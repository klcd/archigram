"""Performance benchmarks for the FR-7 zero-LLM `archigram diff` CI wedge."""

from __future__ import annotations

from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.diff_wedge import (
    DeltaContextSvgArtifact,
    DiffGovernanceMode,
    GitFileStat,
    MaterialityDecision,
    TraceRegressionDelta,
    find_subjective_verdict_terms,
)
from archigram.domain.ir import (
    EdgeRelation,
    InteractionTraceIR,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
    TraceEvent,
    TraceParticipant,
)
from archigram.entrypoints.cli.diff_wedge import (
    MaterialityInputs,
    compute_trace_regression_delta,
    evaluate_diff_materiality,
    render_diff_context_svg,
)

_MS = 1_000_000
_LAYERS = ("domain", "ports", "features", "entrypoints")
_NODES = 240


def _stamp() -> ProvenanceStamp:
    return ProvenanceStamp(
        grade=ProvenanceGrade.OBSERVED,
        extractor="perf_diff_ci_wedge",
        input_sha256="f" * 64,
        file_path="perf.json",
    )


def _layered_graph(*, head: bool) -> StructuralGraphIR:
    stamp = _stamp()
    ids = [f"app.{_LAYERS[i % 4]}.mod{i:03d}" for i in range(_NODES)]
    nodes = {
        sid: IRNode(symbol_id=sid, label=sid, kind=NodeKind.MODULE, provenance=stamp) for sid in ids
    }
    edges = [
        IREdge(
            edge_id=f"e{i}",
            source=ids[i],
            target=ids[i + 1],
            relation=EdgeRelation.CALLS,
            provenance=stamp,
        )
        for i in range(_NODES - 1)
        if not (head and i % 17 == 0)
    ]
    if head:
        edges.extend(
            IREdge(
                edge_id=f"x{i}",
                source=ids[i],
                target=ids[(i * 7 + 3) % _NODES],
                relation=EdgeRelation.IMPORTS,
                provenance=stamp,
            )
            for i in range(0, _NODES, 9)
            if ids[i] != ids[(i * 7 + 3) % _NODES]
        )
    return StructuralGraphIR(nodes=nodes, edges=tuple(edges))


def _trace(par_width: int, seq_count: int, trace_id: str) -> InteractionTraceIR:
    stamp = _stamp()
    names = ["gw", *(f"svc{i}" for i in range(max(par_width, seq_count)))]
    participants = {
        n: TraceParticipant(participant_id=n, symbol_id=n, label=n, provenance=stamp) for n in names
    }
    events: dict[str, TraceEvent] = {}

    def add(event_id: str, callee: str, start_ms: int, end_ms: int, parent: str | None) -> None:
        events[event_id] = TraceEvent(
            event_id=event_id,
            caller_id="gw",
            callee_id=callee,
            signature=f"op_{event_id}",
            parent_event_id=parent,
            clock_domain_id="clock",
            start_ns=start_ms * _MS,
            end_ns=end_ms * _MS,
            provenance=stamp,
        )

    add("root", "gw", 0, 10_000, None)
    for i in range(par_width):
        add(f"p{i}", f"svc{i}", 10 + i, 60 + i, "root")
    for j in range(seq_count):
        add(f"q{j}", f"svc{j}", 200 + j * 20, 210 + j * 20, "root")
    return InteractionTraceIR(trace_id=trace_id, participants=participants, events=events)


def test_perf_materiality_preflight_100_file_diff(benchmark: Any) -> None:
    """Benchmark the zero-LLM materiality preflight over a 100-file synthetic diff."""
    files = tuple(
        GitFileStat(
            path=(
                f"docs/page{i}.md"
                if i % 3 == 0
                else f"tests/unit{i}.py"
                if i % 3 == 1
                else f"src/lib/mod{i}.py"
            ),
            additions=i % 11,
            deletions=i % 7,
        )
        for i in range(100)
    )
    base, head = _layered_graph(head=False), _layered_graph(head=True)
    inputs = MaterialityInputs(
        changed_files=files,
        base_ir=base,
        head_ir=head,
        governance_mode=DiffGovernanceMode.PROACTIVE,
    )
    decision: MaterialityDecision = benchmark(evaluate_diff_materiality, inputs)
    assert decision.material is True
    assert decision.changed_files_count == 100
    assert decision.cross_layer_edges_changed > 0
    assert find_subjective_verdict_terms(decision.model_dump_json()) == ()


def test_perf_one_hop_dual_theme_svg_emission(benchmark: Any) -> None:
    """Benchmark 1-hop Camo-safe dual-theme delta SVG emission over a 240-node graph."""
    base, head = _layered_graph(head=False), _layered_graph(head=True)

    def render_views() -> tuple[DeltaContextSvgArtifact | None, ...]:
        return tuple(render_diff_context_svg(f"view_{i}", base, head, ("gw",)) for i in range(4))

    artifacts = benchmark(render_views)
    for art in artifacts:
        assert art is not None
        assert "@media (prefers-color-scheme: dark)" in art.svg_content
        assert "<script" not in art.svg_content
        assert art.camo_safe


def test_perf_trace_delta_sp_poset_concurrency_shift(benchmark: Any) -> None:
    """Benchmark base-vs-head OTLP/IR trace compaction + SP-Poset concurrency shift."""
    base, head = _trace(0, 40, "perf-base"), _trace(24, 40, "perf-head")

    delta: TraceRegressionDelta | None = benchmark(compute_trace_regression_delta, base, head)
    assert delta is not None
    assert delta.concurrency_delta.par_group_delta == 1
    assert delta.concurrency_delta.parallel_event_delta == 24
    assert delta.concurrency_delta.direction_summary.startswith("parallelization")
    assert delta.trace_ids_cited == ("perf-base", "perf-head")
