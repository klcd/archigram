"""Zero-LLM PR CI wedge for ``archigram diff`` (FR-7).

Adds, on top of the baseline-vs-head regression comparator:

* git 3-dot merge-base resolution and snapshot materialization (``git archive`` -> temp tree),
* OTLP / InteractionTraceIR base-vs-head SP-Poset concurrency deltas,
* a deterministic materiality preflight with ``ask`` / ``on-demand`` / ``proactive`` governance,
* 1-hop "colour means change" GitHub-Camo-safe dual-theme delta SVGs, and
* objective-only Markdown sections (counts, trace ids and file citations; never a verdict).
"""

from __future__ import annotations

import html
import math
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from archigram.domain.diff_wedge import (
    FORBIDDEN_VERDICT_TERMS,
    DeltaContextSvgArtifact,
    DiffGovernanceMode,
    GitFileStat,
    GitRangeResolution,
    MaterialityDecision,
    SpPosetConcurrencyDelta,
    TraceRegressionDelta,
    contains_subjective_verdict,
    find_subjective_verdict_terms,
    neutralize_verdict_terms,
)
from archigram.domain.ir import InteractionTraceIR, NodeKind, StructuralGraphIR
from archigram.entrypoints.cli.pipeline import InputFormat, load_canonical_ir
from archigram.features.reduce_trace import (
    TraceCompactionEngine,
    TraceFragment,
    TraceFragmentKind,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from archigram.domain.ir import CanonicalIR
    from archigram.entrypoints.cli.pipeline import PipelineCompilationResult

__all__ = [
    "FORBIDDEN_VERDICT_TERMS",
    "GitSnapshots",
    "MaterialityInputs",
    "build_delta_svgs",
    "classify_changed_path",
    "compute_trace_regression_delta",
    "contains_subjective_verdict",
    "evaluate_diff_materiality",
    "find_subjective_verdict_terms",
    "format_ask_offer_line",
    "is_camo_safe_svg",
    "is_git_ref",
    "load_trace_ir",
    "materialize_git_tree",
    "parse_git_numstat",
    "render_diff_context_svg",
    "render_wedge_markdown_sections",
    "resolve_git_merge_base_snapshots",
    "resolve_git_range",
    "svg_artifact_filename",
    "validate_git_ref",
]

# --------------------------------------------------------------------------------------
# Git 3-dot merge-base resolution
# --------------------------------------------------------------------------------------

_SAFE_REF_RE = re.compile(r"[A-Za-z0-9._/@~^+-]+")
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")
_GIT_TIMEOUT_S = 120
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
_RENAME_BRACE_RE = re.compile(r"\{[^{}]*? => ([^{}]*)\}")


def validate_git_ref(ref: str) -> str:
    """Reject empty, whitespace-bearing, NUL, flag-like (leading ``-``) or malformed git refs."""
    if (
        not ref
        or ref != ref.strip()
        or ref.startswith("-")
        or ".." in ref
        or _SAFE_REF_RE.fullmatch(ref) is None
    ):
        msg = f"Unsafe or malformed git ref: {ref!r}"
        raise ValueError(msg)
    return ref


def _git_bin() -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        msg = "git executable was not found on PATH"
        raise FileNotFoundError(msg)
    return git_bin


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_OVERRIDE_ENV_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603
        [_git_bin(), "-c", "core.quotepath=false", *args],
        cwd=repo_root,
        env=_git_env(),
        capture_output=True,
        check=False,
        timeout=_GIT_TIMEOUT_S,
    )
    if proc.returncode != 0:
        err = " ".join(proc.stderr.decode("utf-8", errors="replace").split())
        msg = f"git {args[0]} failed (exit {proc.returncode}): {err}"
        raise ValueError(msg)
    return proc.stdout.decode("utf-8", errors="replace")


def _clean_numstat_path(raw: str) -> str:
    path = raw.strip()
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1]
    if " => " not in path:
        return path
    if "{" in path:
        return _RENAME_BRACE_RE.sub(lambda m: m.group(1), path).replace("//", "/").lstrip("/")
    return path.split(" => ", 1)[1]


def _numstat_count(token: str) -> int:
    return int(token) if token.isdigit() else 0


def parse_git_numstat(text: str) -> tuple[GitFileStat, ...]:
    """Parse ``git diff --numstat`` output; binary ``-`` markers count as zero lines."""
    stats: list[GitFileStat] = []
    for line in text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        path = _clean_numstat_path(parts[2])
        if not path.strip():
            continue
        stats.append(
            GitFileStat(
                path=path,
                additions=_numstat_count(parts[0].strip()),
                deletions=_numstat_count(parts[1].strip()),
            )
        )
    return tuple(stats)


def _verify_commit(repo_root: Path, ref: str) -> str:
    sha = _run_git(repo_root, "rev-parse", "--verify", f"{validate_git_ref(ref)}^{{commit}}")
    return sha.strip()


def is_git_ref(repo_root: Path, ref: str) -> bool:
    """True when ``ref`` is a well-formed ref resolving to a commit inside ``repo_root``."""
    try:
        _verify_commit(repo_root, ref)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return True


def resolve_git_range(repo_root: Path, base_ref: str, head_ref: str) -> GitRangeResolution:
    """Resolve the 3-dot range ``merge-base(base, head)...head`` with per-file numstat."""
    base = validate_git_ref(base_ref)
    head = validate_git_ref(head_ref)
    head_sha = _verify_commit(repo_root, head)
    _verify_commit(repo_root, base)
    merge_base_sha = _run_git(repo_root, "merge-base", base, head).strip()
    if not merge_base_sha:
        msg = f"No merge base between '{base}' and '{head}'"
        raise ValueError(msg)
    numstat = _run_git(repo_root, "diff", "--numstat", merge_base_sha, head_sha, "--")
    return GitRangeResolution(
        base_ref=base,
        head_ref=head,
        merge_base_sha=merge_base_sha,
        head_sha=head_sha,
        diff_range=f"{merge_base_sha}...{head_sha}",
        changed_files=parse_git_numstat(numstat),
    )


def materialize_git_tree(repo_root: Path, sha: str, dest: Path) -> None:
    """Stream ``git archive`` of ``sha`` into ``dest`` via ``tarfile`` ``filter="data"``."""
    if _SHA_RE.fullmatch(sha) is None:
        msg = f"Refusing to archive non-SHA revision {sha!r}"
        raise ValueError(msg)
    argv = [_git_bin(), "archive", "--format=tar", sha]
    with subprocess.Popen(  # noqa: S603
        argv,
        cwd=repo_root,
        env=_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        if proc.stdout is None:  # pragma: no cover - PIPE always provides a stream
            msg = "git archive produced no output stream"
            raise ValueError(msg)
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                tar.extractall(dest, filter="data")
        except tarfile.TarError as exc:
            proc.kill()
            msg = f"Could not extract git tree {sha}: {exc}"
            raise ValueError(msg) from exc
    if proc.returncode != 0:
        msg = f"git archive failed for {sha} (exit {proc.returncode})"
        raise ValueError(msg)


def _load_snapshot_ir(repo_root: Path, sha: str, input_format: InputFormat) -> CanonicalIR:
    with tempfile.TemporaryDirectory(prefix="archigram-diff-") as tmp:
        dest = Path(tmp) / "tree"
        dest.mkdir()
        materialize_git_tree(repo_root, sha, dest)
        return load_canonical_ir(dest, input_format)


@dataclass(frozen=True, slots=True)
class GitSnapshots:
    """Merge-base and head Canonical IR snapshots plus the resolved 3-dot range."""

    head_ir: CanonicalIR
    base_ir: CanonicalIR | None
    git_range: GitRangeResolution | None
    base_unavailable_reason: str | None


def resolve_git_merge_base_snapshots(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str,
    input_format: InputFormat = InputFormat.AUTO,
) -> GitSnapshots:
    """Load head and merge-base snapshots; an unusable base degrades (``base_ir=None``).

    The head ref must resolve (errors propagate as usage errors). The baseline is the *merge
    base* of ``base_ref`` and ``head_ref`` (GitHub's 3-dot PR semantics), so unrelated commits
    that landed on ``base_ref`` after the fork never appear as PR changes.
    """
    head_sha = _verify_commit(repo_root, head_ref)
    head_ir = _load_snapshot_ir(repo_root, head_sha, input_format)
    if base_ref is None:
        return GitSnapshots(head_ir, None, None, "--base was not provided")
    try:
        git_range = resolve_git_range(repo_root, base_ref, head_ref)
        base_ir = _load_snapshot_ir(repo_root, git_range.merge_base_sha, input_format)
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
        reason = f"base ref '{base_ref}' could not be loaded ({type(exc).__name__}: {exc})"
        return GitSnapshots(head_ir, None, None, reason)
    return GitSnapshots(head_ir, base_ir, git_range, None)


# --------------------------------------------------------------------------------------
# Graph normalization shared by materiality + SVG rendering
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _GNode:
    label: str
    signature: str
    kind: str


@dataclass(frozen=True, slots=True)
class _Graph:
    nodes: dict[str, _GNode]
    edges: dict[str, tuple[str, str]]


_EMPTY_GRAPH = _Graph({}, {})


def _edge_key(src: str, relation: str, dst: str) -> str:
    return f"{src} -[{relation}]-> {dst}"


def _graph_of(ir: CanonicalIR | None) -> _Graph:
    if isinstance(ir, StructuralGraphIR):
        nodes = {
            sid: _GNode(n.label, f"{n.kind.value}|{n.parent_id or ''}", n.kind.value)
            for sid, n in ir.nodes.items()
        }
        edges = {
            _edge_key(e.source, e.relation.value, e.target): (e.source, e.target) for e in ir.edges
        }
        return _Graph(nodes, edges)
    if isinstance(ir, InteractionTraceIR):
        nodes = {
            pid: _GNode(p.label, p.kind.value, p.kind.value) for pid, p in ir.participants.items()
        }
        edges = {
            _edge_key(ev.caller_id, "call", ev.callee_id): (ev.caller_id, ev.callee_id)
            for ev in ir.events.values()
        }
        return _Graph(nodes, edges)
    return _EMPTY_GRAPH


# --------------------------------------------------------------------------------------
# OTLP / InteractionTraceIR delta + SP-Poset concurrency shift
# --------------------------------------------------------------------------------------


def load_trace_ir(source: Path | str) -> InteractionTraceIR:
    """Load an InteractionTraceIR JSON or OTLP JSON/NDJSON trace (format auto-detected)."""
    ir = load_canonical_ir(source, InputFormat.AUTO)
    if not isinstance(ir, InteractionTraceIR):
        msg = f"Trace input '{source}' is not an interaction trace (got {ir.ir_mode})"
        raise ValueError(msg)
    return ir


@dataclass(slots=True)
class _ConcurrencyCounts:
    par_groups: int = 0
    parallel_maps: int = 0
    parallel_events: int = 0
    sequential_events: int = 0
    parallel_by_service: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _TraceShape:
    span_count: int
    counts: _ConcurrencyCounts
    edges: frozenset[tuple[str, str]]
    evidence: frozenset[str]
    trace_ids: frozenset[str]


def _fragment_service(frag: TraceFragment, ir: InteractionTraceIR) -> str:
    event = ir.events.get(frag.event_id or "")
    if event is None:
        return ""
    participant = ir.participants.get(event.callee_id)
    return participant.symbol_id if participant is not None else event.callee_id


def _walk_fragments(
    frags: Iterable[TraceFragment],
    ir: InteractionTraceIR,
    counts: _ConcurrencyCounts,
    *,
    in_par: bool,
) -> None:
    for frag in frags:
        child_par = in_par
        if frag.kind is TraceFragmentKind.PAR:
            counts.par_groups += 1
            child_par = True
        else:
            if frag.kind is TraceFragmentKind.PARALLEL_MAP:
                counts.parallel_maps += 1
                child_par = True
            weight = frag.repeat_count
            if in_par or child_par:
                counts.parallel_events += weight
                service = _fragment_service(frag, ir)
                if service:
                    counts.parallel_by_service[service] = (
                        counts.parallel_by_service.get(service, 0) + weight
                    )
            else:
                counts.sequential_events += weight
        _walk_fragments(frag.children, ir, counts, in_par=child_par)


def _evidence_grades(ir: InteractionTraceIR) -> frozenset[str]:
    declared = ir.metadata.get("meta.evidence")
    if declared:
        return frozenset({declared})
    if not ir.events:
        return frozenset({"illustrative"})
    return frozenset(ev.provenance.grade.value for ev in ir.events.values())


def _cited_trace_ids(ir: InteractionTraceIR) -> frozenset[str]:
    cited = {ir.trace_id}
    cited.update(tid for tid in ir.metadata.get("meta.trace_ids", "").split(",") if tid)
    return frozenset(cited)


def _trace_edges(ir: InteractionTraceIR) -> frozenset[tuple[str, str]]:
    def symbol(pid: str) -> str:
        participant = ir.participants.get(pid)
        return participant.symbol_id if participant is not None else pid

    return frozenset(
        (symbol(ev.caller_id), symbol(ev.callee_id))
        for ev in ir.events.values()
        if ev.caller_id != ev.callee_id
    )


def _trace_shape(ir: InteractionTraceIR | None) -> _TraceShape:
    counts = _ConcurrencyCounts()
    if ir is None:
        return _TraceShape(0, counts, frozenset(), frozenset(), frozenset())
    compacted, fragments = TraceCompactionEngine().compact_with_fragments(ir)
    _walk_fragments(fragments, compacted, counts, in_par=False)
    return _TraceShape(
        span_count=len(ir.events),
        counts=counts,
        edges=_trace_edges(ir),
        evidence=_evidence_grades(ir),
        trace_ids=_cited_trace_ids(ir),
    )


def _plural(count: int, noun: str) -> str:
    return f"{abs(count)} {noun}" if abs(count) == 1 else f"{abs(count)} {noun}s"


def _signed_phrase(delta: int, noun: str) -> str:
    sign = "+" if delta > 0 else "-"
    return f"{sign}{_plural(delta, noun)}"


def _direction_summary(par_delta: int, parallel_delta: int, seq_delta: int) -> str:
    """Purely objective direction phrase (no verdict vocabulary)."""
    parts = [
        _signed_phrase(delta, noun)
        for delta, noun in (
            (par_delta, "par group"),
            (parallel_delta, "parallel span"),
            (seq_delta, "sequential span"),
        )
        if delta != 0
    ]
    if not parts:
        return "unchanged"
    signals = (par_delta, parallel_delta)
    if any(s > 0 for s in signals) and not any(s < 0 for s in signals):
        label = "parallelization"
    elif any(s < 0 for s in signals) and not any(s > 0 for s in signals):
        label = "serialization"
    elif any(s != 0 for s in signals):
        label = "mixed concurrency shift"
    else:
        label = "sequential span count change"
    return f"{label} ({', '.join(parts)})"


def _concurrency_delta(
    base: _TraceShape, head: _TraceShape, edge_services: set[str]
) -> SpPosetConcurrencyDelta:
    b, h = base.counts, head.counts
    services = set(edge_services)
    for svc in set(b.parallel_by_service) | set(h.parallel_by_service):
        if b.parallel_by_service.get(svc, 0) != h.parallel_by_service.get(svc, 0):
            services.add(svc)
    par_d = h.par_groups - b.par_groups
    parallel_d = h.parallel_events - b.parallel_events
    seq_d = h.sequential_events - b.sequential_events
    return SpPosetConcurrencyDelta(
        base_par_groups=b.par_groups,
        head_par_groups=h.par_groups,
        par_group_delta=par_d,
        base_parallel_events=b.parallel_events,
        head_parallel_events=h.parallel_events,
        parallel_event_delta=parallel_d,
        base_sequential_events=b.sequential_events,
        head_sequential_events=h.sequential_events,
        sequential_event_delta=seq_d,
        base_parallel_maps=b.parallel_maps,
        head_parallel_maps=h.parallel_maps,
        shifted_services=tuple(sorted(services)),
        direction_summary=_direction_summary(par_d, parallel_d, seq_d),
    )


def compute_trace_regression_delta(
    base_trace: InteractionTraceIR | None,
    head_trace: InteractionTraceIR | None,
) -> TraceRegressionDelta | None:
    """Compare compacted base/head traces; a missing side counts as an empty trace."""
    if base_trace is None and head_trace is None:
        return None
    base, head = _trace_shape(base_trace), _trace_shape(head_trace)
    added = head.edges - base.edges
    removed = base.edges - head.edges
    edge_services = {svc for edge in (*added, *removed) for svc in edge}
    return TraceRegressionDelta(
        base_span_count=base.span_count,
        head_span_count=head.span_count,
        span_delta=head.span_count - base.span_count,
        added_trace_edges=tuple(sorted(f"{s} -> {t}" for s, t in added)),
        removed_trace_edges=tuple(sorted(f"{s} -> {t}" for s, t in removed)),
        concurrency_delta=_concurrency_delta(base, head, edge_services),
        evidence_grades=tuple(sorted(base.evidence | head.evidence)),
        trace_ids_cited=tuple(sorted(base.trace_ids | head.trace_ids)),
    )


# --------------------------------------------------------------------------------------
# Deterministic materiality preflight + governance
# --------------------------------------------------------------------------------------

_DOC_SUFFIXES = frozenset({".md", ".rst", ".txt", ".adoc", ".png", ".svg"})
_LOCKFILES = frozenset(
    {
        "uv.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "cargo.lock",
        "go.sum",
        "poetry.lock",
    }
)
_TEST_DIRS = ("tests/", "test/", "__tests__/")
_TEST_NAME_RE = re.compile(
    r"^(test_.+\.py|.+_test\.py|.+\.(test|spec)\.(ts|tsx|js|jsx)|.+_test\.go)$"
)
_API_DB_PATH_MARKERS = (
    "/api/",
    "/routes",
    "/endpoints",
    "/schema",
    "/migrations",
    "/ports/",
    "/db/",
)
_LAYERS = frozenset({"entrypoints", "features", "ports", "domain"})
_SURFACE_SEGMENTS = frozenset(
    {"ports", "port", "gateway", "gateways", "api", "db", "routes", "endpoints", "entrypoints"}
)
_SURFACE_KINDS = frozenset({NodeKind.DATABASE.value, NodeKind.TABLE.value, NodeKind.QUEUE.value})
_ID_SPLIT_RE = re.compile(r"[./:\\\s]+")
_MAX_TOUCHES = 50
_MAX_TRIGGER_FILES = 5
_LOCALIZED_MAX_FILES = 2
_LOCALIZED_MAX_LINES = 40

SUPPRESS_REASON = (
    "suppressed by materiality preflight: docs/lockfile/test-only or <=40-line localized edit"
)
_ASK_REASON = "governance mode 'ask' awaits confirmation before rendering diagrams"
_ON_DEMAND_REASON = (
    "governance mode 'on-demand' awaits explicit invocation (--force-material) "
    "before rendering diagrams"
)


def classify_changed_path(path: str) -> str:
    """Classify a repo path as ``docs``, ``lockfile``, ``test`` or ``code``."""
    posix = PurePosixPath(path.replace("\\", "/").lstrip("/"))
    lowered = posix.as_posix().lower()
    name = posix.name.lower()
    padded = f"/{lowered}"
    if name in _LOCKFILES:
        return "lockfile"
    if lowered.startswith("docs/") or "/docs/" in padded or posix.suffix.lower() in _DOC_SUFFIXES:
        return "docs"
    if any(f"/{d}" in padded for d in _TEST_DIRS) or _TEST_NAME_RE.match(name):
        return "test"
    return "code"


def _is_api_db_path(path: str) -> bool:
    posix = PurePosixPath(path.replace("\\", "/").lstrip("/"))
    padded = f"/{posix.as_posix().lower()}"
    return (
        any(marker in padded for marker in _API_DB_PATH_MARKERS)
        or posix.name.lower() == "models.py"
        or posix.suffix.lower() == ".sql"
    )


def _zone(symbol_id: str) -> str:
    segments = [s for s in _ID_SPLIT_RE.split(symbol_id) if s]
    for segment in segments:
        if segment in _LAYERS:
            return segment
    return segments[0] if segments else symbol_id


def _is_surface_node(symbol_id: str, node: _GNode | None) -> bool:
    if node is not None and node.kind in _SURFACE_KINDS:
        return True
    return any(s.lower() in _SURFACE_SEGMENTS for s in _ID_SPLIT_RE.split(symbol_id) if s)


@dataclass(frozen=True, slots=True)
class _StructuralSignals:
    cross_layer_edges: int
    surface_touches: tuple[str, ...]
    churn: int


def _structural_signals(
    base_ir: CanonicalIR | None, head_ir: CanonicalIR | None
) -> _StructuralSignals:
    if base_ir is None or head_ir is None:
        return _StructuralSignals(0, (), 0)
    base, head = _graph_of(base_ir), _graph_of(head_ir)
    added_edges = {k: head.edges[k] for k in head.edges.keys() - base.edges.keys()}
    removed_edges = {k: base.edges[k] for k in base.edges.keys() - head.edges.keys()}
    added_nodes = head.nodes.keys() - base.nodes.keys()
    removed_nodes = base.nodes.keys() - head.nodes.keys()
    cross = sum(
        1
        for src, dst in (*added_edges.values(), *removed_edges.values())
        if _zone(src) != _zone(dst)
    )
    touches: set[str] = set()
    for sid in added_nodes:
        if _is_surface_node(sid, head.nodes.get(sid)):
            touches.add(f"ir:node:{sid}")
    for sid in removed_nodes:
        if _is_surface_node(sid, base.nodes.get(sid)):
            touches.add(f"ir:node:{sid}")
    nodes = {**base.nodes, **head.nodes}
    for key, (src, dst) in (*added_edges.items(), *removed_edges.items()):
        if _is_surface_node(src, nodes.get(src)) or _is_surface_node(dst, nodes.get(dst)):
            touches.add(f"ir:edge:{key}")
    churn = len(added_edges) + len(removed_edges) + len(added_nodes) + len(removed_nodes)
    return _StructuralSignals(cross, tuple(sorted(touches)), churn)


@dataclass(frozen=True, slots=True)
class MaterialityInputs:
    """Everything the deterministic materiality preflight inspects (no LLM, no I/O)."""

    changed_files: tuple[GitFileStat, ...] = ()
    base_ir: CanonicalIR | None = None
    head_ir: CanonicalIR | None = None
    declared_change_count: int = 0
    new_error_count: int = 0
    trace_delta: TraceRegressionDelta | None = None
    governance_mode: DiffGovernanceMode = DiffGovernanceMode.PROACTIVE
    force_material: bool = False


def _trace_shift_count(delta: TraceRegressionDelta | None) -> int:
    if delta is None:
        return 0
    cd = delta.concurrency_delta
    flags = (cd.par_group_delta, cd.parallel_event_delta, cd.sequential_event_delta)
    return (
        sum(1 for f in flags if f != 0)
        + len(delta.added_trace_edges)
        + len(delta.removed_trace_edges)
    )


def _trigger_reasons(
    cross_layer: int,
    touches: tuple[str, ...],
    inputs: MaterialityInputs,
    shifts: int,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if cross_layer:
        reasons.append(f"cross-layer edges changed: {cross_layer}")
    if touches:
        reasons.append(f"API/DB/storage surface touches: {len(touches)}")
    if inputs.declared_change_count:
        reasons.append(f"declared relationship changes: {inputs.declared_change_count}")
    if inputs.new_error_count:
        reasons.append(f"new Gate 1-5 errors: {inputs.new_error_count}")
    if shifts:
        reasons.append(f"SP-Poset concurrency shifts: {shifts}")
    return tuple(reasons)


def _footprint_verdict(
    inputs: MaterialityInputs,
    non_trivial: tuple[str, ...],
    non_trivial_lines: int,
    churn: int,
) -> tuple[bool, str | None]:
    """Decide materiality when no structural trigger fired -> ``(material, reason)``."""
    if not inputs.changed_files:
        if inputs.base_ir is None:
            return True, "baseline unavailable: structural comparison not possible"
        if churn:
            return True, f"structural churn without file stats: {churn} node/edge change(s)"
        return False, None
    localized = (
        len(non_trivial) <= _LOCALIZED_MAX_FILES and non_trivial_lines <= _LOCALIZED_MAX_LINES
    )
    if not non_trivial or localized:
        return False, None
    footprint = f"{len(non_trivial)} file(s), {non_trivial_lines} line(s)"
    return True, f"non-trivial change footprint: {footprint}"


def _apply_governance(
    *, material: bool, mode: DiffGovernanceMode, force: bool
) -> tuple[bool, str | None]:
    if mode is DiffGovernanceMode.PROACTIVE:
        should = material or force
        return should, None if should else SUPPRESS_REASON
    if force:
        return True, None
    if not material:
        return False, SUPPRESS_REASON
    return False, _ASK_REASON if mode is DiffGovernanceMode.ASK else _ON_DEMAND_REASON


def evaluate_diff_materiality(inputs: MaterialityInputs) -> MaterialityDecision:
    """Pure deterministic preflight: structural triggers first, then footprint suppression."""
    classified = [(f, classify_changed_path(f.path)) for f in inputs.changed_files]
    code_files = [f for f, cls in classified if cls == "code"]
    non_trivial = tuple(sorted(f.path for f in code_files))
    non_trivial_lines = sum(f.total_lines for f in code_files)
    signals = _structural_signals(inputs.base_ir, inputs.head_ir)
    path_touches = tuple(f"file:{p}" for p in non_trivial if _is_api_db_path(p))
    touches = tuple(sorted({*path_touches, *signals.surface_touches}))[:_MAX_TOUCHES]
    shifts = _trace_shift_count(inputs.trace_delta)

    reasons = _trigger_reasons(signals.cross_layer_edges, touches, inputs, shifts)
    material = bool(reasons)
    if not material:
        material, reason = _footprint_verdict(inputs, non_trivial, non_trivial_lines, signals.churn)
        reasons = (reason,) if reason else ()
    should_render, suppress_reason = _apply_governance(
        material=material, mode=inputs.governance_mode, force=inputs.force_material
    )
    return MaterialityDecision(
        material=material,
        governance_mode=inputs.governance_mode,
        should_render=should_render,
        suppress_reason=suppress_reason,
        trigger_reasons=reasons,
        changed_files_count=len(inputs.changed_files),
        total_lines_changed=sum(f.total_lines for f in inputs.changed_files),
        non_trivial_files=non_trivial,
        cross_layer_edges_changed=signals.cross_layer_edges,
        api_or_db_touches=touches,
        sp_poset_concurrency_shifts=shifts,
    )


def format_ask_offer_line(decision: MaterialityDecision) -> str:
    """Concise objective one-line offer used in ``ask`` mode (no diagrams)."""
    reasons = "; ".join(decision.trigger_reasons[:3]) or "material change detected"
    return neutralize_verdict_terms(
        f"ArchiGram: material architectural change detected ({reasons}). Diagram rendering is "
        "paused in `ask` mode; re-run with `--force-material` or `--mode proactive` to render "
        "the diff and 1-hop context SVGs."
    )


# --------------------------------------------------------------------------------------
# 1-hop "colour means change" Camo-safe dual-theme SVG
# --------------------------------------------------------------------------------------

_NODE_W = 184
_NODE_H = 44
_GAP_X = 56
_GAP_Y = 44
_MARGIN = 24
_TOP = 56
_LEGEND_H = 72
_MAX_SVG_NODES = 48
_MAX_COLS = 4
_MAX_LABEL_CHARS = 26
_ON_ATTR_RE = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
_XMLNS = 'xmlns="http://www.w3.org/2000/svg"'
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_SVG_STYLE = (
    ":root{--bg:#ffffff;--label:#0f172a;--add:#15803d;--add-bg:#f0fdf4;--rem:#b91c1c;"
    "--rem-bg:#fef2f2;--mod:#b45309;--mod-bg:#fffbeb;--ctx:#475569;--ctx-bg:#f8fafc}"
    "@media (prefers-color-scheme: dark){:root{--bg:#0b0f19;--label:#e2e8f0;--add:#4ade80;"
    "--add-bg:#052e16;--rem:#f87171;--rem-bg:#450a0a;--mod:#fbbf24;--mod-bg:#451a03;"
    "--ctx:#94a3b8;--ctx-bg:#111827}}"
    ".bg{fill:var(--bg)}"
    ".lbl{fill:var(--label);font:12px ui-monospace,SFMono-Regular,Menlo,monospace}"
    ".hdr{fill:var(--label);font:600 13px system-ui,sans-serif}"
    ".n-add{fill:var(--add-bg);stroke:var(--add);stroke-width:2}"
    ".n-rem{fill:var(--rem-bg);stroke:var(--rem);stroke-width:2;stroke-dasharray:6 4}"
    ".n-mod{fill:var(--mod-bg);stroke:var(--mod);stroke-width:2}"
    ".n-ctx{fill:var(--ctx-bg);stroke:var(--ctx);stroke-width:1}"
    ".e-add{stroke:var(--add);stroke-width:2;fill:none}"
    ".e-rem{stroke:var(--rem);stroke-width:2;fill:none;stroke-dasharray:6 4}"
    ".e-ctx{stroke:var(--ctx);stroke-width:1;fill:none}"
    ".t-add{fill:var(--add);font-weight:700}"
    ".t-rem{fill:var(--rem);font-weight:700}"
    ".t-mod{fill:var(--mod);font-weight:700}"
    ".t-ctx{fill:var(--ctx)}"
    ".m-add{fill:var(--add)}.m-rem{fill:var(--rem)}.m-ctx{fill:var(--ctx)}"
)
_SVG_MARKERS = "".join(
    f'<marker id="a-{k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
    f'markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 z" class="m-{k}"/></marker>'
    for k in ("add", "rem", "ctx")
)
_TAGS = {"add": "(+)", "rem": "(-)", "mod": "(~)", "ctx": ""}


def is_camo_safe_svg(svg: str) -> bool:
    """True when ``svg`` has no scripts, foreignObject, ``on*=`` handlers or external URLs."""
    body = svg.replace(_XMLNS, "").lower()
    if any(token in body for token in ("<script", "<foreignobject", "http://", "https://")):
        return False
    return _ON_ATTR_RE.search(svg) is None


def _svg_text(value: str) -> str:
    printable = "".join(ch for ch in value if ch.isprintable())
    cleaned = neutralize_verdict_terms(_SCHEME_RE.sub("url:", printable))
    return html.escape(cleaned, quote=True).replace("=", "&#61;")


def _clip(label: str) -> str:
    if len(label) <= _MAX_LABEL_CHARS:
        return label
    return "…" + label[-(_MAX_LABEL_CHARS - 1) :]


def svg_artifact_filename(view_id: str) -> str:
    """Deterministic single-segment filename for a view's delta SVG."""
    stem = _FILENAME_SAFE_RE.sub("_", view_id).strip("._") or "view"
    return f"{stem}.delta.svg"


@dataclass(frozen=True, slots=True)
class _ViewDelta:
    status: dict[str, str]
    order: tuple[str, ...]
    added_nodes: tuple[str, ...]
    removed_nodes: tuple[str, ...]
    added_edges: tuple[str, ...]
    removed_edges: tuple[str, ...]
    context_nodes: tuple[str, ...]
    edges: dict[str, tuple[str, str]]
    edge_status: dict[str, str]


def _modified_nodes(base: _Graph, head: _Graph, shifted: frozenset[str]) -> tuple[str, ...]:
    return tuple(
        sorted(
            sid
            for sid in base.nodes.keys() & head.nodes.keys()
            if base.nodes[sid].signature != head.nodes[sid].signature
            or base.nodes[sid].label != head.nodes[sid].label
            or sid in shifted
            or head.nodes[sid].label in shifted
        )
    )


def _one_hop_neighbors(touched: set[str], union_edges: dict[str, tuple[str, str]]) -> set[str]:
    neighbors: set[str] = set()
    for src, dst in union_edges.values():
        if src in touched:
            neighbors.add(dst)
        if dst in touched:
            neighbors.add(src)
    return neighbors


def _compute_view_delta(base: _Graph, head: _Graph, shifted: frozenset[str]) -> _ViewDelta | None:
    added_nodes = tuple(sorted(head.nodes.keys() - base.nodes.keys()))
    removed_nodes = tuple(sorted(base.nodes.keys() - head.nodes.keys()))
    modified = _modified_nodes(base, head, shifted)
    added_edges = tuple(sorted(head.edges.keys() - base.edges.keys()))
    removed_edges = tuple(sorted(base.edges.keys() - head.edges.keys()))
    if not (added_nodes or removed_nodes or modified or added_edges or removed_edges):
        return None
    union_edges = {**base.edges, **head.edges}
    status = {
        **dict.fromkeys(added_nodes, "add"),
        **dict.fromkeys(removed_nodes, "rem"),
        **dict.fromkeys(modified, "mod"),
    }
    core = [*added_nodes, *removed_nodes, *modified]
    endpoints = {n for k in (*added_edges, *removed_edges) for n in union_edges[k]}
    touched = set(core) | endpoints
    neighbors = _one_hop_neighbors(touched, union_edges)
    context = sorted((touched | neighbors) - set(core))
    order = tuple([*core, *context][:_MAX_SVG_NODES])
    shown = set(order)
    for sid in order:
        status.setdefault(sid, "ctx")
    edge_status = {k: "add" for k in added_edges} | {k: "rem" for k in removed_edges}
    edges = {
        k: v
        for k, v in sorted(union_edges.items())
        if v[0] in shown
        and v[1] in shown
        and (k in edge_status or v[0] in touched or v[1] in touched)
    }
    for k in edges:
        edge_status.setdefault(k, "ctx")
    return _ViewDelta(
        status={k: v for k, v in status.items() if k in shown},
        order=order,
        added_nodes=added_nodes,
        removed_nodes=removed_nodes,
        added_edges=added_edges,
        removed_edges=removed_edges,
        context_nodes=tuple(n for n in order if status[n] == "ctx"),
        edges=edges,
        edge_status=edge_status,
    )


def _layout(count: int) -> tuple[int, int]:
    cols = max(1, min(_MAX_COLS, math.ceil(math.sqrt(count))))
    return cols, math.ceil(count / cols)


def _node_center(index: int, cols: int) -> tuple[float, float]:
    col, row = index % cols, index // cols
    return (
        _MARGIN + col * (_NODE_W + _GAP_X) + _NODE_W / 2,
        _TOP + row * (_NODE_H + _GAP_Y) + _NODE_H / 2,
    )


def _clip_to_box(
    src: tuple[float, float], dst: tuple[float, float]
) -> tuple[float, float, float, float]:
    dx, dy = dst[0] - src[0], dst[1] - src[1]
    if dx == 0 and dy == 0:
        return src[0], src[1], dst[0], dst[1]
    scale = min(
        (_NODE_W / 2 + 2) / abs(dx) if dx else math.inf,
        (_NODE_H / 2 + 2) / abs(dy) if dy else math.inf,
    )
    return (
        src[0] + dx * scale,
        src[1] + dy * scale,
        dst[0] - dx * scale,
        dst[1] - dy * scale,
    )


def _svg_edge(key: str, kind: str, p1: tuple[float, float], p2: tuple[float, float]) -> str:
    x1, y1, x2, y2 = _clip_to_box(p1, p2)
    line = (
        f'<line class="e-{kind}" x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
        f'marker-end="url(#a-{kind})"><title>{_svg_text(key)}</title></line>'
    )
    if kind == "ctx":
        return line
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2 - 4
    tag = f'<text class="t-{kind}" x="{mx:.1f}" y="{my:.1f}" font-size="11">{_TAGS[kind]}</text>'
    return line + tag


def _svg_node(sid: str, label: str, kind: str, center: tuple[float, float]) -> str:
    x, y = center[0] - _NODE_W / 2, center[1] - _NODE_H / 2
    tag = f'<tspan class="t-{kind}">{_TAGS[kind]} </tspan>' if _TAGS[kind] else ""
    return (
        f"<g><title>{_svg_text(sid)}</title>"
        f'<rect class="n-{kind}" x="{x:.1f}" y="{y:.1f}" width="{_NODE_W}" height="{_NODE_H}" '
        f'rx="6" ry="6"/>'
        f'<text class="lbl" x="{x + 10:.1f}" y="{center[1] + 4:.1f}">{tag}'
        f"{_svg_text(_clip(label))}</text></g>"
    )


def _svg_legend(y: float) -> str:
    items = (
        ("add", "(+) added"),
        ("rem", "(-) removed"),
        ("mod", "(~) modified / concurrency-shifted"),
        ("ctx", "unchanged 1-hop context"),
    )
    cells: list[str] = []
    for idx, (kind, text) in enumerate(items):
        lx = _MARGIN + (idx % 2) * 280
        ly = y + (idx // 2) * 22
        cells.append(
            f'<rect class="n-{kind}" x="{lx}" y="{ly - 11:.0f}" width="14" height="14" rx="3"/>'
            f'<text class="lbl" x="{lx + 22}" y="{ly:.0f}">{_svg_text(text)}</text>'
        )
    return "".join(cells)


def _compose_svg(view_id: str, delta: _ViewDelta, labels: dict[str, str]) -> str:
    cols, rows = _layout(len(delta.order))
    width = 2 * _MARGIN + cols * _NODE_W + (cols - 1) * _GAP_X
    width = max(width, 2 * _MARGIN + 2 * 280)
    grid_h = rows * _NODE_H + (rows - 1) * _GAP_Y
    height = _TOP + grid_h + _LEGEND_H
    centers = {sid: _node_center(i, cols) for i, sid in enumerate(delta.order)}
    header = (
        f"{view_id}: +{len(delta.added_nodes)}/-{len(delta.removed_nodes)} nodes, "
        f"+{len(delta.added_edges)}/-{len(delta.removed_edges)} edges"
    )
    edges = "".join(
        _svg_edge(key, delta.edge_status[key], centers[src], centers[dst])
        for key, (src, dst) in delta.edges.items()
        if src != dst
    )
    nodes = "".join(
        _svg_node(sid, labels.get(sid, sid), delta.status[sid], centers[sid]) for sid in delta.order
    )
    return (
        f'<svg {_XMLNS} viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="{_svg_text("ArchiGram delta context " + view_id)}">'
        f"<title>{_svg_text('ArchiGram delta context: ' + view_id)}</title>"
        f"<style>{_SVG_STYLE}</style><defs>{_SVG_MARKERS}</defs>"
        f'<rect class="bg" x="0" y="0" width="{width}" height="{height}"/>'
        f'<text class="hdr" x="{_MARGIN}" y="30">{_svg_text(header)}</text>'
        f"{edges}{nodes}{_svg_legend(_TOP + grid_h + 28)}</svg>"
    )


def render_diff_context_svg(
    view_id: str,
    base_ir: CanonicalIR | None,
    head_ir: CanonicalIR | None,
    shifted_services: Iterable[str] = (),
) -> DeltaContextSvgArtifact | None:
    """Render the per-view 1-hop delta SVG; ``None`` when the view has no changes."""
    if base_ir is None or head_ir is None:
        return None
    base, head = _graph_of(base_ir), _graph_of(head_ir)
    delta = _compute_view_delta(base, head, frozenset(shifted_services))
    if delta is None:
        return None
    labels = {sid: node.label for sid, node in {**base.nodes, **head.nodes}.items()}
    svg = _compose_svg(view_id, delta, labels)
    return DeltaContextSvgArtifact(
        view_id=view_id,
        svg_content=svg,
        added_nodes=delta.added_nodes,
        removed_nodes=delta.removed_nodes,
        added_edges=delta.added_edges,
        removed_edges=delta.removed_edges,
        one_hop_context_nodes=delta.context_nodes,
        camo_safe=is_camo_safe_svg(svg),
    )


def build_delta_svgs(
    base_comp: PipelineCompilationResult | None,
    head_comp: PipelineCompilationResult,
    trace_delta: TraceRegressionDelta | None = None,
) -> tuple[DeltaContextSvgArtifact, ...]:
    """Render one delta SVG for every curated view that changed between base and head."""
    if base_comp is None:
        return ()
    shifted = (
        frozenset(trace_delta.concurrency_delta.shifted_services)
        if trace_delta is not None
        else frozenset()
    )
    artifacts: list[DeltaContextSvgArtifact] = []
    for view in head_comp.spec.views:
        base_art = base_comp.views.get(view.id)
        head_art = head_comp.views.get(view.id)
        if base_art is None or head_art is None:
            continue
        artifact = render_diff_context_svg(
            view.id, base_art.curated_ir, head_art.curated_ir, shifted
        )
        if artifact is not None:
            artifacts.append(artifact)
    return tuple(artifacts)


# --------------------------------------------------------------------------------------
# Objective-only Markdown sections
# --------------------------------------------------------------------------------------

_MAX_FILE_ROWS = 25
_MAX_EDGE_ITEMS = 10


def _md(text: str) -> str:
    return neutralize_verdict_terms(text.replace("|", "\\|").replace("\n", " "))


def _signed(value: int) -> str:
    return f"+{value}" if value > 0 else str(value)


def _render_git_section(
    git_range: GitRangeResolution | None, materiality: MaterialityDecision | None
) -> list[str]:
    lines = ["", "### Git Range & Files", ""]
    if git_range is not None:
        files = git_range.changed_files
        adds = sum(f.additions for f in files)
        dels = sum(f.deletions for f in files)
        lines += [
            f"- Range (3-dot merge-base): `{_md(git_range.base_ref)}...{_md(git_range.head_ref)}`",
            f"- Merge base: `{git_range.merge_base_sha[:12]}`; head: `{git_range.head_sha[:12]}`",
            f"- Changed files: `{len(files)}` (`+{adds}` / `-{dels}` lines)",
        ]
        if files:
            lines += ["", "| File | Added | Removed |", "| --- | --- | --- |"]
            lines += [
                f"| `{_md(f.path)}` | {f.additions} | {f.deletions} |"
                for f in files[:_MAX_FILE_ROWS]
            ]
            if len(files) > _MAX_FILE_ROWS:
                lines.append(f"| ... and {len(files) - _MAX_FILE_ROWS} more file(s) | | |")
    if materiality is not None:
        triggers = "; ".join(_md(r) for r in materiality.trigger_reasons) or "none"
        lines += [
            "",
            f"- Materiality preflight (mode `{materiality.governance_mode.value}`): "
            f"material=`{str(materiality.material).lower()}`; triggers: {triggers}",
            f"- Non-trivial files: `{len(materiality.non_trivial_files)}`; "
            f"cross-layer edges changed: `{materiality.cross_layer_edges_changed}`; "
            f"API/DB touches: `{len(materiality.api_or_db_touches)}`",
        ]
    return lines


def _edge_items(label: str, edges: Sequence[str]) -> str:
    shown = ", ".join(f"`{_md(e)}`" for e in edges[:_MAX_EDGE_ITEMS])
    extra = len(edges) - _MAX_EDGE_ITEMS
    suffix = f" (+{extra} more)" if extra > 0 else ""
    return f"- {label} ({len(edges)}): {shown}{suffix}"


def _render_trace_section(delta: TraceRegressionDelta) -> list[str]:
    cd = delta.concurrency_delta
    lines = [
        "",
        "### OTLP & SP-Poset Concurrency Delta",
        "",
        f"- Spans: `{delta.base_span_count}` -> `{delta.head_span_count}` "
        f"(`{_signed(delta.span_delta)}`)",
        f"- SP-Poset `par` groups: `{cd.base_par_groups}` -> `{cd.head_par_groups}` "
        f"(`{_signed(cd.par_group_delta)}`)",
        f"- Parallel spans: `{cd.base_parallel_events}` -> `{cd.head_parallel_events}` "
        f"(`{_signed(cd.parallel_event_delta)}`); parallel maps: "
        f"`{cd.base_parallel_maps}` -> `{cd.head_parallel_maps}`",
        f"- Sequential spans: `{cd.base_sequential_events}` -> `{cd.head_sequential_events}` "
        f"(`{_signed(cd.sequential_event_delta)}`)",
        f"- Concurrency direction: {_md(cd.direction_summary)}",
    ]
    if cd.shifted_services:
        lines.append("- Shifted services: " + ", ".join(f"`{_md(s)}`" for s in cd.shifted_services))
    if delta.added_trace_edges:
        lines.append(_edge_items("Added trace edges", delta.added_trace_edges))
    if delta.removed_trace_edges:
        lines.append(_edge_items("Removed trace edges", delta.removed_trace_edges))
    grades = ", ".join(f"`{_md(g)}`" for g in delta.evidence_grades) or "none"
    ids = ", ".join(f"`{_md(t)}`" for t in delta.trace_ids_cited) or "none"
    lines += [f"- Evidence grades: {grades}", f"- Trace IDs cited: {ids}"]
    return lines


def _render_svg_section(
    svgs: Sequence[DeltaContextSvgArtifact], filenames: dict[str, str]
) -> list[str]:
    lines = [
        "",
        "### 1-Hop Context Delta SVGs",
        "",
        "Legend: green `(+)` added, red `(-)` removed, amber `(~)` modified / "
        "concurrency-shifted, slate = unchanged 1-hop context.",
        "",
    ]
    for art in svgs:
        file_note = f" - `{_md(filenames[art.view_id])}`" if art.view_id in filenames else ""
        lines.append(
            f"- `{_md(art.view_id)}`: nodes `+{len(art.added_nodes)}/-{len(art.removed_nodes)}`, "
            f"edges `+{len(art.added_edges)}/-{len(art.removed_edges)}`, "
            f"1-hop context nodes `{len(art.one_hop_context_nodes)}`{file_note}"
        )
    return lines


def render_wedge_markdown_sections(
    *,
    git_range: GitRangeResolution | None,
    trace_delta: TraceRegressionDelta | None,
    materiality: MaterialityDecision | None,
    delta_svgs: Sequence[DeltaContextSvgArtifact],
    svg_filenames: dict[str, str] | None = None,
) -> str:
    """Objective-only Markdown sections appended to the PR report (empty when nothing to add)."""
    lines: list[str] = []
    if git_range is not None or materiality is not None:
        lines += _render_git_section(git_range, materiality)
    if trace_delta is not None:
        lines += _render_trace_section(trace_delta)
    if delta_svgs:
        lines += _render_svg_section(delta_svgs, svg_filenames or {})
    return "\n".join(lines)
