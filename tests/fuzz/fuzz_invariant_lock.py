"""Hypothesis fuzz suite for view invariant lockfiles, anti-weakening, and curate CLI guards."""

from __future__ import annotations

import json
import string
import tempfile
from pathlib import Path
from typing import Literal

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from typer.testing import CliRunner

from archigram.domain.edit_trace import EditOperation, parse_edit_trace_json
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    PruneLeavesRule,
    ReachabilityAssertion,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.curate_cli import (
    curate_app,
    set_view_budget,
    upsert_view,
    upsert_view_rule,
)
from archigram.entrypoints.cli.invariant_lock import (
    InvariantCheckReport,
    InvariantLockFile,
    InvariantViolationKind,
    InvariantWeakeningError,
    build_invariant_lock,
    check_invariants_not_weakened,
    check_spec_against_baseline_spec,
    check_spec_against_lockfile,
    compare_view_invariants,
    invariants_app,
    load_invariant_lock,
    parse_invariant_lock_json,
    parse_invariant_lock_yaml,
    write_invariant_lock,
)

_TOKEN = st.text(
    alphabet=string.ascii_lowercase + string.digits + "_",
    min_size=3,
    max_size=10,
).filter(lambda s: s[0].isalpha())


@st.composite
def _reachability_strategy(draw: st.DrawFn) -> ReachabilityAssertion:
    src = f"pkg.{draw(_TOKEN)}"
    dst = f"pkg.{draw(_TOKEN)}"
    vias = tuple(draw(st.lists(_TOKEN, min_size=0, max_size=2, unique=True)))
    return ReachabilityAssertion(from_node=src, to_node=dst, via_relations=vias)


@st.composite
def _strict_invariants_strategy(draw: st.DrawFn) -> ViewInvariants:
    protected = tuple(
        f"node.{tok}" for tok in draw(st.lists(_TOKEN, min_size=1, max_size=4, unique=True))
    )
    preserve = tuple(draw(st.lists(_reachability_strategy(), min_size=1, max_size=3, unique=True)))
    require = tuple(draw(st.lists(_reachability_strategy(), min_size=1, max_size=3, unique=True)))
    min_nodes = draw(st.integers(min_value=2, max_value=6))
    max_nodes = draw(st.integers(min_value=min_nodes + 4, max_value=min_nodes + 20))
    edge_max = draw(st.integers(min_value=10, max_value=50))
    return ViewInvariants(
        protected_nodes=protected,
        preserve_reachability=preserve,
        require_reachability=require,
        preserve_partial_order=True,
        forbid_new_cycles=True,
        node_budget=BudgetRange(min_count=min_nodes, max_count=max_nodes),
        edge_budget_max=edge_max,
        overflow_strategy="fail",
    )


@st.composite
def _spec_strategy(draw: st.DrawFn, *, min_views: int = 1, max_views: int = 3) -> CurationSpecV1:
    view_ids = draw(st.lists(_TOKEN, min_size=min_views, max_size=max_views, unique=True))
    views: list[DiagramViewSpec] = []
    for idx, vid in enumerate(view_ids):
        inv = draw(_strict_invariants_strategy())
        views.append(
            DiagramViewSpec(
                id=f"v_{idx}_{vid}",
                title=f"View {vid}",
                ir_mode=draw(st.sampled_from(list(IRMode))),
                target_renderer=draw(st.sampled_from(list(TargetRenderer))),
                invariants=inv,
            )
        )
    return CurationSpecV1(views=tuple(views))


@settings(max_examples=40, deadline=None)
@given(
    base_inv=_strict_invariants_strategy(),
    view_id=_TOKEN,
    extra_node=_TOKEN,
    extra_reach=_reachability_strategy(),
)
def test_strengthening_and_reordering_invariants_never_fail(
    base_inv: ViewInvariants,
    view_id: str,
    extra_node: str,
    extra_reach: ReachabilityAssertion,
) -> None:
    """Adding constraints, tightening budgets, and permuting sets are always accepted."""
    new_min = min(base_inv.node_budget.max_count, base_inv.node_budget.min_count + 1)
    new_max = max(new_min, base_inv.node_budget.max_count - 1)
    tighter = ViewInvariants(
        protected_nodes=(*reversed(base_inv.protected_nodes), f"extra.{extra_node}"),
        preserve_reachability=(*reversed(base_inv.preserve_reachability), extra_reach),
        require_reachability=(*reversed(base_inv.require_reachability), extra_reach),
        preserve_partial_order=True,
        forbid_new_cycles=True,
        node_budget=BudgetRange(min_count=new_min, max_count=new_max),
        edge_budget_max=max(0, base_inv.edge_budget_max - 1),
        overflow_strategy="fail",
    )
    assert compare_view_invariants(view_id, base_inv, tighter) == ()


@settings(max_examples=40, deadline=None)
@given(
    base_inv=_strict_invariants_strategy(),
    view_id=_TOKEN,
    weakening_kind=st.sampled_from(
        [
            InvariantViolationKind.PROTECTED_NODE_REMOVED,
            InvariantViolationKind.PRESERVE_REACHABILITY_REMOVED,
            InvariantViolationKind.REQUIRE_REACHABILITY_REMOVED,
            InvariantViolationKind.PARTIAL_ORDER_WEAKENED,
            InvariantViolationKind.CYCLE_CHECK_WEAKENED,
            InvariantViolationKind.NODE_BUDGET_MIN_LOWERED,
            InvariantViolationKind.NODE_BUDGET_MAX_RAISED,
            InvariantViolationKind.EDGE_BUDGET_RAISED,
            InvariantViolationKind.OVERFLOW_STRATEGY_WEAKENED,
        ]
    ),
)
def test_every_single_invariant_weakening_vector_is_detected(
    base_inv: ViewInvariants,
    view_id: str,
    weakening_kind: InvariantViolationKind,
) -> None:
    """Every defined weakening vector triggers its exact InvariantViolationKind."""
    updates: dict[str, object] = {}
    if weakening_kind is InvariantViolationKind.PROTECTED_NODE_REMOVED:
        updates["protected_nodes"] = base_inv.protected_nodes[1:]
    elif weakening_kind is InvariantViolationKind.PRESERVE_REACHABILITY_REMOVED:
        updates["preserve_reachability"] = base_inv.preserve_reachability[1:]
    elif weakening_kind is InvariantViolationKind.REQUIRE_REACHABILITY_REMOVED:
        updates["require_reachability"] = base_inv.require_reachability[1:]
    elif weakening_kind is InvariantViolationKind.PARTIAL_ORDER_WEAKENED:
        updates["preserve_partial_order"] = False
    elif weakening_kind is InvariantViolationKind.CYCLE_CHECK_WEAKENED:
        updates["forbid_new_cycles"] = False
    elif weakening_kind is InvariantViolationKind.NODE_BUDGET_MIN_LOWERED:
        updates["node_budget"] = BudgetRange(
            min_count=base_inv.node_budget.min_count - 1,
            max_count=base_inv.node_budget.max_count,
        )
    elif weakening_kind is InvariantViolationKind.NODE_BUDGET_MAX_RAISED:
        updates["node_budget"] = BudgetRange(
            min_count=base_inv.node_budget.min_count,
            max_count=base_inv.node_budget.max_count + 1,
        )
    elif weakening_kind is InvariantViolationKind.EDGE_BUDGET_RAISED:
        updates["edge_budget_max"] = base_inv.edge_budget_max + 1
    elif weakening_kind is InvariantViolationKind.OVERFLOW_STRATEGY_WEAKENED:
        updates["overflow_strategy"] = "spanning_tree_table"

    weakened = base_inv.model_copy(update=updates)
    violations = compare_view_invariants(view_id, base_inv, weakened)
    assert violations
    assert any(v.kind is weakening_kind and v.view_id == view_id for v in violations)


@settings(max_examples=30, deadline=None)
@given(
    spec=_spec_strategy(min_views=2, max_views=3),
    drop_idx=st.integers(min_value=0, max_value=1),
    extra_vid=_TOKEN,
)
def test_view_removal_is_rejected_while_view_addition_and_rule_edits_pass(
    spec: CurationSpecV1,
    drop_idx: int,
    extra_vid: str,
) -> None:
    """Removing a locked view fails with view_removed; adding views or rules passes."""
    removed_view = spec.views[drop_idx]
    shrunk = spec.model_copy(
        update={"views": tuple(v for idx, v in enumerate(spec.views) if idx != drop_idx)}
    )
    fail_report = check_invariants_not_weakened(spec, shrunk)
    assert not fail_report.passed
    assert any(
        v.kind is InvariantViolationKind.VIEW_REMOVED and v.view_id == removed_view.id
        for v in fail_report.violations
    )

    added_view = DiagramViewSpec(
        id=f"extra_{extra_vid}",
        title="Extra View",
        ir_mode=IRMode.STRUCTURAL_GRAPH,
        target_renderer=TargetRenderer.MERMAID,
    )
    edited_first = spec.views[0].model_copy(
        update={
            "title": "Renamed Title",
            "rules": (PruneLeavesRule(id="r_leaf", node_id_globs=("pkg.leaf.*",)),),
        }
    )
    expanded = spec.model_copy(update={"views": (edited_first, *spec.views[1:], added_view)})
    pass_report = check_invariants_not_weakened(spec, expanded)
    assert pass_report.passed
    assert pass_report.violations == ()


@settings(max_examples=30, deadline=None)
@given(
    spec=_spec_strategy(min_views=1, max_views=3),
    fmt=st.sampled_from(["json", "yaml"]),
    tamper_mode=st.sampled_from(["mutate_budget", "mutate_entry_digest", "mutate_contract_digest"]),
)
def test_lockfile_roundtrip_determinism_and_tamper_detection(
    spec: CurationSpecV1,
    fmt: Literal["json", "yaml"],
    tamper_mode: str,
) -> None:
    """Lockfiles are order-independent, round-trip cleanly, and reject any tampering."""
    reordered = spec.model_copy(update={"views": tuple(reversed(spec.views))})
    lock_a = build_invariant_lock(spec)
    lock_b = build_invariant_lock(reordered)
    assert lock_a == lock_b
    assert lock_a.contract_sha256 == lock_b.contract_sha256

    with tempfile.TemporaryDirectory() as tmp:
        lock_path = Path(tmp) / f"invariants.lock.{fmt}"
        written = write_invariant_lock(spec, lock_path, fmt=fmt)
        loaded = load_invariant_lock(lock_path)
        assert loaded == written == lock_a

        raw_text = lock_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text) if fmt == "json" else yaml.safe_load(raw_text)
        assert isinstance(payload, dict)

        if tamper_mode == "mutate_budget":
            payload["views"][0]["invariants"]["edge_budget_max"] += 5
        elif tamper_mode == "mutate_entry_digest":
            old_hex = payload["views"][0]["invariants_sha256"]
            flipped = ("0" if old_hex[0] != "0" else "1") + old_hex[1:]
            payload["views"][0]["invariants_sha256"] = flipped
        else:
            old_hex = payload["contract_sha256"]
            flipped = ("0" if old_hex[0] != "0" else "1") + old_hex[1:]
            payload["contract_sha256"] = flipped

        tampered_text = json.dumps(payload) if fmt == "json" else yaml.safe_dump(payload)
        lock_path.write_text(tampered_text, encoding="utf-8")
        with pytest.raises((ValidationError, ValueError)):
            load_invariant_lock(lock_path)
        with pytest.raises((ValidationError, ValueError)):
            parse_invariant_lock_json(json.dumps(payload))
        with pytest.raises((ValidationError, ValueError)):
            parse_invariant_lock_yaml(yaml.safe_dump(payload))


@settings(max_examples=25, deadline=None)
@given(spec=_spec_strategy(min_views=1, max_views=2))
def test_invariants_cli_lock_and_check_subcommands(spec: CurationSpecV1) -> None:
    """`invariants_app lock` and `check` enforce --baseline / --lock and --allow-weaken."""
    runner = CliRunner()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        baseline_path = tmp_dir / "baseline.yaml"
        candidate_path = tmp_dir / "candidate.yaml"
        lock_path = tmp_dir / "invariants.lock.json"

        baseline_path.write_text(dump_curation_spec_yaml(spec), encoding="utf-8")

        lock_res = runner.invoke(
            invariants_app,
            ["lock", str(baseline_path), "--out", str(lock_path)],
        )
        assert lock_res.exit_code == 0, lock_res.stdout
        assert isinstance(load_invariant_lock(lock_path), InvariantLockFile)

        # Weakened candidate: disable forbid_new_cycles on first view
        weak_view = spec.views[0].model_copy(
            update={
                "invariants": spec.views[0].invariants.model_copy(
                    update={"forbid_new_cycles": False}
                )
            }
        )
        weak_spec = spec.model_copy(update={"views": (weak_view, *spec.views[1:])})
        candidate_path.write_text(dump_curation_spec_yaml(weak_spec), encoding="utf-8")

        assert not check_spec_against_baseline_spec(baseline_path, candidate_path).passed
        assert not check_spec_against_lockfile(lock_path, candidate_path).passed

        res_base = runner.invoke(
            invariants_app,
            ["check", str(candidate_path), "--baseline", str(baseline_path), "--json"],
        )
        assert res_base.exit_code == 1
        parsed_report = InvariantCheckReport.model_validate_json(res_base.stdout)
        assert not parsed_report.passed
        assert any(
            v.kind is InvariantViolationKind.CYCLE_CHECK_WEAKENED for v in parsed_report.violations
        )

        res_lock = runner.invoke(
            invariants_app,
            ["check", str(candidate_path), "--lock", str(lock_path)],
        )
        assert res_lock.exit_code == 1

        res_allowed = runner.invoke(
            invariants_app,
            ["check", str(candidate_path), "--lock", str(lock_path), "--allow-weaken"],
        )
        assert res_allowed.exit_code == 0, res_allowed.stdout

        res_usage = runner.invoke(invariants_app, ["check", str(candidate_path)])
        assert res_usage.exit_code == 2


@settings(max_examples=25, deadline=None)
@given(
    view_tok=_TOKEN,
    min_nodes=st.integers(min_value=2, max_value=5),
    span=st.integers(min_value=4, max_value=12),
    edge_max=st.integers(min_value=12, max_value=30),
)
def test_curate_cli_rejects_weakening_and_records_edit_trace(
    view_tok: str,
    min_nodes: int,
    span: int,
    edge_max: int,
) -> None:
    """`curate init` and `curate budget` reject weakening unless --allow-weaken is passed."""
    view_id = f"v_{view_tok}"
    max_nodes = min_nodes + span
    initial_spec = CurationSpecV1(
        views=(
            DiagramViewSpec(
                id=view_id,
                title="Locked View",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.D2,
                invariants=ViewInvariants(
                    protected_nodes=(f"core.{view_tok}",),
                    node_budget=BudgetRange(min_count=min_nodes, max_count=max_nodes),
                    edge_budget_max=edge_max,
                    overflow_strategy="fail",
                ),
            ),
        )
    )
    runner = CliRunner()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        spec_path = tmp_dir / "diagram-views.yaml"
        lock_path = tmp_dir / "invariants.lock.json"
        trace_path = tmp_dir / "edit-trace.json"

        spec_path.write_text(dump_curation_spec_yaml(initial_spec), encoding="utf-8")
        write_invariant_lock(initial_spec, lock_path)
        before_yaml = spec_path.read_text(encoding="utf-8")

        # 1. `curate init` without --allow-weaken must reject resetting existing invariants
        init_reject = runner.invoke(
            curate_app,
            [
                "init",
                str(spec_path),
                "--view",
                view_id,
                "--title",
                "Reset Attempt",
                "--edit-trace-out",
                str(trace_path),
            ],
        )
        assert init_reject.exit_code == 2
        assert spec_path.read_text(encoding="utf-8") == before_yaml

        # 2. `curate budget` raising max_nodes without --allow-weaken must fail & record trace
        budget_reject = runner.invoke(
            curate_app,
            [
                "budget",
                str(spec_path),
                "--view",
                view_id,
                "--min-nodes",
                str(min_nodes),
                "--max-nodes",
                str(max_nodes + 3),
                "--max-edges",
                str(edge_max),
                "--edit-trace-out",
                str(trace_path),
            ],
        )
        assert budget_reject.exit_code == 2
        assert spec_path.read_text(encoding="utf-8") == before_yaml

        # 3. Direct Python API also enforces lock and records rejected step once
        with pytest.raises(InvariantWeakeningError):
            set_view_budget(
                spec_path,
                view_id,
                min_nodes,
                max_nodes,
                edge_max + 5,
                edit_trace_out=trace_path,
                lock_path=lock_path,
            )

        trace = parse_edit_trace_json(trace_path.read_text(encoding="utf-8"))
        assert len(trace.steps) == 3
        assert trace.rejected_step_count == 3
        assert trace.accepted_step_count == 0
        assert trace.steps[0].operation is EditOperation.INIT_VIEW
        assert trace.steps[1].operation is EditOperation.BUDGET_CHANGE

        # 4. Strengthening budget and rule mutations succeed without --allow-weaken
        tighter = runner.invoke(
            curate_app,
            [
                "budget",
                str(spec_path),
                "--view",
                view_id,
                "--min-nodes",
                str(min_nodes + 1),
                "--max-nodes",
                str(max_nodes - 1),
                "--max-edges",
                str(edge_max - 2),
                "--lock",
                str(lock_path),
            ],
        )
        assert tighter.exit_code == 0, tighter.stdout
        upsert_view_rule(
            spec_path,
            view_id,
            PruneLeavesRule(id="r_prune", node_id_globs=("pkg.leaf.*",)),
        )

        # 5. Explicit --allow-weaken permits loosening budget and resetting via upsert_view
        weaken_budget = runner.invoke(
            curate_app,
            [
                "budget",
                str(spec_path),
                "--view",
                view_id,
                "--min-nodes",
                "1",
                "--max-nodes",
                str(max_nodes + 10),
                "--max-edges",
                str(edge_max + 20),
                "--overflow",
                "spanning_tree_table",
                "--allow-weaken",
            ],
        )
        assert weaken_budget.exit_code == 0, weaken_budget.stdout
        parsed_after = parse_curation_spec_yaml(spec_path.read_text(encoding="utf-8"))
        assert parsed_after.views[0].invariants.overflow_strategy == "spanning_tree_table"
        assert parsed_after.views[0].invariants.node_budget.max_count == max_nodes + 10

        upsert_view(
            spec_path,
            DiagramViewSpec(
                id=view_id,
                title="Authorized Reset",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.D2,
            ),
            allow_weaken=True,
        )
        parsed_reset = parse_curation_spec_yaml(spec_path.read_text(encoding="utf-8"))
        assert parsed_reset.views[0].title == "Authorized Reset"
