"""Bounded 3-Turn Lint-Repair Loop, Deterministic Heuristic Proposer, and View Compilation."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from archigram.domain.concurrency import SpanInterval, cluster_overlapping_siblings
from archigram.domain.diagnostics import (
    DiagnosticSeverity,
    GateId,
    LayoutDiagnosticReceipt,
    LintDiagnostic,
    LintReport,
    QualityProfile,
    evaluate_report_for_quality,
    resolve_quality_profile,
)
from archigram.domain.edit_trace import (
    GLOBAL_VIEW_ID,
    AgentEditStep,
    AgentEditTraceIR,
    EditFootprint,
    EditGateReceipt,
    EditOperation,
    build_agent_edit_trace,
    dump_edit_trace_json,
)
from archigram.domain.ir import (
    CanonicalIR,
    EdgeRelation,
    InteractionTraceIR,
    StructuralGraphIR,
)
from archigram.domain.spec import (
    BudgetRange,
    BypassVerticesRule,
    CollapsePartitionRule,
    CurationSpecV1,
    DiagramVariant,
    DiagramViewSpec,
    FullScope,
    GlobalAbstractionRule,
    IRMode,
    KHopNeighborhoodScope,
    PruneLeavesRule,
    ReachabilityAssertion,
    TargetRenderer,
    TraceCompactionConfig,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.domain.style import (
    DEFAULT_MERMAID_THEME,
    NEUTRAL_BORDER_HEX,
    TRANSPARENT_FILL,
    LinePattern,
    MermaidThemeConfig,
    resolve_edge_visual_style,
)
from archigram.features.digest import (
    GraphDigestGenerator,
    StructuralDigest,
)
from archigram.features.emit_d2 import D2Emitter
from archigram.features.emit_html import HtmlInteractiveEmitter
from archigram.features.emit_likec4 import LikeC4Emitter
from archigram.features.emit_mermaid import MermaidEmitter
from archigram.features.emit_plantuml import PlantUmlEmitter
from archigram.features.lint_budget import (
    CognitiveBudgetAndOrphanGate,
    apply_spanning_tree_edge_fallback,
)
from archigram.features.lint_grounding import (
    GroundingAndBoundaryGate,
    collect_observed_symbols,
    matches_glob,
)
from archigram.features.lint_syntax import Gate5SyntaxHarness
from archigram.features.lint_topology import TopologicalInvariantGate
from archigram.features.reduce_structural import (
    CycleInducedError,
    StructuralTopologicalReducer,
)
from archigram.features.reduce_trace import TraceCompactionEngine

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from archigram.ports.contracts import DiagramEmitterPort

_CANONICAL_IR_ADAPTER: TypeAdapter[CanonicalIR] = TypeAdapter(CanonicalIR)
_DIGEST_GENERATOR = GraphDigestGenerator()
_STRUCTURAL_REDUCER = StructuralTopologicalReducer()
_TRACE_COMPACTOR = TraceCompactionEngine()
_GATE_1_2 = GroundingAndBoundaryGate()
_GATE_3 = TopologicalInvariantGate()
_GATE_4 = CognitiveBudgetAndOrphanGate()
_GATE_5 = Gate5SyntaxHarness()
_EMITTERS: dict[TargetRenderer, DiagramEmitterPort] = {
    TargetRenderer.MERMAID: MermaidEmitter(),
    TargetRenderer.D2: D2Emitter(),
    TargetRenderer.PLANTUML: PlantUmlEmitter(),
    TargetRenderer.LIKEC4: LikeC4Emitter(),
}


def parse_canonical_ir_json(ir_json: str) -> CanonicalIR:
    """Parse and validate a raw JSON string into a CanonicalIR instance."""
    return _CANONICAL_IR_ADAPTER.validate_json(ir_json)


@runtime_checkable
class RuleProposerProtocol(Protocol):
    """Protocol for temperature-0 LLM or deterministic rule-based CurationSpecV1 proposers."""

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str: ...


class CompiledViewPreview(BaseModel):
    """Compiled preview metrics, emitted diagram text, and lint summary for a single view."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    view_id: str
    title: str
    ir_mode: str
    target_renderer: str
    node_count: int = Field(ge=0)
    edge_count: int = Field(ge=0)
    branch_count: int = Field(ge=0)
    diagram_text: str
    overflow_markdown_table: str = ""
    syntax_valid: bool = True


class CuratedViewsPreviewReport(BaseModel):
    """Structured JSON preview payload returned by the preview_curated_views MCP tool."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    passed: bool
    lint_report: LintReport
    views: tuple[CompiledViewPreview, ...] = Field(default_factory=tuple)
    quality: QualityProfile | None = None
    receipts: tuple[LayoutDiagnosticReceipt, ...] = Field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class ProposeResult:
    """Outcome of executing the bounded 3-turn lint-repair curation spec proposal loop."""

    succeeded: bool
    turns_used: int
    spec: CurationSpecV1 | None
    spec_yaml: str
    final_report: LintReport
    history: tuple[LintReport, ...]
    edit_trace: AgentEditTraceIR | None = None
    circuit_breaker_tripped: bool = False
    stall_count: int = 0
    halt_reason: str = ""
    overrides_capped_count: int = 0
    restored_last_known_good: bool = False
    last_known_good_spec: CurationSpecV1 | None = None
    last_known_good_report: LintReport | None = None


def make_schema_error_diagnostic(exc: Exception) -> LintDiagnostic:
    """Wrap a YAML or CurationSpecV1 schema validation error into a Gate 1 LintDiagnostic."""
    err_text = str(exc).strip() or "Invalid CurationSpecV1 YAML structure."
    return LintDiagnostic(
        gate=GateId.GATE_1_GROUNDING,
        severity=DiagnosticSeverity.ERROR,
        code="INVALID_CURATION_SPEC_SCHEMA",
        message=f"Failed to parse or validate CurationSpecV1 YAML: {err_text}",
        offending_symbols=("schema_version",),
        repair_hint=(
            "Emit valid CurationSpecV1 YAML with schema_version='1.0', valid closed-world "
            "rule operators ('prune_leaves', 'bypass_vertices', 'collapse_partition'), "
            "and non-blank identifiers."
        ),
    )


def _escape_dot_str(value: str) -> str:
    cleaned = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", "\\n")
    )
    return f'"{cleaned}"'


def _dot_preamble_lines(graph_title: str) -> list[str]:
    return [
        f"digraph {_escape_dot_str(graph_title)} {{",
        '  rankdir="LR";',
        f"  bgcolor={_escape_dot_str(TRANSPARENT_FILL)};",
        '  splines="ortho";',
        (
            f'  node [shape="box", style="rounded", '
            f"color={_escape_dot_str(NEUTRAL_BORDER_HEX)}, "
            f"fontcolor={_escape_dot_str(NEUTRAL_BORDER_HEX)}];"
        ),
        f'  edge [penwidth="1.5", fontcolor={_escape_dot_str(NEUTRAL_BORDER_HEX)}];',
    ]


def _dot_line_style(pattern: LinePattern) -> str:
    if pattern is LinePattern.DASHED:
        return "dashed"
    if pattern is LinePattern.BOLD:
        return "bold"
    return "solid"


def _emit_structural_dot(ir: StructuralGraphIR) -> str:
    lines = _dot_preamble_lines(ir.graph_id)
    children_by_parent: dict[str | None, list[str]] = {}
    for sym_id in sorted(ir.nodes):
        parent_id = ir.nodes[sym_id].parent_id
        parent_key = parent_id if (parent_id is not None and parent_id in ir.nodes) else None
        children_by_parent.setdefault(parent_key, []).append(sym_id)

    def _emit_level(parent_key: str | None, indent: str) -> None:
        for sym_id in children_by_parent.get(parent_key, ()):
            node = ir.nodes[sym_id]
            child_ids = children_by_parent.get(sym_id, [])
            kind_val = _escape_dot_str(node.kind.value)
            node_attrs = f"[label={_escape_dot_str(node.label)}, kind={kind_val}, _kind={kind_val}]"
            if child_ids:
                cluster_id = f"cluster_{sym_id}"
                lines.append(f"{indent}subgraph {_escape_dot_str(cluster_id)} {{")
                lines.append(f"{indent}  label={_escape_dot_str(node.label)};")
                lines.append(f"{indent}  bgcolor={_escape_dot_str(TRANSPARENT_FILL)};")
                lines.append(f'{indent}  style="rounded,dashed";')
                lines.append(f"{indent}  color={_escape_dot_str(NEUTRAL_BORDER_HEX)};")
                lines.append(f"{indent}  fontcolor={_escape_dot_str(NEUTRAL_BORDER_HEX)};")
                lines.append(f"{indent}  {_escape_dot_str(sym_id)} {node_attrs};")
                _emit_level(sym_id, indent + "  ")
                lines.append(f"{indent}}}")
            else:
                lines.append(f"{indent}{_escape_dot_str(sym_id)} {node_attrs};")

    _emit_level(None, "  ")
    for edge in sorted(ir.edges, key=lambda e: (e.source, e.target, e.relation.value, e.edge_id)):
        visual = resolve_edge_visual_style(edge.relation, edge.sync_kind)
        style = _dot_line_style(visual.line_pattern)
        rel_str = _escape_dot_str(edge.relation.value)
        lines.append(
            f"  {_escape_dot_str(edge.source)} -> {_escape_dot_str(edge.target)} "
            f"[xlabel={rel_str}, _rel_kind={rel_str}, "
            f"_sync_kind={_escape_dot_str(edge.sync_kind.value)}, "
            f"style={_escape_dot_str(style)}, "
            f"color={_escape_dot_str(visual.stroke_hex)}, "
            f"arrowhead={_escape_dot_str(visual.dot_arrowhead)}];"
        )
    lines.append("}")
    return "\n".join(lines) + "\n"


def _emit_trace_dot(ir: InteractionTraceIR) -> str:
    lines = _dot_preamble_lines(ir.trace_id)
    for pid in sorted(ir.participants):
        participant = ir.participants[pid]
        kind_val = _escape_dot_str(participant.kind.value)
        lines.append(
            f"  {_escape_dot_str(pid)} "
            f"[label={_escape_dot_str(participant.label)}, kind={kind_val}, _kind={kind_val}];"
        )
    ordered_events = sorted(
        ir.events.values(),
        key=lambda ev: (ev.start_ns, ev.end_ns, ev.event_id),
    )
    for event in ordered_events:
        visual = resolve_edge_visual_style(EdgeRelation.CALLS, event.sync_kind)
        style = _dot_line_style(visual.line_pattern)
        lines.append(
            f"  {_escape_dot_str(event.caller_id)} -> {_escape_dot_str(event.callee_id)} "
            f"[xlabel={_escape_dot_str(event.signature)}, "
            f"style={_escape_dot_str(style)}, "
            f"color={_escape_dot_str(visual.stroke_hex)}, "
            f"arrowhead={_escape_dot_str(visual.dot_arrowhead)}];"
        )
    lines.append("}")
    return "\n".join(lines) + "\n"


def emit_deterministic_dot(ir: CanonicalIR) -> str:
    """Emit deterministic Graphviz `.dot` source for StructuralGraphIR or InteractionTraceIR."""
    if isinstance(ir, StructuralGraphIR):
        return _emit_structural_dot(ir)
    return _emit_trace_dot(ir)


def _append_overflow_comment(
    diagram_source: str,
    renderer: TargetRenderer,
    overflow_filename: str,
    overflow_markdown: str,
) -> str:
    if not overflow_markdown:
        return diagram_source
    prefix_map: dict[TargetRenderer, str] = {
        TargetRenderer.MERMAID: "%%",
        TargetRenderer.D2: "#",
        TargetRenderer.PLANTUML: "'",
        TargetRenderer.LIKEC4: "//",
        TargetRenderer.DOT: "//",
        TargetRenderer.HTML: "<!--",
    }
    prefix = prefix_map[renderer]
    row_count = max(0, len(overflow_markdown.splitlines()) - 2)
    comment_lines = [
        f"{prefix} Companion overflow table ({row_count} omitted edges): {overflow_filename}",
        *(f"{prefix} {line}" for line in overflow_markdown.splitlines()),
    ]
    if renderer is TargetRenderer.HTML:
        body_lines = [
            f"Companion overflow table ({row_count} omitted edges): {overflow_filename}",
            *overflow_markdown.splitlines(),
        ]
        safe_comment = "\n".join(line.replace("-->", "-- >") for line in body_lines)
        return diagram_source.rstrip("\n") + f"\n<!--\n{safe_comment}\n-->\n"
    if renderer is TargetRenderer.PLANTUML:
        stripped = diagram_source.rstrip("\n")
        if stripped.endswith("@enduml"):
            body = stripped[: -len("@enduml")].rstrip("\n")
            return "\n".join([body, *comment_lines, "@enduml"]) + "\n"
    return diagram_source.rstrip("\n") + "\n" + "\n".join(comment_lines) + "\n"


def emit_view_source(
    ir: CanonicalIR,
    view: DiagramViewSpec,
    overflow_markdown: str = "",
    mermaid_theme: MermaidThemeConfig = DEFAULT_MERMAID_THEME,
) -> str:
    """Emit deterministic target diagram source for a view, appending overflow comment if any."""
    meta_updates: dict[str, str] = {}
    if view.diagram_variant is not DiagramVariant.AUTO:
        meta_updates["diagram_variant"] = view.diagram_variant.value
    if view.animate_edges is not None:
        meta_updates["animate_edges"] = "true" if view.animate_edges else "false"
    effective_ir = (
        ir.model_copy(update={"metadata": {**ir.metadata, **meta_updates}}) if meta_updates else ir
    )
    if view.target_renderer is TargetRenderer.DOT:
        raw_source = emit_deterministic_dot(effective_ir)
    elif view.target_renderer is TargetRenderer.MERMAID:
        raw_source = MermaidEmitter(mermaid_theme).emit(effective_ir)
    elif view.target_renderer is TargetRenderer.HTML:
        raw_source = HtmlInteractiveEmitter().emit(effective_ir, view=view)
    else:
        emitter = _EMITTERS[view.target_renderer]
        raw_source = emitter.emit(effective_ir)
    overflow_file = f"{view.id}.overflow.md"
    return _append_overflow_comment(
        raw_source, view.target_renderer, overflow_file, overflow_markdown
    )


def emit_view_diagram(
    ir: CanonicalIR,
    renderer: TargetRenderer,
    *,
    diagram_variant: DiagramVariant = DiagramVariant.AUTO,
    animate_edges: bool | None = None,
    mermaid_theme: MermaidThemeConfig = DEFAULT_MERMAID_THEME,
) -> str:
    """Deterministically emit diagram text for a curated view IR and target renderer."""
    synthetic_view = DiagramViewSpec(
        id="preview",
        title="Preview",
        ir_mode=IRMode(ir.ir_mode),
        target_renderer=renderer,
        diagram_variant=diagram_variant,
        animate_edges=animate_edges,
    )
    return emit_view_source(
        ir,
        synthetic_view,
        overflow_markdown="",
        mermaid_theme=mermaid_theme,
    )


def _compute_view_branch_count(curated: CanonicalIR, view: DiagramViewSpec) -> int:
    if isinstance(curated, StructuralGraphIR):
        regions = {e.parallel_region_id for e in curated.edges if e.parallel_region_id is not None}
        return len(regions)
    if len(curated.events) < 2:
        return 0
    intervals = [
        SpanInterval(
            event_id=ev.event_id,
            parent_event_id=ev.parent_event_id,
            clock_domain_id=ev.clock_domain_id,
            start_ns=ev.start_ns,
            end_ns=ev.end_ns,
            callee_id=ev.callee_id,
            signature=ev.signature,
        )
        for ev in curated.events.values()
    ]
    clusters = cluster_overlapping_siblings(
        intervals,
        epsilon_ns=view.trace_compaction.parallel_epsilon_ns,
    )
    return max((len(c.event_ids) for c in clusters), default=0)


def _reduce_single_view(
    observed_ir: CanonicalIR,
    view: DiagramViewSpec,
    global_rules: tuple[GlobalAbstractionRule, ...],
) -> tuple[CanonicalIR | None, list[LintDiagnostic]]:
    if isinstance(observed_ir, StructuralGraphIR) and view.ir_mode is IRMode.STRUCTURAL_GRAPH:
        try:
            reduced = _STRUCTURAL_REDUCER.reduce(observed_ir, view, global_rules)
        except CycleInducedError as exc:
            return None, [
                LintDiagnostic(
                    gate=GateId.GATE_3_TOPOLOGY_POSET,
                    severity=DiagnosticSeverity.ERROR,
                    code="INDUCED_PARTITION_CYCLE",
                    rule_id=exc.rule_id,
                    view_id=view.id,
                    offending_symbols=exc.member_ids or (exc.target_node_id,),
                    witness_path=exc.witness_path,
                    message=str(exc),
                    repair_hint=(
                        f"Split member_globs or add exclude_ids on collapse_partition rule "
                        f"'{exc.rule_id}' to prevent inducing a cycle."
                    ),
                )
            ]
        except ValueError as exc:
            return None, [
                LintDiagnostic(
                    gate=GateId.GATE_1_GROUNDING,
                    severity=DiagnosticSeverity.ERROR,
                    code="REDUCTION_RULE_CONFLICT",
                    view_id=view.id,
                    offending_symbols=(view.id,),
                    message=str(exc),
                    repair_hint="Choose a unique target_node_id or adjust rule globs.",
                )
            ]
        return reduced, []

    if isinstance(observed_ir, InteractionTraceIR) and view.ir_mode is IRMode.INTERACTION_TRACE:
        compacted = _TRACE_COMPACTOR.compact(observed_ir, view.trace_compaction)
        return compacted, []

    return None, [
        LintDiagnostic(
            gate=GateId.GATE_1_GROUNDING,
            severity=DiagnosticSeverity.ERROR,
            code="IR_MODE_MISMATCH",
            view_id=view.id,
            offending_symbols=(view.id,),
            message=(
                f"View '{view.id}' specifies ir_mode='{view.ir_mode.value}', "
                f"which does not match observed ir_mode='{observed_ir.ir_mode}'."
            ),
            repair_hint=f"Set view '{view.id}' ir_mode to '{observed_ir.ir_mode}'.",
        )
    ]


def _preview_and_validate_syntax(
    view: DiagramViewSpec,
    curated: CanonicalIR,
) -> tuple[CompiledViewPreview, list[LintDiagnostic]]:
    render_ir = curated
    overflow_md = ""
    if (
        isinstance(curated, StructuralGraphIR)
        and view.invariants.overflow_strategy == "spanning_tree_table"
        and len(curated.edges) > view.invariants.edge_budget_max
    ):
        render_ir, overflow_md = apply_spanning_tree_edge_fallback(
            curated,
            view.invariants.edge_budget_max,
        )

    diagram_text = emit_view_source(render_ir, view, overflow_markdown="")
    syntax_res = _GATE_5.validate(view.target_renderer.value, diagram_text)
    diagnostics: list[LintDiagnostic] = []
    if not syntax_res.valid:
        err_joined = "; ".join(syntax_res.errors) or "Invalid emitted syntax"
        diagnostics.append(
            LintDiagnostic(
                gate=GateId.GATE_5_SYNTAX,
                severity=DiagnosticSeverity.ERROR,
                code="SYNTAX_VALIDATION_FAILED",
                view_id=view.id,
                offending_symbols=(view.id,),
                message=(
                    f"Gate 5 syntax validation failed for view '{view.id}' "
                    f"({view.target_renderer.value}): {err_joined}"
                ),
                repair_hint=(
                    f"Ensure view '{view.id}' produces non-empty, syntactically valid "
                    f"'{view.target_renderer.value}' diagram source."
                ),
            )
        )

    node_count = (
        len(curated.nodes) if isinstance(curated, StructuralGraphIR) else len(curated.participants)
    )
    edge_count = (
        len(curated.edges) if isinstance(curated, StructuralGraphIR) else len(curated.events)
    )
    preview = CompiledViewPreview(
        view_id=view.id,
        title=view.title,
        ir_mode=view.ir_mode.value,
        target_renderer=view.target_renderer.value,
        node_count=node_count,
        edge_count=edge_count,
        branch_count=_compute_view_branch_count(curated, view),
        diagram_text=diagram_text,
        overflow_markdown_table=overflow_md,
        syntax_valid=syntax_res.valid,
    )
    return preview, diagnostics


def evaluate_curation_spec(
    observed_ir: CanonicalIR,
    spec: CurationSpecV1,
    *,
    quality: QualityProfile | str | None = None,
) -> CuratedViewsPreviewReport:
    """Execute reductions, run Gates 1-5, and compile previews for all views in CurationSpecV1."""
    resolved_quality = resolve_quality_profile(quality) if quality is not None else None
    diagnostics: list[LintDiagnostic] = []
    if not spec.views:
        diagnostics.append(
            LintDiagnostic(
                gate=GateId.GATE_1_GROUNDING,
                severity=DiagnosticSeverity.ERROR,
                code="EMPTY_VIEWS_SPEC",
                message="CurationSpecV1 must define at least one view in 'views'.",
                offending_symbols=("views",),
                repair_hint="Add at least one DiagramViewSpec entry under 'views'.",
            )
        )

    g12_initial = _GATE_1_2.check(observed_ir, spec, curated_views=None)
    g1_errors = [
        d
        for d in g12_initial.diagnostics
        if d.gate is GateId.GATE_1_GROUNDING and d.severity is DiagnosticSeverity.ERROR
    ]

    curated_views: dict[str, CanonicalIR] = {}
    reduction_diags: list[LintDiagnostic] = []
    if not g1_errors:
        for view in spec.views:
            curated, r_diags = _reduce_single_view(observed_ir, view, spec.global_abstractions)
            reduction_diags.extend(r_diags)
            if curated is not None:
                curated_views[view.id] = curated

    g12_report = _GATE_1_2.check(
        observed_ir,
        spec,
        curated_views=curated_views if curated_views else None,
    )
    diagnostics.extend(g12_report.diagnostics)
    diagnostics.extend(reduction_diags)

    g3_report = _GATE_3.check(
        observed_ir,
        spec,
        curated_views=curated_views if curated_views else None,
    )
    diagnostics.extend(g3_report.diagnostics)

    if curated_views:
        g4_report = _GATE_4.check(
            observed_ir,
            spec,
            curated_views=curated_views,
            quality=resolved_quality,
        )
        diagnostics.extend(g4_report.diagnostics)

    previews: list[CompiledViewPreview] = []
    for view in spec.views:
        curated = curated_views.get(view.id)
        if curated is None:
            continue
        preview, g5_diags = _preview_and_validate_syntax(view, curated)
        previews.append(preview)
        diagnostics.extend(g5_diags)

    raw_report = LintReport.from_diagnostics(diagnostics)
    lint_report = (
        evaluate_report_for_quality(raw_report, resolved_quality)
        if resolved_quality is not None
        else raw_report
    )
    return CuratedViewsPreviewReport(
        passed=lint_report.passed,
        lint_report=lint_report,
        views=tuple(previews),
        quality=lint_report.quality,
        receipts=lint_report.receipts,
    )


def _compute_orphan_leaves(ir: StructuralGraphIR) -> tuple[str, ...]:
    degrees: dict[str, int] = dict.fromkeys(ir.nodes, 0)
    for edge in ir.edges:
        degrees[edge.source] = degrees.get(edge.source, 0) + 1
        degrees[edge.target] = degrees.get(edge.target, 0) + 1
    parents = {node.parent_id for node in ir.nodes.values() if node.parent_id is not None}
    return tuple(sym for sym in sorted(ir.nodes) if degrees.get(sym, 0) == 0 and sym not in parents)


def _build_structural_baseline_rules(
    ir: StructuralGraphIR,
    digest: StructuralDigest,
    target_budget: int = 20,
) -> tuple[GlobalAbstractionRule, ...]:
    rules: list[GlobalAbstractionRule] = []
    orphans = _compute_orphan_leaves(ir)
    if orphans:
        rules.append(
            PruneLeavesRule(
                id="prune_isolated_leaves",
                node_id_globs=orphans,
                direction="both",
            )
        )

    remaining_count = len(ir.nodes) - len(orphans)
    if remaining_count <= target_budget:
        return tuple(rules)

    parents = {node.parent_id for node in ir.nodes.values() if node.parent_id is not None}
    sink_candidates = [
        leaf.symbol_id
        for leaf in digest.candidate_leaf_sinks
        if leaf.symbol_id not in orphans and leaf.symbol_id not in parents
    ]
    if sink_candidates and remaining_count - len(sink_candidates) >= 1:
        need = remaining_count - target_budget
        pruned_sinks = tuple(sink_candidates[: max(1, min(len(sink_candidates), need))])
        rules.append(
            PruneLeavesRule(
                id="prune_sink_leaves",
                node_id_globs=pruned_sinks,
                direction="sink",
            )
        )
        remaining_count -= len(pruned_sinks)

    return tuple(rules)


def build_heuristic_baseline_spec(ir: CanonicalIR | None) -> CurationSpecV1:
    """Build a deterministic, valid baseline CurationSpecV1 tailored to the observed CanonicalIR."""
    if isinstance(ir, InteractionTraceIR):
        part_count = len(ir.participants)
        ev_count = len(ir.events)
        min_nodes = 1 if part_count >= 1 else 0
        max_nodes = max(25, part_count + 5)
        max_edges = max(40, ev_count + 5)
        return CurationSpecV1(
            views=(
                DiagramViewSpec(
                    id="interaction_overview",
                    title=f"Interaction Trace Overview ({ir.trace_id})",
                    ir_mode=IRMode.INTERACTION_TRACE,
                    target_renderer=TargetRenderer.MERMAID,
                    trace_compaction=TraceCompactionConfig(
                        fold_loops=True,
                        fold_loop_with_opt=True,
                        cut_recursion=True,
                        fold_parallel_siblings=True,
                        fold_parallel_map=True,
                        max_par_branches=6,
                    ),
                    invariants=ViewInvariants(
                        node_budget=BudgetRange(min_count=min_nodes, max_count=max_nodes),
                        edge_budget_max=max_edges,
                    ),
                ),
            ),
        )

    if isinstance(ir, StructuralGraphIR):
        digest = _DIGEST_GENERATOR.digest_structural(ir)
        rules = _build_structural_baseline_rules(ir, digest)
        node_count = len(ir.nodes)
        min_nodes = 1 if node_count >= 1 else 0
        max_nodes = max(25, node_count)
        scope = FullScope()
        if node_count > 25 and digest.top_hubs:
            focal = tuple(h.symbol_id for h in digest.top_hubs[:3])
            scope = KHopNeighborhoodScope(
                focal_nodes=focal,
                upstream_depth=1,
                downstream_depth=1,
            )
            max_nodes = max(25, node_count)
        return CurationSpecV1(
            views=(
                DiagramViewSpec(
                    id="structural_overview",
                    title=f"Structural Overview ({ir.graph_id})",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.MERMAID,
                    rules=rules,
                    scope=scope,
                    invariants=ViewInvariants(
                        node_budget=BudgetRange(min_count=min_nodes, max_count=max_nodes),
                        edge_budget_max=max(40, len(ir.edges)),
                        overflow_strategy="spanning_tree_table",
                    ),
                ),
            ),
        )

    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="default_overview",
                title="Default Architectural Overview",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                invariants=ViewInvariants(
                    node_budget=BudgetRange(min_count=0, max_count=50),
                    edge_budget_max=100,
                ),
            ),
        ),
    )


def _extract_suggested_symbol(repair_hint: str) -> str | None:
    marker = "Did you mean '"
    pos = repair_hint.find(marker)
    if pos == -1:
        return None
    start = pos + len(marker)
    end = repair_hint.find("'", start)
    if end == -1:
        return None
    return repair_hint[start:end]


def _repair_symbol_tuple(
    symbols: tuple[str, ...],
    bad_to_good: dict[str, str | None],
    fallback_pool: tuple[str, ...],
    *,
    min_len: int = 0,
) -> tuple[str, ...]:
    repaired: list[str] = []
    for sym in symbols:
        if sym in bad_to_good:
            replacement = bad_to_good[sym]
            if replacement is not None and replacement not in repaired:
                repaired.append(replacement)
        elif sym not in repaired:
            repaired.append(sym)
    if len(repaired) < min_len and fallback_pool:
        for cand in fallback_pool:
            if cand not in repaired:
                repaired.append(cand)
            if len(repaired) >= min_len:
                break
    return tuple(repaired)


def _repair_prune_rule(
    rule: PruneLeavesRule,
    rule_diags: Sequence[LintDiagnostic],
    codes: set[str],
    zero_globs: set[str],
) -> tuple[GlobalAbstractionRule, ...]:
    if "PRUNE_INTERNAL_BRIDGE" in codes:
        bridge_syms = {
            sym
            for d in rule_diags
            if d.code == "PRUNE_INTERNAL_BRIDGE"
            for sym in d.offending_symbols
        }
        kept_globs = tuple(
            g
            for g in rule.node_id_globs
            if g not in zero_globs and not any(matches_glob(bs, g) for bs in bridge_syms)
        )
        converted: list[GlobalAbstractionRule] = []
        if bridge_syms:
            converted.append(
                BypassVerticesRule(
                    id=f"{rule.id}_bypass",
                    node_id_globs=tuple(sorted(bridge_syms)),
                )
            )
        if kept_globs and not bridge_syms:
            converted.append(rule.model_copy(update={"node_id_globs": kept_globs}))
        return tuple(converted)

    if "PROTECTED_NODE_DROPPED" in codes:
        dropped = {
            sym
            for d in rule_diags
            if d.code == "PROTECTED_NODE_DROPPED"
            for sym in d.offending_symbols
        }
        kept = tuple(
            g
            for g in rule.node_id_globs
            if g not in zero_globs and not any(matches_glob(p, g) for p in dropped)
        )
        return (rule.model_copy(update={"node_id_globs": kept}),) if kept else ()

    cleaned = tuple(g for g in rule.node_id_globs if g not in zero_globs)
    return (rule.model_copy(update={"node_id_globs": cleaned}),) if cleaned else ()


def _repair_bypass_rule(
    rule: BypassVerticesRule,
    rule_diags: Sequence[LintDiagnostic],
    codes: set[str],
    zero_globs: set[str],
) -> tuple[GlobalAbstractionRule, ...]:
    if "BICLIQUE_FANOUT_EXCEEDED" in codes or "PROTECTED_NODE_DROPPED" in codes:
        bad_nodes = {sym for d in rule_diags for sym in d.offending_symbols}
        kept = tuple(
            g
            for g in rule.node_id_globs
            if g not in zero_globs and not any(matches_glob(b, g) for b in bad_nodes)
        )
        return (rule.model_copy(update={"node_id_globs": kept}),) if kept else ()
    invalid_rels = {
        sym for d in rule_diags if d.code == "INVALID_EDGE_RELATION" for sym in d.offending_symbols
    }
    cleaned_globs = tuple(g for g in rule.node_id_globs if g not in zero_globs)
    if not cleaned_globs:
        return ()
    cleaned_rels = tuple(r for r in rule.preserve_edge_relations if r not in invalid_rels)
    return (
        rule.model_copy(
            update={
                "node_id_globs": cleaned_globs,
                "preserve_edge_relations": cleaned_rels,
                "preserve_concurrency_kind": True,
            }
        ),
    )


def _repair_single_rule(
    rule: GlobalAbstractionRule,
    diagnostics: Sequence[LintDiagnostic],
    bad_symbols: dict[str, str | None],
    zero_globs: set[str],
    observed_pool: tuple[str, ...],
) -> tuple[GlobalAbstractionRule, ...]:
    rule_diags = [d for d in diagnostics if d.rule_id == rule.id]
    codes = {d.code for d in rule_diags}
    if "INDUCED_PARTITION_CYCLE" in codes or "DISCONNECTED_PARTITION_MERGE" in codes:
        return ()
    if isinstance(rule, PruneLeavesRule):
        return _repair_prune_rule(rule, rule_diags, codes, zero_globs)
    if isinstance(rule, BypassVerticesRule):
        return _repair_bypass_rule(rule, rule_diags, codes, zero_globs)
    cleaned_members = tuple(g for g in rule.member_globs if g not in zero_globs)
    if not cleaned_members:
        return ()
    cleaned_excludes = _repair_symbol_tuple(rule.exclude_ids, bad_symbols, observed_pool)
    return (
        rule.model_copy(
            update={
                "member_globs": cleaned_members,
                "exclude_ids": cleaned_excludes,
            }
        ),
    )


def _repair_reachability_assertions(
    assertions: tuple[ReachabilityAssertion, ...],
    view_diags: Sequence[LintDiagnostic],
    codes: set[str],
    bad_symbols: dict[str, str | None],
    observed_pool: tuple[str, ...],
) -> tuple[ReachabilityAssertion, ...]:
    if "REACHABILITY_SEVERED" in codes:
        return ()
    invalid_rels = {
        sym for d in view_diags if d.code == "INVALID_EDGE_RELATION" for sym in d.offending_symbols
    }
    repaired: list[ReachabilityAssertion] = []
    for reach in assertions:
        f_rep = _repair_symbol_tuple((reach.from_node,), bad_symbols, observed_pool)
        t_rep = _repair_symbol_tuple((reach.to_node,), bad_symbols, observed_pool)
        if f_rep and t_rep:
            rels = tuple(r for r in reach.via_relations if r not in invalid_rels)
            repaired.append(
                ReachabilityAssertion(
                    from_node=f_rep[0],
                    to_node=t_rep[0],
                    via_relations=rels,
                )
            )
    return tuple(repaired)


def _repair_budgets_and_orphans(
    view: DiagramViewSpec,
    view_diags: Sequence[LintDiagnostic],
    codes: set[str],
    rules: list[GlobalAbstractionRule],
    observed_ir: CanonicalIR | None,
) -> tuple[BudgetRange, int, Literal["fail", "spanning_tree_table"], bool]:
    inv = view.invariants
    node_budget = inv.node_budget
    edge_budget_max = inv.edge_budget_max
    overflow_strategy: Literal["fail", "spanning_tree_table"] = inv.overflow_strategy
    widen_scope = False

    if "NODE_BUDGET_EXCEEDED" in codes:
        if isinstance(observed_ir, StructuralGraphIR) and observed_ir.nodes:
            digest = _DIGEST_GENERATOR.digest_structural(observed_ir)
            if digest.communities:
                rules.append(
                    CollapsePartitionRule(
                        id=f"collapse_{view.id}_budget",
                        target_node_id=f"super.{view.id}_cluster",
                        label="Collapsed Cluster",
                        member_globs=digest.communities[0].member_symbols,
                    )
                )
        offending_count = max(
            (len(d.offending_symbols) for d in view_diags if d.code == "NODE_BUDGET_EXCEEDED"),
            default=node_budget.max_count,
        )
        node_budget = BudgetRange(
            min_count=min(node_budget.min_count, offending_count),
            max_count=max(node_budget.max_count, offending_count),
        )
    if "NODE_BUDGET_UNDERRUN" in codes:
        rules[:] = [r for r in rules if not isinstance(r, PruneLeavesRule)]
        widen_scope = True
        node_budget = BudgetRange(min_count=0, max_count=max(1, node_budget.max_count))
    if "EDGE_BUDGET_EXCEEDED" in codes:
        overflow_strategy = "spanning_tree_table"
        offending_edges = max(
            (len(d.offending_symbols) for d in view_diags if d.code == "EDGE_BUDGET_EXCEEDED"),
            default=edge_budget_max,
        )
        edge_budget_max = max(edge_budget_max, offending_edges)
    if "ACCIDENTAL_ORPHAN_NODE" in codes:
        protected_set = frozenset(inv.protected_nodes)
        orphan_syms = tuple(
            sorted(
                {
                    sym
                    for d in view_diags
                    if d.code == "ACCIDENTAL_ORPHAN_NODE"
                    for sym in d.offending_symbols
                    if sym not in protected_set
                }
            )
        )
        if orphan_syms:
            rules.append(
                PruneLeavesRule(
                    id=f"prune_orphans_{view.id}",
                    node_id_globs=orphan_syms,
                    direction="both",
                )
            )
    return node_budget, edge_budget_max, overflow_strategy, widen_scope


def _repair_view_invariants_and_scope(
    view: DiagramViewSpec,
    view_diags: Sequence[LintDiagnostic],
    bad_symbols: dict[str, str | None],
    observed_pool: tuple[str, ...],
    observed_ir: CanonicalIR | None,
) -> DiagramViewSpec:
    codes = {d.code for d in view_diags}
    inv = view.invariants
    scope = view.scope
    rules = list(view.rules)

    protected = _repair_symbol_tuple(inv.protected_nodes, bad_symbols, observed_pool)
    repaired_reach = _repair_reachability_assertions(
        inv.preserve_reachability,
        view_diags,
        codes,
        bad_symbols,
        observed_pool,
    )
    node_budget, edge_budget_max, overflow_strategy, widen_scope = _repair_budgets_and_orphans(
        view,
        view_diags,
        codes,
        rules,
        observed_ir,
    )

    if isinstance(scope, KHopNeighborhoodScope):
        focals = _repair_symbol_tuple(scope.focal_nodes, bad_symbols, observed_pool, min_len=1)
        need_full = (
            widen_scope
            or "PROTECTED_NODE_DROPPED" in codes
            or "REACHABILITY_SEVERED" in codes
            or not focals
        )
        scope = FullScope() if need_full else scope.model_copy(update={"focal_nodes": focals})

    trace_cfg = view.trace_compaction
    if "PAR_BRANCH_BUDGET_EXCEEDED" in codes:
        max_branches = max(
            (
                len(d.offending_symbols)
                for d in view_diags
                if d.code == "PAR_BRANCH_BUDGET_EXCEEDED"
            ),
            default=trace_cfg.max_par_branches,
        )
        trace_cfg = trace_cfg.model_copy(
            update={
                "fold_parallel_siblings": True,
                "fold_parallel_map": True,
                "max_par_branches": max(2, max_branches),
            }
        )

    ir_mode = (
        IRMode(observed_ir.ir_mode)
        if ("IR_MODE_MISMATCH" in codes and observed_ir is not None)
        else view.ir_mode
    )
    new_inv = inv.model_copy(
        update={
            "protected_nodes": protected,
            "preserve_reachability": repaired_reach,
            "node_budget": node_budget,
            "edge_budget_max": edge_budget_max,
            "overflow_strategy": overflow_strategy,
        }
    )
    return view.model_copy(
        update={
            "ir_mode": ir_mode,
            "rules": tuple(rules),
            "scope": scope,
            "trace_compaction": trace_cfg,
            "invariants": new_inv,
        }
    )


def _extract_bad_symbols_and_globs(
    diagnostics: Sequence[LintDiagnostic],
) -> tuple[dict[str, str | None], set[str]]:
    bad_symbols: dict[str, str | None] = {}
    zero_globs: set[str] = set()
    for diag in diagnostics:
        if diag.code == "UNKNOWN_SYMBOL_ID":
            suggested = _extract_suggested_symbol(diag.repair_hint)
            for sym in diag.offending_symbols:
                bad_symbols[sym] = suggested
        elif diag.code == "ZERO_MATCH_GLOB":
            zero_globs.update(diag.offending_symbols)
    return bad_symbols, zero_globs


def _finalize_repaired_spec(
    prior_spec: CurationSpecV1,
    candidate: CurationSpecV1,
    observed_ir: CanonicalIR | None,
) -> CurationSpecV1:
    if observed_ir is None or evaluate_curation_spec(observed_ir, candidate).passed:
        return candidate
    baseline = build_heuristic_baseline_spec(observed_ir)
    if prior_spec.views and baseline.views:
        template = baseline.views[0]
        repaired_views = tuple(
            template.model_copy(
                update={
                    "id": pv.id,
                    "title": pv.title,
                    "target_renderer": pv.target_renderer,
                    "diagram_variant": pv.diagram_variant,
                    "animate_edges": pv.animate_edges,
                    "render_svg": pv.render_svg,
                }
            )
            for pv in prior_spec.views
        )
        return baseline.model_copy(
            update={
                "views": repaired_views,
                "metadata": dict(prior_spec.metadata),
            }
        )
    return baseline


def repair_curation_spec_from_diagnostics(
    prior_spec_yaml: str | None,
    diagnostics: tuple[LintDiagnostic, ...],
    observed_ir: CanonicalIR | None = None,
) -> CurationSpecV1:
    """Apply deterministic targeted self-repair to a CurationSpecV1 using Gate 1-5 diagnostics."""
    if prior_spec_yaml is None:
        return build_heuristic_baseline_spec(observed_ir)
    try:
        spec = parse_curation_spec_yaml(prior_spec_yaml)
    except Exception:
        return build_heuristic_baseline_spec(observed_ir)

    if not spec.views or any(d.code == "EMPTY_VIEWS_SPEC" for d in diagnostics):
        return build_heuristic_baseline_spec(observed_ir)

    observed_pool = (
        tuple(sorted(collect_observed_symbols(observed_ir))) if observed_ir is not None else ()
    )
    bad_symbols, zero_globs = _extract_bad_symbols_and_globs(diagnostics)

    repaired_globals = [
        rep
        for g_rule in spec.global_abstractions
        for rep in _repair_single_rule(g_rule, diagnostics, bad_symbols, zero_globs, observed_pool)
    ]

    repaired_views: list[DiagramViewSpec] = []
    for view in spec.views:
        v_diags = [d for d in diagnostics if d.view_id in {None, view.id}]
        v_rules = [
            rep
            for v_rule in view.rules
            for rep in _repair_single_rule(v_rule, v_diags, bad_symbols, zero_globs, observed_pool)
        ]
        updated_view = view.model_copy(update={"rules": tuple(v_rules)})
        repaired_views.append(
            _repair_view_invariants_and_scope(
                updated_view,
                v_diags,
                bad_symbols,
                observed_pool,
                observed_ir,
            )
        )

    try:
        candidate = CurationSpecV1(
            global_abstractions=tuple(repaired_globals),
            views=tuple(repaired_views),
            metadata=dict(spec.metadata),
        )
    except Exception:
        return build_heuristic_baseline_spec(observed_ir)

    return _finalize_repaired_spec(spec, candidate, observed_ir)


class DeterministicHeuristicProposer:
    """Offline deterministic rule-based baseline and diagnostic self-repair proposer."""

    def __init__(self, observed_ir: CanonicalIR | None = None) -> None:
        self._observed_ir = observed_ir

    def bind_ir(self, observed_ir: CanonicalIR) -> None:
        """Bind the current observed CanonicalIR for symbol-grounded baseline and repair."""
        self._observed_ir = observed_ir

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str:
        """Generate or repair a CurationSpecV1 YAML deterministically."""
        _ = digest_markdown
        if turn <= 1 or prior_spec_yaml is None or not diagnostics:
            spec = build_heuristic_baseline_spec(self._observed_ir)
            return dump_curation_spec_yaml(spec)

        repaired = repair_curation_spec_from_diagnostics(
            prior_spec_yaml,
            diagnostics,
            self._observed_ir,
        )
        return dump_curation_spec_yaml(repaired)


def operation_for_rule(rule: GlobalAbstractionRule) -> EditOperation:
    """Map a closed-world CurationSpecV1 abstraction rule to its EditOperation."""
    if isinstance(rule, PruneLeavesRule):
        return EditOperation.PRUNE_LEAVES
    if isinstance(rule, BypassVerticesRule):
        return EditOperation.BYPASS_VERTICES
    return EditOperation.COLLAPSE_PARTITION


def footprint_for_rule(rule: GlobalAbstractionRule) -> EditFootprint:
    """Extract read/write symbol globs and target supernode ID from an abstraction rule."""
    if isinstance(rule, CollapsePartitionRule):
        return EditFootprint(
            read_patterns=(*rule.member_globs, *rule.exclude_ids),
            write_patterns=rule.member_globs,
            target_node_id=rule.target_node_id,
        )
    return EditFootprint(
        read_patterns=rule.node_id_globs,
        write_patterns=rule.node_id_globs,
    )


def _diag_applies_to_step(
    diag: LintDiagnostic,
    view_id: str,
    rule_id: str | None,
) -> bool:
    if view_id == GLOBAL_VIEW_ID:
        if rule_id is not None:
            return diag.rule_id == rule_id or (diag.view_id is None and diag.rule_id is None)
        return diag.view_id is None
    if diag.view_id is None and diag.rule_id is None:
        return True
    if rule_id is not None:
        return (diag.view_id == view_id and diag.rule_id in {None, rule_id}) or (
            diag.view_id is None and diag.rule_id == rule_id
        )
    return diag.view_id == view_id and diag.rule_id is None


def receipt_for_step(
    report: LintReport,
    view_id: str,
    rule_id: str | None = None,
) -> EditGateReceipt:
    """Construct a scoped EditGateReceipt for one view/rule step from a full LintReport."""
    relevant = tuple(d for d in report.diagnostics if _diag_applies_to_step(d, view_id, rule_id))
    scoped_report = (
        report if relevant == report.diagnostics else LintReport.from_diagnostics(relevant)
    )
    return EditGateReceipt.from_lint_report(scoped_report, accepted=scoped_report.passed)


@dataclass(frozen=True, slots=True)
class EditFailureIndex:
    """Lookup index of failed steps from a prior turn for causal repair linking."""

    by_view_rule: dict[tuple[str, str], str]
    by_diag_rule: dict[str, str]
    by_view: dict[str, str]
    global_step_id: str | None = None

    @classmethod
    def from_steps(cls, steps: Sequence[AgentEditStep]) -> EditFailureIndex:
        """Build a failure lookup index from one turn's recorded AgentEditSteps."""
        by_view_rule: dict[tuple[str, str], str] = {}
        by_diag_rule: dict[str, str] = {}
        by_view: dict[str, str] = {}
        global_step_id: str | None = None

        for step in steps:
            failed = (not step.gate_report.accepted) or (not step.gate_report.lint_report.passed)
            if not failed:
                continue
            if step.view_id == GLOBAL_VIEW_ID and global_step_id is None:
                global_step_id = step.step_id
            if step.rule_id is not None:
                by_view_rule[(step.view_id, step.rule_id)] = step.step_id
            for diag in step.gate_report.lint_report.diagnostics:
                if diag.rule_id is not None and diag.severity is DiagnosticSeverity.ERROR:
                    by_diag_rule[diag.rule_id] = step.step_id
            if step.view_id not in by_view or step.operation is not EditOperation.INIT_VIEW:
                by_view[step.view_id] = step.step_id

        return cls(
            by_view_rule=by_view_rule,
            by_diag_rule=by_diag_rule,
            by_view=by_view,
            global_step_id=global_step_id,
        )

    def match_trigger(self, view_id: str, rule_id: str | None) -> str | None:
        """Return the prior failed step ID that most specifically triggered this repair step."""
        if rule_id is not None:
            direct = self.by_view_rule.get((view_id, rule_id)) or self.by_diag_rule.get(rule_id)
            if direct is not None:
                return direct
        return self.by_view.get(view_id, self.global_step_id)


@dataclass(frozen=True, slots=True)
class _StepDetails:
    rule_id: str | None = None
    rule_before: dict[str, JsonValue] | None = None
    rule_after: dict[str, JsonValue] | None = None
    footprint: EditFootprint | None = None
    summary: str = ""


@dataclass(slots=True)
class _TurnRecordCtx:
    turn: int
    report: LintReport
    step_counter: list[int]
    failure_index: EditFailureIndex | None

    def make_step(
        self,
        view_id: str,
        operation: EditOperation,
        details: _StepDetails | None = None,
    ) -> AgentEditStep:
        info = details if details is not None else _StepDetails()
        idx = self.step_counter[0]
        self.step_counter[0] += 1
        suffix = f"{view_id}_{info.rule_id}" if info.rule_id else f"{view_id}_{operation.value}"
        trig = (
            self.failure_index.match_trigger(view_id, info.rule_id)
            if self.failure_index is not None
            else None
        )
        return AgentEditStep(
            step_id=f"t{self.turn}_s{idx}_{suffix}",
            turn=self.turn,
            view_id=view_id,
            operation=operation,
            rule_id=info.rule_id,
            rule_before=info.rule_before,
            rule_after=info.rule_after,
            footprint=info.footprint if info.footprint is not None else EditFootprint(),
            gate_report=receipt_for_step(self.report, view_id, info.rule_id),
            triggered_by_step_id=trig,
            summary=info.summary,
        )


def _diff_rule_sequences(
    prior_rules: tuple[GlobalAbstractionRule, ...],
    next_rules: tuple[GlobalAbstractionRule, ...],
    view_id: str,
    ctx: _TurnRecordCtx,
) -> list[AgentEditStep]:
    steps: list[AgentEditStep] = []
    prior_by_id = {r.id: r for r in prior_rules}
    next_ids = {r.id for r in next_rules}

    for rule in next_rules:
        prev = prior_by_id.get(rule.id)
        if prev == rule:
            continue
        verb = "Added" if prev is None else "Updated"
        steps.append(
            ctx.make_step(
                view_id,
                operation_for_rule(rule),
                _StepDetails(
                    rule_id=rule.id,
                    rule_before=prev.model_dump(mode="json") if prev is not None else None,
                    rule_after=rule.model_dump(mode="json"),
                    footprint=footprint_for_rule(rule),
                    summary=f"{verb} {rule.op} rule '{rule.id}' on '{view_id}'",
                ),
            )
        )

    for prev in prior_rules:
        if prev.id not in next_ids:
            steps.append(
                ctx.make_step(
                    view_id,
                    EditOperation.DELETE_RULE,
                    _StepDetails(
                        rule_id=prev.id,
                        rule_before=prev.model_dump(mode="json"),
                        rule_after=None,
                        footprint=footprint_for_rule(prev),
                        summary=f"Deleted {prev.op} rule '{prev.id}' from '{view_id}'",
                    ),
                )
            )
    return steps


def _scope_footprint(scope: KHopNeighborhoodScope | FullScope) -> EditFootprint:
    if isinstance(scope, KHopNeighborhoodScope):
        return EditFootprint(read_patterns=scope.focal_nodes, invariants_touched=("scope",))
    return EditFootprint(invariants_touched=("scope",))


def _invariants_footprint(inv: ViewInvariants) -> EditFootprint:
    syms = tuple(
        dict.fromkeys(
            [
                *inv.protected_nodes,
                *(r.from_node for r in inv.preserve_reachability),
                *(r.to_node for r in inv.preserve_reachability),
                *(r.from_node for r in inv.require_reachability),
                *(r.to_node for r in inv.require_reachability),
            ]
        )
    )
    return EditFootprint(read_patterns=syms, invariants_touched=("invariants",))


def _budget_payload(inv: ViewInvariants) -> dict[str, JsonValue]:
    return {
        "node_budget": inv.node_budget.model_dump(mode="json"),
        "edge_budget_max": inv.edge_budget_max,
        "overflow_strategy": inv.overflow_strategy,
    }


def _non_budget_invariants_payload(inv: ViewInvariants) -> dict[str, JsonValue]:
    return {
        "protected_nodes": list(inv.protected_nodes),
        "preserve_reachability": [r.model_dump(mode="json") for r in inv.preserve_reachability],
        "require_reachability": [r.model_dump(mode="json") for r in inv.require_reachability],
        "preserve_partial_order": inv.preserve_partial_order,
        "forbid_new_cycles": inv.forbid_new_cycles,
    }


def _diff_view_settings(
    prev_view: DiagramViewSpec,
    view: DiagramViewSpec,
    ctx: _TurnRecordCtx,
) -> list[AgentEditStep]:
    steps: list[AgentEditStep] = []
    if prev_view.scope != view.scope:
        steps.append(
            ctx.make_step(
                view.id,
                EditOperation.SCOPE_CHANGE,
                _StepDetails(
                    rule_before=prev_view.scope.model_dump(mode="json"),
                    rule_after=view.scope.model_dump(mode="json"),
                    footprint=_scope_footprint(view.scope),
                    summary=f"Updated scope on '{view.id}' to {view.scope.mode}",
                ),
            )
        )
    if prev_view.simplify != view.simplify:
        steps.append(
            ctx.make_step(
                view.id,
                EditOperation.SIMPLIFY_CHANGE,
                _StepDetails(
                    rule_before=prev_view.simplify.model_dump(mode="json"),
                    rule_after=view.simplify.model_dump(mode="json"),
                    footprint=EditFootprint(invariants_touched=("simplify",)),
                    summary=f"Updated simplify settings on '{view.id}'",
                ),
            )
        )
    if prev_view.trace_compaction != view.trace_compaction:
        steps.append(
            ctx.make_step(
                view.id,
                EditOperation.TRACE_COMPACTION,
                _StepDetails(
                    rule_before=prev_view.trace_compaction.model_dump(mode="json"),
                    rule_after=view.trace_compaction.model_dump(mode="json"),
                    footprint=EditFootprint(invariants_touched=("trace_compaction",)),
                    summary=f"Updated trace_compaction settings on '{view.id}'",
                ),
            )
        )
    if _budget_payload(prev_view.invariants) != _budget_payload(view.invariants):
        steps.append(
            ctx.make_step(
                view.id,
                EditOperation.BUDGET_CHANGE,
                _StepDetails(
                    rule_before=_budget_payload(prev_view.invariants),
                    rule_after=_budget_payload(view.invariants),
                    footprint=EditFootprint(
                        invariants_touched=("node_budget", "edge_budget_max", "overflow_strategy")
                    ),
                    summary=f"Updated budget invariants on '{view.id}'",
                ),
            )
        )
    if _non_budget_invariants_payload(prev_view.invariants) != _non_budget_invariants_payload(
        view.invariants
    ):
        steps.append(
            ctx.make_step(
                view.id,
                EditOperation.INVARIANT_CHANGE,
                _StepDetails(
                    rule_before=_non_budget_invariants_payload(prev_view.invariants),
                    rule_after=_non_budget_invariants_payload(view.invariants),
                    footprint=_invariants_footprint(view.invariants),
                    summary=f"Updated structural/reachability invariants on '{view.id}'",
                ),
            )
        )
    return steps


def _diff_single_view(
    prev_view: DiagramViewSpec | None,
    view: DiagramViewSpec,
    ctx: _TurnRecordCtx,
) -> list[AgentEditStep]:
    if prev_view is None:
        steps = [
            ctx.make_step(
                view.id,
                EditOperation.INIT_VIEW,
                _StepDetails(
                    rule_after={
                        "id": view.id,
                        "ir_mode": view.ir_mode.value,
                        "target_renderer": view.target_renderer.value,
                    },
                    footprint=EditFootprint(invariants_touched=("view",)),
                    summary=f"Initialized view '{view.id}' ({view.target_renderer.value})",
                ),
            )
        ]
        steps.extend(_diff_rule_sequences((), view.rules, view.id, ctx))
        if not isinstance(view.scope, FullScope):
            steps.append(
                ctx.make_step(
                    view.id,
                    EditOperation.SCOPE_CHANGE,
                    _StepDetails(
                        rule_after=view.scope.model_dump(mode="json"),
                        footprint=_scope_footprint(view.scope),
                        summary=f"Set initial scope on '{view.id}' to {view.scope.mode}",
                    ),
                )
            )
        return steps

    steps = _diff_rule_sequences(prev_view.rules, view.rules, view.id, ctx)
    steps.extend(_diff_view_settings(prev_view, view, ctx))
    if not steps and prev_view != view:
        steps.append(
            ctx.make_step(
                view.id,
                EditOperation.REPAIR_OVERRIDE,
                _StepDetails(
                    rule_before={"ir_mode": prev_view.ir_mode.value, "title": prev_view.title},
                    rule_after={"ir_mode": view.ir_mode.value, "title": view.title},
                    footprint=EditFootprint(invariants_touched=("view_metadata",)),
                    summary=f"Updated view configuration on '{view.id}'",
                ),
            )
        )
    return steps


def diff_specs_to_edit_steps(
    prior_spec: CurationSpecV1 | None,
    next_spec: CurationSpecV1,
    *,
    turn: int,
    report: LintReport,
    step_counter: list[int],
    failure_index: EditFailureIndex | None = None,
) -> list[AgentEditStep]:
    """Diff two CurationSpecV1 versions into causal AgentEditStep records."""
    ctx = _TurnRecordCtx(
        turn=turn,
        report=report,
        step_counter=step_counter,
        failure_index=failure_index,
    )
    prior_globals = prior_spec.global_abstractions if prior_spec is not None else ()
    steps = _diff_rule_sequences(prior_globals, next_spec.global_abstractions, GLOBAL_VIEW_ID, ctx)

    prior_views = {v.id: v for v in prior_spec.views} if prior_spec is not None else {}
    next_view_ids = {v.id for v in next_spec.views}
    for view in next_spec.views:
        steps.extend(_diff_single_view(prior_views.get(view.id), view, ctx))

    if prior_spec is not None:
        for prev_view in prior_spec.views:
            if prev_view.id not in next_view_ids:
                steps.append(
                    ctx.make_step(
                        prev_view.id,
                        EditOperation.REPAIR_OVERRIDE,
                        _StepDetails(
                            rule_before={"id": prev_view.id},
                            rule_after=None,
                            footprint=EditFootprint(invariants_touched=("view",)),
                            summary=f"Removed view '{prev_view.id}'",
                        ),
                    )
                )

    if not steps:
        fallback_view = next_spec.views[0].id if next_spec.views else GLOBAL_VIEW_ID
        steps.append(
            ctx.make_step(
                fallback_view,
                EditOperation.REPAIR_OVERRIDE,
                _StepDetails(
                    footprint=EditFootprint(invariants_touched=("spec",)),
                    summary=f"Turn {turn} evaluated unchanged CurationSpecV1",
                ),
            )
        )
    return steps


def record_schema_error_step(
    turn: int,
    report: LintReport,
    raw_yaml_len: int,
    step_counter: list[int],
    failure_index: EditFailureIndex | None = None,
) -> AgentEditStep:
    """Record a failed AgentEditStep when candidate YAML fails CurationSpecV1 parsing."""
    ctx = _TurnRecordCtx(
        turn=turn,
        report=report,
        step_counter=step_counter,
        failure_index=failure_index,
    )
    return ctx.make_step(
        GLOBAL_VIEW_ID,
        EditOperation.REPAIR_OVERRIDE,
        _StepDetails(
            rule_after={"raw_yaml_length": raw_yaml_len},
            footprint=EditFootprint(invariants_touched=("schema_version",)),
            summary=f"Turn {turn} CurationSpecV1 schema validation failed",
        ),
    )


_GATE_SEVERITY_WEIGHTS: dict[GateId, int] = {
    GateId.GATE_1_GROUNDING: 5,
    GateId.GATE_2_BOUNDARY_LEAF: 4,
    GateId.GATE_3_TOPOLOGY_POSET: 3,
    GateId.GATE_4_BUDGET_ORPHAN: 2,
    GateId.GATE_5_SYNTAX: 1,
}
_REPAIRABLE_RULE_CODES: frozenset[str] = frozenset(
    {
        "ZERO_MATCH_GLOB",
        "UNKNOWN_SYMBOL_ID",
        "PRUNE_INTERNAL_BRIDGE",
        "INDUCED_PARTITION_CYCLE",
        "DISCONNECTED_PARTITION_MERGE",
        "BICLIQUE_FANOUT_EXCEEDED",
        "PROTECTED_NODE_DROPPED",
        "REACHABILITY_SEVERED",
        "REDUCTION_RULE_CONFLICT",
    }
)


def compute_diagnostic_score(report: LintReport) -> tuple[int, int, int]:
    """Return deterministic (error_count, warning_count, gate_severity_sum) tuple."""
    errs = 0
    warns = 0
    severity_sum = 0
    for diag in report.diagnostics:
        is_err = diag.severity is DiagnosticSeverity.ERROR
        if is_err:
            errs += 1
        else:
            warns += 1
        severity_sum += _GATE_SEVERITY_WEIGHTS[diag.gate] * (10 if is_err else 1)
    return (errs, warns, severity_sum)


@dataclass(frozen=True, slots=True)
class _DiagOverrideContext:
    flagged_rule_ids: frozenset[str]
    unknown_symbols: frozenset[str]
    flagged_scope_views: frozenset[str]


def _extract_diag_override_context(
    diagnostics: Sequence[LintDiagnostic],
) -> _DiagOverrideContext:
    flagged_rules = {
        d.rule_id for d in diagnostics if d.rule_id is not None and d.code in _REPAIRABLE_RULE_CODES
    }
    unknown_syms = {
        sym for d in diagnostics if d.code == "UNKNOWN_SYMBOL_ID" for sym in d.offending_symbols
    }
    flagged_scopes = {
        d.view_id
        for d in diagnostics
        if d.view_id is not None
        and d.rule_id is None
        and d.code in {"UNKNOWN_SYMBOL_ID", "REACHABILITY_SEVERED"}
    }
    return _DiagOverrideContext(
        flagged_rule_ids=frozenset(flagged_rules),
        unknown_symbols=frozenset(unknown_syms),
        flagged_scope_views=frozenset(flagged_scopes),
    )


def _consume_override_budget(remaining: list[int]) -> bool:
    if remaining[0] > 0:
        remaining[0] -= 1
        return True
    return False


def _scope_widened(
    prior_scope: KHopNeighborhoodScope | FullScope,
    next_scope: KHopNeighborhoodScope | FullScope,
) -> bool:
    if isinstance(prior_scope, KHopNeighborhoodScope) and isinstance(next_scope, FullScope):
        return True
    if isinstance(prior_scope, KHopNeighborhoodScope) and isinstance(
        next_scope, KHopNeighborhoodScope
    ):
        return (
            next_scope.upstream_depth > prior_scope.upstream_depth
            or next_scope.downstream_depth > prior_scope.downstream_depth
        )
    return False


def _budget_relaxed(prior_inv: ViewInvariants, next_inv: ViewInvariants) -> bool:
    return (
        next_inv.node_budget.max_count > prior_inv.node_budget.max_count
        or next_inv.node_budget.min_count < prior_inv.node_budget.min_count
        or next_inv.edge_budget_max > prior_inv.edge_budget_max
        or (
            prior_inv.overflow_strategy == "fail"
            and next_inv.overflow_strategy == "spanning_tree_table"
        )
    )


def _cap_invariant_relaxations(
    prior_inv: ViewInvariants,
    next_inv: ViewInvariants,
    unknown_syms: frozenset[str],
    remaining: list[int],
) -> tuple[ViewInvariants, int]:
    capped = 0
    updates: dict[str, object] = {}

    dropped_prot = set(prior_inv.protected_nodes) - set(next_inv.protected_nodes)
    if (dropped_prot - unknown_syms) and not _consume_override_budget(remaining):
        updates["protected_nodes"] = prior_inv.protected_nodes
        capped += 1

    reach_reduced = len(next_inv.preserve_reachability) < len(
        prior_inv.preserve_reachability
    ) or len(next_inv.require_reachability) < len(prior_inv.require_reachability)
    if reach_reduced and not _consume_override_budget(remaining):
        updates["preserve_reachability"] = prior_inv.preserve_reachability
        updates["require_reachability"] = prior_inv.require_reachability
        capped += 1

    topo_relaxed = (prior_inv.preserve_partial_order and not next_inv.preserve_partial_order) or (
        prior_inv.forbid_new_cycles and not next_inv.forbid_new_cycles
    )
    if topo_relaxed and not _consume_override_budget(remaining):
        updates["preserve_partial_order"] = prior_inv.preserve_partial_order
        updates["forbid_new_cycles"] = prior_inv.forbid_new_cycles
        capped += 1

    if _budget_relaxed(prior_inv, next_inv) and not _consume_override_budget(remaining):
        updates["node_budget"] = prior_inv.node_budget
        updates["edge_budget_max"] = prior_inv.edge_budget_max
        updates["overflow_strategy"] = prior_inv.overflow_strategy
        capped += 1

    return (next_inv.model_copy(update=updates) if updates else next_inv), capped


def _cap_rule_deletions(
    prior_rules: tuple[GlobalAbstractionRule, ...],
    next_rules: tuple[GlobalAbstractionRule, ...],
    flagged_rule_ids: frozenset[str],
    remaining: list[int],
) -> tuple[tuple[GlobalAbstractionRule, ...], int]:
    next_ids = {r.id for r in next_rules}
    restored = list(next_rules)
    capped = 0
    for rule in prior_rules:
        if (
            rule.id not in next_ids
            and rule.id not in flagged_rule_ids
            and not _consume_override_budget(remaining)
        ):
            restored.append(rule)
            capped += 1
    return tuple(restored), capped


def _cap_single_view_overrides(
    prior_view: DiagramViewSpec,
    next_view: DiagramViewSpec,
    ctx: _DiagOverrideContext,
    remaining: list[int],
) -> tuple[DiagramViewSpec, int]:
    capped = 0
    updates: dict[str, object] = {}

    if (
        next_view.id not in ctx.flagged_scope_views
        and _scope_widened(prior_view.scope, next_view.scope)
        and not _consume_override_budget(remaining)
    ):
        updates["scope"] = prior_view.scope
        capped += 1

    prior_depth = prior_view.trace_compaction.max_call_depth
    next_depth = next_view.trace_compaction.max_call_depth
    depth_relaxed = (prior_depth is not None and next_depth is None) or (
        prior_depth is not None and next_depth is not None and next_depth > prior_depth
    )
    tc_relaxed = (
        next_view.trace_compaction.max_par_branches > prior_view.trace_compaction.max_par_branches
        or depth_relaxed
    )
    if tc_relaxed and not _consume_override_budget(remaining):
        updates["trace_compaction"] = prior_view.trace_compaction.model_copy(
            update={
                "max_par_branches": prior_view.trace_compaction.max_par_branches,
                "max_call_depth": prior_view.trace_compaction.max_call_depth,
            }
        )
        capped += 1

    capped_inv, inv_capped = _cap_invariant_relaxations(
        prior_view.invariants,
        next_view.invariants,
        ctx.unknown_symbols,
        remaining,
    )
    capped += inv_capped
    if capped_inv != next_view.invariants:
        updates["invariants"] = capped_inv

    capped_rules, rules_capped = _cap_rule_deletions(
        prior_view.rules,
        next_view.rules,
        ctx.flagged_rule_ids,
        remaining,
    )
    capped += rules_capped
    if capped_rules != next_view.rules:
        updates["rules"] = capped_rules

    return (next_view.model_copy(update=updates) if updates else next_view), capped


def enforce_single_override_per_round(
    prior_spec: CurationSpecV1 | None,
    candidate_spec: CurationSpecV1,
    prior_diags: Sequence[LintDiagnostic] = (),
    *,
    max_overrides: int = 1,
) -> tuple[CurationSpecV1, int]:
    """Enforce at most `max_overrides` constraint relaxations/overrides in one repair round."""
    if prior_spec is None:
        return candidate_spec, 0
    ctx = _extract_diag_override_context(prior_diags)
    remaining = [max_overrides]
    capped_total = 0

    prior_views = {v.id: v for v in prior_spec.views}
    new_views: list[DiagramViewSpec] = []
    for view in candidate_spec.views:
        prev = prior_views.get(view.id)
        if prev is None:
            new_views.append(view)
            continue
        capped_view, view_capped = _cap_single_view_overrides(prev, view, ctx, remaining)
        new_views.append(capped_view)
        capped_total += view_capped

    capped_globals, globals_capped = _cap_rule_deletions(
        prior_spec.global_abstractions,
        candidate_spec.global_abstractions,
        ctx.flagged_rule_ids,
        remaining,
    )
    capped_total += globals_capped
    if capped_total == 0:
        return candidate_spec, 0
    return (
        candidate_spec.model_copy(
            update={"views": tuple(new_views), "global_abstractions": capped_globals}
        ),
        capped_total,
    )


@dataclass(slots=True)
class RepairCircuitBreaker:
    """Enforces 1-override/round and aborts after 2 consecutive non-improving repair rounds."""

    max_stalls: int = 2
    max_overrides_per_round: int = 1
    best_score: tuple[int, int, int] | None = None
    stall_count: int = 0
    tripped: bool = False
    halt_reason: str = ""
    overrides_capped_count: int = 0
    last_known_good_spec: CurationSpecV1 | None = None
    last_known_good_yaml: str = ""
    last_known_good_report: LintReport | None = None

    def seed_known_good(
        self,
        spec: CurationSpecV1,
        report: LintReport,
        spec_yaml: str | None = None,
    ) -> None:
        """Seed an initial known-good spec/report before repair rounds begin."""
        self.last_known_good_spec = spec
        self.last_known_good_yaml = (
            spec_yaml if spec_yaml is not None else dump_curation_spec_yaml(spec)
        )
        self.last_known_good_report = report
        self.best_score = compute_diagnostic_score(report)

    def record_round(
        self,
        report: LintReport,
        spec: CurationSpecV1 | None,
        spec_yaml: str,
        *,
        is_repair_round: bool,
        capped_overrides: int = 0,
    ) -> bool:
        """Record one round's score; return True when 2 consecutive stalls trip the breaker."""
        self.overrides_capped_count += capped_overrides
        score = compute_diagnostic_score(report)
        if report.passed and spec is not None:
            self.last_known_good_spec = spec
            self.last_known_good_yaml = spec_yaml
            self.last_known_good_report = report
            self.best_score = score
            self.stall_count = 0
            return False

        if not is_repair_round or self.best_score is None:
            self.best_score = score
            self.stall_count = 0
            return False

        if score < self.best_score:
            self.best_score = score
            self.stall_count = 0
            return False

        self.stall_count += 1
        if self.stall_count >= self.max_stalls:
            self.tripped = True
            self.halt_reason = (
                f"Circuit breaker tripped after {self.stall_count} consecutive "
                "non-improving repair rounds."
            )
            return True
        return False


def _propose_trace_id(ir: CanonicalIR) -> str:
    target = ir.graph_id if isinstance(ir, StructuralGraphIR) else ir.trace_id
    return f"propose:{target}"


def _validate_max_turns(max_turns: int) -> int:
    if isinstance(max_turns, bool) or not (1 <= max_turns <= 3):
        msg = f"max_turns must be between 1 and 3 (got {max_turns})"
        raise ValueError(msg)
    return max_turns


@dataclass(slots=True)
class _ProposeLoopState:
    ir: CanonicalIR
    proposer: RuleProposerProtocol
    digest_md: str
    quality: QualityProfile | None = None
    breaker: RepairCircuitBreaker = field(default_factory=RepairCircuitBreaker)
    prior_yaml: str | None = None
    prior_spec: CurationSpecV1 | None = None
    prior_diags: tuple[LintDiagnostic, ...] = ()
    history: list[LintReport] = field(default_factory=list)
    recorded_steps: list[AgentEditStep] = field(default_factory=list)
    step_counter: list[int] = field(default_factory=lambda: [0])
    failure_index: EditFailureIndex | None = None
    last_spec: CurationSpecV1 | None = None
    last_yaml: str = ""

    def _record_schema_failure(self, turn: int, candidate_yaml: str, exc: Exception) -> bool:
        raw_report = LintReport.from_diagnostics((make_schema_error_diagnostic(exc),))
        report = evaluate_report_for_quality(raw_report, self.quality)
        self.history.append(report)
        turn_steps = [
            record_schema_error_step(
                turn, report, len(candidate_yaml), self.step_counter, self.failure_index
            )
        ]
        self.recorded_steps.extend(turn_steps)
        self.failure_index = EditFailureIndex.from_steps(turn_steps)
        self.last_spec = None
        self.prior_yaml = candidate_yaml
        self.prior_diags = report.diagnostics
        is_repair = turn > 1 or self.breaker.last_known_good_spec is not None
        return self.breaker.record_round(
            report,
            None,
            candidate_yaml,
            is_repair_round=is_repair,
        )

    def run_turn(self, turn: int) -> tuple[bool, bool]:
        """Run one turn and return `(succeeded, aborted_by_breaker)`."""
        candidate_yaml = self.proposer.propose(
            self.digest_md, self.prior_yaml, self.prior_diags, turn
        )
        self.last_yaml = candidate_yaml
        try:
            parsed_spec = parse_curation_spec_yaml(candidate_yaml)
        except Exception as exc:
            tripped = self._record_schema_failure(turn, candidate_yaml, exc)
            return False, tripped

        is_repair = self.prior_spec is not None
        effective_spec, capped_count = enforce_single_override_per_round(
            self.prior_spec,
            parsed_spec,
            self.prior_diags,
            max_overrides=self.breaker.max_overrides_per_round,
        )
        effective_yaml = (
            dump_curation_spec_yaml(effective_spec) if capped_count > 0 else candidate_yaml
        )
        self.last_spec = effective_spec
        self.last_yaml = effective_yaml

        report = evaluate_curation_spec(self.ir, effective_spec, quality=self.quality).lint_report
        self.history.append(report)
        turn_steps = diff_specs_to_edit_steps(
            self.prior_spec,
            effective_spec,
            turn=turn,
            report=report,
            step_counter=self.step_counter,
            failure_index=self.failure_index,
        )
        self.recorded_steps.extend(turn_steps)
        final_yaml = dump_curation_spec_yaml(effective_spec) if report.passed else effective_yaml
        tripped = self.breaker.record_round(
            report,
            effective_spec,
            final_yaml,
            is_repair_round=is_repair,
            capped_overrides=capped_count,
        )
        if report.passed:
            self.last_yaml = final_yaml
            return True, False
        self.failure_index = EditFailureIndex.from_steps(turn_steps)
        self.prior_spec = effective_spec
        self.prior_yaml = effective_yaml
        self.prior_diags = report.diagnostics
        return False, tripped


def run_propose_loop(
    ir: CanonicalIR,
    proposer: RuleProposerProtocol | None = None,
    *,
    max_turns: int = 3,
    quality: QualityProfile | str | None = None,
    initial_spec: CurationSpecV1 | None = None,
) -> ProposeResult:
    """Run the bounded (1 <= max_turns <= 3) digest -> propose -> 5-Gate lint-repair loop.

    Enforces 1 override/relaxation per repair round, aborts after 2 consecutive non-improving
    rounds, and restores the last known-good spec/report whenever one was observed.

    Raises:
        ValueError: If `max_turns` is a bool or outside `1 <= max_turns <= 3`.
    """
    bounded_turns = _validate_max_turns(max_turns)
    resolved_quality = resolve_quality_profile(quality) if quality is not None else None
    active_proposer: RuleProposerProtocol = (
        proposer if proposer is not None else DeterministicHeuristicProposer(ir)
    )
    if isinstance(active_proposer, DeterministicHeuristicProposer):
        active_proposer.bind_ir(ir)

    breaker = RepairCircuitBreaker()
    prior_spec: CurationSpecV1 | None = None
    prior_yaml: str | None = None
    prior_diags: tuple[LintDiagnostic, ...] = ()
    if initial_spec is not None:
        init_report = evaluate_curation_spec(ir, initial_spec, quality=resolved_quality).lint_report
        prior_spec = initial_spec
        prior_yaml = dump_curation_spec_yaml(initial_spec)
        prior_diags = init_report.diagnostics
        if init_report.passed:
            breaker.seed_known_good(initial_spec, init_report, prior_yaml)
        else:
            breaker.best_score = compute_diagnostic_score(init_report)

    state = _ProposeLoopState(
        ir=ir,
        proposer=active_proposer,
        digest_md=_DIGEST_GENERATOR.to_compact_markdown(ir),
        quality=resolved_quality,
        breaker=breaker,
        prior_yaml=prior_yaml,
        prior_spec=prior_spec,
        prior_diags=prior_diags,
        history=[],
        recorded_steps=[],
        step_counter=[0],
    )
    succeeded = False
    turns_used = bounded_turns
    for turn in range(1, bounded_turns + 1):
        passed, tripped = state.run_turn(turn)
        if passed:
            succeeded = True
            turns_used = turn
            break
        if tripped:
            turns_used = turn
            break

    restored = breaker.tripped and breaker.last_known_good_spec is not None
    final_spec = breaker.last_known_good_spec if restored else state.last_spec
    final_yaml = breaker.last_known_good_yaml if restored else state.last_yaml
    final_report = (
        breaker.last_known_good_report
        if (restored and breaker.last_known_good_report is not None)
        else state.history[-1]
    )

    edit_trace = build_agent_edit_trace(
        _propose_trace_id(ir),
        state.recorded_steps,
        observed_symbols=tuple(sorted(collect_observed_symbols(ir))),
        metadata={"source": "run_propose_loop"},
    )
    return ProposeResult(
        succeeded=succeeded,
        turns_used=turns_used,
        spec=final_spec,
        spec_yaml=final_yaml,
        final_report=final_report,
        history=tuple(state.history),
        edit_trace=edit_trace,
        circuit_breaker_tripped=breaker.tripped,
        stall_count=breaker.stall_count,
        halt_reason=breaker.halt_reason,
        overrides_capped_count=breaker.overrides_capped_count,
        restored_last_known_good=restored,
        last_known_good_spec=breaker.last_known_good_spec,
        last_known_good_report=breaker.last_known_good_report,
    )


def _load_propose_input_ir(
    input_path: str,
    load_canonical_ir: Callable[[Path], CanonicalIR],
) -> CanonicalIR | None:
    """Load CanonicalIR from a directory, .py file, IR JSON, or supported topology format."""
    in_path = Path(input_path)
    if not in_path.exists():
        return None
    try:
        return load_canonical_ir(in_path)
    except Exception:
        if not in_path.is_file():
            return None
    try:
        raw_text = in_path.read_text(encoding="utf-8")
        return parse_canonical_ir_json(raw_text)
    except Exception:
        return None


def run_propose_cli(
    input_path: str,
    out_spec_path: str,
    max_turns: int = 3,
    *,
    ir_loader: Callable[[Path], CanonicalIR],
    proposer: RuleProposerProtocol | None = None,
    edit_trace_out: str | None = None,
) -> int:
    """CLI helper reading CanonicalIR or Python directory, running repair loop, and writing YAML.

    The data-plane `ir_loader` is injected by the caller so this module has no CLI import edge.
    `max_turns` must satisfy `1 <= max_turns <= 3` (`ValueError` otherwise).
    """
    _validate_max_turns(max_turns)
    ir = _load_propose_input_ir(input_path, ir_loader)
    if ir is None:
        return 1

    result = run_propose_loop(ir, proposer=proposer, max_turns=max_turns)
    if edit_trace_out is not None and result.edit_trace is not None:
        trace_file = Path(edit_trace_out)
        trace_file.parent.mkdir(parents=True, exist_ok=True)
        trace_file.write_text(dump_edit_trace_json(result.edit_trace), encoding="utf-8")

    if not result.succeeded or result.spec is None:
        return 1

    out_file = Path(out_spec_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(result.spec_yaml, encoding="utf-8")
    return 0
