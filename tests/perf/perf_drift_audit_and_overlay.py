"""Performance benchmarks for Static-vs.-Runtime Drift Audit & HTML Audit Overlay."""

from __future__ import annotations

from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.drift import DriftAuditReport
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
from archigram.features.emit_html import HTML_BYTE_BUDGET, ThemeMode, render_interactive_html
from archigram.features.lint_drift import audit_static_vs_runtime_drift

_PROV = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="perf_drift",
    input_sha256="cafe1234",
)


def _build_perf_static_and_trace() -> tuple[StructuralGraphIR, InteractionTraceIR]:
    node_count = 40
    nodes: dict[str, IRNode] = {}
    participants: dict[str, TraceParticipant] = {}
    for idx in range(node_count):
        nid = f"src/mod_{idx:02d}.ts"
        nodes[nid] = IRNode(
            symbol_id=nid,
            label=f"mod_{idx:02d}.ts",
            kind=NodeKind.MODULE,
            provenance=_PROV,
        )
        pid = f"svc_{idx:02d}"
        participants[pid] = TraceParticipant(
            participant_id=pid,
            symbol_id=nid,
            label=pid,
            kind=NodeKind.SERVICE,
            provenance=_PROV,
        )
    participants["ext.shadow_gw"] = TraceParticipant(
        participant_id="ext.shadow_gw",
        symbol_id="ext.shadow_gw",
        label="shadow_gw",
        kind=NodeKind.EXTERNAL,
        provenance=_PROV,
    )

    edges: list[IREdge] = [
        IREdge(
            edge_id=f"e_{idx}",
            source=f"src/mod_{idx:02d}.ts",
            target=f"src/mod_{idx + 1:02d}.ts",
            relation=EdgeRelation.IMPORTS,
            provenance=_PROV,
        )
        for idx in range(node_count - 1)
    ]
    edges.append(
        IREdge(
            edge_id="e_dead_jump",
            source="src/mod_00.ts",
            target="src/mod_20.ts",
            relation=EdgeRelation.CALLS,
            provenance=_PROV,
        )
    )

    events: dict[str, TraceEvent] = {
        "ev_root": TraceEvent(
            event_id="ev_root",
            caller_id="svc_00",
            callee_id="svc_00",
            signature="root()",
            clock_domain_id="clk_0",
            start_ns=0,
            end_ns=100_000_000,
            sync_kind=SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_PROV,
        )
    }
    for idx in range(node_count - 1):
        eid = f"ev_hop_{idx:02d}"
        events[eid] = TraceEvent(
            event_id=eid,
            caller_id=f"svc_{idx:02d}",
            callee_id=f"svc_{idx + 1:02d}",
            signature=f"hop_{idx}",
            parent_event_id="ev_root",
            clock_domain_id="clk_0",
            start_ns=1_000 + idx * 10_000,
            end_ns=5_000 + idx * 10_000,
            sync_kind=SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_PROV,
        )
    for idx in range(5):
        events[f"ev_shadow_{idx}"] = TraceEvent(
            event_id=f"ev_shadow_{idx}",
            caller_id=f"svc_{idx:02d}",
            callee_id="ext.shadow_gw",
            signature="POST /shadow",
            parent_event_id="ev_root",
            clock_domain_id="clk_0",
            start_ns=500_000 + idx * 1_000,
            end_ns=500_800 + idx * 1_000,
            sync_kind=SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_PROV,
        )
    events["ev_fp_parent"] = TraceEvent(
        event_id="ev_fp_parent",
        caller_id="svc_01",
        callee_id="svc_02",
        signature="fanout()",
        parent_event_id="ev_root",
        clock_domain_id="clk_0",
        start_ns=600_000,
        end_ns=900_000,
        sync_kind=SyncKind.FORK_JOIN_BRANCH,
        status=EventStatus.OK,
        provenance=_PROV,
    )
    for idx in range(6):
        s_ns = 610_000 + idx * 20_000
        events[f"ev_fp_{idx}"] = TraceEvent(
            event_id=f"ev_fp_{idx}",
            caller_id="svc_02",
            callee_id="svc_03",
            signature=f"branch_{idx}",
            parent_event_id="ev_fp_parent",
            clock_domain_id="clk_0",
            start_ns=s_ns,
            end_ns=s_ns + 15_000,
            sync_kind=SyncKind.FORK_JOIN_BRANCH,
            status=EventStatus.OK,
            attributes={
                "archigram.concurrency_mode": "fork_join",
                "archigram.lock_id": "pool_lock",
            },
            provenance=_PROV,
        )

    static_ir = StructuralGraphIR(graph_id="perf_drift_graph", nodes=nodes, edges=tuple(edges))
    trace_ir = InteractionTraceIR(
        trace_id="perf_drift_trace",
        participants=participants,
        events=events,
        metadata={"meta.evidence": "observed", "meta.git_sha": "deadbeef1234"},
    )
    return static_ir, trace_ir


def test_perf_audit_static_vs_runtime_drift_corpus(benchmark: Any) -> None:
    static_ir, trace_ir = _build_perf_static_and_trace()
    report: DriftAuditReport = benchmark(audit_static_vs_runtime_drift, static_ir, trace_ir)
    assert report.has_anomalies
    assert report.shadow_edge_count == 5
    assert report.dead_coupling_count >= 1
    assert report.false_parallel_count == 1


def test_perf_render_html_with_audit_overlay(benchmark: Any) -> None:
    static_ir, trace_ir = _build_perf_static_and_trace()
    report = audit_static_vs_runtime_drift(static_ir, trace_ir)
    html_out: str = benchmark(
        render_interactive_html,
        static_ir,
        theme=ThemeMode.DARK,
        drift_audit=report,
    )
    assert len(html_out.encode("utf-8")) < HTML_BYTE_BUDGET
    assert "ag-audit-ring" in html_out
    assert "ag-audit-drawer" in html_out


def test_perf_render_html_clean_self_hiding_audit(benchmark: Any) -> None:
    static_ir, _ = _build_perf_static_and_trace()
    clean_report = DriftAuditReport()
    html_out: str = benchmark(
        render_interactive_html,
        static_ir,
        theme=ThemeMode.LIGHT,
        drift_audit=clean_report,
    )
    assert len(html_out.encode("utf-8")) < HTML_BYTE_BUDGET
    assert "ag-audit-ring" not in html_out
    assert "ag-audit-drawer" not in html_out
