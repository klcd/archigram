"""Property-based Hypothesis fuzz tests for FR-7: the zero-LLM `archigram diff` PR CI wedge.

Proves: (1) the deterministic materiality preflight suppresses docs/lockfile/test-only and
<=2-file/<=40-line localized edits yet always fires on cross-layer edges, API/DB surface
changes, declared-relationship breaks and SP-Poset concurrency shifts under every governance
mode; (2) real git repos resolve the 3-dot merge base (ignoring unrelated commits that landed
on `base` after the fork) and render 1-hop dual-theme delta SVGs for Python/TS/Go edits;
(3) base-vs-head trace deltas compute exact SP-Poset parallelization/serialization shifts and
cite trace ids + evidence grades; (4) no generated report/SVG/trace summary/materiality string
ever carries a subjective verdict term and every SVG is GitHub-Camo-safe; (5) the pre-wedge
`DiffOptions` / `PrDiffSummary` contract is unchanged.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.diff_wedge import (
    FORBIDDEN_VERDICT_TERMS,
    DiffGovernanceMode,
    GitFileStat,
    GitRangeResolution,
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
    SyncKind,
    TraceEvent,
    TraceParticipant,
)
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
from archigram.entrypoints.cli.app import (
    EXIT_CLEAN,
    EXIT_LINT_OR_DRIFT,
    EXIT_USAGE_ERROR,
    DiffOptions,
    app,
    execute_diff,
)
from archigram.entrypoints.cli.diff_report import (
    PrDiffSummary,
    RelationshipStatus,
    compute_pr_regression_diff,
)
from archigram.entrypoints.cli.diff_wedge import (
    SUPPRESS_REASON,
    MaterialityInputs,
    classify_changed_path,
    compute_trace_regression_delta,
    evaluate_diff_materiality,
    is_camo_safe_svg,
    parse_git_numstat,
    render_diff_context_svg,
    render_wedge_markdown_sections,
    validate_git_ref,
)

_RUNNER = CliRunner()
_MS = 1_000_000
_HEX_SHA_RE = re.compile(r"[0-9a-f]{40}")
_ON_ATTR_RE = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
_MODES = st.sampled_from(list(DiffGovernanceMode))
_SETTINGS = settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_GIT_SETTINGS = settings(
    max_examples=6, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)

# --------------------------------------------------------------------------------------
# Builders
# --------------------------------------------------------------------------------------


def _stamp() -> ProvenanceStamp:
    return ProvenanceStamp(
        grade=ProvenanceGrade.OBSERVED,
        extractor="fuzz_diff_ci_wedge",
        input_sha256="e" * 64,
        file_path="arch.json",
    )


def _graph(
    nodes: dict[str, NodeKind],
    edges: tuple[tuple[str, str], ...],
) -> StructuralGraphIR:
    stamp = _stamp()
    return StructuralGraphIR(
        nodes={
            sid: IRNode(symbol_id=sid, label=sid, kind=kind, provenance=stamp)
            for sid, kind in nodes.items()
        },
        edges=tuple(
            IREdge(
                edge_id=f"e{idx}",
                source=src,
                target=dst,
                relation=EdgeRelation.CALLS,
                sync_kind=SyncKind.SYNC,
                provenance=stamp,
            )
            for idx, (src, dst) in enumerate(edges)
        ),
    )


def _all_view_spec(invariants: ViewInvariants | None = None) -> CurationSpecV1:
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="all",
                title="All",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                rules=(),
                invariants=invariants
                or ViewInvariants(
                    node_budget=BudgetRange(min_count=1, max_count=500),
                    edge_budget_max=1000,
                ),
            ),
        )
    )


def _trace(
    par_width: int, seq_count: int, trace_id: str, *, illustrative: bool = False
) -> InteractionTraceIR:
    """Root call + `par_width` overlapping distinct spans (PAR) + `seq_count` disjoint spans."""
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

    add("root", "gw", 0, 1000, None)
    for i in range(par_width):
        add(f"p{i}", f"svc{i}", 10 + i, 60 + i, "root")
    for j in range(seq_count):
        add(f"q{j}", f"svc{j}", 100 + j * 20, 110 + j * 20, "root")
    meta = {"meta.evidence": "illustrative"} if illustrative else {}
    return InteractionTraceIR(
        trace_id=trace_id, participants=participants, events=events, metadata=meta
    )


def _range(files: tuple[GitFileStat, ...]) -> GitRangeResolution:
    return GitRangeResolution(
        base_ref="main",
        head_ref="feature",
        merge_base_sha="a" * 40,
        head_sha="b" * 40,
        diff_range=f"{'a' * 40}...{'b' * 40}",
        changed_files=files,
    )


def _all_text(summary: PrDiffSummary) -> str:
    parts = [summary.markdown_report]
    parts.extend(svg.svg_content for svg in summary.delta_svgs)
    if summary.trace_delta is not None:
        parts.append(summary.trace_delta.model_dump_json())
    if summary.materiality is not None:
        parts.append(summary.materiality.model_dump_json())
    return "\n".join(parts)


def _assert_camo_safe(svg: str) -> None:
    assert "<svg" in svg
    assert "@media (prefers-color-scheme: dark)" in svg
    assert "<script" not in svg.lower()
    assert "<foreignobject" not in svg.lower()
    assert _ON_ATTR_RE.search(svg) is None
    assert "http://" not in svg.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "https://" not in svg
    assert is_camo_safe_svg(svg)
    for token in ("#0b0f19", "#e2e8f0", "#15803d", "#4ade80", "#b91c1c", "#f87171"):
        assert token in svg


# --------------------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------------------

_IDX = st.integers(min_value=0, max_value=999)
_DOC_PATHS = st.one_of(
    _IDX.map(lambda i: f"docs/guide{i}.md"),
    _IDX.map(lambda i: f"notes/page{i}.rst"),
    _IDX.map(lambda i: f"assets/img{i}.png"),
    _IDX.map(lambda i: f"diagrams/pic{i}.svg"),
    st.sampled_from(["README.md", "CHANGELOG.txt", "docs/api/overview.adoc"]),
)
_LOCK_PATHS = st.sampled_from(
    ["uv.lock", "web/package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "go.sum"]
)
_TEST_PATHS = st.one_of(
    _IDX.map(lambda i: f"tests/unit{i}.py"),
    _IDX.map(lambda i: f"lib/test_mod{i}.py"),
    _IDX.map(lambda i: f"lib/mod{i}_test.py"),
    _IDX.map(lambda i: f"web/comp{i}.test.ts"),
    _IDX.map(lambda i: f"web/comp{i}.spec.ts"),
    _IDX.map(lambda i: f"pkg/mod{i}_test.go"),
)
_CODE_PATHS = _IDX.map(lambda i: f"lib/util/mod{i}.py")
_TRIVIAL_LINES = st.integers(min_value=0, max_value=10)
_ANY_LINES = st.integers(min_value=0, max_value=5000)


@st.composite
def _trivial_files(draw: st.DrawFn) -> tuple[GitFileStat, ...]:
    """Docs/lockfile/test-only files OR <=2 code files totalling <=40 lines (+ trivial files)."""
    trivial_paths = draw(
        st.lists(st.one_of(_DOC_PATHS, _LOCK_PATHS, _TEST_PATHS), min_size=0, max_size=8)
    )
    stats = [
        GitFileStat(path=p, additions=draw(_ANY_LINES), deletions=draw(_ANY_LINES))
        for p in trivial_paths
    ]
    code_paths = draw(st.lists(_CODE_PATHS, min_size=0, max_size=2, unique=True))
    stats.extend(
        GitFileStat(path=p, additions=draw(_TRIVIAL_LINES), deletions=draw(_TRIVIAL_LINES))
        for p in code_paths
    )
    if not stats:
        stats.append(GitFileStat(path="README.md", additions=1, deletions=0))
    return tuple(stats)


_BASE_GRAPH = _graph(
    {"pkg.domain.a": NodeKind.MODULE, "pkg.features.b": NodeKind.MODULE},
    (("pkg.features.b", "pkg.domain.a"),),
)
_NodeTrigger = Literal["cross_layer", "api_path", "surface_node", "declared", "trace_shift"]
_TRIGGERS: tuple[_NodeTrigger, ...] = (
    "cross_layer",
    "api_path",
    "surface_node",
    "declared",
    "trace_shift",
)

# --------------------------------------------------------------------------------------
# Property 1: materiality preflight + governance
# --------------------------------------------------------------------------------------


@given(files=_trivial_files(), mode=_MODES, force=st.booleans())
@_SETTINGS
def test_fuzz_preflight_suppresses_trivial_changes(
    files: tuple[GitFileStat, ...],
    mode: DiffGovernanceMode,
    force: bool,
) -> None:
    """Docs/lockfile/test-only and <=2-file/<=40-line edits with zero triggers stay silent."""
    decision = evaluate_diff_materiality(
        MaterialityInputs(
            changed_files=files,
            base_ir=_BASE_GRAPH,
            head_ir=_BASE_GRAPH,
            governance_mode=mode,
            force_material=force,
        )
    )
    assert decision.material is False
    assert decision.trigger_reasons == ()
    assert decision.should_render is force
    assert (decision.suppress_reason is None) is force
    assert decision.suppress_reason in {None, SUPPRESS_REASON}
    assert decision.changed_files_count == len(files)
    assert decision.total_lines_changed == sum(f.total_lines for f in files)
    assert all(classify_changed_path(p) == "code" for p in decision.non_trivial_files)

    summary = compute_pr_regression_diff(
        _BASE_GRAPH,
        _BASE_GRAPH,
        _all_view_spec(),
        git_range=_range(files),
        enable_preflight=True,
        governance_mode=mode,
        force_material=force,
    )
    assert summary.suppressed is (not force)
    assert summary.passed
    if force:
        assert "### Git Range & Files" in summary.markdown_report
    else:
        assert summary.markdown_report == ""
        assert summary.delta_svgs == ()
    assert find_subjective_verdict_terms(_all_text(summary)) == ()


def _declared_chain_summary(
    mode: DiffGovernanceMode, force: bool, files: tuple[GitFileStat, ...]
) -> PrDiffSummary:
    ids = [f"pkg.domain.n{i}" for i in range(4)]
    nodes = dict.fromkeys(ids, NodeKind.MODULE)
    chain = tuple(itertools.pairwise(ids))
    spec = _all_view_spec(
        ViewInvariants(
            require_reachability=(ReachabilityAssertion(from_node=ids[0], to_node=ids[-1]),),
            node_budget=BudgetRange(min_count=1, max_count=500),
            edge_budget_max=1000,
        )
    )
    return compute_pr_regression_diff(
        _graph(nodes, chain),
        _graph(nodes, (chain[0], chain[2])),
        spec,
        git_range=_range(files),
        enable_preflight=True,
        governance_mode=mode,
        force_material=force,
    )


def _trigger_summary(
    trigger: _NodeTrigger, mode: DiffGovernanceMode, force: bool, width: int
) -> PrDiffSummary:
    docs_only = (GitFileStat(path="docs/notes.md", additions=3, deletions=1),)
    if trigger == "declared":
        return _declared_chain_summary(mode, force, docs_only)
    base_nodes = {k: v.kind for k, v in _BASE_GRAPH.nodes.items()}
    base_edges = tuple((e.source, e.target) for e in _BASE_GRAPH.edges)
    head = _BASE_GRAPH
    files, trace_delta = docs_only, None
    if trigger == "cross_layer":
        head = _graph(
            {**base_nodes, "pkg.entrypoints.c": NodeKind.MODULE},
            (*base_edges, ("pkg.entrypoints.c", "pkg.features.b")),
        )
    elif trigger == "surface_node":
        head = _graph({**base_nodes, "pkg.domain.store": NodeKind.DATABASE}, base_edges)
    elif trigger == "api_path":
        files = (GitFileStat(path="src/svc/api/users.py", additions=1, deletions=0),)
    else:
        trace_delta = compute_trace_regression_delta(_trace(0, 2, "tb"), _trace(width, 2, "th"))
    return compute_pr_regression_diff(
        _BASE_GRAPH,
        head,
        _all_view_spec(),
        git_range=_range(files),
        trace_delta=trace_delta,
        enable_preflight=True,
        governance_mode=mode,
        force_material=force,
    )


def _assert_governance_outcome(
    summary: PrDiffSummary, decision: MaterialityDecision, mode: DiffGovernanceMode, *, force: bool
) -> None:
    expect_render = mode is DiffGovernanceMode.PROACTIVE or force
    assert decision.should_render is expect_render
    assert summary.suppressed is (not expect_render)
    if expect_render:
        assert decision.suppress_reason is None
        assert "### Git Range & Files" in summary.markdown_report
        assert "ArchiGram PR Architectural & Topological Diff" in summary.markdown_report
        return
    assert summary.delta_svgs == ()
    assert decision.suppress_reason is not None
    if mode is DiffGovernanceMode.ASK:
        assert decision.suppress_reason == (
            "governance mode 'ask' awaits confirmation before rendering diagrams"
        )
        assert summary.markdown_report.startswith("ArchiGram: material")
        assert "\n" not in summary.markdown_report
        assert "<svg" not in summary.markdown_report
    else:
        assert summary.markdown_report == ""


@given(
    trigger=st.sampled_from(_TRIGGERS), mode=_MODES, force=st.booleans(), width=st.integers(2, 5)
)
@_SETTINGS
def test_fuzz_preflight_triggers_across_governance_modes(
    trigger: _NodeTrigger,
    mode: DiffGovernanceMode,
    force: bool,
    width: int,
) -> None:
    """Structural triggers beat docs-only footprints; governance only gates rendering."""
    summary = _trigger_summary(trigger, mode, force, width)
    decision = summary.materiality
    assert isinstance(decision, MaterialityDecision)
    assert decision.material is True
    assert decision.trigger_reasons
    _assert_governance_outcome(summary, decision, mode, force=force)
    specific = {
        "cross_layer": decision.cross_layer_edges_changed >= 1,
        "surface_node": bool(decision.api_or_db_touches),
        "api_path": "file:src/svc/api/users.py" in decision.api_or_db_touches,
        "trace_shift": decision.sp_poset_concurrency_shifts >= 1,
        "declared": any("declared relationship" in r for r in decision.trigger_reasons),
    }
    assert specific[trigger]
    assert find_subjective_verdict_terms(_all_text(summary)) == ()
    if trigger == "declared":
        assert any(c.status is RelationshipStatus.NEWLY_BROKEN for c in summary.declared_changes)


@given(
    n_files=st.integers(min_value=3, max_value=12),
    lines=st.integers(min_value=0, max_value=60),
    mode=_MODES,
)
@_SETTINGS
def test_fuzz_preflight_footprint_beyond_localized_edit_is_material(
    n_files: int, lines: int, mode: DiffGovernanceMode
) -> None:
    """More than 2 code files (or >40 lines) is material even without any structural trigger."""
    many = tuple(
        GitFileStat(path=f"lib/util/mod{i}.py", additions=lines, deletions=0)
        for i in range(n_files)
    )
    decision = evaluate_diff_materiality(
        MaterialityInputs(
            changed_files=many, base_ir=_BASE_GRAPH, head_ir=_BASE_GRAPH, governance_mode=mode
        )
    )
    assert decision.material is True
    assert decision.trigger_reasons[0].startswith("non-trivial change footprint")
    big = (GitFileStat(path="lib/util/big.py", additions=41, deletions=0),)
    one_big = evaluate_diff_materiality(
        MaterialityInputs(changed_files=big, base_ir=_BASE_GRAPH, head_ir=_BASE_GRAPH)
    )
    assert one_big.material is True
    edge = (GitFileStat(path="lib/util/small.py", additions=40, deletions=0),)
    assert not evaluate_diff_materiality(
        MaterialityInputs(changed_files=edge, base_ir=_BASE_GRAPH, head_ir=_BASE_GRAPH)
    ).material


# --------------------------------------------------------------------------------------
# Property 2: real git repos (3-dot merge base, docs-only silence, 1-hop dual-theme SVG)
# --------------------------------------------------------------------------------------

_Lang = Literal["py", "ts", "go"]
_GIT_BIN = shutil.which("git")
_BASE_FILES: dict[_Lang, dict[str, str]] = {
    "py": {
        "src/pkg/domain/m.py": "VALUE = 1\n",
        "src/pkg/features/f.py": "from src.pkg.domain import m\n",
    },
    "ts": {
        "src/domain/m.ts": "export const x = 1;\n",
        "src/features/f.ts": (
            'import { x } from "../domain/m";\nexport function f() { return x; }\n'
        ),
    },
    "go": {
        "go/domain/m.go": "package domain\nfunc X() int { return 1 }\n",
        "go/features/f.go": (
            'package features\nimport "example.com/app/go/domain"\n'
            "func F() int { return domain.X() }\n"
        ),
    },
}
_PR_FILES: dict[_Lang, dict[str, str]] = {
    "py": {"src/pkg/entrypoints/e.py": "import src.pkg.features.f\n"},
    "ts": {
        "src/entrypoints/e.ts": (
            'import { f } from "../features/f";\nexport function run() { return f(); }\n'
        )
    },
    "go": {
        "go/entrypoints/e.go": (
            'package entrypoints\nimport "example.com/app/go/features"\n'
            "func Run() int { return features.F() }\n"
        )
    },
}
_LATER_FILES: dict[_Lang, dict[str, str]] = {
    "py": {"src/pkg/domain/later.py": "LATER = 2\n"},
    "ts": {"src/domain/later.ts": "export const later = 2;\n"},
    "go": {"go/domain/later.go": "package domain\nfunc Later() int { return 2 }\n"},
}


def _git(repo: Path, *args: str) -> str:
    assert _GIT_BIN is not None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(  # noqa: S603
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
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _cli_args(lang: _Lang, repo: Path, spec_file: Path, base: str, head: str) -> list[str]:
    args = [
        "diff",
        "--head",
        head,
        "--base",
        base,
        "--spec",
        str(spec_file),
        "--repo-root",
        str(repo),
    ]
    if lang != "py":
        args += ["--format", "treesitter"]
    return args


def _build_repo(repo: Path, lang: _Lang, pr_files: dict[str, str]) -> tuple[str, str, str]:
    """Fork commit on main, PR commit on `feature`, then an unrelated later commit on main."""
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    fork_sha = _commit_files(repo, {**_BASE_FILES[lang], "README.md": "# readme\n"}, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    feature_sha = _commit_files(repo, pr_files, "pr change")
    _git(repo, "checkout", "-q", "main")
    main_sha = _commit_files(repo, _LATER_FILES[lang], "unrelated commit after fork")
    assert main_sha != fork_sha
    return fork_sha, feature_sha, main_sha


def _assert_cross_layer_render(summary: PrDiffSummary, stdout: str) -> None:
    assert summary.suppressed is False
    assert "### 1-Hop Context Delta SVGs" in stdout
    assert "### Git Range & Files" in stdout
    assert summary.delta_svgs
    for art in summary.delta_svgs:
        _assert_camo_safe(art.svg_content)
        assert art.camo_safe
        assert art.added_nodes
        assert art.one_hop_context_nodes
        # 3-dot semantics: the unrelated later commit is NOT a removed node.
        assert not any("later" in n.lower() for n in art.removed_nodes)
        assert "(+)" in art.svg_content


@pytest.mark.skipif(_GIT_BIN is None, reason="git executable required")
@given(
    lang=st.sampled_from(["py", "ts", "go"]),
    pr_kind=st.sampled_from(["docs_only", "cross_layer"]),
    use_shas=st.booleans(),
)
@_GIT_SETTINGS
def test_fuzz_git_merge_base_ci_wedge(lang: _Lang, pr_kind: str, use_shas: bool) -> None:
    """3-dot merge base ignores later `main` commits; docs-only is silent, cross-layer renders."""
    pr_files = (
        {"README.md": "# readme\nmore docs\n", "docs/guide.md": "guide\n"}
        if pr_kind == "docs_only"
        else _PR_FILES[lang]
    )
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "repo"
        fork_sha, feature_sha, main_sha = _build_repo(repo, lang, pr_files)
        spec_file = tmp / "spec.yaml"
        spec_file.write_text(dump_curation_spec_yaml(_all_view_spec()), encoding="utf-8")
        base_arg, head_arg = (main_sha, feature_sha) if use_shas else ("main", "feature")
        args = _cli_args(lang, repo, spec_file, base_arg, head_arg)
        as_json = _RUNNER.invoke(app, [*args, "--json"])
        assert as_json.exit_code == EXIT_CLEAN, as_json.output
        summary = PrDiffSummary.model_validate_json(as_json.stdout)
        rng = summary.git_range
        assert rng is not None
        assert (rng.merge_base_sha, rng.head_sha) == (fork_sha, feature_sha)
        assert rng.diff_range == f"{fork_sha}...{feature_sha}"
        assert {f.path for f in rng.changed_files} == set(pr_files)
        assert summary.base_available
        decision = summary.materiality
        assert decision is not None

        as_md = _RUNNER.invoke(app, args)
        assert as_md.exit_code == EXIT_CLEAN, as_md.output
        if pr_kind == "docs_only":
            assert decision.material is False
            assert summary.suppressed is True
            assert summary.markdown_report == ""
            assert summary.delta_svgs == ()
            assert as_md.stdout.strip() == ""
        else:
            assert decision.material is True
            assert decision.cross_layer_edges_changed >= 1
            _assert_cross_layer_render(summary, as_md.stdout)
        assert find_subjective_verdict_terms(as_md.stdout + as_json.stdout) == ()


@pytest.mark.skipif(_GIT_BIN is None, reason="git executable required")
@given(bad=st.sampled_from(["-x", "--output=/tmp/pwn", "a b", "a\x00b", "", " ", "a..b", "x;y"]))
@settings(max_examples=8, deadline=None)
def test_fuzz_git_ref_injection_rejected_and_missing_head_is_usage_error(bad: str) -> None:
    """Flag-like/whitespace/NUL refs never reach git; unknown heads stay a usage error."""
    with pytest.raises(ValueError, match="git ref"):
        validate_git_ref(bad)
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        spec_file = tmp / "spec.yaml"
        spec_file.write_text(dump_curation_spec_yaml(_all_view_spec()), encoding="utf-8")
        for head in (str(tmp / "gone.json"), "/nonexistent-dir/gone.json", bad or "x"):
            result = _RUNNER.invoke(
                app, ["diff", "--head", head, "--spec", str(spec_file), "--repo-root", str(tmp)]
            )
            assert result.exit_code == EXIT_USAGE_ERROR


@given(
    lines=st.lists(
        st.tuples(
            st.one_of(st.integers(0, 10_000).map(str), st.just("-")),
            st.one_of(st.integers(0, 10_000).map(str), st.just("-")),
            st.from_regex(r"[a-z]{1,6}(/[a-z]{1,6}){0,3}\.[a-z]{1,3}", fullmatch=True),
        ),
        max_size=20,
    ),
    junk=st.text(max_size=30),
)
@_SETTINGS
def test_fuzz_parse_git_numstat_total_and_binary_safe(
    lines: list[tuple[str, str, str]], junk: str
) -> None:
    """Numstat parsing never crashes; binary `-` markers count as 0; junk lines are skipped."""
    text = "\n".join(f"{a}\t{d}\t{p}" for a, d, p in lines) + "\n" + junk.replace("\t", " ")
    stats = parse_git_numstat(text)
    assert len(stats) == len(lines)
    for stat, (a, d, p) in zip(stats, lines, strict=True):
        assert stat.path == p
        assert stat.additions == (int(a) if a != "-" else 0)
        assert stat.deletions == (int(d) if d != "-" else 0)
        assert stat.total_lines == stat.additions + stat.deletions
    renamed = parse_git_numstat("1\t2\tsrc/{old => new}/x.py\n3\t0\ta.py => b.py\n")
    assert [s.path for s in renamed] == ["src/new/x.py", "b.py"]


# --------------------------------------------------------------------------------------
# Property 3: OTLP / InteractionTraceIR deltas + SP-Poset concurrency shifts
# --------------------------------------------------------------------------------------

_PAR_WIDTH = st.sampled_from([0, 2, 3, 4, 5])


@given(
    base_par=_PAR_WIDTH,
    head_par=_PAR_WIDTH,
    base_seq=st.integers(min_value=0, max_value=4),
    head_seq=st.integers(min_value=0, max_value=4),
    illustrative=st.booleans(),
)
@_SETTINGS
def test_fuzz_trace_delta_exact_sp_poset_shift(
    base_par: int,
    head_par: int,
    base_seq: int,
    head_seq: int,
    illustrative: bool,
) -> None:
    """Parallelization/serialization deltas are exact and cite trace ids + evidence grades."""
    delta = compute_trace_regression_delta(
        _trace(base_par, base_seq, "trace-base", illustrative=illustrative),
        _trace(head_par, head_seq, "trace-head", illustrative=illustrative),
    )
    assert isinstance(delta, TraceRegressionDelta)
    cd = delta.concurrency_delta
    assert (cd.base_par_groups, cd.head_par_groups) == (int(base_par > 0), int(head_par > 0))
    assert (cd.base_parallel_events, cd.head_parallel_events) == (base_par, head_par)
    assert cd.par_group_delta == int(head_par > 0) - int(base_par > 0)
    assert cd.parallel_event_delta == head_par - base_par
    # Sequential spans: the root call plus every disjoint sequential child.
    assert (cd.base_sequential_events, cd.head_sequential_events) == (1 + base_seq, 1 + head_seq)
    assert cd.sequential_event_delta == head_seq - base_seq
    assert delta.span_delta == (1 + head_par + head_seq) - (1 + base_par + base_seq)
    assert delta.trace_ids_cited == ("trace-base", "trace-head")
    assert delta.evidence_grades == (("illustrative",) if illustrative else ("observed",))
    summary = cd.direction_summary
    if cd.par_group_delta > 0 or cd.parallel_event_delta > 0:
        assert summary.startswith("parallelization (")
    elif cd.par_group_delta < 0 or cd.parallel_event_delta < 0:
        assert summary.startswith("serialization (")
    elif cd.sequential_event_delta != 0:
        assert summary.startswith("sequential span count change (")
    else:
        assert summary == "unchanged"
    assert find_subjective_verdict_terms(delta.model_dump_json()) == ()
    shifted = (
        cd.par_group_delta != 0 or cd.parallel_event_delta != 0 or cd.sequential_event_delta != 0
    )
    decision = evaluate_diff_materiality(
        MaterialityInputs(
            changed_files=(GitFileStat(path="README.md", additions=1, deletions=0),),
            trace_delta=delta,
        )
    )
    if shifted or delta.added_trace_edges or delta.removed_trace_edges:
        assert decision.material
        assert decision.sp_poset_concurrency_shifts >= 1
    else:
        assert decision.sp_poset_concurrency_shifts == 0


def _otlp_payload(par_width: int, trace_id: str) -> dict[str, object]:
    spans: list[dict[str, object]] = [
        {
            "traceId": trace_id,
            "spanId": "00000000000000aa",
            "name": "root",
            "kind": 2,
            "startTimeUnixNano": str(0),
            "endTimeUnixNano": str(1000 * _MS),
            "status": {},
        }
    ]
    spans.extend(
        {
            "traceId": trace_id,
            "spanId": f"00000000000001{i:02x}",
            "parentSpanId": "00000000000000aa",
            "name": f"call{i}",
            "kind": 3,
            "startTimeUnixNano": str((10 + i) * _MS),
            "endTimeUnixNano": str((60 + i) * _MS),
            "status": {},
        }
        for i in range(par_width)
    )
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "gateway"}}]
                },
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }


@given(
    base_par=_PAR_WIDTH,
    head_par=_PAR_WIDTH,
    use_otlp=st.booleans(),
    mode=_MODES,
    force=st.booleans(),
)
@_SETTINGS
def test_fuzz_cli_traces_flags_deliver_trace_delta(
    base_par: int,
    head_par: int,
    use_otlp: bool,
    mode: DiffGovernanceMode,
    force: bool,
) -> None:
    """`--traces-base/--traces-head` accept IR JSON or OTLP JSON and drive materiality."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        spec_file = tmp / "spec.yaml"
        spec_file.write_text(dump_curation_spec_yaml(_all_view_spec()), encoding="utf-8")
        head_file = tmp / "head.json"
        head_file.write_text(_BASE_GRAPH.model_dump_json(), encoding="utf-8")
        trace_base, trace_head = tmp / "tb.json", tmp / "th.json"
        if use_otlp:
            trace_base.write_text(json.dumps(_otlp_payload(base_par, "ab" * 16)), encoding="utf-8")
            trace_head.write_text(json.dumps(_otlp_payload(head_par, "cd" * 16)), encoding="utf-8")
        else:
            trace_base.write_text(_trace(base_par, 1, "tb").model_dump_json(), encoding="utf-8")
            trace_head.write_text(_trace(head_par, 1, "th").model_dump_json(), encoding="utf-8")
        args = [
            "diff", "--head", str(head_file), "--base", str(head_file), "--spec", str(spec_file),
            "--traces-base", str(trace_base), "--traces-head", str(trace_head),
            "--preflight", "--mode", mode.value, "--json",
        ]  # fmt: skip
        if force:
            args.append("--force-material")
        result = _RUNNER.invoke(app, args)
        assert result.exit_code == EXIT_CLEAN, result.output
        summary = PrDiffSummary.model_validate_json(result.stdout)
        delta = summary.trace_delta
        assert delta is not None
        expected = (head_par > 0) != (base_par > 0) or head_par != base_par
        assert delta.concurrency_delta.parallel_event_delta == head_par - base_par
        assert bool(delta.trace_ids_cited)
        assert set(delta.evidence_grades) <= {"observed", "illustrative"}
        assert summary.materiality is not None
        assert summary.materiality.material is (
            expected or bool(summary.materiality.trigger_reasons)
        )
        if expected:
            assert summary.materiality.sp_poset_concurrency_shifts >= 1
        bad = _RUNNER.invoke(app, [*args[:6], "--traces-head", str(tmp / "missing.json")])
        assert bad.exit_code == EXIT_USAGE_ERROR


# --------------------------------------------------------------------------------------
# Property 4: zero subjective verdict + Camo-safe SVG invariant
# --------------------------------------------------------------------------------------

_BENIGN_SEG = st.from_regex(r"[a-z][a-z0-9]{2,6}", fullmatch=True).filter(
    lambda s: not find_subjective_verdict_terms(s)
)
_HOSTILE_LABELS = st.sampled_from(
    [
        "safe",
        "LGTM",
        "Do   Not Merge",
        "ship it",
        "approved",
        "<script>alert(1)</script>",
        "onload=alert(1)",
        'a" onclick="x',
        "http://evil.example/x",
        "https://evil.example/y",
        "<foreignObject>x</foreignObject>",
        "a&b<c>d",
        "high risk",
    ]
)


@given(
    layers=st.lists(
        st.sampled_from(["domain", "ports", "features", "entrypoints"]), min_size=3, max_size=6
    ),
    segs=st.lists(_BENIGN_SEG, min_size=3, max_size=6, unique=True),
    extra_edges=st.lists(st.tuples(st.integers(0, 5), st.integers(0, 5)), max_size=6),
    mode=_MODES,
    force=st.booleans(),
    par=_PAR_WIDTH,
)
@_SETTINGS
def test_fuzz_zero_subjective_verdict_and_camo_safe_svgs(
    layers: list[str],
    segs: list[str],
    extra_edges: list[tuple[int, int]],
    mode: DiffGovernanceMode,
    force: bool,
    par: int,
) -> None:
    """No generated surface ever contains a verdict term; every SVG is Camo-safe dual-theme."""
    count = min(len(layers), len(segs))
    ids = [f"app.{layers[i]}.{segs[i]}" for i in range(count)]
    kinds = {sid: (NodeKind.DATABASE if i == 0 else NodeKind.MODULE) for i, sid in enumerate(ids)}
    base = _graph(
        {k: v for k, v in kinds.items() if k != ids[-1]},
        tuple((ids[i], ids[i + 1]) for i in range(count - 2)),
    )
    head_edges = {(ids[i], ids[i + 1]) for i in range(count - 1)}
    head_edges |= {
        (ids[a % count], ids[b % count]) for a, b in extra_edges if a % count != b % count
    }
    head = _graph(kinds, tuple(sorted(head_edges)))
    trace_delta = compute_trace_regression_delta(_trace(0, 1, "tb"), _trace(par, 1, "th"))
    files = (
        GitFileStat(path="src/api/handlers.py", additions=3, deletions=1),
        GitFileStat(path="docs/readme.md", additions=1, deletions=0),
    )
    summary = compute_pr_regression_diff(
        base,
        head,
        _all_view_spec(),
        git_range=_range(files),
        trace_delta=trace_delta,
        enable_preflight=True,
        governance_mode=mode,
        force_material=force,
    )
    assert find_subjective_verdict_terms(_all_text(summary)) == ()
    for art in summary.delta_svgs:
        _assert_camo_safe(art.svg_content)
        assert art.camo_safe
    assert PrDiffSummary.model_validate_json(summary.model_dump_json()) == summary


@given(label=_HOSTILE_LABELS, other=_HOSTILE_LABELS, mode=_MODES)
@_SETTINGS
def test_fuzz_hostile_names_are_neutralized_and_escaped(
    label: str, other: str, mode: DiffGovernanceMode
) -> None:
    """Repo-supplied names carrying verdict words/markup/URLs cannot leak into new surfaces."""
    stamp = _stamp()
    base = StructuralGraphIR(
        nodes={"a": IRNode(symbol_id="a", label="a", kind=NodeKind.MODULE, provenance=stamp)}
    )
    head = StructuralGraphIR(
        nodes={
            "a": IRNode(symbol_id="a", label="a", kind=NodeKind.MODULE, provenance=stamp),
            label: IRNode(symbol_id=label, label=other, kind=NodeKind.MODULE, provenance=stamp),
        },
        edges=(
            IREdge(
                edge_id="e0",
                source="a",
                target=label,
                relation=EdgeRelation.CALLS,
                provenance=stamp,
            ),
        ),
    )
    art = render_diff_context_svg("view/" + label, base, head, shifted_services=(other,))
    assert art is not None
    _assert_camo_safe(art.svg_content)
    assert find_subjective_verdict_terms(art.svg_content) == ()
    decision = evaluate_diff_materiality(
        MaterialityInputs(
            changed_files=(GitFileStat(path=f"docs/{label}.md", additions=1, deletions=1),),
            base_ir=base,
            head_ir=head,
            governance_mode=mode,
        )
    )
    git_range = _range((GitFileStat(path=f"docs/{label}.md", additions=1, deletions=1),))
    md = render_wedge_markdown_sections(
        git_range=git_range,
        trace_delta=None,
        materiality=decision,
        delta_svgs=(art,),
        svg_filenames={art.view_id: f"{label}.svg"},
    )
    assert find_subjective_verdict_terms(md) == ()
    assert find_subjective_verdict_terms(decision.model_dump_json()) == ()
    # All forbidden terms remain detectable in plain text (guard is not a no-op).
    assert find_subjective_verdict_terms(" ".join(FORBIDDEN_VERDICT_TERMS)) == tuple(
        sorted(FORBIDDEN_VERDICT_TERMS)
    )


# --------------------------------------------------------------------------------------
# Property 5: backward compatibility of execute_diff / PrDiffSummary
# --------------------------------------------------------------------------------------


@given(drop_edge=st.booleans(), has_base=st.booleans(), as_positional=st.booleans())
@_SETTINGS
def test_fuzz_execute_diff_backward_compatible_and_json_roundtrip(
    drop_edge: bool, has_base: bool, as_positional: bool
) -> None:
    """Pre-wedge `DiffOptions` calls keep their output: no wedge fields, lossless JSON."""
    head_graph = _graph(
        {k: v.kind for k, v in _BASE_GRAPH.nodes.items()},
        () if drop_edge else tuple((e.source, e.target) for e in _BASE_GRAPH.edges),
    )
    spec = _all_view_spec()
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        base_file, head_file, spec_file = tmp / "b.json", tmp / "h.json", tmp / "s.yaml"
        base_file.write_text(_BASE_GRAPH.model_dump_json(), encoding="utf-8")
        head_file.write_text(head_graph.model_dump_json(), encoding="utf-8")
        spec_file.write_text(dump_curation_spec_yaml(spec), encoding="utf-8")
        base_path = base_file if has_base else None
        options = (
            DiffOptions(base_path, head_file, spec_file)
            if as_positional
            else DiffOptions(base_path=base_path, head_path=head_file, spec_path=spec_file)
        )
        summary = execute_diff(options)
        legacy = compute_pr_regression_diff(
            _BASE_GRAPH if has_base else None,
            head_graph,
            spec,
            base_unavailable_reason=None if has_base else "--base was not provided",
        )
        assert summary == legacy
        assert summary.git_range is None
        assert summary.trace_delta is None
        assert summary.materiality is None
        assert summary.suppressed is False
        assert summary.delta_svgs == ()
        assert "### Git Range & Files" not in summary.markdown_report
        assert PrDiffSummary.model_validate_json(summary.model_dump_json()) == summary
        assert summary.base_available is has_base

        gone = _RUNNER.invoke(
            app, ["diff", "--head", str(tmp / "gone.json"), "--spec", str(spec_file)]
        )
        assert gone.exit_code == EXIT_USAGE_ERROR
        missing_base = _RUNNER.invoke(
            app,
            ["diff", "--head", str(head_file), "--base", str(tmp / "does-not-exist.json"),
             "--spec", str(spec_file)],
        )  # fmt: skip
        assert missing_base.exit_code in {EXIT_CLEAN, EXIT_LINT_OR_DRIFT}
        assert "could not be loaded" in missing_base.stderr
        assert "Base comparison unavailable" in missing_base.stdout
