"""Performance benchmarks: `--from` alias resolution, adapter discovery and recipe ingestion."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from archigram.domain.ir import StructuralGraphIR
from archigram.entrypoints.cli.adapters import (
    format_adapter_table,
    known_tool_names,
    resolve_from_tool,
    resolve_input_selection,
)
from archigram.entrypoints.cli.pipeline import InputFormat, load_canonical_ir
from archigram.features.ingest_dot import DotProfile
from tests.conftest import perf_budget

_RECIPES_DIR = Path(__file__).resolve().parents[2] / "examples" / "recipes"
_RECIPES: list[dict[str, Any]] = yaml.safe_load(
    (_RECIPES_DIR / "recipes.yaml").read_text(encoding="utf-8")
)["recipes"]
_SPELLINGS = [f" {name.upper().replace('-', '_')} " for name in known_tool_names()] * 50


def _resolve_all() -> int:
    resolved = 0
    for name in _SPELLINGS:
        resolve_from_tool(name)
        resolve_input_selection(name, InputFormat.AUTO, DotProfile.AUTO)
        resolved += 1
    return resolved


def test_perf_from_alias_resolution(benchmark: Any) -> None:
    """~2k `--from` resolutions must stay far below CLI start-up noise (< 50 ms)."""
    resolved = benchmark(_resolve_all)
    assert resolved == len(_SPELLINGS)
    assert benchmark.stats["mean"] < perf_budget(0.05)


def test_perf_adapter_table_rendering(benchmark: Any) -> None:
    """`archigram adapters` table rendering is a few-millisecond operation."""
    table = benchmark(format_adapter_table)
    assert "cargo-modules" in table
    assert benchmark.stats["mean"] < perf_budget(0.01)


def _ingest_recipes() -> int:
    total = 0
    for recipe in _RECIPES:
        fmt, profile = resolve_input_selection(recipe["from"], InputFormat.AUTO, DotProfile.AUTO)
        ir = load_canonical_ir(_RECIPES_DIR / recipe["id"] / recipe["input"], fmt, profile)
        assert isinstance(ir, StructuralGraphIR)
        total += len(ir.nodes)
    return total


def test_perf_recipe_ingestion_via_from_alias(benchmark: Any) -> None:
    """All checked-in recipe inputs ingest through `--from` well under a second."""
    total = benchmark(_ingest_recipes)
    assert total > 0
    assert benchmark.stats["mean"] < perf_budget(1.0)
