"""Performance benchmark suite for receipts, quality profiles, K_{m,n} detector, & breaker."""

from __future__ import annotations

from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.diagnostics import (
    DiagnosticSeverity,
    GateId,
    LayoutReceiptReport,
    LintDiagnostic,
    LintReport,
    QualityProfile,
    evaluate_report_for_quality,
)
from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind, StructuralGraphIR
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    TargetRenderer,
    ViewInvariants,
)
from archigram.entrypoints.mcp import enforce_single_override_per_round
from archigram.features.lint_budget import detect_complete_bipartite_meshes

_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="perf_quality_receipts_and_breaker",
    input_sha256="e" * 64,
)


def _build_sparse_dag(node_count: int = 200) -> StructuralGraphIR:
    nodes = {
        f"n_{i}": IRNode(
            symbol_id=f"n_{i}", label=f"N{i}", kind=NodeKind.SERVICE, provenance=_STAMP
        )
        for i in range(node_count)
    }
    edges = tuple(
        IREdge(
            edge_id=f"e_{i}",
            source=f"n_{i}",
            target=f"n_{(i + 1) % node_count if i + 1 < node_count else i}",
            relation=EdgeRelation.CALLS,
            provenance=_STAMP,
        )
        for i in range(node_count - 1)
    )
    return StructuralGraphIR(graph_id="sparse_200", nodes=nodes, edges=edges)


def _build_biclique_graph(m: int = 10, n: int = 10) -> StructuralGraphIR:
    left = [f"u_{i}" for i in range(m)]
    right = [f"v_{j}" for j in range(n)]
    nodes = {
        sym: IRNode(symbol_id=sym, label=sym, kind=NodeKind.SERVICE, provenance=_STAMP)
        for sym in (*left, *right)
    }
    edges = tuple(
        IREdge(
            edge_id=f"be_{i}_{j}",
            source=u,
            target=v,
            relation=EdgeRelation.CALLS,
            provenance=_STAMP,
        )
        for i, u in enumerate(left)
        for j, v in enumerate(right)
    )
    return StructuralGraphIR(graph_id="biclique_10x10", nodes=nodes, edges=edges)


def _build_diagnostics(count: int = 200) -> LintReport:
    diags = tuple(
        LintDiagnostic(
            gate=GateId.GATE_4_BUDGET_ORPHAN if idx % 2 == 0 else GateId.GATE_1_GROUNDING,
            severity=DiagnosticSeverity.WARNING if idx % 2 == 0 else DiagnosticSeverity.ERROR,
            code="NODE_BUDGET_EXCEEDED" if idx % 2 == 0 else "UNKNOWN_SYMBOL_ID",
            message=f"Perf diagnostic {idx}",
            view_id=f"view_{idx % 8}",
            offending_symbols=(f"svc_{idx}",),
            repair_hint="Compact or fix symbol.",
        )
        for idx in range(count)
    )
    return LintReport.from_diagnostics(diags)


_SPARSE_200 = _build_sparse_dag(200)
_BICLIQUE_10X10 = _build_biclique_graph(10, 10)
_REPORT_200 = _build_diagnostics(200)
_PRIOR_SPEC = CurationSpecV1(
    views=(
        DiagramViewSpec(
            id="v1",
            title="Prior",
            ir_mode=IRMode.STRUCTURAL_GRAPH,
            target_renderer=TargetRenderer.MERMAID,
            invariants=ViewInvariants(
                protected_nodes=("n_0",),
                node_budget=BudgetRange(min_count=1, max_count=5),
                edge_budget_max=10,
            ),
        ),
    )
)
_RELAXED_SPEC = CurationSpecV1(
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


def test_perf_layout_receipt_serialization_200_diagnostics(benchmark: Any) -> None:
    payload = benchmark(
        lambda: LayoutReceiptReport.from_lint_report(
            _REPORT_200, quality=QualityProfile.STRICT
        ).model_dump_receipt_json()
    )
    assert "supportedFixes" in payload


def test_perf_antimesh_kmn_sparse_200_nodes(benchmark: Any) -> None:
    bursts = benchmark(detect_complete_bipartite_meshes, _SPARSE_200)
    assert bursts == ()


def test_perf_antimesh_kmn_biclique_10x10(benchmark: Any) -> None:
    bursts = benchmark(detect_complete_bipartite_meshes, _BICLIQUE_10X10)
    assert len(bursts) == 1
    assert bursts[0].edge_count == 100


def test_perf_quality_evaluation_and_override_cap(benchmark: Any) -> None:
    res = benchmark(
        lambda: (
            evaluate_report_for_quality(_REPORT_200, QualityProfile.DRAFT),
            enforce_single_override_per_round(_PRIOR_SPEC, _RELAXED_SPEC),
        )
    )
    assert res[0].passed is False
    assert res[1][1] == 2
