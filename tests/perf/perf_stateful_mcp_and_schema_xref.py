"""Performance benchmark suite for stateful MCP `archigram_project` and `schema-xref`."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import (
    ClassMember,
    EdgeRelation,
    EventStatus,
    InteractionTraceIR,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
    SyncKind,
    TraceEvent,
    TraceParticipant,
)
from archigram.entrypoints.cli.pipeline import load_canonical_ir
from archigram.entrypoints.cli.schema_xref import SchemaXrefReport, run_schema_xref_check
from archigram.entrypoints.mcp import (
    ProjectedGraphResponse,
    StatefulMcpSessionStore,
    archigram_project,
)
from tests.conftest import perf_budget

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BENCH_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="perf_stateful_mcp",
    input_sha256="d" * 64,
)


def _build_250_node_graph() -> StructuralGraphIR:
    nodes: dict[str, IRNode] = {}
    syms: list[str] = []
    for idx in range(250):
        cid = f"pkg.svc_{idx // 25:02d}"
        sym_id = f"{cid}.fn_{idx:03d}"
        syms.append(sym_id)
        nodes[sym_id] = IRNode(
            symbol_id=sym_id,
            label=f"Fn {idx:03d}",
            kind=NodeKind.SERVICE if idx % 25 == 0 else NodeKind.FUNCTION,
            members=(ClassMember(name=f"fn_{idx}", signature=f"fn_{idx}() -> None"),),
            provenance=_BENCH_STAMP,
        )
    edges = tuple(
        IREdge(
            edge_id=f"e_{idx}",
            source=syms[idx],
            target=syms[(idx + 1) % len(syms)],
            relation=EdgeRelation.CALLS,
            provenance=_BENCH_STAMP,
        )
        for idx in range(len(syms))
    )
    return StructuralGraphIR(graph_id="bench_stateful_250", nodes=nodes, edges=edges)


def _build_60_event_trace() -> InteractionTraceIR:
    participants = {
        f"p_{idx}": TraceParticipant(
            participant_id=f"p_{idx}",
            symbol_id=f"svc.p_{idx}",
            label=f"Participant {idx}",
            kind=NodeKind.SERVICE,
            provenance=_BENCH_STAMP,
        )
        for idx in range(15)
    }
    events: dict[str, TraceEvent] = {
        "ev_0": TraceEvent(
            event_id="ev_0",
            caller_id="p_0",
            callee_id="p_1",
            signature="root()",
            clock_domain_id="clk_0",
            start_ns=0,
            end_ns=10_000,
            sync_kind=SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_BENCH_STAMP,
        )
    }
    for idx in range(1, 60):
        caller = f"p_{(idx - 1) % 15}"
        callee = f"p_{idx % 15}"
        events[f"ev_{idx}"] = TraceEvent(
            event_id=f"ev_{idx}",
            caller_id=caller,
            callee_id=callee,
            signature=f"step_{idx}()",
            parent_event_id="ev_0",
            clock_domain_id="clk_0",
            start_ns=idx * 100,
            end_ns=idx * 100 + 500,
            sync_kind=SyncKind.FORK_JOIN_BRANCH if idx % 3 == 0 else SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_BENCH_STAMP,
        )
    return InteractionTraceIR(trace_id="bench_trace_60", participants=participants, events=events)


_GRAPH_250 = _build_250_node_graph()
_TRACE_60 = _build_60_event_trace()


def test_perf_archigram_project_incremental_structural_sub_200ms(benchmark: Any) -> None:
    """Incremental cached `archigram_project` on 250 nodes MUST run in well under 200ms."""
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        ir_path = ws_root / "graph.ir.json"
        ir_path.write_text(_GRAPH_250.model_dump_json(), encoding="utf-8")

        store = StatefulMcpSessionStore()
        cold = ProjectedGraphResponse.model_validate_json(
            archigram_project(
                "graph.ir.json",
                max_nodes=12,
                allowed_roots=(ws_root,),
                session_store=store,
                ir_loader=load_canonical_ir,
            )
        )
        assert cold.passed
        assert cold.provenance is not None
        assert not cold.provenance.cached

        def _run() -> ProjectedGraphResponse:
            raw = archigram_project(
                "graph.ir.json",
                scope="pkg.svc_03",
                depth=2,
                max_nodes=12,
                allowed_roots=(ws_root,),
                session_store=store,
                ir_loader=load_canonical_ir,
            )
            return ProjectedGraphResponse.model_validate_json(raw)

        result = benchmark(_run)
        assert result.passed
        assert result.provenance is not None
        assert result.provenance.cached
        assert len(result.nodes) <= 12
        assert benchmark.stats["mean"] < perf_budget(0.200)


def test_perf_archigram_project_incremental_trace_sp_poset_sub_200ms(benchmark: Any) -> None:
    """Incremental cached `archigram_project` on 60-event trace + SP-Poset runs sub-200ms."""
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        trace_path = ws_root / "trace.ir.json"
        trace_path.write_text(_TRACE_60.model_dump_json(), encoding="utf-8")

        store = StatefulMcpSessionStore()
        _ = archigram_project(
            "trace.ir.json",
            max_nodes=12,
            allowed_roots=(ws_root,),
            session_store=store,
            ir_loader=load_canonical_ir,
        )

        def _run() -> ProjectedGraphResponse:
            raw = archigram_project(
                "trace.ir.json",
                scope="p_0",
                depth=2,
                max_nodes=12,
                allowed_roots=(ws_root,),
                session_store=store,
                ir_loader=load_canonical_ir,
            )
            return ProjectedGraphResponse.model_validate_json(raw)

        result = benchmark(_run)
        assert result.passed
        assert result.provenance is not None
        assert result.provenance.cached
        assert result.sp_poset is not None
        assert result.sp_poset.total_events == 60
        assert benchmark.stats["mean"] < perf_budget(0.200)


def test_perf_schema_xref_repo_check(benchmark: Any) -> None:
    """Benchmark `run_schema_xref_check` across Pydantic v2 models, FastMCP, and companion docs."""

    def _run() -> SchemaXrefReport:
        return run_schema_xref_check(_REPO_ROOT)

    report = benchmark(_run)
    assert report.passed
    assert report.drift_count == 0
