"""Performance benchmarks for view invariant lockfiles and anti-weakening checks."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    ReachabilityAssertion,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
)
from archigram.entrypoints.cli.curate_cli import set_view_budget
from archigram.entrypoints.cli.invariant_lock import (
    InvariantCheckReport,
    InvariantLockFile,
    build_invariant_lock,
    check_invariants_not_weakened,
    load_invariant_lock,
    write_invariant_lock,
)


def _build_large_spec(view_count: int = 20, assertions_per_view: int = 16) -> CurationSpecV1:
    views: list[DiagramViewSpec] = []
    for v_idx in range(view_count):
        protected = tuple(f"pkg.v{v_idx:02d}.core_{n:02d}" for n in range(assertions_per_view))
        reach = tuple(
            ReachabilityAssertion(
                from_node=f"pkg.v{v_idx:02d}.core_{n:02d}",
                to_node=f"pkg.v{v_idx:02d}.sink_{n:02d}",
                via_relations=("calls", "imports"),
            )
            for n in range(assertions_per_view)
        )
        views.append(
            DiagramViewSpec(
                id=f"view_{v_idx:02d}",
                title=f"Architecture View {v_idx}",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                invariants=ViewInvariants(
                    protected_nodes=protected,
                    preserve_reachability=reach,
                    require_reachability=reach[:4],
                    preserve_partial_order=True,
                    forbid_new_cycles=True,
                    node_budget=BudgetRange(min_count=3, max_count=25),
                    edge_budget_max=40,
                    overflow_strategy="fail",
                ),
            )
        )
    return CurationSpecV1(views=tuple(views))


_LARGE_SPEC = _build_large_spec()
_LARGE_LOCK = build_invariant_lock(_LARGE_SPEC)
_WEAKENED_SPEC = _LARGE_SPEC.model_copy(
    update={
        "views": (
            _LARGE_SPEC.views[0].model_copy(
                update={
                    "invariants": _LARGE_SPEC.views[0].invariants.model_copy(
                        update={
                            "protected_nodes": _LARGE_SPEC.views[0].invariants.protected_nodes[1:],
                            "forbid_new_cycles": False,
                            "edge_budget_max": 60,
                        }
                    )
                }
            ),
            *_LARGE_SPEC.views[1:],
        )
    }
)


def test_perf_build_invariant_lock_20_views(benchmark: Any) -> None:
    """Benchmark canonical SHA-256 lockfile generation over 20 dense views."""
    lock: InvariantLockFile = benchmark(build_invariant_lock, _LARGE_SPEC)
    assert len(lock.views) == 20
    assert lock.contract_sha256 == _LARGE_LOCK.contract_sha256


def test_perf_check_invariants_not_weakened_pass(benchmark: Any) -> None:
    """Benchmark anti-weakening verification across 20 views against a verified lock."""
    report: InvariantCheckReport = benchmark(
        check_invariants_not_weakened, _LARGE_LOCK, _LARGE_SPEC
    )
    assert report.passed
    assert report.checked_view_count == 20


def test_perf_check_invariants_not_weakened_reject(benchmark: Any) -> None:
    """Benchmark violation reporting when a candidate spec weakens locked invariants."""
    report: InvariantCheckReport = benchmark(
        check_invariants_not_weakened, _LARGE_LOCK, _WEAKENED_SPEC
    )
    assert not report.passed
    assert len(report.violations) == 3


def test_perf_lockfile_json_write_and_verified_load(benchmark: Any) -> None:
    """Benchmark JSON lockfile persistence and cryptographic integrity verification."""
    with tempfile.TemporaryDirectory() as tmp:
        lock_path = Path(tmp) / "invariants.lock.json"

        def _roundtrip() -> InvariantLockFile:
            write_invariant_lock(_LARGE_LOCK, lock_path, fmt="json")
            return load_invariant_lock(lock_path)

        loaded: InvariantLockFile = benchmark(_roundtrip)
        assert loaded == _LARGE_LOCK


def test_perf_curate_budget_with_invariant_lock_check(benchmark: Any) -> None:
    """Benchmark `set_view_budget` tightening check against an active spec and lockfile."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        spec_path = tmp_dir / "diagram-views.yaml"
        lock_path = tmp_dir / "invariants.lock.json"
        spec_path.write_text(dump_curation_spec_yaml(_LARGE_SPEC), encoding="utf-8")
        write_invariant_lock(_LARGE_LOCK, lock_path)

        def _tighten() -> None:
            set_view_budget(
                spec_path,
                "view_00",
                3,
                25,
                40,
                lock_path=lock_path,
            )

        benchmark(_tighten)
