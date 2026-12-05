"""Performance benchmark suite for isolated server-side MCP extraction & curation ops."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import (
    EdgeRelation,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
)
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
)
from archigram.entrypoints.mcp import (
    CurationMutationReport,
    CurationMutationRequest,
    IsolatedMcpConfig,
    McpSessionTraceRecorder,
    SourceDigestResponse,
    apply_curation_rule_op,
    inspect_source_digest,
)

_BENCH_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="perf_mcp_isolated_curation",
    input_sha256="a" * 64,
    file_path="src/service.py",
    line_span=(1, 80),
)


def _build_200_node_graph() -> StructuralGraphIR:
    nodes: dict[str, IRNode] = {}
    for idx in range(200):
        role = "sink" if idx % 5 == 4 else ("root" if idx % 5 == 0 else "bridge")
        sym_id = f"pkg.c{idx // 25:02d}.{role}_{idx:03d}"
        nodes[sym_id] = IRNode(
            symbol_id=sym_id,
            label=f"Node {idx}",
            kind=NodeKind.SERVICE if role != "sink" else NodeKind.FUNCTION,
            provenance=_BENCH_STAMP,
        )
    syms = list(nodes)
    edges: list[IREdge] = []
    e_idx = 0
    for idx in range(200):
        if idx % 5 == 4:
            continue
        nxt = idx + 1 if idx + 1 < 200 else idx - 1
        edges.append(
            IREdge(
                edge_id=f"e_{e_idx}",
                source=syms[idx],
                target=syms[nxt],
                relation=EdgeRelation.CALLS,
                provenance=_BENCH_STAMP,
            )
        )
        e_idx += 1
    return StructuralGraphIR(graph_id="bench_iso_200", nodes=nodes, edges=tuple(edges))


_GRAPH_200 = _build_200_node_graph()
_SPEC_200 = CurationSpecV1(
    views=(
        DiagramViewSpec(
            id="bench_view",
            title="Isolated MCP Benchmark View",
            ir_mode=IRMode.STRUCTURAL_GRAPH,
            target_renderer=TargetRenderer.MERMAID,
            invariants=ViewInvariants(
                protected_nodes=("pkg.c00.root_000",),
                node_budget=BudgetRange(min_count=1, max_count=250),
                edge_budget_max=400,
            ),
        ),
    )
)


def test_inspect_source_digest_200_nodes_benchmark(benchmark: Any) -> None:
    """Benchmark allowlisted server-side IR loading and bounded digest JSON generation."""
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        ir_file = ws_root / "topology.ir.json"
        ir_file.write_text(_GRAPH_200.model_dump_json(), encoding="utf-8")

        def _run() -> SourceDigestResponse:
            raw = inspect_source_digest(
                "topology.ir.json",
                max_tokens=3200,
                allowed_roots=(ws_root,),
                recorder=McpSessionTraceRecorder(),
            )
            return SourceDigestResponse.model_validate_json(raw)

        result = benchmark(_run)
        assert result.passed
        assert result.digest.ir_mode == "structural_graph"


def test_mutate_curation_spec_dry_run_200_nodes_benchmark(benchmark: Any) -> None:
    """Benchmark closed-world rule mutation + invariant lock + Gates 1-5 on 200 nodes."""
    params_json = json.dumps(
        {
            "id": "prune_sinks",
            "node_id_globs": ["pkg.*.sink_*"],
            "direction": "sink",
        }
    )
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        (ws_root / "topology.ir.json").write_text(_GRAPH_200.model_dump_json(), encoding="utf-8")
        (ws_root / "diagram-views.yaml").write_text(
            dump_curation_spec_yaml(_SPEC_200),
            encoding="utf-8",
        )

        def _run() -> CurationMutationReport:
            cfg = IsolatedMcpConfig(allowed_roots=(ws_root,), recorder=McpSessionTraceRecorder())
            req = CurationMutationRequest(
                spec_path="diagram-views.yaml",
                view_id="bench_view",
                op="prune_leaves",
                params_json=params_json,
                source_path="topology.ir.json",
                dry_run=True,
            )
            return apply_curation_rule_op(req, config=cfg)

        report = benchmark(_run)
        assert report.passed
        assert not report.persisted
