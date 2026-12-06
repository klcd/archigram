"""CLI-only CurationSpecV1 authoring & rule manipulation (`archigram curate ...`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

if TYPE_CHECKING:
    from collections.abc import Callable

import typer
from pydantic import JsonValue, ValidationError

from archigram.domain.diagnostics import (
    DiagnosticSeverity,
    GateId,
    LintDiagnostic,
    LintReport,
)
from archigram.domain.edit_trace import (
    AgentEditStep,
    AgentEditTraceIR,
    EditFootprint,
    EditGateReceipt,
    EditOperation,
    build_agent_edit_trace,
    dump_edit_trace_json,
    parse_edit_trace_json,
)
from archigram.domain.spec import (
    BudgetRange,
    BypassVerticesRule,
    CollapsePartitionRule,
    CurationSpecV1,
    DiagramVariant,
    DiagramViewSpec,
    FullScope,
    IRMode,
    KHopNeighborhoodScope,
    PruneLeavesRule,
    TargetRenderer,
    TraceCompactionConfig,
    ViewInvariants,
    ViewRule,
    ViewScope,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.invariant_lock import (
    InvariantCheckReport,
    InvariantWeakeningError,
    build_invariant_lock,
    check_invariants_not_weakened,
    compare_view_invariants,
    load_invariant_lock,
)

EXIT_USAGE_ERROR = 2
_TYPER_RUNTIME_TYPES = (Path,)

curate_app = typer.Typer(
    name="curate",
    help="Author and manipulate CurationSpecV1 YAML rules deterministically via CLI.",
    no_args_is_help=True,
)


def _load_or_empty_spec(spec_path: Path) -> CurationSpecV1:
    if not spec_path.is_file():
        return CurationSpecV1()
    raw = spec_path.read_text(encoding="utf-8")
    return parse_curation_spec_yaml(raw) if raw.strip() else CurationSpecV1()


def _save_spec(spec_path: Path, spec: CurationSpecV1) -> CurationSpecV1:
    validated = CurationSpecV1.model_validate(spec.model_dump(mode="python"))
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(dump_curation_spec_yaml(validated), encoding="utf-8")
    return validated


def _replace_view(spec: CurationSpecV1, updated_view: DiagramViewSpec) -> CurationSpecV1:
    found = False
    new_views: list[DiagramViewSpec] = []
    for existing in spec.views:
        if existing.id == updated_view.id:
            new_views.append(updated_view)
            found = True
        else:
            new_views.append(existing)
    if not found:
        new_views.append(updated_view)
    return spec.model_copy(update={"views": tuple(new_views)})


def _get_view_or_raise(spec: CurationSpecV1, view_id: str) -> DiagramViewSpec:
    for view in spec.views:
        if view.id == view_id:
            return view
    msg = f"View '{view_id}' does not exist in spec (available: {[v.id for v in spec.views]})"
    raise ValueError(msg)


def _operation_for_view_rule(rule: ViewRule) -> EditOperation:
    if isinstance(rule, PruneLeavesRule):
        return EditOperation.PRUNE_LEAVES
    if isinstance(rule, BypassVerticesRule):
        return EditOperation.BYPASS_VERTICES
    return EditOperation.COLLAPSE_PARTITION


def _footprint_for_view_rule(rule: ViewRule) -> EditFootprint:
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


@dataclass(frozen=True, slots=True)
class _CurateStepSpec:
    view_id: str
    operation: EditOperation
    rule_id: str | None = None
    rule_before: dict[str, JsonValue] | None = None
    rule_after: dict[str, JsonValue] | None = None
    footprint: EditFootprint = field(default_factory=EditFootprint)
    summary: str = ""
    accepted: bool = True
    error_message: str | None = None
    error_code: str = "CURATE_MUTATION_ERROR"
    error_gate: GateId = GateId.GATE_1_GROUNDING


def _find_prior_failed_step_id(
    prior_steps: list[AgentEditStep],
    view_id: str,
    rule_id: str | None,
) -> str | None:
    for prev in reversed(prior_steps):
        if prev.gate_report.accepted and prev.gate_report.lint_report.passed:
            continue
        if rule_id is not None and prev.view_id == view_id and prev.rule_id == rule_id:
            return prev.step_id
    for prev in reversed(prior_steps):
        if (
            not (prev.gate_report.accepted and prev.gate_report.lint_report.passed)
            and prev.view_id == view_id
        ):
            return prev.step_id
    return None


def _build_curate_receipt(step_spec: _CurateStepSpec) -> EditGateReceipt:
    if step_spec.accepted:
        return EditGateReceipt.from_lint_report(LintReport(passed=True), accepted=True)
    diag = LintDiagnostic(
        gate=step_spec.error_gate,
        severity=DiagnosticSeverity.ERROR,
        code=step_spec.error_code,
        message=step_spec.error_message or "Curate mutation failed.",
        view_id=step_spec.view_id,
        rule_id=step_spec.rule_id,
        offending_symbols=(step_spec.rule_id or step_spec.view_id,),
        repair_hint="Verify view ID, rule ID, and rule parameters before retrying.",
    )
    return EditGateReceipt.from_lint_report(
        LintReport.from_diagnostics((diag,)),
        accepted=False,
    )


def _record_curate_step(
    edit_trace_out: Path | None,
    spec_path: Path,
    step_spec: _CurateStepSpec,
) -> AgentEditTraceIR | None:
    if edit_trace_out is None:
        return None
    prior_steps: list[AgentEditStep] = []
    trace_id = f"curate:{spec_path.stem or 'spec'}"
    observed_symbols: tuple[str, ...] = ()
    if edit_trace_out.is_file():
        raw = edit_trace_out.read_text(encoding="utf-8")
        if raw.strip():
            existing = parse_edit_trace_json(raw)
            prior_steps = list(existing.steps)
            trace_id = existing.trace_id
            observed_symbols = existing.observed_symbols

    turn = max((s.turn for s in prior_steps), default=0) + 1
    existing_ids = {s.step_id for s in prior_steps}
    suffix = step_spec.rule_id if step_spec.rule_id is not None else step_spec.operation.value
    candidate_id = f"t{turn}_{step_spec.view_id}_{suffix}"
    step_id = (
        candidate_id if candidate_id not in existing_ids else f"{candidate_id}_{len(prior_steps)}"
    )
    new_step = AgentEditStep(
        step_id=step_id,
        turn=turn,
        view_id=step_spec.view_id,
        operation=step_spec.operation,
        rule_id=step_spec.rule_id,
        rule_before=step_spec.rule_before,
        rule_after=step_spec.rule_after,
        footprint=step_spec.footprint,
        gate_report=_build_curate_receipt(step_spec),
        triggered_by_step_id=_find_prior_failed_step_id(
            prior_steps, step_spec.view_id, step_spec.rule_id
        ),
        summary=step_spec.summary,
    )
    trace = build_agent_edit_trace(
        trace_id,
        [*prior_steps, new_step],
        spec_id=spec_path.name or None,
        observed_symbols=observed_symbols,
        metadata={"source": "archigram_curate", "spec_path": str(spec_path)},
    )
    edit_trace_out.parent.mkdir(parents=True, exist_ok=True)
    edit_trace_out.write_text(dump_edit_trace_json(trace), encoding="utf-8")
    return trace


def _try_record_curate_error(
    edit_trace_out: Path,
    spec_path: Path,
    view_id: str,
    operation: EditOperation,
    rule_id: str | None,
    error_message: str,
) -> None:
    try:
        _record_curate_step(
            edit_trace_out,
            spec_path,
            _CurateStepSpec(
                view_id=view_id,
                operation=operation,
                rule_id=rule_id,
                footprint=EditFootprint(invariants_touched=("curate",)),
                summary=f"Failed {operation.value} on '{view_id}': {error_message}",
                accepted=False,
                error_message=error_message,
            ),
        )
    except (OSError, ValueError, ValidationError):
        return


def _check_view_invariant_lock(
    baseline_spec: CurationSpecV1,
    candidate_spec: CurationSpecV1,
    target_view: DiagramViewSpec,
    lock_path: Path | None,
) -> InvariantCheckReport | None:
    if baseline_spec.views:
        spec_report = check_invariants_not_weakened(baseline_spec, candidate_spec)
        if not spec_report.passed:
            return spec_report
    if lock_path is not None:
        lock = load_invariant_lock(lock_path)
        locked_inv = lock.get_view_invariants(target_view.id)
        if locked_inv is not None:
            violations = compare_view_invariants(target_view.id, locked_inv, target_view.invariants)
            if violations:
                candidate_lock = build_invariant_lock(candidate_spec)
                return InvariantCheckReport(
                    passed=False,
                    checked_view_count=1,
                    baseline_digest=lock.contract_sha256,
                    candidate_digest=candidate_lock.contract_sha256,
                    violations=violations,
                )
    return None


def _enforce_or_record_invariant_lock(  # noqa: PLR0913
    baseline_spec: CurationSpecV1,
    candidate_spec: CurationSpecV1,
    target_view: DiagramViewSpec,
    *,
    spec_path: Path,
    operation: EditOperation,
    rule_before: dict[str, JsonValue] | None,
    rule_after: dict[str, JsonValue] | None,
    edit_trace_out: Path | None,
    lock_path: Path | None,
    allow_weaken: bool,
) -> None:
    if allow_weaken:
        return
    failed_report = _check_view_invariant_lock(
        baseline_spec, candidate_spec, target_view, lock_path
    )
    if failed_report is None:
        return
    exc = InvariantWeakeningError(failed_report)
    if edit_trace_out is not None:
        touched = tuple(sorted({v.field for v in failed_report.violations}))
        _record_curate_step(
            edit_trace_out,
            spec_path,
            _CurateStepSpec(
                view_id=target_view.id,
                operation=operation,
                rule_before=rule_before,
                rule_after=rule_after,
                footprint=EditFootprint(invariants_touched=touched or ("invariants",)),
                summary=f"Rejected {operation.value} on '{target_view.id}': {exc}",
                accepted=False,
                error_message=str(exc),
                error_code="INVARIANT_LOCK_WEAKENING",
                error_gate=GateId.GATE_3_TOPOLOGY_POSET,
            ),
        )
        exc.recorded_to_trace = True
    raise exc


def upsert_view(
    spec_path: Path,
    view: DiagramViewSpec,
    *,
    edit_trace_out: Path | None = None,
    lock_path: Path | None = None,
    allow_weaken: bool = False,
) -> CurationSpecV1:
    """Insert or replace a DiagramViewSpec in `spec_path` and persist validated YAML."""
    spec = _load_or_empty_spec(spec_path)
    prior_view = next((v for v in spec.views if v.id == view.id), None)
    candidate = _replace_view(spec, view)
    rule_before = prior_view.model_dump(mode="json") if prior_view is not None else None
    rule_after = view.model_dump(mode="json")
    _enforce_or_record_invariant_lock(
        spec,
        candidate,
        view,
        spec_path=spec_path,
        operation=EditOperation.INIT_VIEW,
        rule_before=rule_before,
        rule_after=rule_after,
        edit_trace_out=edit_trace_out,
        lock_path=lock_path,
        allow_weaken=allow_weaken,
    )
    saved = _save_spec(spec_path, candidate)
    _record_curate_step(
        edit_trace_out,
        spec_path,
        _CurateStepSpec(
            view_id=view.id,
            operation=EditOperation.INIT_VIEW,
            rule_before=rule_before,
            rule_after=rule_after,
            footprint=EditFootprint(invariants_touched=("view",)),
            summary=(
                f"Initialized view '{view.id}' ({view.ir_mode.value}, {view.target_renderer.value})"
            ),
        ),
    )
    return saved


def upsert_view_rule(
    spec_path: Path,
    view_id: str,
    rule: ViewRule,
    *,
    edit_trace_out: Path | None = None,
) -> CurationSpecV1:
    """Append or replace `rule` (by `rule.id`) on `view_id` in `spec_path`."""
    spec = _load_or_empty_spec(spec_path)
    view = _get_view_or_raise(spec, view_id)
    prior_rule: ViewRule | None = None
    replaced = False
    rules: list[ViewRule] = []
    for existing in view.rules:
        if existing.id == rule.id:
            prior_rule = existing
            rules.append(rule)
            replaced = True
        else:
            rules.append(existing)
    if not replaced:
        rules.append(rule)
    saved = _save_spec(
        spec_path, _replace_view(spec, view.model_copy(update={"rules": tuple(rules)}))
    )
    _record_curate_step(
        edit_trace_out,
        spec_path,
        _CurateStepSpec(
            view_id=view_id,
            operation=_operation_for_view_rule(rule),
            rule_id=rule.id,
            rule_before=prior_rule.model_dump(mode="json") if prior_rule is not None else None,
            rule_after=rule.model_dump(mode="json"),
            footprint=_footprint_for_view_rule(rule),
            summary=f"Upserted {rule.op} rule '{rule.id}' on '{view_id}'",
        ),
    )
    return saved


def delete_view_rule(
    spec_path: Path,
    view_id: str,
    rule_id: str,
    *,
    edit_trace_out: Path | None = None,
) -> CurationSpecV1:
    """Delete `rule_id` from `view_id` in `spec_path`."""
    spec = _load_or_empty_spec(spec_path)
    view = _get_view_or_raise(spec, view_id)
    prior_rule = next((r for r in view.rules if r.id == rule_id), None)
    if prior_rule is None:
        msg = f"Rule '{rule_id}' not found in view '{view_id}'"
        raise ValueError(msg)
    filtered = tuple(r for r in view.rules if r.id != rule_id)
    saved = _save_spec(spec_path, _replace_view(spec, view.model_copy(update={"rules": filtered})))
    _record_curate_step(
        edit_trace_out,
        spec_path,
        _CurateStepSpec(
            view_id=view_id,
            operation=EditOperation.DELETE_RULE,
            rule_id=rule_id,
            rule_before=prior_rule.model_dump(mode="json"),
            rule_after=None,
            footprint=_footprint_for_view_rule(prior_rule),
            summary=f"Deleted rule '{rule_id}' from '{view_id}'",
        ),
    )
    return saved


def set_view_scope(
    spec_path: Path,
    view_id: str,
    scope: ViewScope,
    *,
    edit_trace_out: Path | None = None,
) -> CurationSpecV1:
    """Update `scope` on `view_id` in `spec_path`."""
    spec = _load_or_empty_spec(spec_path)
    view = _get_view_or_raise(spec, view_id)
    saved = _save_spec(spec_path, _replace_view(spec, view.model_copy(update={"scope": scope})))
    read_pats = scope.focal_nodes if isinstance(scope, KHopNeighborhoodScope) else ()
    _record_curate_step(
        edit_trace_out,
        spec_path,
        _CurateStepSpec(
            view_id=view_id,
            operation=EditOperation.SCOPE_CHANGE,
            rule_before=view.scope.model_dump(mode="json"),
            rule_after=scope.model_dump(mode="json"),
            footprint=EditFootprint(read_patterns=read_pats, invariants_touched=("scope",)),
            summary=f"Updated scope on '{view_id}' to {scope.mode}",
        ),
    )
    return saved


def set_view_budget(  # noqa: PLR0913
    spec_path: Path,
    view_id: str,
    min_nodes: int,
    max_nodes: int,
    max_edges: int,
    overflow: Literal["fail", "spanning_tree_table"] = "fail",
    *,
    edit_trace_out: Path | None = None,
    lock_path: Path | None = None,
    allow_weaken: bool = False,
) -> CurationSpecV1:
    """Update cognitive node/edge budget invariants on `view_id` in `spec_path`."""
    spec = _load_or_empty_spec(spec_path)
    view = _get_view_or_raise(spec, view_id)
    prior_inv = view.invariants
    updated_inv = prior_inv.model_copy(
        update={
            "node_budget": BudgetRange(min_count=min_nodes, max_count=max_nodes),
            "edge_budget_max": max_edges,
            "overflow_strategy": overflow,
        }
    )
    updated_view = view.model_copy(update={"invariants": updated_inv})
    candidate = _replace_view(spec, updated_view)
    rule_before: dict[str, JsonValue] = {
        "node_budget": prior_inv.node_budget.model_dump(mode="json"),
        "edge_budget_max": prior_inv.edge_budget_max,
        "overflow_strategy": prior_inv.overflow_strategy,
    }
    rule_after: dict[str, JsonValue] = {
        "node_budget": updated_inv.node_budget.model_dump(mode="json"),
        "edge_budget_max": updated_inv.edge_budget_max,
        "overflow_strategy": updated_inv.overflow_strategy,
    }
    _enforce_or_record_invariant_lock(
        spec,
        candidate,
        updated_view,
        spec_path=spec_path,
        operation=EditOperation.BUDGET_CHANGE,
        rule_before=rule_before,
        rule_after=rule_after,
        edit_trace_out=edit_trace_out,
        lock_path=lock_path,
        allow_weaken=allow_weaken,
    )
    saved = _save_spec(spec_path, candidate)
    _record_curate_step(
        edit_trace_out,
        spec_path,
        _CurateStepSpec(
            view_id=view_id,
            operation=EditOperation.BUDGET_CHANGE,
            rule_before=rule_before,
            rule_after=rule_after,
            footprint=EditFootprint(
                invariants_touched=("node_budget", "edge_budget_max", "overflow_strategy")
            ),
            summary=(
                f"Updated budget [{min_nodes}..{max_nodes} nodes, "
                f"<={max_edges} edges] on '{view_id}'"
            ),
        ),
    )
    return saved


def set_view_trace_compaction(
    spec_path: Path,
    view_id: str,
    config: TraceCompactionConfig,
    *,
    edit_trace_out: Path | None = None,
) -> CurationSpecV1:
    """Update `trace_compaction` configuration on `view_id` in `spec_path`."""
    spec = _load_or_empty_spec(spec_path)
    view = _get_view_or_raise(spec, view_id)
    saved = _save_spec(
        spec_path, _replace_view(spec, view.model_copy(update={"trace_compaction": config}))
    )
    _record_curate_step(
        edit_trace_out,
        spec_path,
        _CurateStepSpec(
            view_id=view_id,
            operation=EditOperation.TRACE_COMPACTION,
            rule_before=view.trace_compaction.model_dump(mode="json"),
            rule_after=config.model_dump(mode="json"),
            footprint=EditFootprint(invariants_touched=("trace_compaction",)),
            summary=(
                f"Updated trace_compaction (max_call_depth={config.max_call_depth}) on '{view_id}'"
            ),
        ),
    )
    return saved


def _run_curate_mutation(
    action_label: str,
    action: Callable[[], object],
    *,
    edit_trace_out: Path | None = None,
    error_context: tuple[Path, str, EditOperation, str | None] | None = None,
) -> None:
    try:
        action()
    except (OSError, ValueError, ValidationError) as exc:
        already_recorded = isinstance(exc, InvariantWeakeningError) and exc.recorded_to_trace
        if edit_trace_out is not None and error_context is not None and not already_recorded:
            spec_path, view_id, operation, rule_id = error_context
            _try_record_curate_error(
                edit_trace_out, spec_path, view_id, operation, rule_id, str(exc)
            )
        typer.echo(f"Curate Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc
    typer.echo(f"[CURATE] {action_label}")


@curate_app.command("init")
def init_cmd(  # noqa: PLR0913, PLR0917
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    title: Annotated[str, typer.Option("--title", "-t", help="Human-readable view title.")],
    ir_mode: Annotated[
        IRMode,
        typer.Option(
            "--ir-mode", help="Canonical IR profile (structural_graph, interaction_trace)."
        ),
    ] = IRMode.STRUCTURAL_GRAPH,
    renderer: Annotated[
        TargetRenderer,
        typer.Option("--renderer", "-r", help="Target diagram renderer."),
    ] = TargetRenderer.D2,
    variant: Annotated[
        DiagramVariant,
        typer.Option("--variant", help="UML 2.5 projection sub-variant."),
    ] = DiagramVariant.AUTO,
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
    lock: Annotated[
        Path | None,
        typer.Option("--lock", "-l", help="Optional invariant lockfile (.json or .yaml)."),
    ] = None,
    allow_weaken: Annotated[
        bool,
        typer.Option(
            "--allow-weaken",
            help="Explicitly authorize weakening existing/locked view invariants.",
        ),
    ] = False,
) -> None:
    """Create or reset a view in a CurationSpecV1 YAML file."""
    new_view = DiagramViewSpec(
        id=view,
        title=title,
        ir_mode=ir_mode,
        target_renderer=renderer,
        diagram_variant=variant,
        render_svg=renderer in {TargetRenderer.D2, TargetRenderer.DOT},
        scope=FullScope(),
        invariants=ViewInvariants(),
    )
    _run_curate_mutation(
        f"Initialized view '{view}' in {spec_path}",
        lambda: upsert_view(
            spec_path,
            new_view,
            edit_trace_out=edit_trace_out,
            lock_path=lock,
            allow_weaken=allow_weaken,
        ),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.INIT_VIEW, None),
    )


@curate_app.command("budget")
def budget_cmd(  # noqa: PLR0913, PLR0917
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    min_nodes: Annotated[
        int, typer.Option("--min-nodes", help="Minimum cognitive node count.")
    ] = 2,
    max_nodes: Annotated[
        int, typer.Option("--max-nodes", help="Maximum cognitive node count.")
    ] = 20,
    max_edges: Annotated[
        int, typer.Option("--max-edges", help="Maximum cognitive edge count.")
    ] = 40,
    overflow: Annotated[
        str,
        typer.Option("--overflow", help="Overflow strategy ('fail' or 'spanning_tree_table')."),
    ] = "fail",
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
    lock: Annotated[
        Path | None,
        typer.Option("--lock", "-l", help="Optional invariant lockfile (.json or .yaml)."),
    ] = None,
    allow_weaken: Annotated[
        bool,
        typer.Option(
            "--allow-weaken",
            help="Explicitly authorize weakening existing/locked view invariants.",
        ),
    ] = False,
) -> None:
    """Set Gate 4 cognitive node/edge budgets on a view."""
    if overflow not in {"fail", "spanning_tree_table"}:
        if edit_trace_out is not None:
            _try_record_curate_error(
                edit_trace_out,
                spec_path,
                view,
                EditOperation.BUDGET_CHANGE,
                None,
                f"invalid overflow '{overflow}'",
            )
        typer.echo(f"Curate Error: invalid overflow '{overflow}'", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR)
    lit_overflow: Literal["fail", "spanning_tree_table"] = (
        "spanning_tree_table" if overflow == "spanning_tree_table" else "fail"
    )
    _run_curate_mutation(
        f"Updated budget [{min_nodes}..{max_nodes} nodes, <={max_edges} edges] on '{view}'",
        lambda: set_view_budget(
            spec_path,
            view,
            min_nodes,
            max_nodes,
            max_edges,
            lit_overflow,
            edit_trace_out=edit_trace_out,
            lock_path=lock,
            allow_weaken=allow_weaken,
        ),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.BUDGET_CHANGE, None),
    )


@curate_app.command("prune-leaves")
def prune_leaves_cmd(
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    rule_id: Annotated[str, typer.Option("--id", help="Deterministic rule ID.")],
    glob: Annotated[list[str], typer.Option("--glob", "-g", help="Node ID glob(s) to prune.")],
    direction: Annotated[
        str,
        typer.Option("--direction", help="Leaf pruning direction ('sink', 'root', or 'both')."),
    ] = "both",
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
) -> None:
    """Delete unnecessary degree-0 leaf sinks/roots matching `--glob`."""
    if direction not in {"sink", "root", "both"}:
        if edit_trace_out is not None:
            _try_record_curate_error(
                edit_trace_out,
                spec_path,
                view,
                EditOperation.PRUNE_LEAVES,
                rule_id,
                f"invalid direction '{direction}'",
            )
        typer.echo(f"Curate Error: invalid direction '{direction}'", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR)
    lit_dir: Literal["sink", "root", "both"] = (
        "sink" if direction == "sink" else ("root" if direction == "root" else "both")
    )
    rule = PruneLeavesRule(id=rule_id, node_id_globs=tuple(glob), direction=lit_dir)
    _run_curate_mutation(
        f"Added prune_leaves rule '{rule_id}' to '{view}'",
        lambda: upsert_view_rule(spec_path, view, rule, edit_trace_out=edit_trace_out),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.PRUNE_LEAVES, rule_id),
    )


@curate_app.command("bypass")
def bypass_cmd(
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    rule_id: Annotated[str, typer.Option("--id", help="Deterministic rule ID.")],
    glob: Annotated[list[str], typer.Option("--glob", "-g", help="Intermediate vertex glob(s).")],
    max_fanout: Annotated[int, typer.Option("--max-fanout", help="Max fanout product.")] = 25,
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
) -> None:
    """Delete pass-through intermediate vertices while splicing transitive paths."""
    rule = BypassVerticesRule(id=rule_id, node_id_globs=tuple(glob), max_fanout_product=max_fanout)
    _run_curate_mutation(
        f"Added bypass_vertices rule '{rule_id}' to '{view}'",
        lambda: upsert_view_rule(spec_path, view, rule, edit_trace_out=edit_trace_out),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.BYPASS_VERTICES, rule_id),
    )


@curate_app.command("collapse")
def collapse_cmd(  # noqa: PLR0913, PLR0917
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    rule_id: Annotated[str, typer.Option("--id", help="Deterministic rule ID.")],
    target: Annotated[str, typer.Option("--target", help="Target supernode ID.")],
    label: Annotated[str, typer.Option("--label", help="Supernode display label.")],
    glob: Annotated[
        list[str],
        typer.Option("--glob", "-g", help="Member glob(s) (prefix with '!' to exclude an ID)."),
    ],
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
) -> None:
    """Collapse internal symbol partitions into a bounded supernode."""
    includes = tuple(g for g in glob if not g.startswith("!"))
    excludes = tuple(g[1:] for g in glob if g.startswith("!") and len(g) > 1)

    def _apply_collapse() -> None:
        rule = CollapsePartitionRule(
            id=rule_id,
            target_node_id=target,
            label=label,
            member_globs=includes,
            exclude_ids=excludes,
        )
        upsert_view_rule(spec_path, view, rule, edit_trace_out=edit_trace_out)

    _run_curate_mutation(
        f"Added collapse_partition rule '{rule_id}' -> '{target}' on '{view}'",
        _apply_collapse,
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.COLLAPSE_PARTITION, rule_id),
    )


@curate_app.command("scope-khop")
def scope_khop_cmd(
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    focal: Annotated[list[str], typer.Option("--focal", "-f", help="Focal symbol ID(s).")],
    upstream: Annotated[int, typer.Option("--upstream", help="Upstream hop depth.")] = 1,
    downstream: Annotated[int, typer.Option("--downstream", help="Downstream hop depth.")] = 1,
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
) -> None:
    """Delete out-of-neighborhood branches by scoping a view to k-hop focal symbols."""
    scope = KHopNeighborhoodScope(
        focal_nodes=tuple(focal),
        upstream_depth=upstream,
        downstream_depth=downstream,
    )
    _run_curate_mutation(
        f"Scoped '{view}' to k-hop (up={upstream}, down={downstream}) around {focal}",
        lambda: set_view_scope(spec_path, view, scope, edit_trace_out=edit_trace_out),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.SCOPE_CHANGE, None),
    )


@curate_app.command("trace-config")
def trace_config_cmd(
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    max_depth: Annotated[
        int, typer.Option("--max-depth", help="Maximum call depth to retain.")
    ] = 3,
    fold_loops: Annotated[bool, typer.Option("--fold-loops/--no-fold-loops")] = True,
    fold_parallel: Annotated[bool, typer.Option("--fold-parallel/--no-fold-parallel")] = True,
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
) -> None:
    """Configure R1-R6 trace compaction to prune deep internal frames and fold loops."""
    cfg = TraceCompactionConfig(
        max_call_depth=max_depth,
        fold_loops=fold_loops,
        fold_loop_with_opt=fold_loops,
        fold_parallel_siblings=fold_parallel,
        fold_parallel_map=fold_parallel,
    )
    _run_curate_mutation(
        f"Updated trace_compaction (max_call_depth={max_depth}) on '{view}'",
        lambda: set_view_trace_compaction(spec_path, view, cfg, edit_trace_out=edit_trace_out),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.TRACE_COMPACTION, None),
    )


@curate_app.command("delete-rule")
def delete_rule_cmd(
    spec_path: Annotated[Path, typer.Argument(help="Path to CurationSpecV1 YAML file.")],
    view: Annotated[str, typer.Option("--view", "-v", help="View identifier.")],
    rule_id: Annotated[str, typer.Option("--id", help="Rule ID to delete.")],
    edit_trace_out: Annotated[
        Path | None,
        typer.Option("--edit-trace-out", help="Optional AgentEditTraceIR JSON output path."),
    ] = None,
) -> None:
    """Remove a rule by ID from a view."""
    _run_curate_mutation(
        f"Deleted rule '{rule_id}' from '{view}'",
        lambda: delete_view_rule(spec_path, view, rule_id, edit_trace_out=edit_trace_out),
        edit_trace_out=edit_trace_out,
        error_context=(spec_path, view, EditOperation.DELETE_RULE, rule_id),
    )
