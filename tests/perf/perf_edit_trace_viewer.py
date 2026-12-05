"""Performance benchmarks for the standalone offline SP-Poset Edit-Trace Viewer."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from archigram.domain.diagnostics import DiagnosticSeverity, GateId, LintDiagnostic, LintReport
from archigram.domain.edit_trace import (
    AgentEditStep,
    AgentEditTraceIR,
    EditFootprint,
    EditGateReceipt,
    EditOperation,
    build_agent_edit_trace,
)
from archigram.entrypoints.cli.edit_trace_viewer import (
    render_edit_trace_html,
    write_edit_trace_html,
)

_MAX_VIEWER_BYTES = 300 * 1024


def _build_observed_symbols() -> tuple[str, ...]:
    namespaces = ("auth", "billing", "ingest", "reduce", "lint", "emit", "cli", "mcp")
    return tuple(f"{ns}.mod_{idx:02d}" for ns in namespaces for idx in range(25))


def _build_multiview_steps(count: int) -> list[AgentEditStep]:
    views = ("l0_mermaid", "l0_d2", "l1_ingestors", "l1_reducers", "l2_domain", "l2_mcp")
    namespaces = ("auth", "billing", "ingest", "reduce", "lint", "emit")
    steps: list[AgentEditStep] = []
    for idx in range(count):
        view_idx = idx % len(views)
        turn = (idx // 40) + 1
        view_id = views[view_idx]
        ns = namespaces[view_idx]
        op = (
            EditOperation.PRUNE_LEAVES,
            EditOperation.BYPASS_VERTICES,
            EditOperation.COLLAPSE_PARTITION,
        )[(idx // 6) % 3]
        failed = turn == 1 and view_idx == 0 and idx < 6
        receipt = (
            EditGateReceipt.from_lint_report(
                LintReport.from_diagnostics(
                    (
                        LintDiagnostic(
                            gate=GateId.GATE_1_GROUNDING,
                            severity=DiagnosticSeverity.ERROR,
                            code="UNGROUNDED_SYMBOL",
                            message="Missing symbol",
                            view_id=view_id,
                            offending_symbols=(f"{ns}.mod_00",),
                            repair_hint="Use observed symbol.",
                        ),
                    )
                ),
                accepted=False,
            )
            if failed
            else EditGateReceipt()
        )
        steps.append(
            AgentEditStep(
                step_id=f"step_{idx:03d}",
                turn=turn,
                view_id=view_id,
                operation=op,
                rule_id=f"rule_{view_id}_{idx // 6}",
                rule_before={"op": op.value, "idx": idx - 1} if idx >= 6 else None,
                rule_after={"op": op.value, "idx": idx},
                footprint=EditFootprint(
                    read_patterns=(f"{ns}.mod_0*",),
                    write_patterns=(f"{ns}.mod_{idx % 25:02d}",),
                    target_node_id=f"{ns}_super"
                    if op is EditOperation.COLLAPSE_PARTITION
                    else None,
                ),
                gate_report=receipt,
                summary=f"Perf step {idx} on {view_id}",
            )
        )
    return steps


def _build_parallel_lane_steps(lanes: int, stages: int) -> list[AgentEditStep]:
    steps: list[AgentEditStep] = []
    for stage in range(stages):
        for bucket in range(lanes):
            steps.append(
                AgentEditStep(
                    step_id=f"p_{bucket}_{stage}",
                    turn=stage + 1,
                    view_id="overview",
                    operation=EditOperation.PRUNE_LEAVES,
                    rule_id=f"rule_b{bucket}_s{stage}",
                    footprint=EditFootprint(
                        read_patterns=(f"svc_{bucket}.sub_*",),
                        write_patterns=(f"svc_{bucket}.sub_{stage}",),
                    ),
                )
            )
    return steps


def test_perf_render_edit_trace_html_36_typical_multiview_steps(benchmark: Any) -> None:
    trace: AgentEditTraceIR = build_agent_edit_trace(
        "perf_viewer_36",
        _build_multiview_steps(36),
        observed_symbols=_build_observed_symbols(),
    )
    rendered: str = benchmark(render_edit_trace_html, trace)
    assert len(rendered.encode("utf-8")) < _MAX_VIEWER_BYTES
    assert "|| PARALLEL" in rendered


def test_perf_render_edit_trace_html_40_parallel_lanes(benchmark: Any) -> None:
    trace: AgentEditTraceIR = build_agent_edit_trace(
        "perf_viewer_parallel_40",
        _build_parallel_lane_steps(lanes=8, stages=5),
    )
    rendered: str = benchmark(render_edit_trace_html, trace)
    assert len(rendered.encode("utf-8")) < _MAX_VIEWER_BYTES
    assert "* SEQUENTIAL" in rendered


def test_perf_render_edit_trace_html_120_stress_steps(benchmark: Any) -> None:
    trace: AgentEditTraceIR = build_agent_edit_trace(
        "perf_viewer_stress_120",
        _build_multiview_steps(120),
        observed_symbols=_build_observed_symbols(),
    )
    rendered: str = benchmark(render_edit_trace_html, trace)
    assert '<svg id="poset-svg"' in rendered
    assert "|| PARALLEL" in rendered


def test_perf_write_edit_trace_html_60_steps(benchmark: Any) -> None:
    trace: AgentEditTraceIR = build_agent_edit_trace(
        "perf_viewer_write_60",
        _build_multiview_steps(60),
        observed_symbols=_build_observed_symbols(),
    )
    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp) / "trace.html"
        written: Path = benchmark(write_edit_trace_html, trace, out_path)
        assert written.is_file()
        assert written.stat().st_size < _MAX_VIEWER_BYTES
