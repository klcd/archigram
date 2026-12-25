"""Performance benchmark suite for dependency-cruiser JSON ingestion."""

from __future__ import annotations

import json
import time
from typing import Any

from archigram.domain.ir import NodeKind
from archigram.features.ingest_depcruise import DepcruiseStructuralIngestor
from tests.conftest import perf_budget

_MODULES = 3000
_DEPS_PER_MODULE = 6
_NPM_PACKAGES = 40
_BUDGET_SECONDS = 3.0


def _module_path(index: int) -> str:
    return f"packages/pkg_{index % 25}/src/feature_{index % 97}/module_{index}.ts"


def _dependency(index: int, slot: int) -> dict[str, Any]:
    selector = (index * 7 + slot * 13) % 10
    if selector == 0:
        pkg = f"@scope/lib_{(index + slot) % _NPM_PACKAGES}"
        return {
            "module": pkg,
            "resolved": f"node_modules/{pkg}/dist/index.js",
            "coreModule": False,
            "couldNotResolve": False,
            "dynamic": False,
            "circular": False,
            "dependencyTypes": ["npm"],
        }
    if selector == 1:
        return {
            "module": "node:fs",
            "resolved": "fs",
            "coreModule": True,
            "dependencyTypes": ["core"],
        }
    target = (index * 31 + slot * 17 + 1) % _MODULES
    kinds = (["import"], ["type-only"], ["dynamic-import"])
    types = ["local", "aliased-tsconfig", *kinds[slot % 3]]
    return {
        "module": f"@app/module_{target}",
        "resolved": _module_path(target),
        "coreModule": False,
        "couldNotResolve": False,
        "dynamic": slot % 3 == 2,
        "circular": target < index,
        "dependencyTypes": types,
    }


def _build_fixture() -> str:
    modules = [
        {
            "source": _module_path(i),
            "dependencies": [_dependency(i, s) for s in range(_DEPS_PER_MODULE)],
            "valid": True,
        }
        for i in range(_MODULES)
    ]
    return json.dumps({"modules": modules, "summary": {"totalCruised": _MODULES}})


_FIXTURE = _build_fixture()
_INGESTOR = DepcruiseStructuralIngestor()


def test_ingest_3000_module_depcruise_graph_benchmark(benchmark: Any) -> None:
    started = time.perf_counter()
    ir = benchmark(_INGESTOR.ingest, _FIXTURE)
    elapsed = time.perf_counter() - started
    local = sum(1 for n in ir.nodes.values() if n.kind is NodeKind.MODULE)
    assert local == _MODULES
    assert len(ir.edges) > _MODULES * 3
    assert elapsed / max(1, benchmark.stats.stats.rounds) < perf_budget(_BUDGET_SECONDS)
