"""Hypothesis property-based fuzz suite for AgentEditTraceIR and SP-Poset edit grouping."""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.concurrency import PosetCotreeNode, PosetModuleKind
from archigram.domain.diagnostics import DiagnosticSeverity, GateId, LintDiagnostic, LintReport
from archigram.domain.edit_trace import (
    GLOBAL_VIEW_ID,
    AgentEditStep,
    EditConflictKind,
    EditDependency,
    EditFootprint,
    EditGateReceipt,
    EditGroupNode,
    EditOperation,
    analyze_edit_dependencies,
    build_agent_edit_trace,
    dump_edit_trace_json,
    export_edit_trace_json_schema,
    format_edit_group_summary,
    globs_may_overlap,
    parse_edit_trace_json,
    reconstruct_edit_order,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_FUZZ_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.DERIVED_DETERMINISTIC,
    rule_id="edit_trace_fuzzer",
    backing_ids=("step_0",),
)

_VIEW_POOL = ("overview", "ingestors", "reducers", "linters", "emitters")
_NAMESPACE_POOL = ("auth", "billing", "ingest", "reduce", "emit")
_LEAF_POOL = ("login", "invoice", "parser", "compactor", "renderer")
_INVARIANT_POOL = ("node_budget", "edge_budget", "reachability:a->b", "forbid_new_cycles")
_TARGET_POOL = ("auth_core", "billing_core", "ingest_core", "reduce_core")

_OBSERVED_SYMBOLS: tuple[str, ...] = tuple(
    f"{ns}.{leaf}" for ns in _NAMESPACE_POOL for leaf in _LEAF_POOL
)


def _reference_transitive_closure(
    nodes: Sequence[str],
    edges: Sequence[tuple[str, str]],
) -> frozenset[tuple[str, str]]:
    """Independent BFS transitive closure oracle for verifying SP-Poset equivalence."""
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for src, dst in edges:
        adj[src].append(dst)

    pairs: set[tuple[str, str]] = set()
    for start in nodes:
        visited: set[str] = set()
        queue: deque[str] = deque(adj[start])
        while queue:
            curr = queue.popleft()
            if curr in visited:
                continue
            visited.add(curr)
            pairs.add((start, curr))
            queue.extend(adj[curr])
    return frozenset(pairs)


def _assert_dag_acyclic(nodes: Sequence[str], edges: Sequence[tuple[str, str]]) -> None:
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    indegree: dict[str, int] = dict.fromkeys(nodes, 0)
    for src, dst in edges:
        adj[src].append(dst)
        indegree[dst] += 1

    queue = deque(n for n, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        curr = queue.popleft()
        visited += 1
        for nxt in adj[curr]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    assert visited == len(nodes)


def _collect_group_dependencies(group: EditGroupNode) -> list[EditDependency]:
    collected = list(group.dependency_edges)
    for child in group.children:
        collected.extend(_collect_group_dependencies(child))
    return collected


def _assert_group_matches_cotree(
    group: EditGroupNode,
    cotree: PosetCotreeNode,
    closure: frozenset[tuple[str, str]],
) -> None:
    assert group.kind is cotree.kind
    assert group.concurrency_mode is cotree.concurrency_mode
    assert len(group.children) == len(cotree.children)

    if group.kind is PosetModuleKind.LEAF:
        assert group.step_id == cotree.node_id
        assert group.step_ids == (cotree.node_id,)
        assert not group.dependency_edges
        assert not group.conflict_reasons
        return

    if group.kind is PosetModuleKind.PARALLEL:
        assert not group.dependency_edges
        assert not group.conflict_reasons
        for idx, left_child in enumerate(group.children):
            for right_child in group.children[idx + 1 :]:
                for u in left_child.step_ids:
                    for v in right_child.step_ids:
                        assert (u, v) not in closure
                        assert (v, u) not in closure

    for g_child, c_child in zip(group.children, cotree.children, strict=True):
        _assert_group_matches_cotree(g_child, c_child, closure)


def _make_failed_receipt(view_id: str, rule_id: str | None, symbol: str) -> EditGateReceipt:
    diag = LintDiagnostic(
        gate=GateId.GATE_1_GROUNDING,
        severity=DiagnosticSeverity.ERROR,
        code="UNGROUNDED_SYMBOL",
        message=f"Symbol '{symbol}' not grounded",
        rule_id=rule_id,
        view_id=view_id,
        offending_symbols=(symbol,),
        repair_hint=f"Replace '{symbol}' with an observed symbol.",
    )
    report = LintReport.from_diagnostics((diag,))
    return EditGateReceipt.from_lint_report(report, accepted=False)


@st.composite
def _symbol_pattern_strategy(draw: st.DrawFn) -> str:
    ns = draw(st.sampled_from(_NAMESPACE_POOL))
    mode = draw(st.integers(min_value=0, max_value=2))
    if mode == 0:
        leaf = draw(st.sampled_from(_LEAF_POOL))
        return f"{ns}.{leaf}"
    if mode == 1:
        return f"{ns}.*"
    return f"{ns}.l*"


@st.composite
def _edit_step_strategy(draw: st.DrawFn, idx: int) -> AgentEditStep:
    turn = draw(st.integers(min_value=1, max_value=4))
    view_id = draw(st.sampled_from((*_VIEW_POOL, GLOBAL_VIEW_ID)))
    operation = draw(st.sampled_from(tuple(EditOperation)))
    rule_id = draw(st.one_of(st.none(), st.sampled_from(("r_alpha", "r_beta", "r_gamma"))))
    read_pats = tuple(draw(st.lists(_symbol_pattern_strategy(), min_size=0, max_size=2)))
    write_pats = tuple(draw(st.lists(_symbol_pattern_strategy(), min_size=0, max_size=2)))
    target_node = draw(st.one_of(st.none(), st.sampled_from(_TARGET_POOL)))
    invariants = tuple(draw(st.lists(st.sampled_from(_INVARIANT_POOL), min_size=0, max_size=2)))
    failed = draw(st.booleans())
    receipt = (
        _make_failed_receipt(view_id, rule_id, f"{_NAMESPACE_POOL[0]}.{_LEAF_POOL[0]}")
        if failed
        else EditGateReceipt()
    )
    return AgentEditStep(
        step_id=f"s{idx:02d}",
        turn=turn,
        view_id=view_id,
        operation=operation,
        rule_id=rule_id,
        rule_before={"op": operation.value, "turn": turn - 1} if turn > 1 else None,
        rule_after={"op": operation.value, "turn": turn},
        footprint=EditFootprint(
            read_patterns=read_pats,
            write_patterns=write_pats,
            target_node_id=target_node,
            invariants_touched=invariants,
        ),
        gate_report=receipt,
        summary=f"Fuzzed step {idx}",
    )


@st.composite
def _edit_trace_steps_strategy(draw: st.DrawFn) -> list[AgentEditStep]:
    count = draw(st.integers(min_value=1, max_value=14))
    steps = [draw(_edit_step_strategy(idx)) for idx in range(count)]
    sorted_by_turn = sorted(steps, key=lambda s: s.turn)
    patched: list[AgentEditStep] = []
    for pos, step in enumerate(sorted_by_turn):
        trig: str | None = None
        if pos > 0 and draw(st.integers(min_value=0, max_value=3)) == 0:
            earlier = sorted_by_turn[draw(st.integers(min_value=0, max_value=pos - 1))]
            if earlier.turn <= step.turn:
                trig = earlier.step_id
        patched.append(step.model_copy(update={"triggered_by_step_id": trig}))
    return patched


@given(steps=_edit_trace_steps_strategy(), use_observed=st.booleans())
@settings(max_examples=120)
def test_fuzz_edit_trace_determinism_acyclicity_poset_and_roundtrip(
    steps: list[AgentEditStep],
    use_observed: bool,
) -> None:
    """Verify DAG acyclicity, poset soundness, determinism, and JSON round-trip."""
    symbols = _OBSERVED_SYMBOLS if use_observed else ()
    trace_a = build_agent_edit_trace(
        "fuzz_trace",
        steps,
        spec_id="diagram-views",
        observed_symbols=symbols,
        provenance=_FUZZ_STAMP,
        metadata={"source": "fuzz"},
    )
    trace_b = build_agent_edit_trace(
        "fuzz_trace",
        steps,
        spec_id="diagram-views",
        observed_symbols=symbols,
        provenance=_FUZZ_STAMP,
        metadata={"source": "fuzz"},
    )

    assert trace_a == trace_b
    raw_json = dump_edit_trace_json(trace_a)
    assert raw_json == dump_edit_trace_json(trace_b)
    assert parse_edit_trace_json(raw_json) == trace_a

    node_ids = [s.step_id for s in trace_a.steps]
    edges = [(d.src_step_id, d.dst_step_id) for d in trace_a.dependencies]
    _assert_dag_acyclic(node_ids, edges)

    closure = _reference_transitive_closure(node_ids, edges)
    assert reconstruct_edit_order(trace_a) == closure

    assert trace_a.cotree is not None
    assert trace_a.root_group is not None
    _assert_group_matches_cotree(trace_a.root_group, trace_a.cotree, closure)

    partitioned_deps = _collect_group_dependencies(trace_a.root_group)
    assert len(partitioned_deps) == len(trace_a.dependencies)
    assert set(partitioned_deps) == set(trace_a.dependencies)

    summary = format_edit_group_summary(trace_a.root_group)
    for sid in node_ids:
        assert sid in summary


@given(
    view_names=st.lists(
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyz0123456789_",
            min_size=2,
            max_size=8,
        ),
        min_size=2,
        max_size=6,
        unique=True,
    ),
    turns=st.lists(st.integers(min_value=1, max_value=5), min_size=6, max_size=6),
    seed_perm=st.permutations(range(6)),
)
@settings(max_examples=80)
def test_fuzz_disjoint_views_always_group_in_parallel(
    view_names: list[str],
    turns: list[int],
    seed_perm: list[int],
) -> None:
    """Edits targeting distinct views without repair links commute into PARALLEL (||)."""
    steps = [
        AgentEditStep(
            step_id=f"view_step_{idx}",
            turn=turns[idx],
            view_id=view_name,
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="shared_rule_name",
            footprint=EditFootprint(
                read_patterns=("auth.*",),
                write_patterns=("auth.*",),
                target_node_id="same_supernode_name",
                invariants_touched=("node_budget",),
            ),
        )
        for idx, view_name in enumerate(view_names)
    ]
    permuted = [steps[idx % len(steps)] for idx in seed_perm if idx < len(steps)]

    trace_orig = build_agent_edit_trace("parallel_views", steps)
    trace_perm = build_agent_edit_trace("parallel_views", permuted)

    assert not trace_orig.dependencies
    assert not trace_perm.dependencies
    assert trace_orig.cotree is not None
    assert trace_orig.cotree.kind is PosetModuleKind.PARALLEL
    assert trace_orig.cotree == trace_perm.cotree
    assert trace_orig.root_group is not None
    assert trace_orig.root_group.kind is PosetModuleKind.PARALLEL
    assert "||" in format_edit_group_summary(trace_orig.root_group)


@given(
    namespaces=st.lists(
        st.sampled_from(_NAMESPACE_POOL),
        min_size=2,
        max_size=5,
        unique=True,
    ),
    use_observed=st.booleans(),
)
@settings(max_examples=60)
def test_fuzz_same_view_disjoint_subgraphs_and_read_read_commute(
    namespaces: list[str],
    use_observed: bool,
) -> None:
    """Same-view edits with disjoint symbol footprints or read-only overlaps stay PARALLEL."""
    symbols = _OBSERVED_SYMBOLS if use_observed else ()
    disjoint_steps = [
        AgentEditStep(
            step_id=f"sub_{idx}",
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            rule_id=f"rule_{ns}",
            footprint=EditFootprint(
                read_patterns=(f"{ns}.*",),
                write_patterns=(f"{ns}.*",),
            ),
        )
        for idx, ns in enumerate(namespaces)
    ]
    disjoint_trace = build_agent_edit_trace(
        "same_view_disjoint",
        disjoint_steps,
        observed_symbols=symbols,
    )
    assert not disjoint_trace.dependencies
    assert disjoint_trace.root_group is not None
    assert disjoint_trace.root_group.kind is PosetModuleKind.PARALLEL

    read_only_steps = [
        AgentEditStep(
            step_id=f"reader_{idx}",
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            rule_id=f"read_rule_{idx}",
            footprint=EditFootprint(
                read_patterns=(f"{namespaces[0]}.*",),
                write_patterns=(),
            ),
        )
        for idx in range(len(namespaces))
    ]
    read_trace = build_agent_edit_trace(
        "same_view_readers",
        read_only_steps,
        observed_symbols=symbols,
    )
    assert not read_trace.dependencies
    assert read_trace.root_group is not None
    assert read_trace.root_group.kind is PosetModuleKind.PARALLEL


@given(
    ops=st.lists(
        st.sampled_from(
            (
                EditOperation.PRUNE_LEAVES,
                EditOperation.BYPASS_VERTICES,
                EditOperation.COLLAPSE_PARTITION,
            )
        ),
        min_size=2,
        max_size=5,
    ),
    pattern=st.sampled_from(("auth.*", "auth.login", "billing.*")),
    use_observed=st.booleans(),
)
@settings(max_examples=60)
def test_fuzz_overlapping_writes_and_cascading_targets_serialize(
    ops: list[EditOperation],
    pattern: str,
    use_observed: bool,
) -> None:
    """Overlapping write footprints on the same view serialize into SERIES (*)."""
    symbols = _OBSERVED_SYMBOLS if use_observed else ()
    steps = [
        AgentEditStep(
            step_id=f"seq_{idx}",
            turn=idx + 1,
            view_id="overview",
            operation=op,
            rule_id=f"rule_{idx}",
            footprint=EditFootprint(
                write_patterns=(pattern,),
                target_node_id="super_node" if op is EditOperation.COLLAPSE_PARTITION else None,
            ),
        )
        for idx, op in enumerate(ops)
    ]
    trace = build_agent_edit_trace("serial_writes", steps, observed_symbols=symbols)
    assert len(trace.dependencies) == len(ops) * (len(ops) - 1) // 2
    assert all(
        dep.conflict_kind
        in {
            EditConflictKind.OVERLAPPING_SYMBOL_FOOTPRINT,
            EditConflictKind.SHARED_TARGET_NODE,
        }
        for dep in trace.dependencies
    )
    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.SERIES
    assert [child.step_id for child in trace.root_group.children] == [s.step_id for s in steps]
    assert "*" in format_edit_group_summary(trace.root_group)

    cascade_steps = [
        AgentEditStep(
            step_id="collapse_first",
            turn=1,
            view_id="overview",
            operation=EditOperation.COLLAPSE_PARTITION,
            rule_id="r_collapse",
            footprint=EditFootprint(
                write_patterns=(pattern,),
                target_node_id="super_node",
            ),
        ),
        AgentEditStep(
            step_id="prune_super",
            turn=2,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="r_prune",
            footprint=EditFootprint(write_patterns=("super_*",)),
        ),
    ]
    cascade_trace = build_agent_edit_trace(
        "cascade_target",
        cascade_steps,
        observed_symbols=symbols,
    )
    assert len(cascade_trace.dependencies) == 1
    assert cascade_trace.dependencies[0].conflict_kind is EditConflictKind.SHARED_TARGET_NODE
    assert cascade_trace.root_group is not None
    assert cascade_trace.root_group.kind is PosetModuleKind.SERIES


@given(
    repair_op=st.sampled_from(
        (EditOperation.PRUNE_LEAVES, EditOperation.DELETE_RULE, EditOperation.REPAIR_OVERRIDE)
    ),
    parallel_view=st.sampled_from(("ingestors", "emitters", "linters")),
)
@settings(max_examples=40)
def test_fuzz_diagnostic_repair_chain_parallels_unrelated_view(
    repair_op: EditOperation,
    parallel_view: str,
) -> None:
    """Turn-2 repair serializes behind turn-1 failure while staying parallel to other views."""
    steps = [
        AgentEditStep(
            step_id="t1_overview_fail",
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="r_bad",
            footprint=EditFootprint(write_patterns=("auth.typo",)),
            gate_report=_make_failed_receipt("overview", "r_bad", "auth.typo"),
        ),
        AgentEditStep(
            step_id="t1_other_pass",
            turn=1,
            view_id=parallel_view,
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="r_ok",
            footprint=EditFootprint(write_patterns=("emit.*",)),
        ),
        AgentEditStep(
            step_id="t2_overview_repair",
            turn=2,
            view_id="overview",
            operation=repair_op,
            rule_id="r_fixed",
            footprint=EditFootprint(write_patterns=("auth.login",)),
        ),
    ]
    trace = build_agent_edit_trace("repair_trace", steps, observed_symbols=_OBSERVED_SYMBOLS)

    assert len(trace.dependencies) == 1
    dep = trace.dependencies[0]
    assert dep.src_step_id == "t1_overview_fail"
    assert dep.dst_step_id == "t2_overview_repair"
    assert dep.conflict_kind is EditConflictKind.DIAGNOSTIC_REPAIR_CAUSALITY

    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.PARALLEL
    assert trace.parallel_group_count == 1
    assert trace.sequential_group_count == 1
    assert trace.total_turns == 2
    assert trace.accepted_step_count == 2
    assert trace.rejected_step_count == 1


@given(
    x_pat=st.sampled_from(("auth.login", "auth.*")),
    y_pat=st.sampled_from(("billing.invoice", "billing.*")),
)
@settings(max_examples=20)
def test_fuzz_read_read_nonconflict_produces_prime_n_poset(x_pat: str, y_pat: str) -> None:
    """Induced-N dependency pattern (a->c<-b->d) yields a PRIME node with exact witness."""
    steps = [
        AgentEditStep(
            step_id="b",
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="rb",
            footprint=EditFootprint(write_patterns=(x_pat,)),
        ),
        AgentEditStep(
            step_id="a",
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="ra",
            footprint=EditFootprint(write_patterns=(y_pat,)),
        ),
        AgentEditStep(
            step_id="c",
            turn=1,
            view_id="overview",
            operation=EditOperation.BYPASS_VERTICES,
            rule_id="rc",
            footprint=EditFootprint(read_patterns=(x_pat, y_pat)),
        ),
        AgentEditStep(
            step_id="d",
            turn=1,
            view_id="overview",
            operation=EditOperation.BYPASS_VERTICES,
            rule_id="rd",
            footprint=EditFootprint(read_patterns=(x_pat,)),
        ),
    ]
    trace = build_agent_edit_trace("prime_n", steps, observed_symbols=_OBSERVED_SYMBOLS)
    assert trace.cotree is not None
    assert trace.cotree.kind is PosetModuleKind.PRIME
    assert trace.cotree.induced_n_witness is not None
    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.PRIME
    assert reconstruct_edit_order(trace) == frozenset({("b", "c"), ("b", "d"), ("a", "c")})


@given(
    blank_id=st.sampled_from(("", "   ", "\t\n")),
    bad_turn=st.integers(max_value=0),
)
@settings(max_examples=20)
def test_fuzz_validation_guards_and_empty_trace(blank_id: str, bad_turn: int) -> None:
    """Verify strict Pydantic validators, glob overlap helpers, empty trace, and JSON schema."""
    with pytest.raises(ValidationError):
        AgentEditStep(
            step_id=blank_id,
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
        )
    with pytest.raises(ValidationError):
        AgentEditStep(
            step_id="valid",
            turn=bad_turn,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
        )
    with pytest.raises(ValidationError):
        AgentEditStep(
            step_id="self_trig",
            turn=1,
            view_id="overview",
            operation=EditOperation.PRUNE_LEAVES,
            triggered_by_step_id="self_trig",
        )

    with pytest.raises(ValueError, match="later-turn"):
        analyze_edit_dependencies(
            [
                AgentEditStep(
                    step_id="early",
                    turn=1,
                    view_id="overview",
                    operation=EditOperation.PRUNE_LEAVES,
                    triggered_by_step_id="late",
                ),
                AgentEditStep(
                    step_id="late",
                    turn=2,
                    view_id="overview",
                    operation=EditOperation.PRUNE_LEAVES,
                ),
            ]
        )

    empty_trace = build_agent_edit_trace("empty", [])
    assert empty_trace.cotree is None
    assert empty_trace.root_group is None
    assert reconstruct_edit_order(empty_trace) == frozenset()
    assert parse_edit_trace_json(dump_edit_trace_json(empty_trace)) == empty_trace

    assert globs_may_overlap("auth.*", "auth.login")
    assert not globs_may_overlap("auth.*", "billing.*")
    assert not globs_may_overlap("*_repo", "*_service")
    schema = export_edit_trace_json_schema()
    assert "properties" in schema
