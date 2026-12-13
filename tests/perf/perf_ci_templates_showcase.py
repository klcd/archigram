"""Performance benchmarks for the Phase-4 CI templates and the raw-vs-compacted showcase."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from archigram.domain.diff_wedge import find_subjective_verdict_terms
from archigram.domain.ir import InteractionTraceIR
from archigram.domain.spec import TraceCompactionConfig
from archigram.entrypoints.cli.pipeline import load_canonical_ir
from archigram.features.emit_html import HTML_BYTE_BUDGET, render_interactive_html
from archigram.features.reduce_trace import TraceCompactionEngine

if TYPE_CHECKING:
    from pytest_benchmark.fixture import BenchmarkFixture

_ROOT = Path(__file__).resolve().parents[2]
_RAW_TRACE = _ROOT / "docs" / "showcase" / "raw-trace.otlp.json"
_INDEX = _ROOT / "docs" / "index.html"
_TEMPLATES = (
    _ROOT / "action.yml",
    _ROOT / "examples" / "ci" / "github-workflow.yml",
    _ROOT / "examples" / "ci" / "archigram-diff.gitlab-ci.yml",
)
_ROWS_RE = re.compile(
    r'<script type="application/json" id="showcase-raw-data">(.*?)</script>', re.DOTALL
)


def test_perf_compact_and_emit_showcase_trace(benchmark: BenchmarkFixture) -> None:
    """Ingest 379 raw spans, compact them (R1-R6 + SP-Poset) and emit the offline HTML."""

    def build() -> str:
        ir = load_canonical_ir(_RAW_TRACE)
        assert isinstance(ir, InteractionTraceIR)
        compacted, _ = TraceCompactionEngine().compact_with_fragments(ir, TraceCompactionConfig())
        return render_interactive_html(compacted, title="perf")

    html_doc = benchmark(build)
    assert len(html_doc.encode("utf-8")) < HTML_BYTE_BUDGET
    assert "data-toggle-poset" in html_doc


def test_perf_validate_ci_templates(benchmark: BenchmarkFixture) -> None:
    """Parse all three templates and scan them for verdict vocabulary."""

    def validate() -> int:
        total = 0
        for path in _TEMPLATES:
            text = path.read_text(encoding="utf-8")
            doc: Any = yaml.safe_load(text)
            assert isinstance(doc, dict)
            assert find_subjective_verdict_terms(text) == ()
            total += len(text)
        return total

    assert benchmark(validate) > 0


def test_perf_parse_embedded_showcase_rows(benchmark: BenchmarkFixture) -> None:
    """Extract and decode the embedded raw-span rows from docs/index.html."""
    html_doc = _INDEX.read_text(encoding="utf-8")

    def extract() -> int:
        match = _ROWS_RE.search(html_doc)
        assert match is not None
        return len(json.loads(match.group(1)))

    assert benchmark(extract) >= 300
