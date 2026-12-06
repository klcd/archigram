"""Performance benchmarks for the standalone offline interactive HTML+SVG target."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import (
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
from archigram.entrypoints.cli.html_target import (
    HTML_BYTE_BUDGET,
    ThemeMode,
    compile_interactive_html,
    render_interactive_html,
    write_interactive_html,
)

_PROV = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="perf_html_target",
    input_sha256="cafe1234",
)


def _build_structural_graph(node_count: int, container_count: int = 4) -> StructuralGraphIR:
    nodes: dict[str, IRNode] = {}
    for c_idx in range(container_count):
        cid = f"pkg_{c_idx}"
        nodes[cid] = IRNode(
            symbol_id=cid,
            label=f"Package {c_idx}",
            kind=NodeKind.PACKAGE,
            provenance=_PROV,
        )
    for idx in range(node_count):
        nid = f"mod_{idx:03d}"
        parent = f"pkg_{idx % container_count}" if container_count > 0 else None
        nodes[nid] = IRNode(
            symbol_id=nid,
            label=f"Module {idx:03d}",
            kind=NodeKind.MODULE,
            parent_id=parent,
            attributes={"tier": "backend"},
            provenance=_PROV,
        )

    edges: list[IREdge] = []
    for idx in range(node_count - 1):
        edges.append(
            IREdge(
                edge_id=f"e_seq_{idx}",
                source=f"mod_{idx:03d}",
                target=f"mod_{idx + 1:03d}",
                relation=EdgeRelation.CALLS,
                provenance=_PROV,
            )
        )
        if idx + 3 < node_count and idx % 2 == 0:
            edges.append(
                IREdge(
                    edge_id=f"e_skip_{idx}",
                    source=f"mod_{idx:03d}",
                    target=f"mod_{idx + 3:03d}",
                    relation=EdgeRelation.IMPORTS,
                    sync_kind=SyncKind.ASYNC_FIRE_FORGET,
                    provenance=_PROV,
                )
            )
    return StructuralGraphIR(graph_id="perf_structural", nodes=nodes, edges=tuple(edges))


def _build_sp_poset_trace(stages: int, branches: int) -> InteractionTraceIR:
    participants = {
        f"p_{i}": TraceParticipant(
            participant_id=f"p_{i}",
            symbol_id=f"svc.p_{i}",
            label=f"Service {i}",
            kind=NodeKind.SERVICE,
            provenance=_PROV,
        )
        for i in range(max(4, branches))
    }
    events: dict[str, TraceEvent] = {}
    prev_gate: str | None = None
    for st_idx in range(stages):
        gate_id = f"gate_{st_idx}"
        gate_start = st_idx * 10_000_000
        events[gate_id] = TraceEvent(
            event_id=gate_id,
            caller_id="p_0",
            callee_id="p_1",
            signature=f"stage_{st_idx}()",
            parent_event_id=prev_gate,
            clock_domain_id="clk_main",
            start_ns=gate_start,
            end_ns=gate_start + 500_000,
            sync_kind=SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_PROV,
        )
        for br_idx in range(branches):
            bid = f"s{st_idx}_b{br_idx}"
            b_start = gate_start + 600_000
            events[bid] = TraceEvent(
                event_id=bid,
                caller_id="p_1",
                callee_id=f"p_{(br_idx + 2) % len(participants)}",
                signature=f"worker_{br_idx}()",
                parent_event_id=gate_id,
                clock_domain_id="clk_main",
                start_ns=b_start,
                end_ns=b_start + (br_idx + 1) * 400_000,
                sync_kind=SyncKind.FORK_JOIN_BRANCH,
                status=EventStatus.OK,
                provenance=_PROV,
            )
        prev_gate = gate_id
    return InteractionTraceIR(
        trace_id="perf_sp_trace",
        participants=participants,
        events=events,
    )


def test_perf_render_structural_html_40_nodes(benchmark: Any) -> None:
    graph = _build_structural_graph(40, container_count=4)
    html_out: str = benchmark(render_interactive_html, graph, theme=ThemeMode.DARK)
    assert len(html_out.encode("utf-8")) < HTML_BYTE_BUDGET
    assert 'id="ag-svg"' in html_out


def test_perf_render_trace_html_48_sp_poset_events(benchmark: Any) -> None:
    trace = _build_sp_poset_trace(stages=8, branches=5)
    html_out: str = benchmark(render_interactive_html, trace, theme=ThemeMode.LIGHT)
    assert len(html_out.encode("utf-8")) < HTML_BYTE_BUDGET
    assert "data-poset-group-id=" in html_out


def test_perf_reanchor_structural_html_60_nodes(benchmark: Any) -> None:
    base_graph = _build_structural_graph(50, container_count=5)
    base_anchors = compile_interactive_html(base_graph).anchors
    expanded_graph = _build_structural_graph(60, container_count=5)
    res = benchmark(
        compile_interactive_html,
        expanded_graph,
        anchors=base_anchors,
        theme=ThemeMode.AUTO,
    )
    assert len(res.html.encode("utf-8")) < HTML_BYTE_BUDGET
    for nid, saved in base_anchors.nodes.items():
        if nid in res.anchors.nodes:
            assert res.anchors.nodes[nid].x == saved.x
            assert res.anchors.nodes[nid].y == saved.y


def test_perf_write_interactive_html_with_anchors(benchmark: Any) -> None:
    graph = _build_structural_graph(32, container_count=4)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        out_html = tmp_dir / "diagram.html"
        anchors_path = tmp_dir / "anchors.json"
        written: Path = benchmark(
            write_interactive_html,
            graph,
            out_html,
            anchors_path=anchors_path,
        )
        assert written.is_file()
        assert anchors_path.is_file()
        assert written.stat().st_size < HTML_BYTE_BUDGET
