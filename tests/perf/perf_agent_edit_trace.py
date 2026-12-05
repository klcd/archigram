"""Performance benchmarks for AgentEditTraceIR dependency analysis and SP-Poset grouping."""

from __future__ import annotations

from typing import Any

from archigram.domain.concurrency import PosetModuleKind
from archigram.domain.diagnostics import DiagnosticSeverity, GateId, LintDiagnostic, LintReport
from archigram.domain.edit_trace import (
    AgentEditStep,
    AgentEditTraceIR,
    EditFootprint,
    EditGateReceipt,
    EditOperation,
    build_agent_edit_trace,
    dump_edit_trace_json,
    parse_edit_trace_json,
)


def _build_observed_symbols() -> tuple[str, ...]:
    namespaces = ("auth", "billing", "ingest", "reduce", "lint", "emit", "cli", "mcp")
    return tuple(f"{ns}.mod_{idx:02d}" for ns in namespaces for idx in range(25))


def _build_120_multiview_steps() -> list[AgentEditStep]:
    """Build 120 realistic steps across 6 views with 3 repair turns and cascading rules."""
    views = ("l0_mermaid", "l0_d2", "l1_ingestors", "l1_reducers", "l2_domain", "l2_mcp")
    steps: list[AgentEditStep] = []
    for idx in range(120):
        view_idx = idx % len(views)
        turn = (idx // 40) + 1
        view_id = views[view_idx]
        ns = ("auth", "billing", "ingest", "reduce", "lint", "emit")[view_idx]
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
                footprint=EditFootprint(
                    read_patterns=(f"{ns}.mod_0*",),
                    write_patterns=(f"{ns}.mod_{idx % 25:02d}",),
                    target_node_id=f"{ns}_super"
                    if op is EditOperation.COLLAPSE_PARTITION
                    else None,
                ),
                gate_report=receipt,
            )
        )
    return steps


def _build_100_single_view_conservative_steps() -> list[AgentEditStep]:
    """Build 100 steps on a single view across 10 disjoint subgraphs (10 serial chains)."""
    steps: list[AgentEditStep] = []
    for idx in range(100):
        bucket = idx % 10
        stage = idx // 10
        steps.append(
            AgentEditStep(
                step_id=f"sv_{idx:03d}",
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


def test_perf_build_edit_trace_120_multiview_steps_with_symbols(benchmark: Any) -> None:
    steps = _build_120_multiview_steps()
    observed = _build_observed_symbols()

    trace: AgentEditTraceIR = benchmark(
        build_agent_edit_trace,
        "perf_multiview_120",
        steps,
        observed_symbols=observed,
    )
    assert len(trace.steps) == 120
    assert trace.cotree is not None
    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.PARALLEL


def test_perf_build_edit_trace_100_single_view_conservative_globs(benchmark: Any) -> None:
    steps = _build_100_single_view_conservative_steps()

    trace: AgentEditTraceIR = benchmark(
        build_agent_edit_trace,
        "perf_single_view_100",
        steps,
    )
    assert len(trace.steps) == 100
    assert trace.cotree is not None
    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.PARALLEL
    assert len(trace.root_group.children) == 10


def test_perf_edit_trace_json_roundtrip_120_steps(benchmark: Any) -> None:
    trace = build_agent_edit_trace(
        "perf_roundtrip_120",
        _build_120_multiview_steps(),
        observed_symbols=_build_observed_symbols(),
    )

    def _roundtrip() -> AgentEditTraceIR:
        return parse_edit_trace_json(dump_edit_trace_json(trace))

    restored: AgentEditTraceIR = benchmark(_roundtrip)
    assert restored == trace
