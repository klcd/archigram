"""Performance benchmarks for guardrail path matching and SVG companion SHA-256 verification."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Any

from archigram.entrypoints.cli.guardrails import (
    DotGuardrailPolicy,
    evaluate_changed_paths,
    verify_svg_companion_hashes,
)


def _build_mixed_repo_paths(count: int) -> tuple[str, ...]:
    paths: list[str] = []
    for idx in range(count):
        bucket = idx % 5
        if bucket == 0:
            paths.append(f"src/archigram/features/slice_{idx}/module_{idx}.py")
        elif bucket == 1:
            paths.append(f"inputs/topology_{idx}/graph_{idx}.dot")
        elif bucket == 2:
            paths.append(f"docs/architecture/diagrams/view_{idx}.d2.svg")
        elif bucket == 3:
            paths.append(f"docs/architecture/sub_{idx}/custom-views.yaml")
        else:
            paths.append(f"tests/fixtures/dot/fixture_{idx}.dot")
    return tuple(paths)


def _build_synthetic_svg_bundle(root: Path, count: int) -> Path:
    for idx in range(count):
        src = root / f"view_{idx}.d2"
        svg = root / f"view_{idx}.d2.svg"
        body = f"a_{idx} -> b_{idx}: step {idx}\n"
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        src.write_text(body, encoding="utf-8")
        svg.write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg">'
            f"<!-- archigram-source-sha256: {sha} --><rect /></svg>",
            encoding="utf-8",
        )
    return root


def test_perf_evaluate_changed_paths_batch(benchmark: Any) -> None:
    """Benchmark guardrail path normalization and glob classification across 500 mixed paths."""
    paths = _build_mixed_repo_paths(500)
    policy = DotGuardrailPolicy(allow_globs=("tests/fixtures/**",))

    def _run() -> int:
        report = evaluate_changed_paths(paths, policy)
        return len(report.violations)

    violation_count = benchmark(_run)
    assert violation_count == 300


def test_perf_verify_svg_companion_hashes(benchmark: Any) -> None:
    """Benchmark companion SVG `archigram-source-sha256` verification across 25 diagram pairs."""
    with tempfile.TemporaryDirectory() as tmp_str:
        bundle_dir = _build_synthetic_svg_bundle(Path(tmp_str), 25)

        def _run() -> bool:
            report = verify_svg_companion_hashes(bundle_dir)
            return report.passed

        assert benchmark(_run)
