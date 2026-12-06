"""Guardrail policy, path protection, and SVG provenance verification for hooks and CI."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

if TYPE_CHECKING:
    from collections.abc import Iterable

EXIT_CLEAN = 0
EXIT_VIOLATION = 1
EXIT_USAGE_ERROR = 2

ENV_ALLOW_DOT_EDIT = "ARCHIGRAM_ALLOW_DOT_EDIT"
ENV_ALLOW_COMPILED_EDIT = "ARCHIGRAM_ALLOW_COMPILED_EDIT"
ENV_ALLOW_CONTRACT_EDIT = "ARCHIGRAM_ALLOW_CONTRACT_EDIT"

_TYPER_RUNTIME_TYPES = (Path,)

_SVG_SOURCE_SHA_RE = re.compile(r"<!--\s*archigram-source-sha256:\s*([0-9a-fA-F]{64})\s*-->")
_MARKDOWN_SYNC_MARKER_RE = re.compile(r"<!--\s*archigram:start\s+[^\s>]+\s*-->")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@^{}~-]+$")
_COMPANION_SOURCE_EXTENSIONS = (".d2", ".dot", ".mmd", ".puml", ".c4")

_REMEDIATION_DOT = (
    "Do not hand-edit committed .dot topology files. Prefer direct source/SCIP/OTLP extraction "
    "(e.g. `archigram apply src/...`) and curate views via `archigram curate` or `archigram mcp`."
)
_REMEDIATION_COMPILED = (
    "Do not hand-edit compiled diagram outputs. Regenerate deterministically with "
    "`archigram apply ...` (or `just docs`) and verify via `archigram apply --check`."
)
_REMEDIATION_CONTRACT = (
    "Modify *-views.yaml and invariant lockfiles through `archigram curate` or `archigram mcp`, "
    "and verify contracts with `check-invariants` / `archigram lint`."
)
_REMEDIATION_MARKDOWN = (
    "Do not hand-edit inside `<!-- archigram:start ... -->` blocks. Sync inline diagrams via "
    "`archigram apply --sync-md ...` (or `just docs`)."
)
_REMEDIATION_SVG = (
    "Regenerate companion SVG files via `archigram apply` / `archigram triage` (or `just docs`) "
    "so `archigram-source-sha256` matches the compiled diagram source."
)

guardrails_app = typer.Typer(
    name="guardrails",
    help="Enforce .dot source, compiled diagram, contract, and SVG provenance guardrails.",
    add_completion=False,
    no_args_is_help=True,
)


class UnsafeRepoPathError(ValueError):
    """Raised when a path escapes repository bounds or contains unsafe characters."""


class GuardrailViolationKind(StrEnum):
    """Machine-readable classification for guardrail violations."""

    DIRECT_DOT_EDIT = "direct_dot_edit"
    COMPILED_DIAGRAM_EDIT = "compiled_diagram_edit"
    CURATION_CONTRACT_EDIT = "curation_contract_edit"
    MARKDOWN_SYNC_EDIT = "markdown_sync_edit"
    SVG_HASH_MISMATCH = "svg_hash_mismatch"
    SVG_HASH_MISSING = "svg_hash_missing"
    SVG_SOURCE_MISSING = "svg_source_missing"
    UNSAFE_PATH = "unsafe_path"


def _validate_glob_tuple(patterns: tuple[str, ...]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in patterns:
        norm = raw.replace("\\", "/").strip()
        if not norm or "\x00" in norm:
            msg = f"Invalid empty or NUL-containing guardrail glob: {raw!r}"
            raise ValueError(msg)
        if norm.startswith("/") or _WINDOWS_DRIVE_RE.match(norm):
            msg = f"Guardrail glob must be repository-relative: {raw!r}"
            raise ValueError(msg)
        segs = [seg for seg in norm.split("/") if seg not in {"", "."}]
        if not segs or ".." in segs:
            msg = f"Guardrail glob must not contain '..' traversal or empty segments: {raw!r}"
            raise ValueError(msg)
        cleaned.append("/".join(segs))
    return tuple(cleaned)


class DotGuardrailPolicy(BaseModel):
    """Configurable guardrail policy protecting .dot inputs, compiled outputs, and specs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    dot_globs: tuple[str, ...] = ("**/*.dot",)
    compiled_diagram_globs: tuple[str, ...] = (
        "docs/**/*.mmd",
        "docs/**/*.d2",
        "docs/**/*.puml",
        "docs/**/*.c4",
        "docs/**/*.dot",
        "docs/**/*.svg",
        "docs/**/*.html",
        "docs/**/*.overflow.md",
    )
    markdown_sync_globs: tuple[str, ...] = ("docs/**/*.md",)
    curation_contract_globs: tuple[str, ...] = (
        "**/*-views.yaml",
        "**/*invariants.lock.json",
        "**/*.invariants.lock",
    )
    allow_globs: tuple[str, ...] = ()
    allow_dot_env_var: str = ENV_ALLOW_DOT_EDIT
    allow_compiled_env_var: str = ENV_ALLOW_COMPILED_EDIT
    allow_contract_env_var: str = ENV_ALLOW_CONTRACT_EDIT

    @field_validator(
        "dot_globs",
        "compiled_diagram_globs",
        "markdown_sync_globs",
        "curation_contract_globs",
        "allow_globs",
    )
    @classmethod
    def _check_globs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_glob_tuple(value)


ArtifactGuardrailPolicy = DotGuardrailPolicy


class GuardrailViolation(BaseModel):
    """Single actionable guardrail violation reported by path or SVG provenance checks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    kind: GuardrailViolationKind
    matched_glob: str | None = None
    message: str
    remediation: str


class GuardrailReport(BaseModel):
    """Deterministic evaluation result across changed repository paths."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    checked_paths: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    violations: tuple[GuardrailViolation, ...] = ()


class SvgHashCheckEntry(BaseModel):
    """Provenance check result for a single companion SVG file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    svg_path: str
    source_path: str | None = None
    expected_sha256: str | None = None
    found_sha256: str | None = None
    valid: bool
    kind: GuardrailViolationKind | None = None
    message: str


class SvgHashReport(BaseModel):
    """Aggregated SVG companion `archigram-source-sha256` verification report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    entries: tuple[SvgHashCheckEntry, ...] = ()
    violations: tuple[GuardrailViolation, ...] = ()


@dataclass(frozen=True, slots=True)
class EvaluationOverrides:
    """Explicit override flags controlling whether protected classes may be modified."""

    allow_direct_dot: bool = False
    allow_compiled_outputs: bool = False
    allow_contract_edits: bool = False


@dataclass(frozen=True, slots=True)
class CheckPathsOptions:
    """Options for running CLI path + SVG provenance checks."""

    repo_root: Path = Path(".")
    policy_path: Path | None = None
    staged: bool = True
    base_ref: str | None = None
    head_ref: str | None = None
    allow_dot_edit: bool = False
    allow_compiled: bool = False
    allow_contract_edit: bool = False
    verify_svg_hashes: bool = True


def parse_guardrail_policy_yaml(raw_yaml: str) -> DotGuardrailPolicy:
    """Parse and strictly validate a YAML string into a `DotGuardrailPolicy`."""
    loaded = yaml.safe_load(raw_yaml)
    if loaded is None:
        return DotGuardrailPolicy()
    if not isinstance(loaded, dict):
        msg = "Guardrail policy YAML root must be a mapping."
        raise ValueError(msg)
    return DotGuardrailPolicy.model_validate(loaded)


def dump_guardrail_policy_yaml(policy: DotGuardrailPolicy) -> str:
    """Serialize a `DotGuardrailPolicy` deterministically to YAML."""
    payload = policy.model_dump(mode="json")
    return yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)


def load_guardrail_policy(policy_path: Path | None) -> DotGuardrailPolicy:
    """Load `DotGuardrailPolicy` from YAML file, or return defaults when None."""
    if policy_path is None:
        return DotGuardrailPolicy()
    if not policy_path.is_file():
        msg = f"Guardrail policy file not found: {policy_path}"
        raise FileNotFoundError(msg)
    return parse_guardrail_policy_yaml(policy_path.read_text(encoding="utf-8"))


def normalize_repo_path(raw_path: str) -> str:
    """Normalize a repository-relative path to POSIX segments while blocking root escapes."""
    if not raw_path or not raw_path.strip() or "\x00" in raw_path:
        msg = f"Empty or NUL-containing path is not allowed: {raw_path!r}"
        raise UnsafeRepoPathError(msg)
    posix_raw = raw_path.strip().replace("\\", "/")
    if posix_raw.startswith("/") or _WINDOWS_DRIVE_RE.match(posix_raw):
        msg = f"Absolute or drive-qualified path is outside repo-relative scope: {raw_path!r}"
        raise UnsafeRepoPathError(msg)

    stack: list[str] = []
    for seg in posix_raw.split("/"):
        if seg in {"", "."}:
            continue
        if seg == "..":
            if not stack:
                msg = f"Path traversal escapes repository root: {raw_path!r}"
                raise UnsafeRepoPathError(msg)
            stack.pop()
        else:
            stack.append(seg)
    if not stack:
        msg = f"Path resolves to empty repository root: {raw_path!r}"
        raise UnsafeRepoPathError(msg)
    return "/".join(stack)


@lru_cache(maxsize=1024)
def _match_segments(path_segs: tuple[str, ...], pat_segs: tuple[str, ...]) -> bool:
    p_len = len(pat_segs)
    s_len = len(path_segs)
    dp = [[False] * (s_len + 1) for _ in range(p_len + 1)]
    dp[0][0] = True
    for pi in range(1, p_len + 1):
        if pat_segs[pi - 1] == "**":
            dp[pi][0] = dp[pi - 1][0]
    for pi in range(1, p_len + 1):
        pat_seg = pat_segs[pi - 1]
        for si in range(1, s_len + 1):
            if pat_seg == "**":
                dp[pi][si] = dp[pi - 1][si] or dp[pi][si - 1]
            elif fnmatchcase(path_segs[si - 1], pat_seg):
                dp[pi][si] = dp[pi - 1][si - 1]
    return dp[p_len][s_len]


def matches_path_glob(normalized_path: str, pattern: str) -> bool:
    """Match a normalized POSIX relative path against a segment-aware glob (`**` = 0+ dirs)."""
    norm_pat = normalize_repo_path(pattern)
    return _match_segments(tuple(normalized_path.split("/")), tuple(norm_pat.split("/")))


def _first_matching_glob(normalized_path: str, patterns: Iterable[str]) -> str | None:
    for pattern in patterns:
        if matches_path_glob(normalized_path, pattern):
            return pattern
    return None


def _file_has_markdown_sync_markers(repo_root: Path | None, normalized_path: str) -> bool:
    if repo_root is None:
        return False
    candidate = (repo_root / normalized_path).resolve()
    resolved_root = repo_root.resolve()
    if not candidate.is_relative_to(resolved_root) or not candidate.is_file():
        return False
    try:
        content = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return _MARKDOWN_SYNC_MARKER_RE.search(content) is not None


def _classify_protected_path(
    norm_path: str,
    policy: DotGuardrailPolicy,
    overrides: EvaluationOverrides,
    repo_root: Path | None,
) -> GuardrailViolation | None:
    rules: tuple[
        tuple[tuple[str, ...], bool, GuardrailViolationKind, str, str, bool],
        ...,
    ] = (
        (
            policy.compiled_diagram_globs,
            overrides.allow_compiled_outputs,
            GuardrailViolationKind.COMPILED_DIAGRAM_EDIT,
            f"Direct modification of compiled diagram artifact '{norm_path}' is blocked.",
            _REMEDIATION_COMPILED,
            False,
        ),
        (
            policy.dot_globs,
            overrides.allow_direct_dot,
            GuardrailViolationKind.DIRECT_DOT_EDIT,
            f"Direct edit to protected .dot topology input '{norm_path}' is blocked.",
            _REMEDIATION_DOT,
            False,
        ),
        (
            policy.curation_contract_globs,
            overrides.allow_contract_edits,
            GuardrailViolationKind.CURATION_CONTRACT_EDIT,
            f"Direct edit to curation/invariant contract '{norm_path}' is flagged.",
            _REMEDIATION_CONTRACT,
            False,
        ),
        (
            policy.markdown_sync_globs,
            overrides.allow_compiled_outputs,
            GuardrailViolationKind.MARKDOWN_SYNC_EDIT,
            (
                f"Markdown file '{norm_path}' contains managed archigram sync blocks; "
                "regenerate via --sync-md instead of direct editing."
            ),
            _REMEDIATION_MARKDOWN,
            True,
        ),
    )
    for globs, allowed, kind, message, remediation, require_sync_markers in rules:
        matched = _first_matching_glob(norm_path, globs)
        if matched is None:
            continue
        if require_sync_markers and not _file_has_markdown_sync_markers(repo_root, norm_path):
            continue
        return (
            None
            if allowed
            else GuardrailViolation(
                path=norm_path,
                kind=kind,
                matched_glob=matched,
                message=message,
                remediation=remediation,
            )
        )
    return None


def evaluate_changed_paths(
    changed_paths: Iterable[str],
    policy: DotGuardrailPolicy | None = None,
    *,
    allow_direct_dot: bool = False,
    allow_compiled_outputs: bool = False,
    allow_contract_edits: bool = False,
    repo_root: Path | None = None,
) -> GuardrailReport:
    """Evaluate changed paths deterministically against a `DotGuardrailPolicy`."""
    active_policy = policy if policy is not None else DotGuardrailPolicy()
    overrides = EvaluationOverrides(
        allow_direct_dot=allow_direct_dot,
        allow_compiled_outputs=allow_compiled_outputs,
        allow_contract_edits=allow_contract_edits,
    )
    checked: list[str] = []
    allowed: list[str] = []
    violations: list[GuardrailViolation] = []
    seen_normalized: set[str] = set()

    for raw_path in changed_paths:
        try:
            norm_path = normalize_repo_path(raw_path)
        except UnsafeRepoPathError as exc:
            checked.append(raw_path)
            violations.append(
                GuardrailViolation(
                    path=raw_path,
                    kind=GuardrailViolationKind.UNSAFE_PATH,
                    message=str(exc),
                    remediation="Supply a safe repository-relative path without '..' escapes.",
                )
            )
            continue

        if norm_path in seen_normalized:
            continue
        seen_normalized.add(norm_path)
        checked.append(norm_path)

        if _first_matching_glob(norm_path, active_policy.allow_globs) is not None:
            allowed.append(norm_path)
            continue

        violation = _classify_protected_path(norm_path, active_policy, overrides, repo_root)
        if violation is not None:
            violations.append(violation)
        else:
            allowed.append(norm_path)

    return GuardrailReport(
        passed=not violations,
        checked_paths=tuple(checked),
        allowed_paths=tuple(allowed),
        violations=tuple(violations),
    )


def _validate_git_ref(ref_value: str) -> str:
    cleaned = ref_value.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or "\x00" in cleaned
        or not _SAFE_GIT_REF_RE.fullmatch(cleaned)
    ):
        msg = f"Unsafe or malformed git ref: {ref_value!r}"
        raise ValueError(msg)
    return cleaned


_GIT_OVERRIDE_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)


def _resolve_repo_git_dir(repo_root: Path) -> Path | None:
    marker = repo_root / ".git"
    if marker.is_dir():
        return marker.resolve()
    if marker.is_file():
        first_line = marker.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        if first_line.startswith("gitdir:"):
            raw_dir = first_line.removeprefix("gitdir:").strip()
            candidate = Path(raw_dir)
            return (
                candidate.resolve()
                if candidate.is_absolute()
                else (repo_root / candidate).resolve()
            )
    return None


def _git_subprocess_env(repo_root: Path) -> dict[str, str] | None:
    env_git_dir = os.environ.get("GIT_DIR")
    if not env_git_dir:
        return None
    own_git_dir = _resolve_repo_git_dir(repo_root)
    if own_git_dir is None:
        return None
    if Path(env_git_dir).resolve() == own_git_dir:
        return None
    return {k: v for k, v in os.environ.items() if k not in _GIT_OVERRIDE_ENV_VARS}


def collect_git_changed_paths(
    repo_root: Path,
    *,
    staged: bool = True,
    base_ref: str | None = None,
    head_ref: str | None = None,
) -> tuple[str, ...]:
    """Collect changed relative file paths from git using safe NUL-delimited argv execution."""
    git_bin = shutil.which("git")
    if git_bin is None:
        msg = "git executable was not found on PATH."
        raise RuntimeError(msg)

    argv = [git_bin, "diff", "--name-only", "-z"]
    if base_ref is not None:
        argv.append(_validate_git_ref(base_ref))
        if head_ref is not None:
            argv.append(_validate_git_ref(head_ref))
    elif staged:
        argv.append("--cached")
    argv.append("--")

    proc = subprocess.run(  # noqa: S603
        argv,
        cwd=repo_root,
        env=_git_subprocess_env(repo_root),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        msg = f"git diff failed (exit {proc.returncode}): {err_msg}"
        raise ValueError(msg)

    paths = sorted(
        {
            entry.decode("utf-8", errors="surrogateescape")
            for entry in proc.stdout.split(b"\x00")
            if entry
        }
    )
    return tuple(paths)


def _resolve_companion_source(svg_path: Path) -> Path | None:
    if not svg_path.name.lower().endswith(".svg"):
        return None
    stripped = svg_path.with_name(svg_path.name[:-4])
    if stripped.suffix.lower() in _COMPANION_SOURCE_EXTENSIONS or stripped.is_file():
        return stripped
    for ext in _COMPANION_SOURCE_EXTENSIONS:
        candidate = svg_path.with_suffix(ext)
        if candidate.is_file():
            return candidate
    return stripped


def _format_display_path(path: Path, repo_root: Path | None) -> str:
    if repo_root is None:
        return path.as_posix()
    resolved_root = repo_root.resolve()
    resolved_path = path.resolve()
    if resolved_path.is_relative_to(resolved_root):
        return resolved_path.relative_to(resolved_root).as_posix()
    return path.as_posix()


def verify_single_svg_hash(
    svg_path: Path,
    source_path: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> SvgHashCheckEntry:
    """Verify an SVG file embeds a matching `archigram-source-sha256` tag for its source."""
    display_svg = _format_display_path(svg_path, repo_root)
    if not svg_path.is_file():
        return SvgHashCheckEntry(
            svg_path=display_svg,
            valid=False,
            kind=GuardrailViolationKind.SVG_SOURCE_MISSING,
            message=f"SVG file does not exist: {display_svg}",
        )

    companion = source_path if source_path is not None else _resolve_companion_source(svg_path)
    display_src = _format_display_path(companion, repo_root) if companion is not None else None
    if companion is None or not companion.is_file():
        return SvgHashCheckEntry(
            svg_path=display_svg,
            source_path=display_src,
            valid=False,
            kind=GuardrailViolationKind.SVG_SOURCE_MISSING,
            message=f"Missing compiled companion source for SVG '{display_svg}': {display_src}",
        )

    expected_sha = hashlib.sha256(companion.read_bytes()).hexdigest()
    svg_text = svg_path.read_text(encoding="utf-8")
    found_tags = [tag.lower() for tag in _SVG_SOURCE_SHA_RE.findall(svg_text)]
    if "<svg" not in svg_text or not found_tags:
        return SvgHashCheckEntry(
            svg_path=display_svg,
            source_path=display_src,
            expected_sha256=expected_sha,
            valid=False,
            kind=GuardrailViolationKind.SVG_HASH_MISSING,
            message=f"SVG '{display_svg}' is missing '<svg' root or 'archigram-source-sha256' tag.",
        )

    unique_tags = sorted(set(found_tags))
    if len(unique_tags) != 1 or unique_tags[0] != expected_sha:
        return SvgHashCheckEntry(
            svg_path=display_svg,
            source_path=display_src,
            expected_sha256=expected_sha,
            found_sha256=unique_tags[0],
            valid=False,
            kind=GuardrailViolationKind.SVG_HASH_MISMATCH,
            message=(
                f"SVG '{display_svg}' provenance hash mismatch "
                f"(found {unique_tags[0][:12]}..., expected {expected_sha[:12]}...)."
            ),
        )

    return SvgHashCheckEntry(
        svg_path=display_svg,
        source_path=display_src,
        expected_sha256=expected_sha,
        found_sha256=unique_tags[0],
        valid=True,
        message=f"SVG '{display_svg}' matches source SHA-256 {expected_sha[:12]}...",
    )


def verify_svg_companion_hashes(
    target: Path,
    *,
    repo_root: Path | None = None,
) -> SvgHashReport:
    """Verify `archigram-source-sha256` provenance across a single SVG or directory tree."""
    if not target.exists():
        msg = f"SVG check target does not exist: {target}"
        raise FileNotFoundError(msg)

    svg_files = (
        [target]
        if target.is_file()
        else sorted(
            (p for p in target.rglob("*.svg") if p.is_file()),
            key=lambda p: p.as_posix(),
        )
    )
    entries = tuple(verify_single_svg_hash(svg_file, repo_root=repo_root) for svg_file in svg_files)
    violations = tuple(
        GuardrailViolation(
            path=entry.svg_path,
            kind=entry.kind or GuardrailViolationKind.SVG_HASH_MISMATCH,
            message=entry.message,
            remediation=_REMEDIATION_SVG,
        )
        for entry in entries
        if not entry.valid
    )
    return SvgHashReport(
        passed=not violations,
        entries=entries,
        violations=violations,
    )


def _merge_svg_checks_for_changed_paths(
    report: GuardrailReport,
    repo_root: Path,
) -> GuardrailReport:
    extra_violations: list[GuardrailViolation] = []
    for rel_path in report.allowed_paths:
        if not rel_path.lower().endswith(".svg"):
            continue
        svg_candidate = (repo_root / rel_path).resolve()
        if not svg_candidate.is_relative_to(repo_root.resolve()) or not svg_candidate.is_file():
            continue
        entry = verify_single_svg_hash(svg_candidate, repo_root=repo_root)
        if not entry.valid:
            extra_violations.append(
                GuardrailViolation(
                    path=entry.svg_path,
                    kind=entry.kind or GuardrailViolationKind.SVG_HASH_MISMATCH,
                    message=entry.message,
                    remediation=_REMEDIATION_SVG,
                )
            )
    if not extra_violations:
        return report
    combined = (*report.violations, *extra_violations)
    return report.model_copy(update={"passed": False, "violations": combined})


def resolve_override_flags(
    policy: DotGuardrailPolicy,
    *,
    allow_dot_edit: bool = False,
    allow_compiled: bool = False,
    allow_contract_edit: bool = False,
) -> EvaluationOverrides:
    """Resolve explicit CLI/function override flags together with policy environment vars."""
    return EvaluationOverrides(
        allow_direct_dot=allow_dot_edit or os.environ.get(policy.allow_dot_env_var) == "1",
        allow_compiled_outputs=allow_compiled
        or os.environ.get(policy.allow_compiled_env_var) == "1",
        allow_contract_edits=allow_contract_edit
        or os.environ.get(policy.allow_contract_env_var) == "1",
    )


def execute_check_paths(
    explicit_paths: Iterable[str] | None,
    options: CheckPathsOptions,
) -> GuardrailReport:
    """Execute path guardrail + optional changed-SVG provenance checks."""
    policy = load_guardrail_policy(options.policy_path)
    overrides = resolve_override_flags(
        policy,
        allow_dot_edit=options.allow_dot_edit,
        allow_compiled=options.allow_compiled,
        allow_contract_edit=options.allow_contract_edit,
    )
    paths_to_check = (
        tuple(explicit_paths)
        if explicit_paths is not None
        else collect_git_changed_paths(
            options.repo_root,
            staged=options.staged,
            base_ref=options.base_ref,
            head_ref=options.head_ref,
        )
    )
    report = evaluate_changed_paths(
        paths_to_check,
        policy,
        allow_direct_dot=overrides.allow_direct_dot,
        allow_compiled_outputs=overrides.allow_compiled_outputs,
        allow_contract_edits=overrides.allow_contract_edits,
        repo_root=options.repo_root,
    )
    if options.verify_svg_hashes:
        return _merge_svg_checks_for_changed_paths(report, options.repo_root)
    return report


def _emit_guardrail_report(report: GuardrailReport, *, output_json: bool) -> None:
    if output_json:
        typer.echo(report.model_dump_json(indent=2))
        return
    if report.passed:
        typer.echo(f"Guardrails OK ({len(report.checked_paths)} path(s) checked, 0 violations).")
        return
    typer.echo(f"Guardrail violations detected ({len(report.violations)}):", err=True)
    for violation in report.violations:
        typer.echo(f"  [{violation.kind.value}] {violation.path}: {violation.message}", err=True)
        typer.echo(f"    Remediation: {violation.remediation}", err=True)


def _emit_svg_report(report: SvgHashReport, *, output_json: bool) -> None:
    if output_json:
        typer.echo(report.model_dump_json(indent=2))
        return
    if report.passed:
        typer.echo(f"SVG provenance OK ({len(report.entries)} file(s) verified).")
        return
    typer.echo(f"SVG provenance verification failed ({len(report.violations)}):", err=True)
    for violation in report.violations:
        typer.echo(f"  [{violation.kind.value}] {violation.path}: {violation.message}", err=True)
        typer.echo(f"    Remediation: {violation.remediation}", err=True)


@guardrails_app.command("check-paths")
def check_paths_cmd(  # noqa: PLR0913, PLR0917
    paths: Annotated[
        list[str] | None,
        typer.Argument(help="Explicit repo-relative paths to check (defaults to git diff)."),
    ] = None,
    policy: Annotated[
        Path | None,
        typer.Option("--policy", "-p", help="Optional YAML path defining DotGuardrailPolicy."),
    ] = None,
    repo_root: Annotated[
        Path,
        typer.Option("--repo-root", help="Repository root for git inspection & SVG/MD checks."),
    ] = Path("."),
    staged: Annotated[
        bool,
        typer.Option(
            "--staged/--no-staged", help="Inspect staged git changes when no paths given."
        ),
    ] = True,
    base: Annotated[
        str | None,
        typer.Option("--base", help="Optional base git ref for diff inspection."),
    ] = None,
    head: Annotated[
        str | None,
        typer.Option("--head", help="Optional head git ref paired with --base."),
    ] = None,
    allow_dot_edit: Annotated[
        bool,
        typer.Option("--allow-dot-edit", help="Allow direct edits to .dot topology sources."),
    ] = False,
    allow_compiled: Annotated[
        bool,
        typer.Option("--allow-compiled", help="Allow compiled diagram & sync-md changes."),
    ] = False,
    allow_contract_edit: Annotated[
        bool,
        typer.Option("--allow-contract-edit", help="Allow *-views.yaml & lockfile changes."),
    ] = False,
    verify_svg_hashes: Annotated[
        bool,
        typer.Option("--verify-svg-hashes/--no-verify-svg-hashes", help="Verify allowed SVGs."),
    ] = True,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured GuardrailReport JSON."),
    ] = False,
) -> None:
    """Check staged, ref-diffed, or explicit paths against .dot and artifact guardrails."""
    explicit = paths if paths else None
    options = CheckPathsOptions(
        repo_root=repo_root,
        policy_path=policy,
        staged=staged,
        base_ref=base,
        head_ref=head,
        allow_dot_edit=allow_dot_edit,
        allow_compiled=allow_compiled,
        allow_contract_edit=allow_contract_edit,
        verify_svg_hashes=verify_svg_hashes,
    )
    try:
        report = execute_check_paths(explicit, options)
    except (FileNotFoundError, OSError, RuntimeError, ValueError, ValidationError) as exc:
        typer.echo(f"Guardrail Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    _emit_guardrail_report(report, output_json=output_json)
    if not report.passed:
        raise typer.Exit(code=EXIT_VIOLATION)


@guardrails_app.command("check-svg-hashes")
def check_svg_hashes_cmd(
    target: Annotated[
        Path,
        typer.Argument(help="SVG file or directory containing compiled companion SVGs."),
    ],
    repo_root: Annotated[
        Path | None,
        typer.Option("--repo-root", help="Optional repo root for relative path reporting."),
    ] = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured SvgHashReport JSON."),
    ] = False,
) -> None:
    """Verify `archigram-source-sha256` metadata tags in companion SVG files."""
    try:
        report = verify_svg_companion_hashes(target, repo_root=repo_root)
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError) as exc:
        typer.echo(f"Guardrail Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    _emit_svg_report(report, output_json=output_json)
    if not report.passed:
        raise typer.Exit(code=EXIT_VIOLATION)


def main() -> None:
    """Standalone CLI entrypoint for `guardrails_app`."""
    guardrails_app()


if __name__ == "__main__":
    main()
