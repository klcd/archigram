"""Pure domain schema and SP-Poset dependency analyzer for agent diagram edit traces."""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator

from archigram.domain import NonBlankStr, ProvenanceStamp, validate_non_blank
from archigram.domain.concurrency import (
    ConcurrencyMode,
    PosetCotreeNode,
    PosetModuleKind,
    decompose_causal_poset,
    reconstruct_causal_order,
)
from archigram.domain.diagnostics import DiagnosticSeverity, GateId, LintReport
from archigram.domain.glob import matches_glob

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "GLOBAL_VIEW_ID",
    "AgentEditGroup",
    "AgentEditStep",
    "AgentEditTraceIR",
    "EditConflictKind",
    "EditDependency",
    "EditFootprint",
    "EditGateReceipt",
    "EditGateStatus",
    "EditGroupNode",
    "EditOperation",
    "analyze_edit_dependencies",
    "build_agent_edit_trace",
    "dump_edit_trace_json",
    "export_edit_trace_json_schema",
    "format_edit_group_summary",
    "globs_may_overlap",
    "parse_edit_trace_json",
    "reconstruct_edit_order",
]

GLOBAL_VIEW_ID = "__global__"
_GLOB_META = frozenset("*?[")


class EditOperation(StrEnum):
    """Canonical diagram curation and repair operations performed by an agent."""

    PRUNE_LEAVES = "prune_leaves"
    BYPASS_VERTICES = "bypass_vertices"
    COLLAPSE_PARTITION = "collapse_partition"
    SCOPE_CHANGE = "scope_change"
    BUDGET_CHANGE = "budget_change"
    TRACE_COMPACTION = "trace_compaction"
    SIMPLIFY_CHANGE = "simplify_change"
    INVARIANT_CHANGE = "invariant_change"
    INIT_VIEW = "init_view"
    DELETE_RULE = "delete_rule"
    REPAIR_OVERRIDE = "repair_override"


_VIEW_WIDE_OPERATIONS: frozenset[EditOperation] = frozenset(
    {
        EditOperation.INIT_VIEW,
        EditOperation.SCOPE_CHANGE,
        EditOperation.BUDGET_CHANGE,
        EditOperation.TRACE_COMPACTION,
        EditOperation.SIMPLIFY_CHANGE,
        EditOperation.INVARIANT_CHANGE,
        EditOperation.REPAIR_OVERRIDE,
    }
)


class EditConflictKind(StrEnum):
    """Explicit causal or read/write conflict classification for an edit dependency edge."""

    SAME_VIEW_RULE_ORDER = "same_view_rule_order"
    OVERLAPPING_SYMBOL_FOOTPRINT = "overlapping_symbol_footprint"
    SHARED_TARGET_NODE = "shared_target_node"
    DIAGNOSTIC_REPAIR_CAUSALITY = "diagnostic_repair_causality"
    SCOPE_OR_INVARIANT_DEPENDENCY = "scope_or_invariant_dependency"


class EditGateStatus(StrEnum):
    """Per-gate validation status recorded for an edit step."""

    PASSED = "passed"
    FAILED = "failed"
    WARNED = "warned"
    SKIPPED = "skipped"


def _derive_gate_statuses(lint_report: LintReport) -> dict[GateId, EditGateStatus]:
    statuses: dict[GateId, EditGateStatus] = {}
    for gate in GateId:
        diags = lint_report.by_gate(gate)
        if any(diag.severity is DiagnosticSeverity.ERROR for diag in diags):
            statuses[gate] = EditGateStatus.FAILED
        elif any(diag.severity is DiagnosticSeverity.WARNING for diag in diags):
            statuses[gate] = EditGateStatus.WARNED
        else:
            statuses[gate] = EditGateStatus.PASSED
    return statuses


class EditGateReceipt(BaseModel):
    """Immutable Gate 1-5 verification receipt and acceptance status for one edit step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    accepted: bool = True
    lint_report: LintReport = Field(default_factory=lambda: LintReport(passed=True))
    gate_statuses: dict[GateId, EditGateStatus] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _populate_gate_statuses(cls, data: object) -> object:
        if not isinstance(data, Mapping) or data.get("gate_statuses") is not None:
            return data
        raw_report = data.get("lint_report")
        if isinstance(raw_report, LintReport):
            report = raw_report
        elif isinstance(raw_report, Mapping):
            report = LintReport.model_validate(raw_report)
        else:
            report = LintReport(passed=True)
        updated = dict(data)
        updated["gate_statuses"] = _derive_gate_statuses(report)
        return updated

    @classmethod
    def from_lint_report(
        cls,
        lint_report: LintReport,
        *,
        accepted: bool | None = None,
        gate_statuses: Mapping[GateId, EditGateStatus] | None = None,
    ) -> EditGateReceipt:
        """Construct an EditGateReceipt deriving Gate 1-5 statuses from a LintReport."""
        resolved_accepted = lint_report.passed if accepted is None else accepted
        resolved_statuses = (
            dict(gate_statuses) if gate_statuses is not None else _derive_gate_statuses(lint_report)
        )
        return cls(
            accepted=resolved_accepted,
            lint_report=lint_report,
            gate_statuses=resolved_statuses,
        )


class EditFootprint(BaseModel):
    """Read/write symbol patterns, target supernode, and invariants touched by an edit step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    read_patterns: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    write_patterns: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    target_node_id: NonBlankStr | None = None
    invariants_touched: tuple[NonBlankStr, ...] = Field(default_factory=tuple)


class AgentEditStep(BaseModel):
    """Single immutable agent edit operation with rule diff, footprint, and gate receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: NonBlankStr
    turn: int = Field(ge=1)
    view_id: NonBlankStr
    operation: EditOperation
    rule_id: NonBlankStr | None = None
    rule_before: dict[str, JsonValue] | None = None
    rule_after: dict[str, JsonValue] | None = None
    footprint: EditFootprint = Field(default_factory=EditFootprint)
    gate_report: EditGateReceipt = Field(default_factory=EditGateReceipt)
    triggered_by_step_id: NonBlankStr | None = None
    summary: str = ""

    @model_validator(mode="after")
    def _validate_no_self_trigger(self) -> AgentEditStep:
        if self.triggered_by_step_id == self.step_id:
            msg = f"AgentEditStep '{self.step_id}' cannot trigger itself"
            raise ValueError(msg)
        return self


class EditDependency(BaseModel):
    """Directed ordering constraint between two edit steps with explicit conflict rationale."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    src_step_id: NonBlankStr
    dst_step_id: NonBlankStr
    conflict_kind: EditConflictKind
    reason: NonBlankStr
    shared_symbols: tuple[NonBlankStr, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def _validate_non_self_loop(self) -> EditDependency:
        if self.src_step_id == self.dst_step_id:
            msg = f"EditDependency self-loop detected on step '{self.src_step_id}'"
            raise ValueError(msg)
        return self


def _validate_prime_group_edges(
    child_count: int,
    edges: tuple[tuple[int, int], ...],
) -> None:
    for src, dst in edges:
        if src == dst or not (0 <= src < child_count and 0 <= dst < child_count):
            msg = f"Invalid prime_child_edges entry ({src}, {dst}) for {child_count} children"
            raise ValueError(msg)


class EditGroupNode(BaseModel):
    """Typed SP-Poset edit group node wrapping Parallel (||) and Sequential (*) structure."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    group_id: NonBlankStr
    kind: PosetModuleKind
    concurrency_mode: ConcurrencyMode
    label: NonBlankStr
    step_id: NonBlankStr | None = None
    step_ids: tuple[NonBlankStr, ...] = Field(min_length=1)
    conflict_reasons: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    dependency_edges: tuple[EditDependency, ...] = Field(default_factory=tuple)
    children: tuple[EditGroupNode, ...] = Field(default_factory=tuple)
    prime_child_edges: tuple[tuple[int, int], ...] = Field(default_factory=tuple)
    induced_n_witness: tuple[NonBlankStr, NonBlankStr, NonBlankStr, NonBlankStr] | None = None

    @model_validator(mode="after")
    def _validate_group_node(self) -> EditGroupNode:
        if self.kind is PosetModuleKind.LEAF:
            if (
                self.step_id is None
                or self.step_ids != (self.step_id,)
                or self.children
                or self.prime_child_edges
                or self.induced_n_witness is not None
            ):
                msg = "LEAF EditGroupNode requires matching step_id/step_ids and no children"
                raise ValueError(msg)
            return self

        if self.step_id is not None:
            msg = f"{self.kind.value} EditGroupNode must not define step_id"
            raise ValueError(msg)
        if self.kind is PosetModuleKind.PRIME:
            if len(self.children) < 4 or self.induced_n_witness is None:
                msg = "PRIME EditGroupNode requires >= 4 children and an induced_n_witness"
                raise ValueError(msg)
            _validate_prime_group_edges(len(self.children), self.prime_child_edges)
        elif len(self.children) < 2 or self.prime_child_edges or self.induced_n_witness is not None:
            msg = f"{self.kind.value} EditGroupNode requires >= 2 children and no prime metadata"
            raise ValueError(msg)
        return self


EditGroupNode.model_rebuild()
AgentEditGroup = EditGroupNode


def _collect_group_counts(node: EditGroupNode | None) -> tuple[int, int]:
    if node is None or node.kind is PosetModuleKind.LEAF:
        return 0, 0
    parallel_count = 1 if node.kind is PosetModuleKind.PARALLEL else 0
    series_count = 1 if node.kind is PosetModuleKind.SERIES else 0
    for child in node.children:
        c_par, c_ser = _collect_group_counts(child)
        parallel_count += c_par
        series_count += c_ser
    return parallel_count, series_count


def _validate_trace_references(
    steps: tuple[AgentEditStep, ...],
    dependencies: tuple[EditDependency, ...],
) -> set[str]:
    step_ids: set[str] = set()
    for step in steps:
        if step.step_id in step_ids:
            msg = f"Duplicate step_id '{step.step_id}' in AgentEditTraceIR"
            raise ValueError(msg)
        step_ids.add(step.step_id)

    for dep in dependencies:
        if dep.src_step_id not in step_ids or dep.dst_step_id not in step_ids:
            msg = (
                f"EditDependency ({dep.src_step_id!r} -> {dep.dst_step_id!r}) "
                "references unknown step_id"
            )
            raise ValueError(msg)
    return step_ids


class AgentEditTraceIR(BaseModel):
    """Canonical Intermediate Representation for agent diagram edit traces and SP-Poset groups."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    trace_id: NonBlankStr
    spec_id: NonBlankStr | None = None
    observed_symbols: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    steps: tuple[AgentEditStep, ...] = Field(default_factory=tuple)
    dependencies: tuple[EditDependency, ...] = Field(default_factory=tuple)
    cotree: PosetCotreeNode | None = None
    root_group: EditGroupNode | None = None
    provenance: ProvenanceStamp | None = None
    metadata: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_trace_invariants(self) -> AgentEditTraceIR:
        step_ids = _validate_trace_references(self.steps, self.dependencies)
        if not self.steps:
            if self.cotree is not None or self.root_group is not None:
                msg = "Empty AgentEditTraceIR must have cotree=None and root_group=None"
                raise ValueError(msg)
            return self
        if self.cotree is None or self.root_group is None:
            msg = "Non-empty AgentEditTraceIR requires both cotree and root_group"
            raise ValueError(msg)
        if set(self.root_group.step_ids) != step_ids:
            msg = "root_group.step_ids must cover the exact set of steps in AgentEditTraceIR"
            raise ValueError(msg)
        return self

    @property
    def total_turns(self) -> int:
        """Return the highest turn index recorded in this trace, or 0 if empty."""
        return max((step.turn for step in self.steps), default=0)

    @property
    def accepted_step_count(self) -> int:
        """Return the number of edit steps whose gate receipt was accepted."""
        return sum(1 for step in self.steps if step.gate_report.accepted)

    @property
    def rejected_step_count(self) -> int:
        """Return the number of edit steps whose gate receipt was rejected."""
        return sum(1 for step in self.steps if not step.gate_report.accepted)

    @property
    def parallel_group_count(self) -> int:
        """Return the count of PARALLEL (||) modules in root_group."""
        par_count, _ = _collect_group_counts(self.root_group)
        return par_count

    @property
    def sequential_group_count(self) -> int:
        """Return the count of SERIES (*) modules in root_group."""
        _, ser_count = _collect_group_counts(self.root_group)
        return ser_count


def _is_literal_pattern(pattern: str) -> bool:
    return not any(ch in _GLOB_META for ch in pattern)


def _glob_prefix(pattern: str) -> str:
    for idx, ch in enumerate(pattern):
        if ch in _GLOB_META:
            # '.**' in glob.py matches an optional '.<rest>', so stop before '.'
            if idx > 0 and pattern[idx - 1 : idx + 2] == ".**":
                return pattern[: idx - 1]
            return pattern[:idx]
    return pattern


def _glob_suffix(pattern: str) -> str:
    last_meta = -1
    for idx, ch in enumerate(pattern):
        if ch in "*?[]":
            last_meta = idx
    if last_meta == -1:
        return pattern
    # '**/' in glob.py matches an optional '<dir>/', so stop after '/'
    if last_meta >= 1 and pattern[last_meta - 1 : last_meta + 2] == "**/":
        return pattern[last_meta + 2 :]
    return pattern[last_meta + 1 :]


def _conservative_glob_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    left_lit = _is_literal_pattern(left)
    right_lit = _is_literal_pattern(right)
    if left_lit or right_lit:
        if left_lit and right_lit:
            return False
        return matches_glob(left, right) if left_lit else matches_glob(right, left)

    p_left = _glob_prefix(left)
    p_right = _glob_prefix(right)
    if not (p_left.startswith(p_right) or p_right.startswith(p_left)):
        return False

    s_left = _glob_suffix(left)
    s_right = _glob_suffix(right)
    return s_left.endswith(s_right) or s_right.endswith(s_left)


def globs_may_overlap(
    left: str,
    right: str,
    *,
    observed_symbols: Sequence[str] = (),
) -> bool:
    """Return True if two symbol patterns may match a common symbol."""
    if not observed_symbols:
        return _conservative_glob_overlap(left, right)
    if left == right:
        return True
    if _is_literal_pattern(left) and matches_glob(left, right):
        return True
    if _is_literal_pattern(right) and matches_glob(right, left):
        return True
    return any(matches_glob(sym, left) and matches_glob(sym, right) for sym in observed_symbols)


def _build_trigger_graph(
    steps: Sequence[AgentEditStep],
) -> tuple[dict[str, tuple[int, AgentEditStep]], dict[str, list[str]], dict[str, int]]:
    by_id: dict[str, tuple[int, AgentEditStep]] = {}
    for idx, step in enumerate(steps):
        if step.step_id in by_id:
            msg = f"Duplicate step_id '{step.step_id}' in edit trace"
            raise ValueError(msg)
        by_id[step.step_id] = (idx, step)

    dependents: dict[str, list[str]] = {step.step_id: [] for step in steps}
    indegree: dict[str, int] = {step.step_id: 0 for step in steps}
    for step in steps:
        trig = step.triggered_by_step_id
        if trig is None or trig not in by_id:
            continue
        _, src_step = by_id[trig]
        if src_step.turn > step.turn:
            msg = (
                f"Step '{step.step_id}' (turn {step.turn}) cannot be triggered by "
                f"later-turn step '{src_step.step_id}' (turn {src_step.turn})"
            )
            raise ValueError(msg)
        dependents[trig].append(step.step_id)
        indegree[step.step_id] += 1
    return by_id, dependents, indegree


def _order_steps_chronologically(steps: Sequence[AgentEditStep]) -> tuple[AgentEditStep, ...]:
    """Order steps by (turn, original_index) while respecting same-turn causal triggers."""
    if not steps:
        return ()

    by_id, dependents, indegree = _build_trigger_graph(steps)
    heap: list[tuple[int, int, str]] = [
        (step.turn, idx, step.step_id)
        for idx, step in enumerate(steps)
        if indegree[step.step_id] == 0
    ]
    heapq.heapify(heap)

    ordered: list[AgentEditStep] = []
    while heap:
        _, _, sid = heapq.heappop(heap)
        _, step = by_id[sid]
        ordered.append(step)
        for dep_sid in dependents[sid]:
            indegree[dep_sid] -= 1
            if indegree[dep_sid] == 0:
                dep_idx, dep_step = by_id[dep_sid]
                heapq.heappush(heap, (dep_step.turn, dep_idx, dep_sid))

    if len(ordered) != len(steps):
        msg = "Cycle detected in triggered_by_step_id references"
        raise ValueError(msg)
    return tuple(ordered)


@dataclass(frozen=True, slots=True)
class _StepContext:
    step: AgentEditStep
    is_global: bool
    is_view_wide: bool
    invariants: frozenset[str]
    matched_read: frozenset[str]
    matched_write: frozenset[str]
    failed_gate: bool
    diag_views: frozenset[str]
    diag_rules: frozenset[str]
    diag_symbols: frozenset[str]


def _resolve_pattern_matches(
    patterns: tuple[str, ...],
    observed_symbols: Sequence[str],
    cache: dict[str, frozenset[str]],
) -> frozenset[str]:
    if not observed_symbols or not patterns:
        return frozenset()
    matched: set[str] = set()
    for pat in patterns:
        cached = cache.get(pat)
        if cached is None:
            cached = frozenset(sym for sym in observed_symbols if matches_glob(sym, pat))
            cache[pat] = cached
        matched.update(cached)
    return frozenset(matched)


def _build_step_contexts(
    ordered: tuple[AgentEditStep, ...],
    observed_symbols: Sequence[str],
) -> tuple[_StepContext, ...]:
    cache: dict[str, frozenset[str]] = {}
    contexts: list[_StepContext] = []
    for step in ordered:
        diags = step.gate_report.lint_report.diagnostics
        diag_views = frozenset(d.view_id for d in diags if d.view_id is not None)
        diag_rules = frozenset(d.rule_id for d in diags if d.rule_id is not None)
        diag_symbols = frozenset(sym for d in diags for sym in d.offending_symbols)
        failed = (not step.gate_report.accepted) or (not step.gate_report.lint_report.passed)
        contexts.append(
            _StepContext(
                step=step,
                is_global=step.view_id == GLOBAL_VIEW_ID,
                is_view_wide=step.operation in _VIEW_WIDE_OPERATIONS,
                invariants=frozenset(step.footprint.invariants_touched),
                matched_read=_resolve_pattern_matches(
                    step.footprint.read_patterns,
                    observed_symbols,
                    cache,
                ),
                matched_write=_resolve_pattern_matches(
                    step.footprint.write_patterns,
                    observed_symbols,
                    cache,
                ),
                failed_gate=failed,
                diag_views=diag_views,
                diag_rules=diag_rules,
                diag_symbols=diag_symbols,
            )
        )
    return tuple(contexts)


def _pattern_lists_overlap(
    left_patterns: tuple[str, ...],
    right_patterns: tuple[str, ...],
    left_matched: frozenset[str],
    right_matched: frozenset[str],
    has_observed: bool,
) -> tuple[bool, tuple[str, ...]]:
    if not left_patterns or not right_patterns:
        return False, ()

    shared: set[str] = set(left_patterns) & set(right_patterns)
    if has_observed:
        shared.update(left_matched & right_matched)
        for pat_l in left_patterns:
            if _is_literal_pattern(pat_l) and any(
                matches_glob(pat_l, pat_r) for pat_r in right_patterns
            ):
                shared.add(pat_l)
        for pat_r in right_patterns:
            if _is_literal_pattern(pat_r) and any(
                matches_glob(pat_r, pat_l) for pat_l in left_patterns
            ):
                shared.add(pat_r)
        return bool(shared), tuple(sorted(shared))

    for pat_l in left_patterns:
        for pat_r in right_patterns:
            if _conservative_glob_overlap(pat_l, pat_r):
                shared.add(pat_l)
                shared.add(pat_r)
    return bool(shared), tuple(sorted(shared))


def _target_matches_patterns(target_node_id: str | None, patterns: tuple[str, ...]) -> bool:
    if target_node_id is None or not patterns:
        return False
    return any(matches_glob(target_node_id, pat) for pat in patterns)


def _check_repair_causality(src: _StepContext, dst: _StepContext) -> EditDependency | None:
    s_step, d_step = src.step, dst.step
    if d_step.triggered_by_step_id == s_step.step_id:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.DIAGNOSTIC_REPAIR_CAUSALITY,
            reason=(
                f"Step '{d_step.step_id}' (turn {d_step.turn}) explicitly repairs or "
                f"responds to '{s_step.step_id}' (turn {s_step.turn})"
            ),
        )

    if not src.failed_gate or d_step.turn <= s_step.turn:
        return None

    same_view = s_step.view_id == d_step.view_id
    blames_view = d_step.view_id in src.diag_views
    blames_rule = d_step.rule_id is not None and d_step.rule_id in src.diag_rules
    d_patterns = (*d_step.footprint.read_patterns, *d_step.footprint.write_patterns)
    blamed_syms = sorted(
        sym
        for sym in src.diag_symbols
        if sym == d_step.footprint.target_node_id
        or any(matches_glob(sym, pat) for pat in d_patterns)
    )
    if same_view or blames_view or blames_rule or blamed_syms:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.DIAGNOSTIC_REPAIR_CAUSALITY,
            reason=(
                f"Turn {d_step.turn} step '{d_step.step_id}' repairs gate failure from "
                f"turn {s_step.turn} step '{s_step.step_id}' on view '{d_step.view_id}'"
            ),
            shared_symbols=tuple(blamed_syms),
        )
    return None


def _check_target_node_conflict(src: _StepContext, dst: _StepContext) -> EditDependency | None:
    s_step, d_step = src.step, dst.step
    s_target = s_step.footprint.target_node_id
    d_target = d_step.footprint.target_node_id
    s_patterns = (*s_step.footprint.read_patterns, *s_step.footprint.write_patterns)
    d_patterns = (*d_step.footprint.read_patterns, *d_step.footprint.write_patterns)

    if s_target is not None and s_target == d_target:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.SHARED_TARGET_NODE,
            reason=f"Steps share target_node_id '{s_target}' on view '{d_step.view_id}'",
            shared_symbols=(s_target,),
        )
    if _target_matches_patterns(s_target, d_patterns) and s_target is not None:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.SHARED_TARGET_NODE,
            reason=(
                f"Step '{d_step.step_id}' references target_node_id '{s_target}' "
                f"produced by '{s_step.step_id}'"
            ),
            shared_symbols=(s_target,),
        )
    if _target_matches_patterns(d_target, s_patterns) and d_target is not None:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.SHARED_TARGET_NODE,
            reason=(
                f"Step '{d_step.step_id}' writes target_node_id '{d_target}' "
                f"matched by '{s_step.step_id}'"
            ),
            shared_symbols=(d_target,),
        )
    return None


def _check_scope_or_invariant_conflict(
    src: _StepContext,
    dst: _StepContext,
) -> EditDependency | None:
    s_step, d_step = src.step, dst.step
    shared_inv = tuple(sorted(src.invariants & dst.invariants))
    if shared_inv:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.SCOPE_OR_INVARIANT_DEPENDENCY,
            reason=f"Steps touch shared view invariants: {', '.join(shared_inv)}",
            shared_symbols=shared_inv,
        )

    same_view_wide = s_step.view_id == d_step.view_id and (src.is_view_wide or dst.is_view_wide)
    global_wide = (src.is_global and src.is_view_wide) or (dst.is_global and dst.is_view_wide)
    if same_view_wide or global_wide:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.SCOPE_OR_INVARIANT_DEPENDENCY,
            reason=(
                f"View-wide operation ({s_step.operation.value} -> {d_step.operation.value}) "
                f"requires sequential ordering on '{d_step.view_id}'"
            ),
        )
    return None


def _check_symbol_footprint_conflict(
    src: _StepContext,
    dst: _StepContext,
    has_observed: bool,
) -> EditDependency | None:
    s_fp, d_fp = src.step.footprint, dst.step.footprint
    ww, ww_syms = _pattern_lists_overlap(
        s_fp.write_patterns,
        d_fp.write_patterns,
        src.matched_write,
        dst.matched_write,
        has_observed,
    )
    wr, wr_syms = _pattern_lists_overlap(
        s_fp.write_patterns,
        d_fp.read_patterns,
        src.matched_write,
        dst.matched_read,
        has_observed,
    )
    rw, rw_syms = _pattern_lists_overlap(
        s_fp.read_patterns,
        d_fp.write_patterns,
        src.matched_read,
        dst.matched_write,
        has_observed,
    )
    if not (ww or wr or rw):
        return None
    combined = tuple(sorted({*ww_syms, *wr_syms, *rw_syms}))
    return EditDependency(
        src_step_id=src.step.step_id,
        dst_step_id=dst.step.step_id,
        conflict_kind=EditConflictKind.OVERLAPPING_SYMBOL_FOOTPRINT,
        reason=(
            f"Overlapping read/write symbol footprint between '{src.step.step_id}' "
            f"and '{dst.step.step_id}' on view '{dst.step.view_id}'"
        ),
        shared_symbols=combined,
    )


def _detect_pair_conflict(
    src: _StepContext,
    dst: _StepContext,
    has_observed: bool,
) -> EditDependency | None:
    repair_dep = _check_repair_causality(src, dst)
    if repair_dep is not None:
        return repair_dep

    s_step, d_step = src.step, dst.step
    if s_step.view_id != d_step.view_id and not src.is_global and not dst.is_global:
        return None

    if s_step.rule_id is not None and s_step.rule_id == d_step.rule_id:
        return EditDependency(
            src_step_id=s_step.step_id,
            dst_step_id=d_step.step_id,
            conflict_kind=EditConflictKind.SAME_VIEW_RULE_ORDER,
            reason=f"Steps target the same rule_id '{s_step.rule_id}' on view '{d_step.view_id}'",
            shared_symbols=(s_step.rule_id,),
        )

    return (
        _check_target_node_conflict(src, dst)
        or _check_scope_or_invariant_conflict(src, dst)
        or _check_symbol_footprint_conflict(src, dst, has_observed)
    )


def analyze_edit_dependencies(
    steps: Sequence[AgentEditStep],
    *,
    observed_symbols: Sequence[str] = (),
) -> tuple[tuple[AgentEditStep, ...], tuple[EditDependency, ...]]:
    """Deterministically order edit steps and compute pairwise dependency edges."""
    ordered = _order_steps_chronologically(steps)
    if len(ordered) <= 1:
        return ordered, ()

    contexts = _build_step_contexts(ordered, observed_symbols)
    has_observed = bool(observed_symbols)
    dependencies: list[EditDependency] = []

    for i, src_ctx in enumerate(contexts):
        for dst_ctx in contexts[i + 1 :]:
            dep = _detect_pair_conflict(src_ctx, dst_ctx, has_observed)
            if dep is not None:
                dependencies.append(dep)
    return ordered, tuple(dependencies)


def _format_leaf_label(step: AgentEditStep) -> str:
    base = f"[{step.view_id}] T{step.turn} {step.operation.value}"
    return f"{base} ({step.rule_id})" if step.rule_id is not None else base


def _format_internal_label(kind: PosetModuleKind, child_count: int) -> str:
    if kind is PosetModuleKind.PARALLEL:
        return f"Parallel ({child_count} independent groups ||)"
    if kind is PosetModuleKind.SERIES:
        return f"Sequential ({child_count} ordered stages *)"
    return f"Partial Order ({child_count} coupled modules)"


def _collect_cross_child_dependencies(
    child_groups: tuple[EditGroupNode, ...],
    dependencies: tuple[EditDependency, ...],
) -> tuple[tuple[EditDependency, ...], tuple[NonBlankStr, ...]]:
    bucket_of: dict[str, int] = {}
    for idx, child in enumerate(child_groups):
        for sid in child.step_ids:
            bucket_of[sid] = idx

    cross_deps: list[EditDependency] = []
    reasons: list[NonBlankStr] = []
    seen_reasons: set[str] = set()
    for dep in dependencies:
        src_bucket = bucket_of.get(dep.src_step_id)
        dst_bucket = bucket_of.get(dep.dst_step_id)
        if src_bucket is not None and dst_bucket is not None and src_bucket != dst_bucket:
            cross_deps.append(dep)
            formatted = f"{dep.conflict_kind.value}: {dep.reason}"
            if formatted not in seen_reasons:
                seen_reasons.add(formatted)
                reasons.append(formatted)
    return tuple(cross_deps), tuple(reasons)


def _build_edit_group_recursive(
    cotree_node: PosetCotreeNode,
    steps_by_id: Mapping[str, AgentEditStep],
    dependencies: tuple[EditDependency, ...],
    counter: list[int],
) -> EditGroupNode:
    if cotree_node.kind is PosetModuleKind.LEAF and cotree_node.node_id is not None:
        step = steps_by_id[cotree_node.node_id]
        return EditGroupNode(
            group_id=f"step:{step.step_id}",
            kind=PosetModuleKind.LEAF,
            concurrency_mode=cotree_node.concurrency_mode,
            label=_format_leaf_label(step),
            step_id=step.step_id,
            step_ids=(step.step_id,),
        )

    group_idx = counter[0]
    counter[0] += 1
    children = tuple(
        _build_edit_group_recursive(child, steps_by_id, dependencies, counter)
        for child in cotree_node.children
    )
    step_ids = tuple(sid for child in children for sid in child.step_ids)
    cross_deps, reasons = _collect_cross_child_dependencies(children, dependencies)
    return EditGroupNode(
        group_id=f"{cotree_node.kind.value}_{group_idx}",
        kind=cotree_node.kind,
        concurrency_mode=cotree_node.concurrency_mode,
        label=_format_internal_label(cotree_node.kind, len(children)),
        step_ids=step_ids,
        conflict_reasons=reasons,
        dependency_edges=cross_deps,
        children=children,
        prime_child_edges=cotree_node.prime_child_edges,
        induced_n_witness=cotree_node.induced_n_witness,
    )


def build_agent_edit_trace(
    trace_id: str,
    steps: Sequence[AgentEditStep],
    *,
    spec_id: str | None = None,
    observed_symbols: Sequence[str] = (),
    provenance: ProvenanceStamp | None = None,
    metadata: Mapping[str, str] | None = None,
) -> AgentEditTraceIR:
    """Analyze pairwise edit dependencies and decompose into an SP-Poset AgentEditTraceIR."""
    validate_non_blank(trace_id)
    if spec_id is not None:
        validate_non_blank(spec_id)
    cleaned_symbols = tuple(validate_non_blank(sym) for sym in observed_symbols)
    ordered_steps, dependencies = analyze_edit_dependencies(
        steps,
        observed_symbols=cleaned_symbols,
    )
    meta_dict = dict(metadata) if metadata is not None else {}

    if not ordered_steps:
        return AgentEditTraceIR(
            trace_id=trace_id,
            spec_id=spec_id,
            observed_symbols=cleaned_symbols,
            steps=(),
            dependencies=(),
            cotree=None,
            root_group=None,
            provenance=provenance,
            metadata=meta_dict,
        )

    node_ids = [step.step_id for step in ordered_steps]
    edges = [(dep.src_step_id, dep.dst_step_id) for dep in dependencies]
    cotree = decompose_causal_poset(node_ids, edges)
    steps_by_id = {step.step_id: step for step in ordered_steps}
    root_group = _build_edit_group_recursive(cotree, steps_by_id, dependencies, [0])

    return AgentEditTraceIR(
        trace_id=trace_id,
        spec_id=spec_id,
        observed_symbols=cleaned_symbols,
        steps=ordered_steps,
        dependencies=dependencies,
        cotree=cotree,
        root_group=root_group,
        provenance=provenance,
        metadata=meta_dict,
    )


def reconstruct_edit_order(trace: AgentEditTraceIR) -> frozenset[tuple[str, str]]:
    """Reconstruct the exact strict partial order (u < v) encoded by trace.cotree."""
    if trace.cotree is None:
        return frozenset()
    return reconstruct_causal_order(trace.cotree)


def format_edit_group_summary(node: EditGroupNode) -> str:
    """Render a compact algebraic SP-Poset summary string using || and * operators."""
    if node.kind is PosetModuleKind.LEAF and node.step_id is not None:
        return node.step_id
    parts = [format_edit_group_summary(child) for child in node.children]
    if node.kind is PosetModuleKind.PARALLEL:
        return "(" + " || ".join(parts) + ")"
    if node.kind is PosetModuleKind.SERIES:
        return "(" + " * ".join(parts) + ")"
    return "PRIME(" + ", ".join(parts) + ")"


_EDIT_TRACE_ADAPTER: TypeAdapter[AgentEditTraceIR] = TypeAdapter(AgentEditTraceIR)


def parse_edit_trace_json(raw_json: str) -> AgentEditTraceIR:
    """Parse and strictly validate a JSON string into an AgentEditTraceIR."""
    return _EDIT_TRACE_ADAPTER.validate_json(raw_json)


def dump_edit_trace_json(trace: AgentEditTraceIR) -> str:
    """Deterministically serialize an AgentEditTraceIR to indented JSON."""
    return trace.model_dump_json(indent=2)


def export_edit_trace_json_schema() -> dict[str, object]:
    """Return the strict Pydantic v2 JSON Schema for AgentEditTraceIR."""
    return AgentEditTraceIR.model_json_schema()
