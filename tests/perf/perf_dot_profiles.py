"""Performance benchmarks for tool-aware DOT profile normalization on large ecosystem graphs."""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING, Any

import pytest

from archigram.features.ingest_dot import (
    DotProfile,
    DotStructuralIngestor,
    apply_dot_profile,
    detect_dot_profile,
)
from tests.conftest import perf_budget

if TYPE_CHECKING:
    from archigram.domain.ir import StructuralGraphIR

_MODULES = 40
_ITEMS = 25  # 40 x 25 = 1000 leaf symbols per synthetic tool graph


def _cargo_modules_dot() -> str:
    lines = ["digraph {", '    "app" [label="crate|app"];']
    for m in range(_MODULES):
        lines.append(f'    "app::m{m}" [label="pub mod|m{m}"];')
        lines.append(f'    "app" -> "app::m{m}" [label="owns"] [constraint=true];')
        for i in range(_ITEMS):
            lines.append(f'    "app::m{m}::T{i}" [label="pub struct|m{m}::T{i}"];')
            lines.append(f'    "app::m{m}" -> "app::m{m}::T{i}" [label="owns"];')
            dst = f"app::m{(m + 1) % _MODULES}::T{(i * 7) % _ITEMS}"
            lines.append(f'    "app::m{m}::T{i}" -> "{dst}" [label="uses", style="dashed"];')
    return "\n".join([*lines, "}"])


def _jdeps_dot() -> str:
    lines = ['digraph "app.jar" {', "    // Path: app.jar"]
    for m in range(_MODULES):
        for i in range(_ITEMS):
            dst = f"org.lib{(m + i) % 10}.Api{i % 5} (lib{m % 4}.jar)"
            lines.append(f'   "com.app.p{m}.C{i}" -> "{dst}";')
            lines.append(f'   "com.app.p{m}.C{i}" -> "java.lang (java.base)";')
    return "\n".join([*lines, "}"])


def _godepgraph_dot() -> str:
    lines = ["digraph godep {", 'node [shape="box",style="rounded,filled"]']
    total = _MODULES * _ITEMS
    for n in range(total):
        pkg = f"github.com/org/repo/p{n // _ITEMS}/s{n % _ITEMS}"
        lines.append(
            f'"{pkg}" [label="{pkg}" color="paleturquoise" URL="https://godoc.org/{pkg}"];'
        )
        nxt = (n * 13 + 1) % total
        lines.append(f'"{pkg}" -> "github.com/org/repo/p{nxt // _ITEMS}/s{nxt % _ITEMS}";')
    return "\n".join([*lines, "}"])


def _terraform_dot() -> str:
    lines = ["digraph {", '\tcompound = "true"', '\tsubgraph "root" {']
    provider = r"provider[\"registry.terraform.io/hashicorp/aws\"]"
    lines.append(f'\t\t"[root] {provider}" [label = "{provider}", shape = "diamond"]')
    for m in range(_MODULES):
        for i in range(_ITEMS):
            addr = f"module.m{m}.aws_instance.r{i}"
            lines.append(f'\t\t"[root] {addr} (expand)" [label = "{addr}", shape = "box"]')
            lines.append(f'\t\t"[root] {addr} (expand)" -> "[root] {provider}"')
            lines.append(f'\t\t"[root] root" -> "[root] {addr} (expand)"')
    return "\n".join([*lines, "\t}", "}"])


def _bazel_dot() -> str:
    lines = ["digraph mygraph {", "  node [shape=box];"]
    for m in range(_MODULES):
        for i in range(0, _ITEMS, 2):
            src = f"//src/p{m}:t{i}"
            factored = f"//src/p{(m + 1) % _MODULES}:t{i}\\n//src/p{(m + 1) % _MODULES}:t{i + 1}"
            lines.append(f'  "{src}" -> "{factored}"')
            lines.append(f'  "{factored}" -> "@maven//:dep{i % 7}"')
    return "\n".join([*lines, "}"])


_BUILDERS = {
    DotProfile.CARGO_MODULES: _cargo_modules_dot,
    DotProfile.JDEPS: _jdeps_dot,
    DotProfile.GODEPGRAPH: _godepgraph_dot,
    DotProfile.TERRAFORM: _terraform_dot,
    DotProfile.BAZEL: _bazel_dot,
}


@cache
def _generic_ir(profile: DotProfile) -> tuple[str, StructuralGraphIR]:
    text = _BUILDERS[profile]()
    return text, DotStructuralIngestor(DotProfile.GENERIC).ingest(text)


@pytest.mark.parametrize("profile", sorted(_BUILDERS))
def test_profile_normalization_large_graph_benchmark(benchmark: Any, profile: DotProfile) -> None:
    text, generic = _generic_ir(profile)
    assert detect_dot_profile(text) is profile
    normalized = benchmark(apply_dot_profile, generic, profile)
    assert normalized.metadata["_dot_profile"] == profile.value
    assert len(normalized.nodes) >= _MODULES * _ITEMS // 2
    assert all(edge.source in normalized.nodes for edge in normalized.edges)
    assert benchmark.stats.stats.mean < perf_budget(2.0)


def test_profile_renormalization_fixpoint_benchmark(benchmark: Any) -> None:
    _, generic = _generic_ir(DotProfile.CARGO_MODULES)
    normalized = apply_dot_profile(generic, DotProfile.CARGO_MODULES)
    again = benchmark(apply_dot_profile, normalized, DotProfile.CARGO_MODULES)
    assert again.model_dump_json() == normalized.model_dump_json()
