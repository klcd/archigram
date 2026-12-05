"""ArchiGram MCP Control Plane Server exposing digest, 5-Gate lint, and view preview tools."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from mcp.server.mcpserver import MCPServer as FastMCP

from archigram.domain.diagnostics import (
    DiagnosticSeverity,
    GateId,
    LintDiagnostic,
    LintReport,
)
from archigram.domain.edit_trace import (
    AgentEditStep,
    AgentEditTraceIR,
    build_agent_edit_trace,
    dump_edit_trace_json,
)
from archigram.domain.spec import CurationSpecV1, parse_curation_spec_yaml
from archigram.entrypoints.mcp.propose_loop import (
    CuratedViewsPreviewReport,
    EditFailureIndex,
    diff_specs_to_edit_steps,
    evaluate_curation_spec,
    make_schema_error_diagnostic,
    parse_canonical_ir_json,
    record_schema_error_step,
)
from archigram.features.digest import GraphDigestGenerator
from archigram.features.lint_grounding import collect_observed_symbols

if TYPE_CHECKING:
    from archigram.domain.ir import CanonicalIR

_DIGEST_GENERATOR = GraphDigestGenerator()
_CHARS_PER_TOKEN = 3
_MIN_TOKEN_BUDGET = 64
_MAX_TOKEN_BUDGET = 4_000


@dataclass(slots=True)
class _SessionTraceState:
    turn: int = 0
    step_counter: list[int] = field(default_factory=lambda: [0])
    prior_spec: CurationSpecV1 | None = None
    failure_index: EditFailureIndex | None = None
    observed_symbols: set[str] = field(default_factory=set)
    steps: list[AgentEditStep] = field(default_factory=list)


class McpSessionTraceRecorder:
    """In-memory per-session recorder building SP-Poset AgentEditTraceIR across MCP tool calls."""

    def __init__(self) -> None:
        self._sessions: dict[str, _SessionTraceState] = {}

    def _state_for(self, session_id: str) -> _SessionTraceState:
        key = session_id.strip() or "default"
        state = self._sessions.get(key)
        if state is None:
            state = _SessionTraceState()
            self._sessions[key] = state
        return state

    def record_digest(self, ir: CanonicalIR, session_id: str = "default") -> None:
        """Capture observed symbols from an inspected CanonicalIR payload."""
        state = self._state_for(session_id)
        state.observed_symbols.update(collect_observed_symbols(ir))

    def record_evaluation(
        self,
        ir: CanonicalIR | None,
        spec: CurationSpecV1 | None,
        report: LintReport,
        *,
        session_id: str = "default",
        raw_yaml_len: int = 0,
    ) -> None:
        """Record one validate_curation_spec or preview_curated_views evaluation step."""
        state = self._state_for(session_id)
        state.turn += 1
        if ir is not None:
            state.observed_symbols.update(collect_observed_symbols(ir))

        if spec is None:
            turn_steps = [
                record_schema_error_step(
                    state.turn,
                    report,
                    raw_yaml_len,
                    state.step_counter,
                    state.failure_index,
                )
            ]
        else:
            turn_steps = diff_specs_to_edit_steps(
                state.prior_spec,
                spec,
                turn=state.turn,
                report=report,
                step_counter=state.step_counter,
                failure_index=state.failure_index,
            )
            state.prior_spec = spec

        state.steps.extend(turn_steps)
        state.failure_index = None if report.passed else EditFailureIndex.from_steps(turn_steps)

    def build_trace(self, session_id: str = "default") -> AgentEditTraceIR:
        """Build an SP-Poset grouped AgentEditTraceIR for the requested session."""
        key = session_id.strip() or "default"
        state = self._sessions.get(key)
        if state is None:
            return build_agent_edit_trace(
                f"mcp:{key}",
                (),
                metadata={"source": "mcp_server", "session_id": key},
            )
        return build_agent_edit_trace(
            f"mcp:{key}",
            state.steps,
            observed_symbols=tuple(sorted(state.observed_symbols)),
            metadata={"source": "mcp_server", "session_id": key},
        )

    def dump_trace_json(self, session_id: str = "default") -> str:
        """Serialize the session's AgentEditTraceIR to deterministic indented JSON."""
        return dump_edit_trace_json(self.build_trace(session_id))

    def reset(self, session_id: str | None = None) -> None:
        """Clear recorded edit trace state for one session or all sessions."""
        if session_id is None:
            self._sessions.clear()
            return
        self._sessions.pop(session_id.strip() or "default", None)


_DEFAULT_SESSION_RECORDER = McpSessionTraceRecorder()


def _make_ir_error_diagnostic(exc: Exception) -> LintDiagnostic:
    err_text = str(exc).strip() or "Invalid CanonicalIR JSON payload."
    return LintDiagnostic(
        gate=GateId.GATE_1_GROUNDING,
        severity=DiagnosticSeverity.ERROR,
        code="INVALID_CANONICAL_IR_JSON",
        message=f"Failed to parse or validate CanonicalIR JSON: {err_text}",
        offending_symbols=("ir_mode",),
        repair_hint=(
            "Provide a valid CanonicalIR JSON object with schema_version='1.0' and "
            "ir_mode='structural_graph' or 'interaction_trace'."
        ),
    )


def _clamp_digest_to_tokens(markdown: str, max_tokens: int) -> str:
    clamped_tokens = max(_MIN_TOKEN_BUDGET, min(max_tokens, _MAX_TOKEN_BUDGET))
    max_chars = min(12_000, clamped_tokens * _CHARS_PER_TOKEN)
    if len(markdown) <= max_chars:
        return markdown
    suffix = f"\n... [digest truncated to stay under {clamped_tokens}-token budget]"
    keep = max(0, max_chars - len(suffix))
    return markdown[:keep] + suffix


def _get_ir_digest_with_recorder(
    ir_json: str,
    max_tokens: int,
    recorder: McpSessionTraceRecorder,
    session_id: str = "default",
) -> str:
    ir = parse_canonical_ir_json(ir_json)
    recorder.record_digest(ir, session_id=session_id)
    clamped_tokens = max(_MIN_TOKEN_BUDGET, min(max_tokens, _MAX_TOKEN_BUDGET))
    max_items = max(3, min(25, clamped_tokens // 180))
    digest_md = _DIGEST_GENERATOR.to_compact_markdown(ir, max_items_per_section=max_items)
    return _clamp_digest_to_tokens(digest_md, clamped_tokens)


def _evaluate_for_mcp(
    ir_json: str,
    spec_yaml: str,
    recorder: McpSessionTraceRecorder,
    session_id: str = "default",
) -> CuratedViewsPreviewReport:
    try:
        ir = parse_canonical_ir_json(ir_json)
    except Exception as exc:
        report = LintReport.from_diagnostics((_make_ir_error_diagnostic(exc),))
        recorder.record_evaluation(
            None, None, report, session_id=session_id, raw_yaml_len=len(spec_yaml)
        )
        return CuratedViewsPreviewReport(passed=False, lint_report=report, views=())

    try:
        spec = parse_curation_spec_yaml(spec_yaml)
    except Exception as exc:
        report = LintReport.from_diagnostics((make_schema_error_diagnostic(exc),))
        recorder.record_evaluation(
            ir, None, report, session_id=session_id, raw_yaml_len=len(spec_yaml)
        )
        return CuratedViewsPreviewReport(passed=False, lint_report=report, views=())

    preview_report = evaluate_curation_spec(ir, spec)
    recorder.record_evaluation(
        ir,
        spec,
        preview_report.lint_report,
        session_id=session_id,
        raw_yaml_len=len(spec_yaml),
    )
    return preview_report


def get_ir_digest(ir_json: str, max_tokens: int = 3800) -> str:
    """Validate CanonicalIR JSON and return a compact (<4,000-token) Markdown digest."""
    return _get_ir_digest_with_recorder(ir_json, max_tokens, _DEFAULT_SESSION_RECORDER)


def validate_curation_spec(ir_json: str, spec_yaml: str) -> str:
    """Parse CurationSpecV1 YAML, run reductions + Gates 1-5, and return JSON LintReport."""
    preview_report = _evaluate_for_mcp(ir_json, spec_yaml, _DEFAULT_SESSION_RECORDER)
    return preview_report.lint_report.model_dump_json(indent=2)


def preview_curated_views(ir_json: str, spec_yaml: str) -> str:
    """Compile every view in CurationSpecV1 and return JSON counts, lint report, and diagrams."""
    preview_report = _evaluate_for_mcp(ir_json, spec_yaml, _DEFAULT_SESSION_RECORDER)
    return preview_report.model_dump_json(indent=2)


def get_session_edit_trace(
    session_id: str = "default",
    *,
    recorder: McpSessionTraceRecorder | None = None,
) -> str:
    """Return the recorded SP-Poset AgentEditTraceIR JSON for an MCP evaluation session."""
    active_recorder = recorder if recorder is not None else _DEFAULT_SESSION_RECORDER
    return active_recorder.dump_trace_json(session_id)


def create_mcp_server(
    name: str = "archigram",
    *,
    include_edit_trace_tool: bool = False,
    recorder: McpSessionTraceRecorder | None = None,
) -> FastMCP:
    """Construct the deterministic ArchiGram MCP server exposing digest, lint, and preview tools."""
    active_recorder = recorder if recorder is not None else McpSessionTraceRecorder()
    server = FastMCP(name)

    def _tool_get_ir_digest(
        ir_json: str, max_tokens: int = 3800, session_id: str = "default"
    ) -> str:
        return _get_ir_digest_with_recorder(
            ir_json, max_tokens, active_recorder, session_id=session_id
        )

    def _tool_validate_curation_spec(
        ir_json: str, spec_yaml: str, session_id: str = "default"
    ) -> str:
        return _evaluate_for_mcp(
            ir_json, spec_yaml, active_recorder, session_id=session_id
        ).lint_report.model_dump_json(indent=2)

    def _tool_preview_curated_views(
        ir_json: str, spec_yaml: str, session_id: str = "default"
    ) -> str:
        return _evaluate_for_mcp(
            ir_json, spec_yaml, active_recorder, session_id=session_id
        ).model_dump_json(indent=2)

    def _tool_get_session_edit_trace(session_id: str = "default") -> str:
        return active_recorder.dump_trace_json(session_id)

    server.add_tool(
        _tool_get_ir_digest,
        name="get_ir_digest",
        description=(
            "Validate CanonicalIR JSON, run GraphDigestGenerator, and return a compact "
            "(<4,000-token) Markdown digest (Louvain clusters, PageRank hubs, leaf sinks, "
            "wrapper chains, and R5/R6 concurrent fanout hotspots)."
        ),
    )
    server.add_tool(
        _tool_validate_curation_spec,
        name="validate_curation_spec",
        description=(
            "Parse CurationSpecV1 YAML, execute reductions + Gates 1-5, and return a "
            "structured JSON LintReport with passed, offending_symbols, witness_path, "
            "and actionable repair_hints."
        ),
    )
    server.add_tool(
        _tool_preview_curated_views,
        name="preview_curated_views",
        description=(
            "Compile every view in CurationSpecV1, returning JSON with per-view "
            "node/edge/branch counts, LintReport summary, and deterministically emitted "
            ".mmd / .d2 / .puml / .c4 / .dot diagram text."
        ),
    )
    if include_edit_trace_tool:
        server.add_tool(
            _tool_get_session_edit_trace,
            name="get_session_edit_trace",
            description=(
                "Export the session's recorded AgentEditTraceIR JSON with Gate 1-5 receipts "
                "and SP-Poset Parallel (||) / Sequential (*) edit grouping."
            ),
        )

    @server.resource(
        "archigram://session/{session_id}/edit-trace",
        name="session_edit_trace",
        description="Recorded SP-Poset AgentEditTraceIR JSON for an MCP session.",
        mime_type="application/json",
    )
    def _resource_session_edit_trace(session_id: str = "default") -> str:
        return active_recorder.dump_trace_json(session_id)

    return server


def run_mcp_stdio_server() -> None:
    """Run the ArchiGram MCP server over stdio."""
    server = create_mcp_server(include_edit_trace_tool=True)
    server.run(transport="stdio")
