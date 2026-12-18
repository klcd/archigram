"""Hypothesis fuzz suite for the Phase-4 distribution surface: CI templates and the showcase.

Proves: (1) the composite GitHub Action, the example workflow and the GitLab template parse,
carry their required keys, only pin real `archigram diff` options, never reference an LLM or
control-plane command, never contain a subjective verdict term and never interpolate
untrusted `${{ }}` expressions into a shell body; (2) the exact flag vocabulary the templates
use (modes x preflight x traces x svg) runs end to end against a real git merge base with
verdict-free Markdown; (3) `docs/index.html` embeds a self-contained split-screen showcase whose
raw rows mirror the committed OTLP trace and whose compacted SP-Poset page is byte-identical to a
fresh compile (independent of span order) and within the HTML byte budget; (4) the committed
security badge is offline, well-formed XML and agrees with the live `ruff --select S` result.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET  # parses only the repository's own committed SVG
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
import typer.main
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from archigram.domain.diff_wedge import DiffGovernanceMode, find_subjective_verdict_terms
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import EXIT_CLEAN, EXIT_LINT_OR_DRIFT, app
from archigram.entrypoints.cli.guardrails import verify_single_svg_hash
from archigram.features.emit_html import HTML_BYTE_BUDGET

if TYPE_CHECKING:
    from collections.abc import Generator

_ROOT = Path(__file__).resolve().parents[2]
_ACTION = _ROOT / "action.yml"
_GH_EXAMPLE = _ROOT / "examples" / "ci" / "github-workflow.yml"
_GL_TEMPLATE = _ROOT / "examples" / "ci" / "archigram-diff.gitlab-ci.yml"
_INDEX = _ROOT / "docs" / "index.html"
_SHOWCASE_DIR = _ROOT / "docs" / "showcase"
_RAW_TRACE = _SHOWCASE_DIR / "raw-trace.otlp.json"
_COMPACTED = _SHOWCASE_DIR / "compacted-sp-poset.html"
_SHOWCASE_SPEC = _SHOWCASE_DIR / "showcase-views.yaml"
_BADGE = _ROOT / "docs" / "badges" / "security-scan.svg"
_TEMPLATES = (_ACTION, _GH_EXAMPLE, _GL_TEMPLATE)

_RUNNER = CliRunner()
_GIT_BIN = shutil.which("git")
_SETTINGS = settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_HEAVY = settings(max_examples=5, deadline=None, suppress_health_check=[HealthCheck.too_slow])

_REQUIRED_DIFF_FLAGS = frozenset(
    {
        "--base",
        "--head",
        "--spec",
        "--traces-base",
        "--traces-head",
        "--svg-out-dir",
        "--mode",
        "--preflight",
        "--no-preflight",
    }
)
_FORBIDDEN_CONTROL_PLANE = (
    "anthropic",
    "openai",
    "api_key",
    "archigram propose",
    "archigram mcp",
    "--max-turns",
)
_SHOWCASE_SECTION_RE = re.compile(r'<section id="showcase">.*?</section>', re.DOTALL)
_EXTERNAL_REF_RE = re.compile(
    r"""(?:src|href|action)\s*=\s*["']\s*(?:https?:)?//|url\(\s*["']?\s*(?:https?:)?//|@import""",
    re.IGNORECASE,
)
_NETWORK_JS_RE = re.compile(r"\bfetch\s*\(|XMLHttpRequest|WebSocket|\bimport\s*\(|sendBeacon")
_FLAG_RE = re.compile(r"(?<![\w-])--[a-z][a-z-]*")


def _load_yaml(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return {str(k): v for k, v in loaded.items()}


def _steps_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    runs = doc.get("runs")
    if isinstance(runs, dict):
        return list(runs["steps"])
    return [step for job in doc["jobs"].values() for step in job["steps"]]


@cache
def _diff_option_names() -> frozenset[str]:
    group = typer.main.get_command(app)
    commands: dict[str, Any] = getattr(group, "commands", {})
    diff_cmd = commands["diff"]
    names: set[str] = set()
    for param in diff_cmd.params:
        names.update(getattr(param, "opts", ()))
        names.update(getattr(param, "secondary_opts", ()))
    return frozenset(names)


def _diff_script_text(path: Path) -> str:
    """Shell text of every step/script line that invokes `archigram diff`."""
    doc = _load_yaml(path)
    if path == _ACTION:
        return "\n".join(
            str(step["run"])
            for step in _steps_of(doc)
            if step.get("id") == "diff" and "run" in step
        )
    job = doc[".archigram-diff"]
    return "\n".join(str(line) for line in job["script"] if "args=(diff" in str(line))


@cache
def _raw_spans() -> tuple[tuple[str, str, int, int], ...]:
    """`(service, name, start_us, duration_us)` for every span of the committed OTLP trace."""
    payload = json.loads(_RAW_TRACE.read_text(encoding="utf-8"))
    found: list[tuple[str, str, int, int, int]] = []
    for resource in payload["resourceSpans"]:
        service = resource["resource"]["attributes"][0]["value"]["stringValue"]
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                found.append(
                    (
                        service,
                        span["name"],
                        int(span["startTimeUnixNano"]),
                        int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]),
                        0,
                    )
                )
    origin = min(item[2] for item in found)
    return tuple(sorted((s, n, (t - origin) // 1000, d // 1000) for s, n, t, d, _ in found))


@cache
def _embedded_rows() -> tuple[list[Any], ...]:
    html_doc = _INDEX.read_text(encoding="utf-8")
    match = re.search(
        r'<script type="application/json" id="showcase-raw-data">(.*?)</script>',
        html_doc,
        re.DOTALL,
    )
    assert match is not None, "docs/index.html lost its #showcase-raw-data block"
    rows = json.loads(match.group(1))
    assert isinstance(rows, list)
    return tuple(rows)


def _compile_showcase(out_dir: Path, trace: Path) -> str:
    result = _RUNNER.invoke(
        app,
        [
            "apply",
            str(trace),
            "--spec",
            str(_SHOWCASE_SPEC),
            "--out-dir",
            str(out_dir),
        ],
    )
    assert result.exit_code == EXIT_CLEAN, result.output
    return (out_dir / "compacted-sp-poset.html").read_text(encoding="utf-8")


# --------------------------------------------------------------------------------------
# 1. CI templates
# --------------------------------------------------------------------------------------


@given(path=st.sampled_from(_TEMPLATES))
@_SETTINGS
def test_fuzz_templates_parse_and_are_objective(path: Path) -> None:
    """Every template parses as YAML and carries no verdict, LLM or control-plane vocabulary."""
    text = path.read_text(encoding="utf-8")
    doc = _load_yaml(path)
    assert doc
    assert find_subjective_verdict_terms(text) == ()
    lowered = text.lower()
    for forbidden in _FORBIDDEN_CONTROL_PLANE:
        assert forbidden not in lowered, f"{path.name} mentions {forbidden!r}"
    assert "<!-- archigram-diff -->" in text or path == _GH_EXAMPLE


@given(key=st.sampled_from(("name", "description", "inputs", "outputs", "runs")))
@_SETTINGS
def test_fuzz_action_required_keys(key: str) -> None:
    """The composite action declares metadata, inputs/outputs and composite steps."""
    doc = _load_yaml(_ACTION)
    assert key in doc
    assert doc["runs"]["using"] == "composite"
    assert doc["inputs"]["spec"]["required"] is True


@given(name=st.sampled_from(sorted(_load_yaml(_ACTION)["inputs"])))
@_SETTINGS
def test_fuzz_action_inputs_documented_and_used(name: str) -> None:
    """Every declared input has a description and is consumed by some step."""
    doc = _load_yaml(_ACTION)
    spec = doc["inputs"][name]
    assert isinstance(spec.get("description"), str)
    assert spec["description"].strip()
    assert f"inputs.{name}" in _ACTION.read_text(encoding="utf-8")


@given(ref=st.sampled_from(sorted(set(re.findall(r"inputs\.([a-z-]+)", _ACTION.read_text())))))
@_SETTINGS
def test_fuzz_action_references_only_declared_inputs(ref: str) -> None:
    """No `${{ inputs.x }}` expression points at an undeclared input."""
    assert ref in _load_yaml(_ACTION)["inputs"]


@given(index=st.integers(min_value=0, max_value=99))
@_SETTINGS
def test_fuzz_action_run_bodies_use_env_not_expressions(index: int) -> None:
    """Untrusted `${{ }}` expressions only enter shell bodies through `env:` (no injection)."""
    runs = [step for step in _steps_of(_load_yaml(_ACTION)) if "run" in step]
    step = runs[index % len(runs)]
    assert "${{" not in str(step["run"]), step.get("name")


@given(path=st.sampled_from((_ACTION, _GH_EXAMPLE)))
@_SETTINGS
def test_fuzz_github_uses_are_pinned(path: Path) -> None:
    """Every `uses:` reference carries an explicit version/ref after `@`."""
    for step in _steps_of(_load_yaml(path)):
        uses = step.get("uses")
        if uses is not None:
            assert "@" in str(uses), uses


@given(path=st.sampled_from((_ACTION, _GL_TEMPLATE)))
@_SETTINGS
def test_fuzz_template_flags_exist_in_cli(path: Path) -> None:
    """Every flag the template passes to `archigram diff` is a real option of that command."""
    script = _diff_script_text(path)
    used = set(_FLAG_RE.findall(script)) - {"--from"}  # `uvx --from` belongs to uvx
    assert used >= _REQUIRED_DIFF_FLAGS, sorted(_REQUIRED_DIFF_FLAGS - used)
    assert "--format" in used
    assert used <= _diff_option_names(), sorted(used - _diff_option_names())
    assert re.search(r"archigram\s+\"\$\{args\[@\]\}\"|args=\(diff", script)


@given(path=st.sampled_from((_GL_TEMPLATE,)))
@_SETTINGS
def test_fuzz_gitlab_template_shape(path: Path) -> None:
    """The GitLab template exposes a hidden job, an MR rule, artifacts and a concrete job."""
    doc = _load_yaml(path)
    hidden = doc[".archigram-diff"]
    assert any("merge_request_event" in rule["if"] for rule in hidden["rules"])
    assert "image" in hidden
    assert "paths" in hidden["artifacts"]
    assert doc["archigram-diff"]["extends"] == ".archigram-diff"
    variables = doc["variables"]
    for key in (
        "ARCHIGRAM_SPEC",
        "ARCHIGRAM_MODE",
        "ARCHIGRAM_TRACES_BASE",
        "ARCHIGRAM_TRACES_HEAD",
    ):
        assert key in variables
    assert variables["ARCHIGRAM_MODE"] in {m.value for m in DiffGovernanceMode}


@given(
    mode=st.sampled_from(list(DiffGovernanceMode)),
    preflight=st.sampled_from(("auto", "true", "false")),
    with_traces=st.booleans(),
    with_svg=st.booleans(),
)
@_HEAVY
@pytest.mark.skipif(_GIT_BIN is None, reason="git executable required")
def test_fuzz_template_flag_vocabulary_runs_end_to_end(
    mode: DiffGovernanceMode, preflight: str, with_traces: bool, with_svg: bool
) -> None:
    """The templates' exact `diff` invocation works on a real merge base and stays verdict-free."""
    assert _GIT_BIN is not None
    with _isolated_git_env(), tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _write(repo / "src/pkg/domain/m.py", "VALUE = 1\n")
        _write(repo / "src/pkg/features/f.py", "from src.pkg.domain import m\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        _git(repo, "checkout", "-q", "-b", "feature")
        _write(repo / "src/pkg/entrypoints/e.py", "import src.pkg.features.f\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "pr change")
        spec_file = tmp / "spec.yaml"
        spec_file.write_text(dump_curation_spec_yaml(_all_view_spec()), encoding="utf-8")
        args = [
            "diff",
            "--head",
            "feature",
            "--base",
            "main",
            "--spec",
            str(spec_file),
            "--mode",
            mode.value,
            "--format",
            "auto",
            "--repo-root",
            str(repo),
        ]
        if with_traces:
            args += ["--traces-base", str(_RAW_TRACE), "--traces-head", str(_RAW_TRACE)]
        if with_svg:
            args += ["--svg-out-dir", str(tmp / "svg")]
        if preflight == "true":
            args.append("--preflight")
        elif preflight == "false":
            args.append("--no-preflight")
        result = _RUNNER.invoke(app, args)
        assert result.exit_code in {EXIT_CLEAN, EXIT_LINT_OR_DRIFT}, result.output
        assert find_subjective_verdict_terms(result.stdout) == ()


def _all_view_spec() -> CurationSpecV1:
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="all",
                title="All",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                rules=(),
                invariants=ViewInvariants(
                    node_budget=BudgetRange(min_count=1, max_count=500), edge_budget_max=1000
                ),
            ),
        )
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@contextmanager
def _isolated_git_env() -> Generator[None]:
    """Drop inherited `GIT_*` variables (git hooks export GIT_DIR/GIT_INDEX_FILE).

    Without this, `git init/commit` inside a temp repo would act on the host repository.
    """
    with mock.patch.dict(os.environ):
        for key in [k for k in os.environ if k.startswith("GIT_")]:
            del os.environ[key]
        yield


def _git(repo: Path, *args: str) -> None:
    assert _GIT_BIN is not None
    assert not any(k.startswith("GIT_") for k in os.environ), "call inside _isolated_git_env"
    subprocess.run(  # noqa: S603
        [
            _GIT_BIN,
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.x",
            *args,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


# --------------------------------------------------------------------------------------
# 2. Showcase
# --------------------------------------------------------------------------------------


@given(index=st.integers(min_value=0, max_value=10_000))
@_SETTINGS
def test_fuzz_showcase_rows_mirror_raw_trace(index: int) -> None:
    """Every embedded raw row is a span of the committed OTLP trace, and counts agree."""
    rows = _embedded_rows()
    spans = _raw_spans()
    assert len(rows) == len(spans)
    row = rows[index % len(rows)]
    assert (row[0], row[1], row[2], row[3]) in set(spans)
    assert sorted((r[0], r[1], r[2], r[3]) for r in rows) == list(spans)
    assert len(spans) >= 300


@given(path=st.sampled_from((_INDEX, _COMPACTED)))
@_SETTINGS
def test_fuzz_showcase_is_self_contained_and_within_budget(path: Path) -> None:
    """No external fetches/URLs in the showcase, and size budgets hold."""
    text = path.read_text(encoding="utf-8")
    if path == _INDEX:
        section = _SHOWCASE_SECTION_RE.search(text)
        assert section is not None
        scope = section.group(0)
        assert len(text.encode("utf-8")) < 512 * 1024
        assert 'src="showcase/compacted-sp-poset.html"' in scope
        assert 'sandbox="allow-scripts"' in scope
        assert 'href="#showcase"' in text
    else:
        scope = text
        assert len(text.encode("utf-8")) < HTML_BYTE_BUDGET
        assert "http://" not in text
        assert "https://" not in text
    assert _EXTERNAL_REF_RE.search(scope) is None
    assert _NETWORK_JS_RE.search(scope) is None
    assert find_subjective_verdict_terms(scope) == ()


@given(st.sampled_from(("showcase/compacted-sp-poset.html", "badges/security-scan.svg")))
@_SETTINGS
def test_fuzz_showcase_assets_referenced_exist(rel: str) -> None:
    """Relative assets referenced by the page are committed next to it."""
    assert f'"{rel}"' in _INDEX.read_text(encoding="utf-8")
    assert (_ROOT / "docs" / rel).is_file()


@given(seed=st.integers(min_value=0, max_value=2**32 - 1))
@_HEAVY
def test_fuzz_compacted_showcase_is_reproducible_under_span_permutation(seed: int) -> None:
    """The committed compacted HTML equals a fresh compile, whatever order the spans arrive in."""
    payload = json.loads(_RAW_TRACE.read_text(encoding="utf-8"))
    rng = random.Random(seed)  # noqa: S311  # deterministic shuffle, not cryptographic
    rng.shuffle(payload["resourceSpans"])
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            rng.shuffle(scope["spans"])
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        shuffled = tmp / "raw-trace.otlp.json"
        shuffled.write_text(json.dumps(payload), encoding="utf-8")
        fresh = _compile_showcase(tmp / "out", shuffled)
    committed = _COMPACTED.read_text(encoding="utf-8")
    assert fresh == committed
    assert committed.count("data-toggle-poset") >= 1
    assert "[x24 concurrent]" in committed
    assert "[loop x60]" in committed
    assert "[x40 concurrent]" in committed


# --------------------------------------------------------------------------------------
# 3. Security badge
# --------------------------------------------------------------------------------------


@cache
def _ruff_s_findings() -> int:
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            "S",
            "--output-format",
            "json",
            str(_ROOT / "src"),
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return len(json.loads(proc.stdout))


@given(attr=st.sampled_from(("aria-label", "title")))
@_SETTINGS
def test_fuzz_security_badge_is_offline_and_matches_live_scan(attr: str) -> None:
    """The committed badge is well-formed, offline, and states the live ruff-S finding count."""
    root = ET.fromstring(_BADGE.read_text(encoding="utf-8"))  # noqa: S314
    assert root.tag.endswith("svg")
    label = (
        root.attrib["aria-label"]
        if attr == "aria-label"
        else "".join(el.text or "" for el in root.iter() if el.tag.endswith("title"))
    )
    match = re.search(r"(\d+) findings", label)
    assert match is not None, label
    assert int(match.group(1)) == _ruff_s_findings()
    raw = _BADGE.read_text(encoding="utf-8")
    assert "http" not in raw.replace("http://www.w3.org/2000/svg", "")
    assert "<script" not in raw
    assert "<image" not in raw
    entry = verify_single_svg_hash(_BADGE, repo_root=_ROOT)
    assert entry.valid, entry.message
    assert entry.source_path == "docs/badges/security-scan.d2"
    assert f"{_ruff_s_findings()} findings" in (_BADGE.with_suffix(".d2")).read_text(
        encoding="utf-8"
    )
