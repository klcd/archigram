"""Hypothesis fuzz suite for --quality draft|strict, supportedFixes receipts & circuit breaker."""

from __future__ import annotations

import json
import string
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.diagnostics import (
    DiagnosticSeverity,
    GateId,
    LayoutReceiptReport,
    LintDiagnostic,
    LintReport,
    QualityProfile,
    evaluate_report_for_quality,
    passes_quality_profile,
)
from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind, StructuralGraphIR
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import EXIT_CLEAN, EXIT_LINT_OR_DRIFT, app
from archigram.entrypoints.mcp import (
    CurationMutationReport,
    CurationMutationRequest,
    IsolatedMcpConfig,
    RepairCircuitBreaker,
    apply_curation_rule_op,
    compute_diagnostic_score,
    enforce_single_override_per_round,
    preview_curated_views,
    run_propose_loop,
    validate_curation_spec,
)
from archigram.features.lint_budget import (
    CognitiveBudgetAndOrphanGate,
    detect_complete_bipartite_meshes,
)

_RUNNER = CliRunner()
_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="fuzz_quality_receipts_and_breaker",
    input_sha256="d" * 64,
)
_IDENT = st.text(
    alphabet=string.ascii_lowercase + string.digits,
    min_size=3,
    max_size=8,
).filter(lambda s: s[0].isalpha())

_KNOWN_CODES = (
    "ACCIDENTAL_ORPHAN_NODE",
    "PRUNE_INTERNAL_BRIDGE",
    "NODE_BUDGET_EXCEEDED",
    "EDGE_BUDGET_EXCEEDED",
    "DISCONNECTED_PARTITION_MERGE",
    "PROTECTED_NODE_DROPPED",
    "REACHABILITY_SEVERED",
    "G4_ANTI_MESH_TOPOLOGY",
)


@st.composite
def _diagnostic_strategy(draw: st.DrawFn) -> LintDiagnostic:
    code = draw(st.sampled_from(_KNOWN_CODES))
    gate = draw(st.sampled_from(list(GateId)))
    severity = draw(st.sampled_from(list(DiagnosticSeverity)))
    view_id = draw(st.one_of(st.none(), _IDENT))
    rule_id = draw(st.one_of(st.none(), _IDENT))
    sym = draw(_IDENT)
    return LintDiagnostic(
        gate=gate,
        severity=severity,
        code=code,
        message=f"Finding {code} on {sym}",
        view_id=view_id,
        rule_id=rule_id,
        offending_symbols=(sym, f"{sym}_2"),
        witness_path=(sym, f"{sym}_2"),
        repair_hint=f"Repair {code} by adjusting rules for {sym}.",
    )


def _make_bipartite_mesh_ir(m: int, n: int, *, bidirectional: bool) -> StructuralGraphIR:
    left_ids = [f"u_{i}" for i in range(m)]
    right_ids = [f"v_{j}" for j in range(n)]
    nodes = {
        sym: IRNode(symbol_id=sym, label=sym, kind=NodeKind.SERVICE, provenance=_STAMP)
        for sym in (*left_ids, *right_ids)
    }
    edges: list[IREdge] = []
    idx = 0
    for u in left_ids:
        for j, v in enumerate(right_ids):
            src, dst = (v, u) if (bidirectional and j % 2 == 1) else (u, v)
            edges.append(
                IREdge(
                    edge_id=f"e_{idx}",
                    source=src,
                    target=dst,
                    relation=EdgeRelation.CALLS,
                    provenance=_STAMP,
                )
            )
            idx += 1
    return StructuralGraphIR(graph_id="mesh_ir", nodes=nodes, edges=tuple(edges))


def _make_tree_ir(depth_nodes: int) -> StructuralGraphIR:
    ids = [f"t_{i}" for i in range(depth_nodes)]
    nodes = {
        sym: IRNode(symbol_id=sym, label=sym, kind=NodeKind.SERVICE, provenance=_STAMP)
        for sym in ids
    }
    edges = tuple(
        IREdge(
            edge_id=f"te_{i}",
            source=ids[(i - 1) // 2],
            target=ids[i],
            relation=EdgeRelation.CALLS,
            provenance=_STAMP,
        )
        for i in range(1, depth_nodes)
    )
    return StructuralGraphIR(graph_id="tree_ir", nodes=nodes, edges=edges)


def _spec_for_graph(
    graph: StructuralGraphIR,
    *,
    max_nodes: int = 50,
    edge_budget_max: int = 100,
    protected: tuple[str, ...] = (),
) -> CurationSpecV1:
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="main_view",
                title="Main View",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                invariants=ViewInvariants(
                    protected_nodes=protected,
                    node_budget=BudgetRange(min_count=1, max_count=max_nodes),
                    edge_budget_max=edge_budget_max,
                ),
            ),
        )
    )


@settings(max_examples=50, deadline=None)
@given(
    diags=st.lists(_diagnostic_strategy(), min_size=1, max_size=8),
    quality=st.one_of(st.none(), st.sampled_from(list(QualityProfile))),
)
def test_receipts_schema_supported_fixes_and_quality_profiles_round_trip(
    diags: list[LintDiagnostic],
    quality: QualityProfile | None,
) -> None:
    """Receipts always serialize canonical fields, camelCase supportedFixes, and quality rules."""
    base_report = LintReport.from_diagnostics(diags)
    evaluated = evaluate_report_for_quality(base_report, quality)
    assert evaluated.passed is passes_quality_profile(base_report, quality)

    if quality is QualityProfile.STRICT:
        assert evaluated.passed is (len(diags) == 0)
    elif quality is QualityProfile.DRAFT:
        has_semantic_err = any(
            d.severity is DiagnosticSeverity.ERROR
            and d.gate
            in {
                GateId.GATE_1_GROUNDING,
                GateId.GATE_2_BOUNDARY_LEAF,
                GateId.GATE_3_TOPOLOGY_POSET,
            }
            for d in diags
        )
        assert evaluated.passed is (not has_semantic_err)
    else:
        assert evaluated.passed is (not any(d.severity is DiagnosticSeverity.ERROR for d in diags))

    receipt_json = evaluated.model_dump_receipt_json(quality=quality)
    parsed = json.loads(receipt_json)
    assert parsed["passed"] is evaluated.passed
    assert len(parsed["receipts"]) == len(diags)
    for item in parsed["receipts"]:
        assert set(item.keys()) == {
            "gate_id",
            "severity",
            "code",
            "message",
            "subject",
            "evidence",
            "repair_hint",
            "supportedFixes",
        }
        assert set(item["subject"].keys()) == {"kind", "id", "view_id", "rule_id"}
        for fix in item["supportedFixes"]:
            assert set(fix.keys()) == {"action", "op", "params", "description"}

    restored = LayoutReceiptReport.model_validate_json(receipt_json)
    assert restored.passed == evaluated.passed
    assert len(restored.receipts) == len(diags)


@settings(max_examples=30, deadline=None)
@given(
    m=st.integers(min_value=3, max_value=5),
    n=st.integers(min_value=3, max_value=5),
    bidirectional=st.booleans(),
    tree_size=st.integers(min_value=3, max_value=14),
)
def test_antimesh_kmn_detects_bicliques_with_zero_tree_false_positives(
    m: int,
    n: int,
    bidirectional: bool,
    tree_size: int,
) -> None:
    """K_{m,n} (m>=3, n>=3) emits G4_ANTI_MESH_TOPOLOGY; binary trees emit zero anti-mesh."""
    mesh_ir = _make_bipartite_mesh_ir(m, n, bidirectional=bidirectional)
    bursts = detect_complete_bipartite_meshes(mesh_ir)
    assert len(bursts) == 1
    assert len(bursts[0].left_partition) == m
    assert len(bursts[0].right_partition) == n
    assert bursts[0].edge_count == m * n

    spec = _spec_for_graph(mesh_ir)
    gate = CognitiveBudgetAndOrphanGate()
    report = gate.check(mesh_ir, spec)
    mesh_diags = [d for d in report.diagnostics if d.code == "G4_ANTI_MESH_TOPOLOGY"]
    assert len(mesh_diags) == 1
    assert mesh_diags[0].severity is DiagnosticSeverity.WARNING
    assert mesh_diags[0].evidence["m"] == m
    assert mesh_diags[0].evidence["n"] == n
    assert mesh_diags[0].evidence["edge_count"] == m * n
    assert any(f.op == "collapse_partition" for f in mesh_diags[0].supported_fixes)
    assert any(f.op == "bypass_vertices" for f in mesh_diags[0].supported_fixes)

    assert evaluate_report_for_quality(report, QualityProfile.DRAFT).passed is True
    assert evaluate_report_for_quality(report, QualityProfile.STRICT).passed is False

    tree_ir = _make_tree_ir(tree_size)
    assert detect_complete_bipartite_meshes(tree_ir) == ()
    tree_report = gate.check(tree_ir, _spec_for_graph(tree_ir))
    assert not any(d.code == "G4_ANTI_MESH_TOPOLOGY" for d in tree_report.diagnostics)


@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    m=st.integers(min_value=3, max_value=4),
    n=st.integers(min_value=3, max_value=4),
    include_semantic_error=st.booleans(),
)
def test_cli_and_mcp_quality_profiles_and_receipts_consistent(
    m: int,
    n: int,
    include_semantic_error: bool,
) -> None:
    """CLI (lint/apply) and MCP tools enforce draft vs strict identically and emit receipts."""
    mesh_ir = _make_bipartite_mesh_ir(m, n, bidirectional=False)
    protected = ("nonexistent.ghost.node",) if include_semantic_error else ()
    # Tight node budget (max=2) fails Gate 4 in default/strict, but passes Gate 1-3 in draft!
    spec = _spec_for_graph(mesh_ir, max_nodes=2, protected=protected)
    ir_json = mesh_ir.model_dump_json()
    spec_yaml = dump_curation_spec_yaml(spec)

    with tempfile.TemporaryDirectory() as tmp_str:
        root = Path(tmp_str)
        ir_path = root / "mesh.ir.json"
        spec_path = root / "diagram-views.yaml"
        out_dir = root / "out"
        ir_path.write_text(ir_json, encoding="utf-8")
        spec_path.write_text(spec_yaml, encoding="utf-8")

        for profile in ("draft", "strict"):
            res = _RUNNER.invoke(
                app,
                [
                    "lint",
                    str(ir_path),
                    "--spec",
                    str(spec_path),
                    "--quality",
                    profile,
                    "--layout-json",
                ],
            )
            expected_pass = profile == "draft" and not include_semantic_error
            assert res.exit_code == (EXIT_CLEAN if expected_pass else EXIT_LINT_OR_DRIFT)
            payload = json.loads(res.stdout)
            assert payload["passed"] is expected_pass
            assert any(r["code"] == "G4_ANTI_MESH_TOPOLOGY" for r in payload["receipts"])
            assert all("supportedFixes" in r for r in payload["receipts"])

            apply_res = _RUNNER.invoke(
                app,
                [
                    "apply",
                    str(ir_path),
                    "--spec",
                    str(spec_path),
                    "--out-dir",
                    str(out_dir / profile),
                    "--quality",
                    profile,
                    "--json",
                ],
            )
            assert apply_res.exit_code == (EXIT_CLEAN if expected_pass else EXIT_LINT_OR_DRIFT)
            apply_data = json.loads(apply_res.stdout)
            assert apply_data["passed"] is expected_pass
            assert any(r["code"] == "G4_ANTI_MESH_TOPOLOGY" for r in apply_data["receipts"])

            mcp_lint = json.loads(validate_curation_spec(ir_json, spec_yaml, quality=profile))
            mcp_prev = json.loads(preview_curated_views(ir_json, spec_yaml, quality=profile))
            assert mcp_lint["passed"] is expected_pass
            assert mcp_prev["passed"] is expected_pass
            expected_mcp_code = (
                "UNKNOWN_SYMBOL_ID" if include_semantic_error else "G4_ANTI_MESH_TOPOLOGY"
            )
            assert any(r["code"] == expected_mcp_code for r in mcp_lint["receipts"])
            assert any("supportedFixes" in r for r in mcp_prev["receipts"])

            mut_rep = CurationMutationReport.model_validate_json(
                apply_curation_rule_op(
                    CurationMutationRequest(
                        spec_path=spec_path.name,
                        view_id="main_view",
                        op="set_simplify",
                        params_json='{"condense_sccs": true, "transitive_reduction": true}',
                        source_path=ir_path.name,
                        dry_run=True,
                        quality=profile,
                    ),
                    config=IsolatedMcpConfig(allowed_roots=(root,)),
                ).model_dump_json(by_alias=True)
            )
            assert mut_rep.passed is expected_pass
            assert any(r.code == expected_mcp_code for r in mut_rep.receipts)


class _MultiOverrideProposer:
    """Proposer attempting 3 constraint relaxations in Turn 2 (must be capped to 1)."""

    def __init__(self, target_ir: StructuralGraphIR) -> None:
        self._ir = target_ir
        self._node_ids = sorted(target_ir.nodes)

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str:
        _ = (digest_markdown, prior_spec_yaml, diagnostics)
        if turn == 1:
            return dump_curation_spec_yaml(
                CurationSpecV1(
                    views=(
                        DiagramViewSpec(
                            id="v1",
                            title="Strict View",
                            ir_mode=IRMode.STRUCTURAL_GRAPH,
                            target_renderer=TargetRenderer.MERMAID,
                            invariants=ViewInvariants(
                                protected_nodes=(self._node_ids[0],),
                                preserve_partial_order=True,
                                forbid_new_cycles=True,
                                node_budget=BudgetRange(min_count=1, max_count=1),
                                edge_budget_max=0,
                                overflow_strategy="fail",
                            ),
                        ),
                    )
                )
            )
        # Turn 2 attempts to relax protected_nodes, forbid_new_cycles, AND budget at once.
        return dump_curation_spec_yaml(
            CurationSpecV1(
                views=(
                    DiagramViewSpec(
                        id="v1",
                        title="Relaxed View",
                        ir_mode=IRMode.STRUCTURAL_GRAPH,
                        target_renderer=TargetRenderer.MERMAID,
                        invariants=ViewInvariants(
                            protected_nodes=(),
                            preserve_partial_order=False,
                            forbid_new_cycles=False,
                            node_budget=BudgetRange(min_count=1, max_count=50),
                            edge_budget_max=100,
                            overflow_strategy="spanning_tree_table",
                        ),
                    ),
                )
            )
        )


class _StallingMutantProposer:
    """Proposer that breaks an initial known-good spec for 2 consecutive rounds."""

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str:
        _ = (digest_markdown, prior_spec_yaml, diagnostics, turn)
        broken = CurationSpecV1(
            views=(
                DiagramViewSpec(
                    id="main_view",
                    title="Broken Mutant",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.MERMAID,
                    invariants=ViewInvariants(
                        protected_nodes=("ghost.missing.symbol",),
                        node_budget=BudgetRange(min_count=1, max_count=1),
                    ),
                ),
            )
        )
        return dump_curation_spec_yaml(broken)


@settings(max_examples=25, deadline=None)
@given(tree_size=st.integers(min_value=3, max_value=8))
def test_circuit_breaker_caps_multi_overrides_and_restores_known_good_on_2_stalls(
    tree_size: int,
) -> None:
    """Circuit breaker caps >1 override per round and restores last known-good on 2 stalls."""
    tree_ir = _make_tree_ir(tree_size)
    good_spec = _spec_for_graph(tree_ir)

    # 1. Verify multi-override capping (3 relaxations -> capped to 1 override applied).
    prior_spec = CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="v1",
                title="Prior",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                invariants=ViewInvariants(
                    protected_nodes=("t_0",),
                    preserve_partial_order=True,
                    forbid_new_cycles=True,
                    node_budget=BudgetRange(min_count=1, max_count=1),
                    edge_budget_max=0,
                    overflow_strategy="fail",
                ),
            ),
        )
    )
    multi_relaxed = CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="v1",
                title="Relaxed",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                invariants=ViewInvariants(
                    protected_nodes=(),
                    preserve_partial_order=False,
                    forbid_new_cycles=False,
                    node_budget=BudgetRange(min_count=1, max_count=50),
                    edge_budget_max=100,
                    overflow_strategy="spanning_tree_table",
                ),
            ),
        )
    )
    capped, capped_count = enforce_single_override_per_round(prior_spec, multi_relaxed)
    assert capped_count == 2
    assert capped.views[0].invariants.protected_nodes == ()
    assert capped.views[0].invariants.forbid_new_cycles is True
    assert capped.views[0].invariants.node_budget.max_count == 1

    loop_capped = run_propose_loop(tree_ir, _MultiOverrideProposer(tree_ir), max_turns=3)
    assert loop_capped.overrides_capped_count >= 2
    assert loop_capped.circuit_breaker_tripped is True

    # 2. Verify 2 consecutive stalls abort cleanly & restore last known-good spec/report.
    res = run_propose_loop(
        tree_ir,
        _StallingMutantProposer(),
        max_turns=3,
        initial_spec=good_spec,
    )
    assert res.circuit_breaker_tripped is True
    assert res.stall_count == 2
    assert res.turns_used == 2
    assert res.restored_last_known_good is True
    assert res.spec == good_spec
    assert res.last_known_good_spec == good_spec
    assert res.final_report.passed is True
    assert "2 consecutive" in res.halt_reason


@settings(max_examples=30, deadline=None)
@given(
    scores=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=5),
            st.integers(min_value=0, max_value=5),
            st.integers(min_value=0, max_value=50),
        ),
        min_size=1,
        max_size=10,
    )
)
def test_repair_circuit_breaker_stall_count_monotonicity(
    scores: list[tuple[int, int, int]],
) -> None:
    """RepairCircuitBreaker resets stall_count on strict score decrease and trips at 2 stalls."""
    breaker = RepairCircuitBreaker(max_stalls=2)
    dummy_spec = CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="v",
                title="V",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
            ),
        )
    )
    for idx, (errs, warns, _) in enumerate(scores):
        diags = [
            LintDiagnostic(
                gate=GateId.GATE_1_GROUNDING,
                severity=DiagnosticSeverity.ERROR,
                code="ERR",
                message="Err",
                repair_hint="Fix",
            )
            for _ in range(max(1, errs) if (errs == 0 and warns == 0) else errs)
        ] + [
            LintDiagnostic(
                gate=GateId.GATE_4_BUDGET_ORPHAN,
                severity=DiagnosticSeverity.WARNING,
                code="WARN",
                message="Warn",
                repair_hint="Fix",
            )
            for _ in range(warns)
        ]
        report = LintReport.from_diagnostics(diags)
        prev_best = breaker.best_score
        cur_score = compute_diagnostic_score(report)
        tripped = breaker.record_round(
            report,
            dummy_spec,
            "schema_version: '1.0'\n",
            is_repair_round=idx > 0,
        )
        if idx > 0 and prev_best is not None and cur_score < prev_best:
            assert breaker.stall_count == 0
            assert not tripped
        if breaker.stall_count >= 2:
            assert tripped is True
            break
