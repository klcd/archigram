"""Property-based Hypothesis fuzz tests for .dot, compiled diagram, and SVG guardrails."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from typer.testing import CliRunner

from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    PruneLeavesRule,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import EXIT_LINT_OR_DRIFT, app
from archigram.entrypoints.cli.guardrails import (
    EXIT_CLEAN,
    EXIT_USAGE_ERROR,
    EXIT_VIOLATION,
    DotGuardrailPolicy,
    GuardrailReport,
    GuardrailViolationKind,
    UnsafeRepoPathError,
    collect_git_changed_paths,
    dump_guardrail_policy_yaml,
    evaluate_changed_paths,
    guardrails_app,
    matches_path_glob,
    normalize_repo_path,
    parse_guardrail_policy_yaml,
    resolve_override_flags,
    verify_svg_companion_hashes,
)

_RUNNER = CliRunner()
_SEG = st.from_regex(r"^[a-z][a-z0-9_]{1,10}$", fullmatch=True)
_DIAGRAM_EXT = st.sampled_from([".mmd", ".d2", ".puml", ".c4", ".dot", ".svg", ".overflow.md"])
_SAFE_TEXT = st.from_regex(r"^[A-Za-z0-9 _.:=>\n-]{4,80}$", fullmatch=True)


_GIT_OVERRIDE_ENV_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


def _run_git(repo_dir: Path, args: list[str]) -> None:
    git_bin = shutil.which("git")
    assert git_bin is not None
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_OVERRIDE_ENV_VARS}
    proc = subprocess.run(  # noqa: S603
        [git_bin, *args],
        cwd=repo_dir,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"


@given(
    segments=st.lists(_SEG, min_size=1, max_size=4),
    use_dot_prefix=st.booleans(),
    use_backslash=st.booleans(),
    insert_parent_hop=st.booleans(),
)
@settings(max_examples=40, deadline=None)
def test_fuzz_path_normalization_idempotent_and_safe(
    segments: list[str],
    use_dot_prefix: bool,
    use_backslash: bool,
    insert_parent_hop: bool,
) -> None:
    """Valid repo-relative paths normalize idempotently across separators and internal hops."""
    raw_segs = list(segments)
    if insert_parent_hop:
        raw_segs = [*raw_segs[:-1], "scratch_hop", "..", raw_segs[-1]]
    if use_dot_prefix:
        raw_segs = [".", *raw_segs]
    sep = "\\" if use_backslash else "/"
    raw_path = sep.join(raw_segs)
    expected = "/".join(segments)

    normalized = normalize_repo_path(raw_path)
    assert normalized == expected
    assert normalize_repo_path(normalized) == expected


@given(
    bad_kind=st.sampled_from(
        ["escape_root", "nested_escape", "abs_posix", "drive", "nul", "empty"]
    ),
    seg=_SEG,
)
@settings(max_examples=30, deadline=None)
def test_fuzz_unsafe_traversal_and_absolute_paths_always_blocked(
    bad_kind: str,
    seg: str,
) -> None:
    """Root-escaping traversals, absolute paths, and NUL paths are always UNSAFE_PATH."""
    if bad_kind == "escape_root":
        bad_path = f"../{seg}.dot"
    elif bad_kind == "nested_escape":
        bad_path = f"{seg}/../../{seg}.dot"
    elif bad_kind == "abs_posix":
        bad_path = f"/etc/{seg}.dot"
    elif bad_kind == "drive":
        bad_path = f"C:\\{seg}.dot"
    elif bad_kind == "nul":
        bad_path = f"{seg}\x00.dot"
    else:
        bad_path = "   "

    with pytest.raises(UnsafeRepoPathError):
        normalize_repo_path(bad_path)

    permissive_policy = DotGuardrailPolicy(allow_globs=("**",))
    report = evaluate_changed_paths(
        [bad_path],
        permissive_policy,
        allow_direct_dot=True,
        allow_compiled_outputs=True,
        allow_contract_edits=True,
    )
    assert not report.passed
    assert len(report.violations) == 1
    assert report.violations[0].kind is GuardrailViolationKind.UNSAFE_PATH


@given(
    prefix_segs=st.lists(_SEG, min_size=0, max_size=3),
    stem=_SEG,
    allow_direct_dot=st.booleans(),
    allow_compiled=st.booleans(),
)
@settings(max_examples=40, deadline=None)
def test_fuzz_dot_protection_and_allowlist_anti_bypass(
    prefix_segs: list[str],
    stem: str,
    allow_direct_dot: bool,
    allow_compiled: bool,
) -> None:
    """`.dot` inputs are blocked unless overridden; `allow_globs` cannot be bypassed by `..`."""
    input_dot = "/".join([*prefix_segs, f"{stem}.dot"])
    docs_dot = f"docs/{'/'.join([*prefix_segs, f'{stem}.dot'])}"
    allowed_fixture = f"tests/fixtures/{stem}.dot"
    traversal_bypass = f"tests/fixtures/../../{stem}.dot"

    policy = DotGuardrailPolicy(allow_globs=("tests/fixtures/**",))
    report = evaluate_changed_paths(
        [input_dot, docs_dot, allowed_fixture, traversal_bypass],
        policy,
        allow_direct_dot=allow_direct_dot,
        allow_compiled_outputs=allow_compiled,
    )

    assert allowed_fixture in report.allowed_paths
    kinds_by_path = {v.path: v.kind for v in report.violations}

    if allow_direct_dot:
        assert f"{stem}.dot" not in kinds_by_path
        assert input_dot in report.allowed_paths
    else:
        assert kinds_by_path[input_dot] is GuardrailViolationKind.DIRECT_DOT_EDIT
        assert kinds_by_path[f"{stem}.dot"] is GuardrailViolationKind.DIRECT_DOT_EDIT

    if allow_compiled:
        assert docs_dot in report.allowed_paths
    else:
        assert kinds_by_path[docs_dot] is GuardrailViolationKind.COMPILED_DIAGRAM_EDIT


@given(
    sub_dir=_SEG,
    stem=_SEG,
    ext=_DIAGRAM_EXT,
    allow_compiled=st.booleans(),
    allow_contract=st.booleans(),
    has_sync_markers=st.booleans(),
)
@settings(max_examples=35, deadline=None)
def test_fuzz_compiled_outputs_contracts_and_markdown_sync_markers(
    sub_dir: str,
    stem: str,
    ext: str,
    allow_compiled: bool,
    allow_contract: bool,
    has_sync_markers: bool,
) -> None:
    """Compiled outputs, contracts, and marker-managed Markdown docs obey policy overrides."""
    compiled_rel = f"docs/{sub_dir}/{stem}{ext}"
    contract_rel = f"docs/{sub_dir}/{stem}-views.yaml"
    md_rel = f"docs/{sub_dir}/{stem}.md"
    code_rel = f"src/{sub_dir}/{stem}.py"

    with tempfile.TemporaryDirectory() as tmp_str:
        repo_root = Path(tmp_str)
        md_file = repo_root / md_rel
        md_file.parent.mkdir(parents=True, exist_ok=True)
        md_body = (
            f"# Guide\n<!-- archigram:start {stem} -->\n```mermaid\ngraph LR\n```\n"
            f"<!-- archigram:end {stem} -->\n"
            if has_sync_markers
            else f"# Plain Prose\nNo managed blocks in {stem}.\n"
        )
        md_file.write_text(md_body, encoding="utf-8")

        report = evaluate_changed_paths(
            [compiled_rel, contract_rel, md_rel, code_rel],
            DotGuardrailPolicy(),
            allow_compiled_outputs=allow_compiled,
            allow_contract_edits=allow_contract,
            repo_root=repo_root,
        )

    assert code_rel in report.allowed_paths
    kinds_by_path = {v.path: v.kind for v in report.violations}
    assert (compiled_rel in kinds_by_path) is (not allow_compiled)
    if not allow_compiled:
        assert kinds_by_path[compiled_rel] is GuardrailViolationKind.COMPILED_DIAGRAM_EDIT

    assert (contract_rel in kinds_by_path) is (not allow_contract)
    if not allow_contract:
        assert kinds_by_path[contract_rel] is GuardrailViolationKind.CURATION_CONTRACT_EDIT

    expect_md_block = has_sync_markers and not allow_compiled
    assert (md_rel in kinds_by_path) is expect_md_block
    if expect_md_block:
        assert kinds_by_path[md_rel] is GuardrailViolationKind.MARKDOWN_SYNC_EDIT


@given(
    dot_glob_stem=_SEG,
    allow_stem=_SEG,
)
@settings(max_examples=25, deadline=None)
def test_fuzz_policy_yaml_roundtrip_and_invalid_policy_rejected(
    dot_glob_stem: str,
    allow_stem: str,
) -> None:
    """Guardrail policy YAML serialization roundtrips cleanly and rejects invalid specs."""
    policy = DotGuardrailPolicy(
        dot_globs=(f"{dot_glob_stem}/**/*.dot",),
        allow_globs=(f"tests/{allow_stem}/**",),
    )
    dumped = dump_guardrail_policy_yaml(policy)
    reparsed = parse_guardrail_policy_yaml(dumped)
    assert reparsed == policy
    assert matches_path_glob(f"{dot_glob_stem}/nested/a.dot", policy.dot_globs[0])
    assert not matches_path_glob(f"other/{dot_glob_stem}/a.dot", policy.dot_globs[0])

    with pytest.raises(ValidationError):
        DotGuardrailPolicy.model_validate({"unknown_key": True})
    with pytest.raises(ValidationError):
        DotGuardrailPolicy.model_validate({"dot_globs": ["../evil/*.dot"]})


@given(
    stem=_SEG,
    source_body=_SAFE_TEXT,
    tamper_mode=st.sampled_from(
        ["clean", "source_drift", "hash_mismatch", "missing_tag", "dual_tag", "missing_source"]
    ),
)
@settings(max_examples=30, deadline=None)
def test_fuzz_svg_companion_hash_provenance_and_cli(
    stem: str,
    source_body: str,
    tamper_mode: str,
) -> None:
    """SVG companion hash checks pass iff `archigram-source-sha256` matches source bytes."""
    with tempfile.TemporaryDirectory() as tmp_str:
        out_dir = Path(tmp_str)
        src_path = out_dir / f"{stem}.d2"
        svg_path = out_dir / f"{stem}.d2.svg"
        src_path.write_text(source_body, encoding="utf-8")
        src_sha = hashlib.sha256(source_body.encode("utf-8")).hexdigest()

        tag_ok = f"<!-- archigram-source-sha256: {src_sha} -->"
        if tamper_mode == "clean":
            svg_text = f'<svg xmlns="http://www.w3.org/2000/svg">{tag_ok}</svg>'
        elif tamper_mode == "source_drift":
            svg_text = f'<svg xmlns="http://www.w3.org/2000/svg">{tag_ok}</svg>'
            src_path.write_text(f"{source_body}\n# hand edit", encoding="utf-8")
        elif tamper_mode == "hash_mismatch":
            bad_sha = ("0" if src_sha[0] != "0" else "1") + src_sha[1:]
            svg_text = (
                f'<svg xmlns="http://www.w3.org/2000/svg">'
                f"<!-- archigram-source-sha256: {bad_sha} --></svg>"
            )
        elif tamper_mode == "missing_tag":
            svg_text = '<svg xmlns="http://www.w3.org/2000/svg"><rect /></svg>'
        elif tamper_mode == "dual_tag":
            bad_sha = ("f" if src_sha[0] != "f" else "e") + src_sha[1:]
            svg_text = (
                f'<svg xmlns="http://www.w3.org/2000/svg">'
                f"{tag_ok}"
                f"<!-- archigram-source-sha256: {bad_sha} --></svg>"
            )
        else:
            svg_text = f'<svg xmlns="http://www.w3.org/2000/svg">{tag_ok}</svg>'
            src_path.unlink()

        svg_path.write_text(svg_text, encoding="utf-8")
        report = verify_svg_companion_hashes(out_dir)
        cli_res = _RUNNER.invoke(
            guardrails_app,
            ["check-svg-hashes", str(out_dir), "--json"],
        )

        if tamper_mode == "clean":
            assert report.passed
            assert cli_res.exit_code == EXIT_CLEAN
        else:
            assert not report.passed
            assert cli_res.exit_code == EXIT_VIOLATION
            expected_kind = {
                "source_drift": GuardrailViolationKind.SVG_HASH_MISMATCH,
                "hash_mismatch": GuardrailViolationKind.SVG_HASH_MISMATCH,
                "dual_tag": GuardrailViolationKind.SVG_HASH_MISMATCH,
                "missing_tag": GuardrailViolationKind.SVG_HASH_MISSING,
                "missing_source": GuardrailViolationKind.SVG_SOURCE_MISSING,
            }[tamper_mode]
            assert report.violations[0].kind is expected_kind


@given(pkg=_SEG, view_id=_SEG)
@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
def test_fuzz_apply_check_output_drift_contract_intact(pkg: str, view_id: str) -> None:
    """Verify `archigram apply --check` continues failing with exit code 1 on output drift."""
    with tempfile.TemporaryDirectory() as tmp_str:
        root = Path(tmp_str)
        pkg_dir = root / pkg
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text(
            "from .core import Engine\n__all__ = ['Engine']\n", encoding="utf-8"
        )
        (pkg_dir / "core.py").write_text(
            "class Engine:\n    def run(self) -> int:\n        return 1\n", encoding="utf-8"
        )
        spec = CurationSpecV1(
            global_abstractions=(
                PruneLeavesRule(id="prune_init", node_id_globs=(pkg,), direction="both"),
            ),
            views=(
                DiagramViewSpec(
                    id=view_id,
                    title="Drift Check View",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.MERMAID,
                    invariants=ViewInvariants(
                        node_budget=BudgetRange(min_count=1, max_count=20),
                        edge_budget_max=40,
                    ),
                ),
            ),
        )
        spec_path = root / "diagram-views.yaml"
        spec_path.write_text(dump_curation_spec_yaml(spec), encoding="utf-8")
        out_dir = root / "out"

        res_apply = _RUNNER.invoke(
            app, ["apply", str(pkg_dir), "--spec", str(spec_path), "--out-dir", str(out_dir)]
        )
        assert res_apply.exit_code == EXIT_CLEAN, res_apply.output

        res_clean = _RUNNER.invoke(
            app,
            ["apply", str(pkg_dir), "--spec", str(spec_path), "--out-dir", str(out_dir), "--check"],
        )
        assert res_clean.exit_code == EXIT_CLEAN, res_clean.output

        mmd_path = out_dir / f"{view_id}.mmd"
        mmd_path.write_text(
            mmd_path.read_text(encoding="utf-8") + "\n%% drifted\n", encoding="utf-8"
        )
        res_drift = _RUNNER.invoke(
            app,
            ["apply", str(pkg_dir), "--spec", str(spec_path), "--out-dir", str(out_dir), "--check"],
        )
        assert res_drift.exit_code == EXIT_LINT_OR_DRIFT


@given(stem=_SEG, block_dot=st.booleans())
@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
def test_fuzz_git_staged_collection_and_guardrails_cli_check_paths(
    stem: str,
    block_dot: bool,
) -> None:
    """`collect_git_changed_paths` and `guardrails_app check-paths` inspect git staged edits."""
    with tempfile.TemporaryDirectory() as tmp_str:
        repo_dir = Path(tmp_str)
        _run_git(repo_dir, ["init", "-q"])
        _run_git(repo_dir, ["config", "user.email", "fuzz@archigram.local"])
        _run_git(repo_dir, ["config", "user.name", "Fuzz Runner"])

        py_file = repo_dir / f"{stem}.py"
        py_file.write_text("x = 1\n", encoding="utf-8")
        _run_git(repo_dir, ["add", py_file.name])
        _run_git(repo_dir, ["commit", "-q", "-m", "chore: seed"])

        if block_dot:
            dot_file = repo_dir / f"{stem}.dot"
            dot_file.write_text("digraph G { a -> b; }\n", encoding="utf-8")
            _run_git(repo_dir, ["add", dot_file.name])
            expected_staged = (dot_file.name,)
        else:
            py_file.write_text("x = 2\n", encoding="utf-8")
            _run_git(repo_dir, ["add", py_file.name])
            expected_staged = (py_file.name,)

        staged_paths = collect_git_changed_paths(repo_dir, staged=True)
        assert staged_paths == expected_staged

        # Hermetic: a developer-level ARCHIGRAM_ALLOW_DOT_EDIT override must not leak in.
        cli_res = _RUNNER.invoke(
            guardrails_app,
            ["check-paths", "--repo-root", str(repo_dir), "--json"],
            env={"ARCHIGRAM_ALLOW_DOT_EDIT": None},
        )
        parsed = GuardrailReport.model_validate_json(cli_res.stdout)
        if block_dot:
            assert cli_res.exit_code == EXIT_VIOLATION
            assert not parsed.passed
            assert parsed.violations[0].kind is GuardrailViolationKind.DIRECT_DOT_EDIT

            override_res = _RUNNER.invoke(
                guardrails_app,
                ["check-paths", "--repo-root", str(repo_dir), "--allow-dot-edit", "--json"],
            )
            assert override_res.exit_code == EXIT_CLEAN
        else:
            assert cli_res.exit_code == EXIT_CLEAN
            assert parsed.passed

        bad_ref_res = _RUNNER.invoke(
            guardrails_app,
            ["check-paths", "--repo-root", str(repo_dir), "--base", "--upload-pack=evil"],
        )
        assert bad_ref_res.exit_code == EXIT_USAGE_ERROR


@given(
    env_dot=st.booleans(),
    env_compiled=st.booleans(),
    env_contract=st.booleans(),
)
@settings(max_examples=16, deadline=None)
def test_fuzz_env_override_resolution(
    env_dot: bool,
    env_compiled: bool,
    env_contract: bool,
) -> None:
    """Policy environment variable overrides resolve cleanly via `resolve_override_flags`."""
    policy = DotGuardrailPolicy()
    mp = pytest.MonkeyPatch()
    try:
        if env_dot:
            mp.setenv(policy.allow_dot_env_var, "1")
        else:
            mp.delenv(policy.allow_dot_env_var, raising=False)
        if env_compiled:
            mp.setenv(policy.allow_compiled_env_var, "1")
        else:
            mp.delenv(policy.allow_compiled_env_var, raising=False)
        if env_contract:
            mp.setenv(policy.allow_contract_env_var, "1")
        else:
            mp.delenv(policy.allow_contract_env_var, raising=False)

        resolved = resolve_override_flags(policy)
        assert resolved.allow_direct_dot is env_dot
        assert resolved.allow_compiled_outputs is env_compiled
        assert resolved.allow_contract_edits is env_contract
    finally:
        mp.undo()
