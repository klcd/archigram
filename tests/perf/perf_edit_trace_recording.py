"""Performance benchmarks for AgentEditTraceIR recording across propose, MCP, and curate."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.concurrency import PosetModuleKind
from archigram.domain.diagnostics import LintDiagnostic, LintReport
from archigram.domain.edit_trace import AgentEditTraceIR, parse_edit_trace_json
from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind, StructuralGraphIR
from archigram.domain.spec import (
    BudgetRange,
    BypassVerticesRule,
    CurationSpecV1,
    DiagramViewSpec,
    FullScope,
    IRMode,
    PruneLeavesRule,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import ApplyOptions, ApplySyncOutcome, execute_apply
from archigram.entrypoints.cli.curate_cli import (
    delete_view_rule,
    set_view_budget,
    upsert_view,
    upsert_view_rule,
)
from archigram.entrypoints.mcp import (
    McpSessionTraceRecorder,
    ProposeResult,
    create_mcp_server,
    repair_curation_spec_from_diagnostics,
    run_propose_loop,
)

_BENCH_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="perf_edit_trace_recording",
    input_sha256="f" * 64,
    file_path="src/module.py",
    line_span=(1, 100),
)


def _build_structural_graph(node_count: int = 200) -> StructuralGraphIR:
    nodes: dict[str, IRNode] = {}
    for idx in range(node_count):
        role = "sink" if idx % 5 == 4 else ("root" if idx % 5 == 0 else "mid")
        sym = f"svc.c{idx // 20:02d}.{role}_{idx:03d}"
        nodes[sym] = IRNode(
            symbol_id=sym,
            label=f"Node {idx}",
            kind=NodeKind.SERVICE if role != "sink" else NodeKind.FUNCTION,
            provenance=_BENCH_STAMP,
        )
    sym_ids = list(nodes)
    edges: list[IREdge] = []
    edge_idx = 0
    for idx in range(node_count):
        if idx % 5 == 4:
            continue
        nxt = idx + 1 if idx + 1 < node_count else idx - 1
        edges.append(
            IREdge(
                edge_id=f"e_{edge_idx}",
                source=sym_ids[idx],
                target=sym_ids[nxt],
                relation=EdgeRelation.CALLS,
                provenance=_BENCH_STAMP,
            )
        )
        edge_idx += 1
    return StructuralGraphIR(graph_id="perf_edit_trace_graph", nodes=nodes, edges=tuple(edges))


class _ThreeTurnTraceProposer:
    def __init__(self, ir: StructuralGraphIR) -> None:
        self._ir = ir
        self._root = "svc.c00.root_000"
        self._mid = "svc.c00.mid_001"

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str:
        _ = digest_markdown
        if turn == 1:
            return dump_curation_spec_yaml(
                CurationSpecV1(
                    views=(
                        DiagramViewSpec(
                            id="bench_view",
                            title="Bench View",
                            ir_mode=IRMode.STRUCTURAL_GRAPH,
                            target_renderer=TargetRenderer.MERMAID,
                            invariants=ViewInvariants(
                                protected_nodes=(f"{self._root}_typo",),
                                node_budget=BudgetRange(min_count=1, max_count=250),
                                edge_budget_max=500,
                            ),
                        ),
                    )
                )
            )
        if turn == 2:
            return dump_curation_spec_yaml(
                CurationSpecV1(
                    views=(
                        DiagramViewSpec(
                            id="bench_view",
                            title="Bench View",
                            ir_mode=IRMode.STRUCTURAL_GRAPH,
                            target_renderer=TargetRenderer.MERMAID,
                            rules=(
                                PruneLeavesRule(
                                    id="bad_prune",
                                    node_id_globs=(self._mid,),
                                    direction="sink",
                                ),
                            ),
                            scope=FullScope(),
                            invariants=ViewInvariants(
                                protected_nodes=(self._root,),
                                node_budget=BudgetRange(min_count=1, max_count=250),
                                edge_budget_max=500,
                            ),
                        ),
                    )
                )
            )
        return dump_curation_spec_yaml(
            repair_curation_spec_from_diagnostics(prior_spec_yaml, diagnostics, self._ir)
        )


_GRAPH_200 = _build_structural_graph(200)
_PROPOSER = _ThreeTurnTraceProposer(_GRAPH_200)


def test_perf_propose_loop_edit_trace_200_nodes(benchmark: Any) -> None:
    """Benchmark 3-turn propose_loop with full AgentEditTraceIR SP-Poset construction."""

    def _run() -> ProposeResult:
        return run_propose_loop(_GRAPH_200, _PROPOSER, max_turns=3)

    res = benchmark(_run)
    assert res.succeeded
    assert res.turns_used == 3
    assert res.edit_trace is not None
    assert res.edit_trace.total_turns == 3


def test_perf_mcp_session_recorder_multi_turn(benchmark: Any) -> None:
    """Benchmark MCP session recording and SP-Poset trace export across multi-view edits."""
    specs = [
        parse_curation_spec_yaml(
            dump_curation_spec_yaml(
                CurationSpecV1(
                    views=(
                        DiagramViewSpec(
                            id=f"view_{idx}",
                            title=f"View {idx}",
                            ir_mode=IRMode.STRUCTURAL_GRAPH,
                            target_renderer=TargetRenderer.MERMAID,
                            rules=(
                                PruneLeavesRule(
                                    id=f"prune_{idx}",
                                    node_id_globs=(f"svc.c{idx:02d}.sink_*",),
                                    direction="sink",
                                ),
                            ),
                            invariants=ViewInvariants(
                                protected_nodes=("svc.c00.root_000",),
                                node_budget=BudgetRange(min_count=1, max_count=250),
                                edge_budget_max=500,
                            ),
                        ),
                    )
                )
            )
        )
        for idx in range(4)
    ]

    def _run() -> AgentEditTraceIR:
        recorder = McpSessionTraceRecorder()
        create_mcp_server(include_edit_trace_tool=True, recorder=recorder)
        for spec in specs:
            recorder.record_digest(_GRAPH_200, session_id="bench")
            recorder.record_evaluation(
                _GRAPH_200,
                spec,
                LintReport(passed=True),
                session_id="bench",
            )
        return parse_edit_trace_json(recorder.dump_trace_json("bench"))

    trace = benchmark(_run)
    assert trace.total_turns == 4
    assert trace.root_group is not None


def test_perf_curate_cli_multistep_edit_trace_recording(benchmark: Any) -> None:
    """Benchmark multi-step curate_cli mutations emitting an SP-Poset AgentEditTraceIR file."""

    def _run() -> AgentEditTraceIR:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            spec_path = tmp_dir / "diagram-views.yaml"
            trace_path = tmp_dir / "curate-trace.json"
            for view_id in ("v_alpha", "v_beta"):
                upsert_view(
                    spec_path,
                    DiagramViewSpec(
                        id=view_id,
                        title=view_id,
                        ir_mode=IRMode.STRUCTURAL_GRAPH,
                        target_renderer=TargetRenderer.MERMAID,
                    ),
                    edit_trace_out=trace_path,
                )
                upsert_view_rule(
                    spec_path,
                    view_id,
                    PruneLeavesRule(id=f"p_{view_id}", node_id_globs=(f"{view_id}.leaf.*",)),
                    edit_trace_out=trace_path,
                )
                upsert_view_rule(
                    spec_path,
                    view_id,
                    BypassVerticesRule(id=f"b_{view_id}", node_id_globs=(f"{view_id}.mid.*",)),
                    edit_trace_out=trace_path,
                )
                set_view_budget(spec_path, view_id, 2, 20, 40, edit_trace_out=trace_path)
                delete_view_rule(spec_path, view_id, f"p_{view_id}", edit_trace_out=trace_path)
            return parse_edit_trace_json(trace_path.read_text(encoding="utf-8"))

    trace = benchmark(_run)
    assert len(trace.steps) == 10
    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.PARALLEL


def test_perf_apply_check_zero_overhead_baseline(benchmark: Any) -> None:
    """Verify `archigram apply --check` remains fast with zero edit-trace overhead."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ir_path = tmp_dir / "graph.ir.json"
        spec_path = tmp_dir / "diagram-views.yaml"
        out_dir = tmp_dir / "out"
        ir_path.write_text(_GRAPH_200.model_dump_json(), encoding="utf-8")
        spec = CurationSpecV1(
            views=(
                DiagramViewSpec(
                    id="overview",
                    title="Overview",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.MERMAID,
                    invariants=ViewInvariants(
                        protected_nodes=("svc.c00.root_000",),
                        node_budget=BudgetRange(min_count=1, max_count=250),
                        edge_budget_max=500,
                    ),
                ),
            )
        )
        spec_path.write_text(dump_curation_spec_yaml(spec), encoding="utf-8")
        execute_apply(ApplyOptions(input_path=ir_path, spec_path=spec_path, out_dir=out_dir))

        opts = ApplyOptions(
            input_path=ir_path,
            spec_path=spec_path,
            out_dir=out_dir,
            check_only=True,
        )
        outcome: ApplySyncOutcome = benchmark(execute_apply, opts)
        assert outcome.is_clean
