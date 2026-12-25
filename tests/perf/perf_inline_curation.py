"""Performance benchmarks: inline curation flag compilation and corpus-scope exclude filtering."""

from __future__ import annotations

from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.corpus_scope import filter_structural_ir_by_corpus_scope
from archigram.domain.inline_curation import (
    InlineCurationFlags,
    compile_inline_rules,
    merge_inline_rules,
)
from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind, StructuralGraphIR
from archigram.domain.spec import CurationSpecV1
from tests.conftest import perf_budget

_EXCLUDES = ("tests/**", "node_modules", "**/vendor", "*_pb2.py", "build/generated/**")


def _prov(file_path: str | None) -> ProvenanceStamp:
    return ProvenanceStamp(
        grade=ProvenanceGrade.OBSERVED,
        extractor="perf-inline-curation",
        input_sha256="d" * 64,
        file_path=file_path,
    )


def _corpus_ir(node_count: int) -> StructuralGraphIR:
    dirs = ("src/pkg", "tests/unit", "src/vendor/lib", "web/node_modules/x", "src/api")
    nodes = {
        f"n{i}": IRNode(
            symbol_id=f"n{i}",
            label=f"n{i}",
            kind=NodeKind.MODULE,
            provenance=_prov(f"{dirs[i % len(dirs)]}/m{i}.py"),
        )
        for i in range(node_count)
    }
    edges = tuple(
        IREdge(
            edge_id=f"e{i}",
            source=f"n{i}",
            target=f"n{(i * 7 + 1) % node_count}",
            relation=EdgeRelation.IMPORTS,
            provenance=_prov(None),
        )
        for i in range(node_count)
        if (i * 7 + 1) % node_count != i
    )
    return StructuralGraphIR(nodes=nodes, edges=edges)


def _flags(count: int) -> InlineCurationFlags:
    return InlineCurationFlags(
        prune=tuple(f"pkg.leaf{i}.*" for i in range(count)),
        bypass=tuple(f"pkg.mid{i}" for i in range(count)),
        groups=tuple(f"grp{i % 10}=pkg.g{i}.*" for i in range(count)),
    )


def test_perf_compile_and_merge_inline_flags(benchmark: Any) -> None:
    """Compiling + merging 300 inline flags stays well under interactive CLI latency."""
    flags = _flags(100)
    spec = CurationSpecV1()

    def run() -> CurationSpecV1:
        return merge_inline_rules(spec, compile_inline_rules(flags))

    merged = benchmark(run)
    assert len(merged.global_abstractions) == 12
    assert benchmark.stats.stats.mean < perf_budget(0.05)


def test_perf_corpus_scope_filter(benchmark: Any) -> None:
    """Filtering a 3k-node IR by 5 corpus-scope excludes completes fast."""
    ir = _corpus_ir(3_000)

    scoped = benchmark(filter_structural_ir_by_corpus_scope, ir, _EXCLUDES)
    assert 0 < len(scoped.nodes) < len(ir.nodes)
    assert benchmark.stats.stats.mean < perf_budget(0.5)
