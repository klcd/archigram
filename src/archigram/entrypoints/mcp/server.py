"""ArchiGram MCP Control Plane Server exposing digest, 5-Gate lint, and view preview tools."""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import yaml
from mcp.server.mcpserver import MCPServer as FastMCP
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from archigram.domain.diagnostics import (
    DiagnosticSeverity,
    GateId,
    LayoutDiagnosticReceipt,
    LintDiagnostic,
    LintReport,
    QualityProfile,
    resolve_quality_profile,
)
from archigram.domain.edit_trace import (
    AgentEditStep,
    AgentEditTraceIR,
    EditFootprint,
    EditGateReceipt,
    EditOperation,
    build_agent_edit_trace,
    dump_edit_trace_json,
)
from archigram.domain.spec import (
    BypassVerticesRule,
    CollapsePartitionRule,
    CurationSpecV1,
    DiagramViewSpec,
    NonBlankStr,
    PruneLeavesRule,
    SimplifyConfig,
    TraceCompactionConfig,
    ViewRule,
    ViewScope,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.mcp.propose_loop import (
    CompiledViewPreview,
    CuratedViewsPreviewReport,
    EditFailureIndex,
    diff_specs_to_edit_steps,
    evaluate_curation_spec,
    make_schema_error_diagnostic,
    parse_canonical_ir_json,
    record_schema_error_step,
)
from archigram.entrypoints.mcp.stateful import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    McpTransport,
    ProjectedGraphResponse,
    StatefulMcpSessionStore,
    display_relative_path,
    normalize_allowed_roots,
    project_allowlisted_graph,
    resolve_allowlisted_path,
    validate_project_inputs,
)
from archigram.features.digest import GraphDigestGenerator, StructuralDigest, TraceDigest
from archigram.features.lint_grounding import collect_observed_symbols

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from archigram.domain.ir import CanonicalIR

_DIGEST_GENERATOR = GraphDigestGenerator()
_CHARS_PER_TOKEN = 3
_MIN_TOKEN_BUDGET = 64
_MAX_TOKEN_BUDGET = 4_000
_SPEC_ALLOWED_SUFFIXES: frozenset[str] = frozenset({".yaml", ".yml"})
_FORBIDDEN_INVARIANT_FIELDS: frozenset[str] = frozenset(
    {
        "invariants",
        "protected_nodes",
        "preserve_reachability",
        "require_reachability",
        "preserve_partial_order",
        "forbid_new_cycles",
        "node_budget",
        "edge_budget_max",
        "overflow_strategy",
    }
)
_VIEW_SCOPE_ADAPTER: TypeAdapter[ViewScope] = TypeAdapter(ViewScope)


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

    def seed_prior_spec(self, spec: CurationSpecV1, session_id: str = "default") -> None:
        """Initialize baseline spec for diffing if no prior spec was recorded yet."""
        state = self._state_for(session_id)
        if state.prior_spec is None:
            state.prior_spec = spec

    def record_rejected_step(
        self,
        view_id: str,
        report: LintReport,
        *,
        session_id: str = "default",
        summary: str = "",
    ) -> None:
        """Record a rejected mutation step preserving view_id and failed gate receipt."""
        state = self._state_for(session_id)
        state.turn += 1
        idx = state.step_counter[0]
        state.step_counter[0] += 1
        trig = (
            state.failure_index.match_trigger(view_id, None)
            if state.failure_index is not None
            else None
        )
        step = AgentEditStep(
            step_id=f"t{state.turn}_s{idx}_{view_id}_rejected",
            turn=state.turn,
            view_id=view_id,
            operation=EditOperation.REPAIR_OVERRIDE,
            footprint=EditFootprint(invariants_touched=("curation_mutation",)),
            gate_report=EditGateReceipt.from_lint_report(report, accepted=False),
            triggered_by_step_id=trig,
            summary=summary or f"Turn {state.turn} rejected curation mutation on '{view_id}'",
        )
        state.steps.append(step)
        state.failure_index = EditFailureIndex.from_steps([step])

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


def _make_quality_error_diagnostic(exc: Exception) -> LintDiagnostic:
    return LintDiagnostic(
        gate=GateId.GATE_1_GROUNDING,
        severity=DiagnosticSeverity.ERROR,
        code="INVALID_QUALITY_PROFILE",
        message=str(exc).strip() or "Invalid quality profile.",
        offending_symbols=("quality",),
        repair_hint="Pass quality='draft', quality='strict', or omit quality (None).",
    )


def _evaluate_for_mcp(
    ir_json: str,
    spec_yaml: str,
    recorder: McpSessionTraceRecorder,
    session_id: str = "default",
    quality: QualityProfile | str | None = None,
) -> CuratedViewsPreviewReport:
    try:
        resolved_quality = resolve_quality_profile(quality)
    except ValueError as exc:
        report = LintReport.from_diagnostics((_make_quality_error_diagnostic(exc),))
        recorder.record_evaluation(
            None, None, report, session_id=session_id, raw_yaml_len=len(spec_yaml)
        )
        return CuratedViewsPreviewReport(
            passed=False, lint_report=report, views=(), receipts=report.receipts
        )

    try:
        ir = parse_canonical_ir_json(ir_json)
    except Exception as exc:
        report = LintReport.from_diagnostics(
            (_make_ir_error_diagnostic(exc),), quality=resolved_quality
        )
        recorder.record_evaluation(
            None, None, report, session_id=session_id, raw_yaml_len=len(spec_yaml)
        )
        return CuratedViewsPreviewReport(
            passed=False,
            lint_report=report,
            views=(),
            quality=resolved_quality,
            receipts=report.receipts,
        )

    try:
        spec = parse_curation_spec_yaml(spec_yaml)
    except Exception as exc:
        report = LintReport.from_diagnostics(
            (make_schema_error_diagnostic(exc),), quality=resolved_quality
        )
        recorder.record_evaluation(
            ir, None, report, session_id=session_id, raw_yaml_len=len(spec_yaml)
        )
        return CuratedViewsPreviewReport(
            passed=False,
            lint_report=report,
            views=(),
            quality=resolved_quality,
            receipts=report.receipts,
        )

    preview_report = evaluate_curation_spec(ir, spec, quality=resolved_quality)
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


def validate_curation_spec(
    ir_json: str,
    spec_yaml: str,
    quality: QualityProfile | str | None = None,
) -> str:
    """Parse CurationSpecV1 YAML, run reductions + Gates 1-5, and return JSON LintReport."""
    preview_report = _evaluate_for_mcp(
        ir_json, spec_yaml, _DEFAULT_SESSION_RECORDER, quality=quality
    )
    return preview_report.lint_report.model_dump_json(indent=2, by_alias=True)


def preview_curated_views(
    ir_json: str,
    spec_yaml: str,
    quality: QualityProfile | str | None = None,
) -> str:
    """Compile every view in CurationSpecV1 and return JSON counts, lint report, and diagrams."""
    preview_report = _evaluate_for_mcp(
        ir_json, spec_yaml, _DEFAULT_SESSION_RECORDER, quality=quality
    )
    return preview_report.model_dump_json(indent=2, by_alias=True)


def get_session_edit_trace(
    session_id: str = "default",
    *,
    recorder: McpSessionTraceRecorder | None = None,
) -> str:
    """Return the recorded SP-Poset AgentEditTraceIR JSON for an MCP evaluation session."""
    active_recorder = recorder if recorder is not None else _DEFAULT_SESSION_RECORDER
    return active_recorder.dump_trace_json(session_id)


class PruneLeavesParams(BaseModel):
    """Closed-world parameters for the `prune_leaves` MCP mutation op."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonBlankStr
    node_id_globs: tuple[NonBlankStr, ...] = Field(min_length=1)
    direction: Literal["sink", "root", "both"] = "sink"


class BypassVerticesParams(BaseModel):
    """Closed-world parameters for `bypass_vertices` / `bypass_intermediate` MCP ops."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonBlankStr
    node_id_globs: tuple[NonBlankStr, ...] = Field(min_length=1)
    preserve_edge_relations: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    preserve_concurrency_kind: bool = True
    max_fanout_product: int = Field(default=25, ge=1)


class CollapsePartitionParams(BaseModel):
    """Closed-world parameters for `collapse_partition` / `collapse_subgraphs` MCP ops."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonBlankStr
    target_node_id: NonBlankStr
    label: NonBlankStr
    summary: str = ""
    member_globs: tuple[NonBlankStr, ...] = Field(min_length=1)
    exclude_ids: tuple[NonBlankStr, ...] = Field(default_factory=tuple)


class DeleteRuleParams(BaseModel):
    """Closed-world parameters for deleting a single view rule by ID."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: NonBlankStr


class SourceDigestResponse(BaseModel):
    """Bounded JSON response returned by `inspect_source_digest`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: Literal[True] = True
    source_path: str
    ir_mode: str
    digest: StructuralDigest | TraceDigest
    digest_markdown: str
    truncated: bool = False


class SourceDigestErrorResponse(BaseModel):
    """Structured diagnostic error returned by `inspect_source_digest` on rejection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: Literal[False] = False
    error_code: str
    message: str
    repair_hint: str


class CurationMutationRequest(BaseModel):
    """Closed-world mutation request payload for `apply_curation_rule_op`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    spec_path: str
    view_id: NonBlankStr
    op: NonBlankStr
    params_json: str
    source_path: str | None = None
    dry_run: bool = True
    quality: QualityProfile | str | None = None


class CurationMutationReport(BaseModel):
    """Structured JSON outcome returned by `mutate_curation_spec`."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    passed: bool
    persisted: bool
    dry_run: bool
    spec_path: str
    view_id: str
    op: str
    lint_report: LintReport
    views: tuple[CompiledViewPreview, ...] = Field(default_factory=tuple)
    quality: QualityProfile | None = None
    receipts: tuple[LayoutDiagnosticReceipt, ...] = Field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class IsolatedMcpConfig:
    """Server-side allowlist, recorder, session store, and IR loader settings for isolated MCP."""

    allowed_roots: tuple[Path, ...] | None = None
    default_spec_path: Path | None = None
    recorder: McpSessionTraceRecorder | None = None
    session_id: str = "default"
    ir_loader: Callable[[Path], CanonicalIR] | None = None
    session_store: StatefulMcpSessionStore | None = None


_display_relative_path = display_relative_path


def _default_ir_loader(source_path: Path) -> CanonicalIR:
    pipeline_mod = importlib.import_module("archigram.entrypoints.cli.pipeline")
    loader = cast("Callable[[Path], CanonicalIR]", pipeline_mod.load_canonical_ir)
    return loader(source_path)


def _slice_structural_digest(digest: StructuralDigest, limit: int) -> StructuralDigest:
    return digest.model_copy(
        update={
            "containment_summary": digest.containment_summary[:limit],
            "top_hubs": digest.top_hubs[:limit],
            "communities": digest.communities[:limit],
            "community_couplings": digest.community_couplings[:limit],
            "candidate_leaf_sinks": digest.candidate_leaf_sinks[:limit],
            "candidate_wrappers": digest.candidate_wrappers[:limit],
        }
    )


def _slice_trace_digest(digest: TraceDigest, limit: int) -> TraceDigest:
    return digest.model_copy(
        update={
            "participants": digest.participants[:limit],
            "concurrent_fanout_hotspots": digest.concurrent_fanout_hotspots[:limit],
            "repeating_loop_hotspots": digest.repeating_loop_hotspots[:limit],
            "recursive_call_hotspots": digest.recursive_call_hotspots[:limit],
        }
    )


def _slice_digest(
    digest: StructuralDigest | TraceDigest,
    limit: int,
) -> StructuralDigest | TraceDigest:
    if isinstance(digest, StructuralDigest):
        return _slice_structural_digest(digest, limit)
    return _slice_trace_digest(digest, limit)


def _fit_digest_response_to_budget(
    display_path: str,
    ir_mode: str,
    raw_digest: StructuralDigest | TraceDigest,
    clamped_tokens: int,
) -> str:
    max_chars = min(12_000, clamped_tokens * _CHARS_PER_TOKEN)
    max_items = max(3, min(25, clamped_tokens // 180))
    bounded = _slice_digest(raw_digest, max_items)
    md = _clamp_digest_to_tokens(
        _DIGEST_GENERATOR.to_compact_markdown(bounded, max_items_per_section=max_items),
        clamped_tokens,
    )
    initial = SourceDigestResponse(
        source_path=display_path,
        ir_mode=ir_mode,
        digest=bounded,
        digest_markdown=md,
        truncated=False,
    ).model_dump_json(indent=2)
    if len(initial) <= max_chars:
        return initial

    for cap in (5, 2, 0):
        sliced = _slice_digest(raw_digest, cap)
        md_cap = (
            ""
            if cap == 0
            else _clamp_digest_to_tokens(
                _DIGEST_GENERATOR.to_compact_markdown(sliced, max_items_per_section=cap),
                max(_MIN_TOKEN_BUDGET, clamped_tokens // 2),
            )
        )
        candidate = SourceDigestResponse(
            source_path=display_path,
            ir_mode=ir_mode,
            digest=sliced,
            digest_markdown=md_cap,
            truncated=True,
        )
        for indent_val in (2, None):
            rendered = candidate.model_dump_json(indent=indent_val)
            if len(rendered) <= max_chars:
                return rendered

    return SourceDigestResponse(
        source_path=display_path,
        ir_mode=ir_mode,
        digest=_slice_digest(raw_digest, 0),
        digest_markdown="",
        truncated=True,
    ).model_dump_json()


def _inspect_source_digest_with_config(
    source_path: str,
    max_tokens: int,
    config: IsolatedMcpConfig,
    session_id: str,
) -> str:
    recorder = config.recorder if config.recorder is not None else _DEFAULT_SESSION_RECORDER
    loader = config.ir_loader if config.ir_loader is not None else _default_ir_loader
    try:
        roots = normalize_allowed_roots(config.allowed_roots)
        resolved = resolve_allowlisted_path(source_path, roots, must_exist=True)
        ir = loader(resolved)
    except FileNotFoundError as exc:
        return SourceDigestErrorResponse(
            error_code="SOURCE_NOT_FOUND",
            message=str(exc),
            repair_hint="Provide an existing source file or directory inside the allowlisted root.",
        ).model_dump_json(indent=2)
    except (ValueError, OSError, SyntaxError, ValidationError) as exc:
        return SourceDigestErrorResponse(
            error_code="SOURCE_EXTRACTION_REJECTED",
            message=str(exc),
            repair_hint=(
                "Pass a valid source path strictly inside the allowlisted root "
                "(no '..' traversal or escaping symlinks)."
            ),
        ).model_dump_json(indent=2)

    recorder.record_digest(ir, session_id=session_id)
    clamped_tokens = max(_MIN_TOKEN_BUDGET, min(max_tokens, _MAX_TOKEN_BUDGET))
    raw_digest = _DIGEST_GENERATOR.digest(ir)
    display_path = _display_relative_path(resolved, roots)
    return _fit_digest_response_to_budget(display_path, ir.ir_mode, raw_digest, clamped_tokens)


def inspect_source_digest(
    source_path: str,
    max_tokens: int = 3800,
    *,
    allowed_roots: Sequence[Path | str] | None = None,
    recorder: McpSessionTraceRecorder | None = None,
    session_id: str = "default",
    ir_loader: Callable[[Path], CanonicalIR] | None = None,
) -> str:
    """Resolve `source_path` in `allowed_roots`, extract CanonicalIR, and return bounded JSON."""
    roots = tuple(Path(r) for r in allowed_roots) if allowed_roots is not None else None
    config = IsolatedMcpConfig(
        allowed_roots=roots,
        recorder=recorder,
        session_id=session_id,
        ir_loader=ir_loader,
    )
    return _inspect_source_digest_with_config(source_path, max_tokens, config, session_id)


def _upsert_view_rule(view: DiagramViewSpec, rule: ViewRule) -> DiagramViewSpec:
    updated_rules: list[ViewRule] = []
    replaced = False
    for existing in view.rules:
        if existing.id == rule.id:
            updated_rules.append(rule)
            replaced = True
        else:
            updated_rules.append(existing)
    if not replaced:
        updated_rules.append(rule)
    return view.model_copy(update={"rules": tuple(updated_rules)})


def _op_prune_leaves(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    params = PruneLeavesParams.model_validate(payload)
    rule = PruneLeavesRule(
        id=params.id,
        node_id_globs=params.node_id_globs,
        direction=params.direction,
    )
    return _upsert_view_rule(view, rule)


def _op_bypass_vertices(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    params = BypassVerticesParams.model_validate(payload)
    rule = BypassVerticesRule(
        id=params.id,
        node_id_globs=params.node_id_globs,
        preserve_edge_relations=params.preserve_edge_relations,
        preserve_concurrency_kind=params.preserve_concurrency_kind,
        max_fanout_product=params.max_fanout_product,
    )
    return _upsert_view_rule(view, rule)


def _op_collapse_partition(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    params = CollapsePartitionParams.model_validate(payload)
    rule = CollapsePartitionRule(
        id=params.id,
        target_node_id=params.target_node_id,
        label=params.label,
        summary=params.summary,
        member_globs=params.member_globs,
        exclude_ids=params.exclude_ids,
    )
    return _upsert_view_rule(view, rule)


def _op_delete_rule(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    params = DeleteRuleParams.model_validate(payload)
    remaining = tuple(r for r in view.rules if r.id != params.id)
    if len(remaining) == len(view.rules):
        msg = f"Rule '{params.id}' not found in view '{view.id}'."
        raise ValueError(msg)
    return view.model_copy(update={"rules": remaining})


def _op_set_scope(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    scope = _VIEW_SCOPE_ADAPTER.validate_python(payload)
    return view.model_copy(update={"scope": scope})


def _op_set_trace_compaction(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    cfg = TraceCompactionConfig.model_validate(payload)
    return view.model_copy(update={"trace_compaction": cfg})


def _op_set_simplify(view: DiagramViewSpec, payload: dict[str, object]) -> DiagramViewSpec:
    cfg = SimplifyConfig.model_validate(payload)
    return view.model_copy(update={"simplify": cfg})


_MUTATION_HANDLERS: dict[str, Callable[[DiagramViewSpec, dict[str, object]], DiagramViewSpec]] = {
    "prune_leaves": _op_prune_leaves,
    "bypass_vertices": _op_bypass_vertices,
    "bypass_intermediate": _op_bypass_vertices,
    "collapse_partition": _op_collapse_partition,
    "collapse_subgraphs": _op_collapse_partition,
    "delete_rule": _op_delete_rule,
    "set_scope": _op_set_scope,
    "set_trace_compaction": _op_set_trace_compaction,
    "set_simplify": _op_set_simplify,
}


def _parse_params_dict(params_json: str) -> dict[str, object]:
    loaded: object = json.loads(params_json)
    if not isinstance(loaded, dict):
        msg = "params_json must decode to a JSON object."
        raise ValueError(msg)
    return {str(k): v for k, v in loaded.items()}


def _verify_invariants_unchanged(
    original_spec: CurationSpecV1,
    updated_spec: CurationSpecV1,
) -> None:
    if original_spec.global_abstractions != updated_spec.global_abstractions:
        msg = "MCP mutation cannot alter global_abstractions."
        raise ValueError(msg)
    if [v.id for v in original_spec.views] != [v.id for v in updated_spec.views]:
        msg = "MCP mutation cannot add, remove, or reorder views."
        raise ValueError(msg)
    for orig_view, next_view in zip(original_spec.views, updated_spec.views, strict=True):
        if orig_view.invariants != next_view.invariants:
            msg = f"MCP mutation cannot modify view.invariants on '{orig_view.id}'."
            raise ValueError(msg)


def _safe_quality_for_error(raw_quality: QualityProfile | str | None) -> QualityProfile | None:
    try:
        return resolve_quality_profile(raw_quality)
    except ValueError:
        return None


def _mutation_error_report(
    request: CurationMutationRequest,
    *,
    code: str,
    message: str,
    repair_hint: str,
    recorder: McpSessionTraceRecorder,
    session_id: str,
) -> CurationMutationReport:
    resolved_quality = _safe_quality_for_error(request.quality)
    diag = LintDiagnostic(
        gate=GateId.GATE_1_GROUNDING,
        severity=DiagnosticSeverity.ERROR,
        code=code,
        view_id=request.view_id,
        offending_symbols=(request.view_id,),
        message=message,
        repair_hint=repair_hint,
    )
    report = LintReport.from_diagnostics((diag,), quality=resolved_quality)
    recorder.record_rejected_step(
        request.view_id,
        report,
        session_id=session_id,
        summary=f"Rejected {request.op} on '{request.view_id}': {code}",
    )
    return CurationMutationReport(
        passed=False,
        persisted=False,
        dry_run=request.dry_run,
        spec_path=request.spec_path,
        view_id=request.view_id,
        op=request.op,
        lint_report=report,
        views=(),
        quality=resolved_quality,
        receipts=report.receipts,
    )


def _mutate_spec_object(
    original_spec: CurationSpecV1,
    request: CurationMutationRequest,
) -> CurationSpecV1:
    handler = _MUTATION_HANDLERS.get(request.op)
    if handler is None:
        allowed = ", ".join(sorted(_MUTATION_HANDLERS))
        msg = f"Unsupported or forbidden mutation op {request.op!r}; allowed ops: {allowed}."
        raise ValueError(msg)

    payload = _parse_params_dict(request.params_json)
    forbidden_keys = sorted(_FORBIDDEN_INVARIANT_FIELDS.intersection(payload))
    if forbidden_keys:
        msg = (
            f"Forbidden invariant field(s) {forbidden_keys} in params_json: "
            "MCP tools cannot mutate view invariants."
        )
        raise ValueError(msg)

    target_view = next((v for v in original_spec.views if v.id == request.view_id), None)
    if target_view is None:
        msg = f"View '{request.view_id}' not found in spec."
        raise ValueError(msg)

    updated_view = handler(target_view, payload)
    new_views = tuple(updated_view if v.id == request.view_id else v for v in original_spec.views)
    candidate = original_spec.model_copy(update={"views": new_views})
    validated = CurationSpecV1.model_validate(candidate.model_dump(mode="python"))
    _verify_invariants_unchanged(original_spec, validated)
    return validated


def _persist_if_allowed(
    resolved_spec: Path,
    updated_spec: CurationSpecV1,
    *,
    dry_run: bool,
    gates_passed: bool,
) -> bool:
    if dry_run or not gates_passed:
        return False
    resolved_spec.write_text(dump_curation_spec_yaml(updated_spec), encoding="utf-8")
    return True


def _finalize_mutation_with_source(
    request: CurationMutationRequest,
    source_path: str,
    resolved_spec: Path,
    updated_spec: CurationSpecV1,
    roots: tuple[Path, ...],
    cfg: IsolatedMcpConfig,
) -> CurationMutationReport:
    recorder = cfg.recorder if cfg.recorder is not None else _DEFAULT_SESSION_RECORDER
    loader = cfg.ir_loader if cfg.ir_loader is not None else _default_ir_loader
    resolved_quality = resolve_quality_profile(request.quality)
    try:
        resolved_source = resolve_allowlisted_path(source_path, roots, must_exist=True)
        observed_ir = loader(resolved_source)
    except (FileNotFoundError, ValueError, OSError, SyntaxError, ValidationError) as exc:
        return _mutation_error_report(
            request,
            code="SOURCE_EXTRACTION_REJECTED",
            message=str(exc),
            repair_hint="Provide an existing, valid source path strictly inside allowlisted root.",
            recorder=recorder,
            session_id=cfg.session_id,
        )

    preview_report = evaluate_curation_spec(observed_ir, updated_spec, quality=resolved_quality)
    dumped_yaml = dump_curation_spec_yaml(updated_spec)
    recorder.record_evaluation(
        observed_ir,
        updated_spec,
        preview_report.lint_report,
        session_id=cfg.session_id,
        raw_yaml_len=len(dumped_yaml),
    )
    persisted = _persist_if_allowed(
        resolved_spec,
        updated_spec,
        dry_run=request.dry_run,
        gates_passed=preview_report.passed,
    )
    return CurationMutationReport(
        passed=preview_report.passed,
        persisted=persisted,
        dry_run=request.dry_run,
        spec_path=_display_relative_path(resolved_spec, roots),
        view_id=request.view_id,
        op=request.op,
        lint_report=preview_report.lint_report,
        views=preview_report.views,
        quality=preview_report.quality,
        receipts=preview_report.receipts,
    )


def apply_curation_rule_op(
    request: CurationMutationRequest,
    *,
    config: IsolatedMcpConfig | None = None,
) -> CurationMutationReport:
    """Apply a closed-world view rule/scope mutation with invariant lock and Gate 1-5 checks."""
    cfg = config if config is not None else IsolatedMcpConfig()
    recorder = cfg.recorder if cfg.recorder is not None else _DEFAULT_SESSION_RECORDER
    raw_spec = request.spec_path.strip() or (
        str(cfg.default_spec_path) if cfg.default_spec_path is not None else ""
    )

    try:
        resolved_quality = resolve_quality_profile(request.quality)
        roots = normalize_allowed_roots(cfg.allowed_roots)
        resolved_spec = resolve_allowlisted_path(
            raw_spec,
            roots,
            must_exist=True,
            allowed_suffixes=sorted(_SPEC_ALLOWED_SUFFIXES),
        )
        original_spec = parse_curation_spec_yaml(resolved_spec.read_text(encoding="utf-8"))
        updated_spec = _mutate_spec_object(original_spec, request)
    except (
        FileNotFoundError,
        ValueError,
        OSError,
        json.JSONDecodeError,
        yaml.YAMLError,
        ValidationError,
    ) as exc:
        err_msg = str(exc)
        err_code = (
            "FORBIDDEN_INVARIANT_MUTATION"
            if "invariant" in err_msg.lower()
            else "CURATION_MUTATION_REJECTED"
        )
        return _mutation_error_report(
            request,
            code=err_code,
            message=err_msg,
            repair_hint=(
                "Provide a valid allowlisted .yaml spec path, existing view_id, closed-world "
                "op, and schema-valid params_json without extra or invariant fields."
            ),
            recorder=recorder,
            session_id=cfg.session_id,
        )

    recorder.seed_prior_spec(original_spec, session_id=cfg.session_id)
    if request.source_path is not None:
        return _finalize_mutation_with_source(
            request, request.source_path, resolved_spec, updated_spec, roots, cfg
        )

    report = LintReport(passed=True, quality=resolved_quality)
    dumped_yaml = dump_curation_spec_yaml(updated_spec)
    recorder.record_evaluation(
        None,
        updated_spec,
        report,
        session_id=cfg.session_id,
        raw_yaml_len=len(dumped_yaml),
    )
    persisted = _persist_if_allowed(
        resolved_spec,
        updated_spec,
        dry_run=request.dry_run,
        gates_passed=True,
    )
    return CurationMutationReport(
        passed=True,
        persisted=persisted,
        dry_run=request.dry_run,
        spec_path=_display_relative_path(resolved_spec, roots),
        view_id=request.view_id,
        op=request.op,
        lint_report=report,
        views=(),
        quality=resolved_quality,
        receipts=report.receipts,
    )


def mutate_curation_spec(  # noqa: PLR0913, PLR0917
    spec_path: str,
    view_id: str,
    op: str,
    params_json: str,
    source_path: str | None = None,
    dry_run: bool = True,
    quality: QualityProfile | str | None = None,
) -> str:
    """Apply a closed-world view rule/scope mutation and return JSON CurationMutationReport."""
    request = CurationMutationRequest(
        spec_path=spec_path,
        view_id=view_id,
        op=op,
        params_json=params_json,
        source_path=source_path,
        dry_run=dry_run,
        quality=quality,
    )
    return apply_curation_rule_op(request).model_dump_json(indent=2, by_alias=True)


def _register_legacy_tools(server: FastMCP, active_recorder: McpSessionTraceRecorder) -> None:
    def _tool_get_ir_digest(
        ir_json: str, max_tokens: int = 3800, session_id: str = "default"
    ) -> str:
        return _get_ir_digest_with_recorder(
            ir_json, max_tokens, active_recorder, session_id=session_id
        )

    def _tool_validate_curation_spec(
        ir_json: str,
        spec_yaml: str,
        session_id: str = "default",
        quality: str | None = None,
    ) -> str:
        return _evaluate_for_mcp(
            ir_json, spec_yaml, active_recorder, session_id=session_id, quality=quality
        ).lint_report.model_dump_json(indent=2, by_alias=True)

    def _tool_preview_curated_views(
        ir_json: str,
        spec_yaml: str,
        session_id: str = "default",
        quality: str | None = None,
    ) -> str:
        return _evaluate_for_mcp(
            ir_json, spec_yaml, active_recorder, session_id=session_id, quality=quality
        ).model_dump_json(indent=2, by_alias=True)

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
            "repair_hints, and canonical receipts with supportedFixes."
        ),
    )
    server.add_tool(
        _tool_preview_curated_views,
        name="preview_curated_views",
        description=(
            "Compile every view in CurationSpecV1, returning JSON with per-view "
            "node/edge/branch counts, LintReport + receipts summary, and deterministically "
            "emitted .mmd / .d2 / .puml / .c4 / .dot diagram text."
        ),
    )


def archigram_project(  # noqa: PLR0913, PLR0917
    source_path: str,
    scope: str | None = None,
    depth: int = 2,
    max_nodes: int = 12,
    session_id: str = "default",
    include_edge_rollups: bool = True,
    quality: QualityProfile | str | None = None,
    *,
    allowed_roots: Sequence[Path | str] | None = None,
    session_store: StatefulMcpSessionStore | None = None,
    ir_loader: Callable[[Path], CanonicalIR] | None = None,
) -> str:
    """Project a bounded 8-12 node focus subgraph from an allowlisted source path."""
    validated = validate_project_inputs(
        source_path=source_path,
        scope=scope,
        depth=depth,
        max_nodes=max_nodes,
        session_id=session_id,
        include_edge_rollups=include_edge_rollups,
        quality=quality,
    )
    if isinstance(validated, ProjectedGraphResponse):
        return validated.model_dump_json(indent=2)
    loader = ir_loader if ir_loader is not None else _default_ir_loader
    return project_allowlisted_graph(
        validated,
        allowed_roots=allowed_roots,
        session_store=session_store,
        ir_loader=loader,
    ).model_dump_json(indent=2)


def _register_isolated_tools(
    server: FastMCP,
    config: IsolatedMcpConfig,
) -> None:
    def _tool_archigram_project(  # noqa: PLR0913, PLR0917
        source_path: str,
        scope: str | None = None,
        depth: int = 2,
        max_nodes: int = 12,
        session_id: str = "default",
        include_edge_rollups: bool = True,
        quality: QualityProfile | None = None,
    ) -> str:
        validated = validate_project_inputs(
            source_path=source_path,
            scope=scope,
            depth=depth,
            max_nodes=max_nodes,
            session_id=session_id,
            include_edge_rollups=include_edge_rollups,
            quality=quality,
        )
        if isinstance(validated, ProjectedGraphResponse):
            return validated.model_dump_json(indent=2)
        loader = config.ir_loader if config.ir_loader is not None else _default_ir_loader
        return project_allowlisted_graph(
            validated,
            allowed_roots=config.allowed_roots,
            session_store=config.session_store,
            ir_loader=loader,
        ).model_dump_json(indent=2)

    def _tool_inspect_source_digest(
        source_path: str, max_tokens: int = 3800, session_id: str = "default"
    ) -> str:
        return _inspect_source_digest_with_config(source_path, max_tokens, config, session_id)

    def _tool_mutate_curation_spec(  # noqa: PLR0913, PLR0917
        spec_path: str,
        view_id: str,
        op: str,
        params_json: str,
        source_path: str | None = None,
        dry_run: bool = True,
        quality: str | None = None,
    ) -> str:
        try:
            request = CurationMutationRequest(
                spec_path=spec_path,
                view_id=view_id,
                op=op,
                params_json=params_json,
                source_path=source_path,
                dry_run=dry_run,
                quality=quality,
            )
        except ValidationError as exc:
            recorder = config.recorder if config.recorder is not None else _DEFAULT_SESSION_RECORDER
            return _mutation_error_report(
                CurationMutationRequest.model_construct(
                    spec_path=spec_path,
                    view_id=view_id or "__unknown__",
                    op=op or "__unknown__",
                    params_json=params_json,
                    source_path=source_path,
                    dry_run=dry_run,
                    quality=quality,
                ),
                code="INVALID_MUTATION_REQUEST",
                message=str(exc),
                repair_hint="Provide non-blank view_id and op with valid JSON params_json.",
                recorder=recorder,
                session_id=config.session_id,
            ).model_dump_json(indent=2, by_alias=True)
        return apply_curation_rule_op(request, config=config).model_dump_json(
            indent=2, by_alias=True
        )

    server.add_tool(
        _tool_archigram_project,
        name="archigram_project",
        description=(
            "Project a bounded 8-12 node focus subgraph from an allowlisted source path using "
            "cached CanonicalIR, PageRank/degree scoring, k-hop scope expansion, Node Card "
            "container rollups, and SP-Poset concurrency stats."
        ),
    )
    server.add_tool(
        _tool_inspect_source_digest,
        name="inspect_source_digest",
        description=(
            "Extract CanonicalIR deterministically server-side from an allowlisted source path "
            "and return bounded GraphDigestGenerator JSON (no raw .dot reads)."
        ),
    )
    server.add_tool(
        _tool_mutate_curation_spec,
        name="mutate_curation_spec",
        description=(
            "Apply a closed-world view rule/scope/compaction mutation to an allowlisted "
            "*-views.yaml spec without modifying view invariants, enforcing Gates 1-5 "
            "before persisting when source_path is provided."
        ),
    )


def _register_trace_tool_and_resource(
    server: FastMCP,
    active_recorder: McpSessionTraceRecorder,
    *,
    include_edit_trace_tool: bool,
) -> None:
    def _tool_get_session_edit_trace(session_id: str = "default") -> str:
        return active_recorder.dump_trace_json(session_id)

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


def create_mcp_server(
    name: str = "archigram",
    *,
    include_edit_trace_tool: bool = False,
    include_isolated_tools: bool = False,
    recorder: McpSessionTraceRecorder | None = None,
    isolated_config: IsolatedMcpConfig | None = None,
    session_store: StatefulMcpSessionStore | None = None,
) -> FastMCP:
    """Construct the deterministic ArchiGram MCP server exposing digest, lint, and preview tools."""
    active_recorder = recorder if recorder is not None else McpSessionTraceRecorder()
    server = FastMCP(name)
    _register_legacy_tools(server, active_recorder)
    if include_isolated_tools:
        active_store = session_store if session_store is not None else StatefulMcpSessionStore()
        effective_cfg = (
            IsolatedMcpConfig(
                allowed_roots=isolated_config.allowed_roots,
                default_spec_path=isolated_config.default_spec_path,
                recorder=isolated_config.recorder or active_recorder,
                session_id=isolated_config.session_id,
                ir_loader=isolated_config.ir_loader,
                session_store=isolated_config.session_store or active_store,
            )
            if isolated_config is not None
            else IsolatedMcpConfig(recorder=active_recorder, session_store=active_store)
        )
        _register_isolated_tools(server, effective_cfg)
    _register_trace_tool_and_resource(
        server, active_recorder, include_edit_trace_tool=include_edit_trace_tool
    )
    return server


def create_isolated_mcp_server(  # noqa: PLR0913
    name: str = "archigram",
    *,
    allowed_roots: Sequence[Path | str] | None = None,
    default_spec_path: Path | str | None = None,
    include_edit_trace_tool: bool = True,
    recorder: McpSessionTraceRecorder | None = None,
    ir_loader: Callable[[Path], CanonicalIR] | None = None,
    session_store: StatefulMcpSessionStore | None = None,
) -> FastMCP:
    """Construct an isolated ArchiGram MCP server exposing ONLY server-side IR & rule tools."""
    active_recorder = recorder if recorder is not None else McpSessionTraceRecorder()
    active_store = session_store if session_store is not None else StatefulMcpSessionStore()
    roots = normalize_allowed_roots(allowed_roots)
    spec_default = (
        resolve_allowlisted_path(
            default_spec_path,
            roots,
            must_exist=True,
            allowed_suffixes=sorted(_SPEC_ALLOWED_SUFFIXES),
        )
        if default_spec_path is not None
        else None
    )
    config = IsolatedMcpConfig(
        allowed_roots=roots,
        default_spec_path=spec_default,
        recorder=active_recorder,
        ir_loader=ir_loader,
        session_store=active_store,
    )
    server = FastMCP(name)
    _register_isolated_tools(server, config)
    _register_trace_tool_and_resource(
        server, active_recorder, include_edit_trace_tool=include_edit_trace_tool
    )
    return server


def build_mcp_server(
    *,
    isolated: bool = True,
    include_edit_trace_tool: bool = True,
    config: IsolatedMcpConfig | None = None,
) -> FastMCP:
    """Build either an isolated or legacy FastMCP server from optional `IsolatedMcpConfig`."""
    if isolated:
        cfg = config if config is not None else IsolatedMcpConfig()
        return create_isolated_mcp_server(
            allowed_roots=cfg.allowed_roots,
            default_spec_path=cfg.default_spec_path,
            include_edit_trace_tool=include_edit_trace_tool,
            recorder=cfg.recorder,
            ir_loader=cfg.ir_loader,
            session_store=cfg.session_store,
        )
    return create_mcp_server(
        include_edit_trace_tool=include_edit_trace_tool,
        recorder=config.recorder if config is not None else None,
        isolated_config=config,
    )


def build_mcp_http_app(
    server: FastMCP,
    *,
    transport: McpTransport | str = McpTransport.STREAMABLE_HTTP,
    host: str = DEFAULT_MCP_HOST,
) -> object:
    """Return the Starlette ASGI app for opt-in `streamable-http` or `sse` MCP serving."""
    resolved = McpTransport(transport)
    if resolved is McpTransport.STREAMABLE_HTTP:
        return server.streamable_http_app(host=host)
    if resolved is McpTransport.SSE:
        return server.sse_app(host=host)
    msg = f"HTTP ASGI app requires 'streamable-http' or 'sse' transport, got {resolved.value!r}."
    raise ValueError(msg)


def run_mcp_server(
    *,
    isolated: bool = True,
    include_edit_trace_tool: bool = True,
    transport: McpTransport | str = McpTransport.STDIO,
    host: str = DEFAULT_MCP_HOST,
    port: int = DEFAULT_MCP_PORT,
    config: IsolatedMcpConfig | None = None,
) -> None:
    """Run the ArchiGram MCP server over `stdio` or opt-in HTTP (`streamable-http` / `sse`)."""
    resolved_transport = McpTransport(transport)
    server = build_mcp_server(
        isolated=isolated,
        include_edit_trace_tool=include_edit_trace_tool,
        config=config,
    )
    if resolved_transport is McpTransport.STDIO:
        server.run(transport="stdio")
        return
    server.run(transport=resolved_transport.value, host=host, port=port)


def run_mcp_stdio_server(
    *,
    isolated: bool = True,
    include_edit_trace_tool: bool = True,
    allowed_roots: Sequence[Path | str] | None = None,
    default_spec_path: Path | str | None = None,
    ir_loader: Callable[[Path], CanonicalIR] | None = None,
) -> None:
    """Run the ArchiGram MCP server over stdio."""
    roots = normalize_allowed_roots(allowed_roots) if allowed_roots is not None else None
    spec_path = (
        resolve_allowlisted_path(
            default_spec_path,
            roots,
            must_exist=True,
            allowed_suffixes=sorted(_SPEC_ALLOWED_SUFFIXES),
        )
        if default_spec_path is not None
        else None
    )
    run_mcp_server(
        isolated=isolated,
        include_edit_trace_tool=include_edit_trace_tool,
        transport=McpTransport.STDIO,
        config=IsolatedMcpConfig(
            allowed_roots=roots,
            default_spec_path=spec_path,
            ir_loader=ir_loader,
        ),
    )
