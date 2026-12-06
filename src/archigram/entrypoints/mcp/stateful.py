"""Stateful in-memory Canonical IR + SP-Poset MCP store and `archigram_project` engine."""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

import rustworkx as rx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from archigram.domain.concurrency import (
    ConcurrencyMode,
    PosetCotreeNode,
    PosetModuleKind,
    SpanInterval,
    cluster_overlapping_siblings,
    decompose_causal_poset,
)
from archigram.domain.diagnostics import QualityProfile, resolve_quality_profile
from archigram.domain.glob import matches_glob
from archigram.domain.ir import (
    CanonicalIR,
    InteractionTraceIR,
    NodeKind,
    StructuralGraphIR,
    SyncKind,
    TraceEvent,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

DEFAULT_MCP_HOST: Final[str] = "127.0.0.1"
DEFAULT_MCP_PORT: Final[int] = 8765
_CORE_DEFAULT_MIN: Final[int] = 8
_CORE_DEFAULT_MAX: Final[int] = 12
_MAX_POSET_EVENTS: Final[int] = 250
_MAX_NODE_CARDS: Final[int] = 20
_MAX_SIGNATURES_PER_CARD: Final[int] = 5


class McpTransport(StrEnum):
    """Supported FastMCP server transports (`stdio`, `streamable-http`, `sse`)."""

    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable-http"
    SSE = "sse"


def normalize_allowed_roots(
    allowed_roots: Sequence[Path | str] | None = None,
) -> tuple[Path, ...]:
    """Resolve and validate non-empty allowlisted directory roots (defaults to CWD)."""
    if allowed_roots is None:
        return (Path.cwd().resolve(),)
    if not allowed_roots:
        msg = "At least one allowlisted root directory is required."
        raise ValueError(msg)
    resolved_roots: list[Path] = []
    for root in allowed_roots:
        resolved = Path(root).resolve()
        if not resolved.exists() or not resolved.is_dir():
            msg = f"Allowlisted root must be an existing directory: {root}"
            raise ValueError(msg)
        resolved_roots.append(resolved)
    return tuple(resolved_roots)


def resolve_allowlisted_path(
    candidate: str | Path,
    allowed_roots: Sequence[Path | str] | None = None,
    *,
    must_exist: bool = True,
    allowed_suffixes: Sequence[str] | None = None,
) -> Path:
    """Resolve `candidate` strictly inside `allowed_roots`, rejecting traversal & symlink escape."""
    raw_str = str(candidate)
    if not raw_str.strip() or "\x00" in raw_str:
        msg = "Path must be a non-empty string without null bytes."
        raise ValueError(msg)

    raw_path = Path(raw_str)
    if ".." in raw_path.parts:
        msg = f"Path traversal ('..') is forbidden outside allowlist: {raw_str!r}"
        raise ValueError(msg)

    roots = normalize_allowed_roots(allowed_roots)
    target = raw_path if raw_path.is_absolute() else roots[0] / raw_path
    resolved = target.resolve(strict=False)
    if not any(resolved.is_relative_to(root) for root in roots):
        msg = f"Path escapes allowlisted root(s): {raw_str!r}"
        raise ValueError(msg)

    if allowed_suffixes is not None:
        suffix_set = {s.lower() for s in allowed_suffixes}
        if raw_path.suffix.lower() not in suffix_set or resolved.suffix.lower() not in suffix_set:
            msg = (
                f"Disallowed file extension {resolved.suffix!r} for {raw_str!r}; "
                f"allowed extensions: {sorted(suffix_set)}"
            )
            raise ValueError(msg)

    if must_exist and not resolved.exists():
        msg = f"Allowlisted path does not exist: {raw_str!r}"
        raise FileNotFoundError(msg)
    return resolved


def display_relative_path(resolved: Path, roots: tuple[Path, ...]) -> str:
    """Return a clean path relative to the matching allowlisted root."""
    for root in roots:
        if resolved.is_relative_to(root):
            rel = resolved.relative_to(root).as_posix()
            return rel or "."
    return resolved.name


class ProjectRequest(BaseModel):
    """Typed closed-world request payload for `archigram_project`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_path: str
    scope: str | None = None
    depth: int = Field(default=2, ge=0, le=6)
    max_nodes: int = Field(default=12, ge=1, le=50)
    session_id: str = "default"
    include_edge_rollups: bool = True
    quality: QualityProfile | None = None


class ContainerNodeCardRollup(BaseModel):
    """Rolled-up container/module summary for Node Cards when nodes are summarized or omitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    container_id: str
    member_count: int = Field(ge=0)
    hidden_member_ids: tuple[str, ...] = Field(default_factory=tuple)
    edge_count_by_relation: dict[str, int] = Field(default_factory=dict)
    top_signatures: tuple[str, ...] = Field(default_factory=tuple)


class ProjectedNode(BaseModel):
    """Focused node entry returned inside a `ProjectedGraphResponse`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str
    label: str
    kind: NodeKind
    parent_id: str | None = None
    score: float = Field(default=0.0, ge=0.0)
    in_degree: int = Field(default=0, ge=0)
    out_degree: int = Field(default=0, ge=0)
    is_container: bool = False
    member_count: int = Field(default=1, ge=1)
    top_signatures: tuple[str, ...] = Field(default_factory=tuple)


class ProjectedEdge(BaseModel):
    """Deterministic directed edge between focused nodes or rolled-up containers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    target: str
    relation: str
    edge_count: int = Field(default=1, ge=1)
    weight: float = Field(default=1.0, gt=0.0)
    sync_kind: SyncKind = SyncKind.SYNC
    sample_signatures: tuple[str, ...] = Field(default_factory=tuple)


class SPPosetSummary(BaseModel):
    """Cached Series-Parallel / Prime modular poset decomposition summary for trace IR."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root_kind: PosetModuleKind
    concurrency_mode: ConcurrencyMode
    total_events: int = Field(ge=0)
    series_modules: int = Field(default=0, ge=0)
    parallel_modules: int = Field(default=0, ge=0)
    prime_modules: int = Field(default=0, ge=0)
    leaf_count: int = Field(default=0, ge=0)
    max_parallel_width: int = Field(default=0, ge=0)
    has_induced_n_witness: bool = False


class ProjectionProvenance(BaseModel):
    """Provenance and caching metadata for an `archigram_project` response."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_path: str
    ir_mode: str
    ir_digest_sha256: str
    cached: bool
    raw_node_count: int = Field(ge=0)
    raw_edge_count: int = Field(ge=0)
    projected_node_count: int = Field(ge=0)
    projected_edge_count: int = Field(ge=0)


class ProjectedGraphResponse(BaseModel):
    """Deterministic bounded graph/trace projection payload returned by `archigram_project`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool = True
    error_code: str | None = None
    message: str = ""
    repair_hint: str = ""
    session_id: str = "default"
    scope: str | None = None
    depth: int = Field(default=2, ge=0, le=6)
    max_nodes: int = Field(default=12, ge=1, le=50)
    quality: QualityProfile | None = None
    nodes: tuple[ProjectedNode, ...] = Field(default_factory=tuple)
    edges: tuple[ProjectedEdge, ...] = Field(default_factory=tuple)
    node_cards: tuple[ContainerNodeCardRollup, ...] = Field(default_factory=tuple)
    sp_poset: SPPosetSummary | None = None
    provenance: ProjectionProvenance | None = None
    truncation_note: str = ""


@dataclass(frozen=True, slots=True)
class _NodeMeta:
    label: str
    kind: NodeKind
    parent_id: str | None
    signatures: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _RawEdgeMeta:
    source: str
    target: str
    relation: str
    sync_kind: SyncKind
    weight: float
    signature: str = ""


@dataclass(frozen=True, slots=True)
class CachedIRArtifact:
    """In-memory cached Canonical IR, rustworkx graph, PageRank scores, and SP-Poset."""

    resolved_path: Path
    display_path: str
    stat_fingerprint: tuple[tuple[str, int, int], ...]
    ir_digest_sha256: str
    ir: CanonicalIR
    rx_graph: rx.PyDiGraph[str, float]
    sorted_nodes: tuple[str, ...]
    sym_to_idx: dict[str, int]
    node_meta: dict[str, _NodeMeta]
    raw_edges: tuple[_RawEdgeMeta, ...]
    pagerank_scores: dict[str, float]
    in_degrees: dict[str, int]
    out_degrees: dict[str, int]
    containers: dict[str, tuple[str, ...]]
    container_of: dict[str, str]
    sp_poset: PosetCotreeNode | None
    sp_poset_summary: SPPosetSummary | None


@dataclass(slots=True)
class _SessionCache:
    by_path: dict[str, CachedIRArtifact] = field(default_factory=dict)
    by_digest: dict[tuple[str, str], CachedIRArtifact] = field(default_factory=dict)


def _compute_stat_fingerprint(resolved: Path) -> tuple[tuple[str, int, int], ...]:
    if resolved.is_file():
        st = resolved.stat()
        return ((resolved.name, st.st_mtime_ns, st.st_size),)
    entries: list[tuple[str, int, int]] = []
    for root_str, dirnames, filenames in os.walk(resolved):
        dirnames[:] = sorted(
            d for d in dirnames if d not in {"__pycache__", ".git", ".venv", "node_modules"}
        )
        root_path = Path(root_str)
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            full_path = root_path / name
            st = full_path.stat()
            rel = full_path.relative_to(resolved).as_posix()
            entries.append((rel, st.st_mtime_ns, st.st_size))
    entries.sort()
    return tuple(entries)


def _infer_container_id(sym_id: str, parent_id: str | None) -> str:
    if parent_id is not None:
        return parent_id
    if "." in sym_id:
        return sym_id.rsplit(".", 1)[0]
    if "/" in sym_id:
        return sym_id.rsplit("/", 1)[0]
    return "<root>"


def _extract_structural_meta(
    ir: StructuralGraphIR,
) -> tuple[
    tuple[str, ...],
    dict[str, _NodeMeta],
    tuple[_RawEdgeMeta, ...],
]:
    sorted_nodes = tuple(sorted(ir.nodes))
    node_meta: dict[str, _NodeMeta] = {}
    for sym_id in sorted_nodes:
        node = ir.nodes[sym_id]
        sigs = tuple(m.signature or m.name for m in node.members[:_MAX_SIGNATURES_PER_CARD])
        node_meta[sym_id] = _NodeMeta(
            label=node.label,
            kind=node.kind,
            parent_id=node.parent_id,
            signatures=sigs or (node.label,),
        )
    raw_edges = tuple(
        _RawEdgeMeta(
            source=edge.source,
            target=edge.target,
            relation=edge.relation.value,
            sync_kind=edge.sync_kind,
            weight=float(edge.weight),
        )
        for edge in sorted(
            ir.edges,
            key=lambda e: (e.source, e.target, e.relation.value, e.edge_id),
        )
    )
    return sorted_nodes, node_meta, raw_edges


def _extract_trace_meta(
    ir: InteractionTraceIR,
) -> tuple[
    tuple[str, ...],
    dict[str, _NodeMeta],
    tuple[_RawEdgeMeta, ...],
]:
    sorted_nodes = tuple(sorted(ir.participants))
    sigs_by_part: dict[str, list[str]] = defaultdict(list)
    raw_edges: list[_RawEdgeMeta] = []
    for event in sorted(ir.events.values(), key=lambda ev: (ev.start_ns, ev.end_ns, ev.event_id)):
        sigs_by_part[event.caller_id].append(event.signature)
        sigs_by_part[event.callee_id].append(event.signature)
        raw_edges.append(
            _RawEdgeMeta(
                source=event.caller_id,
                target=event.callee_id,
                relation="calls",
                sync_kind=event.sync_kind,
                weight=1.0,
                signature=event.signature,
            )
        )
    node_meta: dict[str, _NodeMeta] = {}
    for pid in sorted_nodes:
        part = ir.participants[pid]
        unique_sigs = tuple(dict.fromkeys(sigs_by_part.get(pid, ())))[:_MAX_SIGNATURES_PER_CARD]
        node_meta[pid] = _NodeMeta(
            label=part.label,
            kind=part.kind,
            parent_id=None,
            signatures=unique_sigs or (part.label,),
        )
    return sorted_nodes, node_meta, tuple(raw_edges)


def _build_rx_and_scores(
    sorted_nodes: tuple[str, ...],
    raw_edges: tuple[_RawEdgeMeta, ...],
) -> tuple[
    rx.PyDiGraph[str, float],
    dict[str, int],
    dict[str, float],
    dict[str, int],
    dict[str, int],
]:
    graph: rx.PyDiGraph[str, float] = rx.PyDiGraph(multigraph=True)
    sym_to_idx: dict[str, int] = {}
    for sym_id in sorted_nodes:
        sym_to_idx[sym_id] = graph.add_node(sym_id)
    for edge in raw_edges:
        graph.add_edge(sym_to_idx[edge.source], sym_to_idx[edge.target], edge.weight)

    node_count = len(sorted_nodes)
    if node_count == 0:
        return graph, sym_to_idx, {}, {}, {}
    if graph.num_edges() == 0:
        uniform = round(1.0 / float(node_count), 8)
        pagerank = dict.fromkeys(sorted_nodes, uniform)
    else:
        raw_pr = dict(rx.pagerank(graph, alpha=0.85, weight_fn=float, max_iter=100, tol=1e-6))
        pagerank = {
            sym_id: round(float(raw_pr.get(sym_to_idx[sym_id], 0.0)), 8) for sym_id in sorted_nodes
        }
    in_deg = {sym_id: graph.in_degree(sym_to_idx[sym_id]) for sym_id in sorted_nodes}
    out_deg = {sym_id: graph.out_degree(sym_to_idx[sym_id]) for sym_id in sorted_nodes}
    return graph, sym_to_idx, pagerank, in_deg, out_deg


def _build_trace_causal_edges(events: Mapping[str, TraceEvent]) -> tuple[tuple[str, str], ...]:
    edges: set[tuple[str, str]] = set()
    for eid, event in events.items():
        if (
            event.parent_event_id is not None
            and event.parent_event_id in events
            and event.parent_event_id != eid
        ):
            edges.add((event.parent_event_id, eid))
        for link_id in event.causal_links:
            if link_id in events and link_id != eid:
                edges.add((link_id, eid))
    return tuple(sorted(edges))


def _summarize_cotree(
    cotree: PosetCotreeNode,
    total_events: int,
) -> SPPosetSummary:
    counts = {"series": 0, "parallel": 0, "prime": 0, "leaf": 0}
    max_width = 1
    has_n_witness = False
    stack: list[PosetCotreeNode] = [cotree]
    while stack:
        node = stack.pop()
        counts[node.kind.value] += 1
        if node.kind is PosetModuleKind.PARALLEL:
            max_width = max(max_width, len(node.children))
        if node.induced_n_witness is not None:
            has_n_witness = True
        stack.extend(node.children)
    return SPPosetSummary(
        root_kind=cotree.kind,
        concurrency_mode=cotree.concurrency_mode,
        total_events=total_events,
        series_modules=counts["series"],
        parallel_modules=counts["parallel"],
        prime_modules=counts["prime"],
        leaf_count=counts["leaf"],
        max_parallel_width=max_width,
        has_induced_n_witness=has_n_witness,
    )


def _compute_trace_poset(
    ir: InteractionTraceIR,
) -> tuple[PosetCotreeNode | None, SPPosetSummary | None]:
    if not ir.events:
        return None, None
    if len(ir.events) <= _MAX_POSET_EVENTS:
        edges = _build_trace_causal_edges(ir.events)
        cotree = decompose_causal_poset(sorted(ir.events), edges)
        return cotree, _summarize_cotree(cotree, len(ir.events))

    intervals = [
        SpanInterval(
            event_id=ev.event_id,
            parent_event_id=ev.parent_event_id,
            clock_domain_id=ev.clock_domain_id,
            start_ns=ev.start_ns,
            end_ns=ev.end_ns,
            callee_id=ev.callee_id,
            signature=ev.signature,
        )
        for ev in ir.events.values()
    ]
    clusters = cluster_overlapping_siblings(intervals, epsilon_ns=0)
    max_width = max((len(c.event_ids) for c in clusters), default=1)
    summary = SPPosetSummary(
        root_kind=PosetModuleKind.SERIES,
        concurrency_mode=ConcurrencyMode.WEAK_SEQUENCING,
        total_events=len(ir.events),
        leaf_count=len(ir.events),
        max_parallel_width=max_width,
    )
    return None, summary


def _build_containers(
    sorted_nodes: tuple[str, ...],
    node_meta: Mapping[str, _NodeMeta],
) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    container_of: dict[str, str] = {}
    for sym_id in sorted_nodes:
        cid = _infer_container_id(sym_id, node_meta[sym_id].parent_id)
        grouped[cid].append(sym_id)
        container_of[sym_id] = cid
    containers = {cid: tuple(members) for cid, members in sorted(grouped.items())}
    return containers, container_of


def _build_cached_artifact(
    resolved: Path,
    display_path: str,
    fingerprint: tuple[tuple[str, int, int], ...],
    digest_sha256: str,
    ir: CanonicalIR,
) -> CachedIRArtifact:
    if isinstance(ir, StructuralGraphIR):
        sorted_nodes, node_meta, raw_edges = _extract_structural_meta(ir)
        sp_poset: PosetCotreeNode | None = None
        sp_summary: SPPosetSummary | None = None
    else:
        sorted_nodes, node_meta, raw_edges = _extract_trace_meta(ir)
        sp_poset, sp_summary = _compute_trace_poset(ir)

    graph, sym_to_idx, pagerank, in_deg, out_deg = _build_rx_and_scores(sorted_nodes, raw_edges)
    containers, container_of = _build_containers(sorted_nodes, node_meta)
    return CachedIRArtifact(
        resolved_path=resolved,
        display_path=display_path,
        stat_fingerprint=fingerprint,
        ir_digest_sha256=digest_sha256,
        ir=ir,
        rx_graph=graph,
        sorted_nodes=sorted_nodes,
        sym_to_idx=sym_to_idx,
        node_meta=node_meta,
        raw_edges=raw_edges,
        pagerank_scores=pagerank,
        in_degrees=in_deg,
        out_degrees=out_deg,
        containers=containers,
        container_of=container_of,
        sp_poset=sp_poset,
        sp_poset_summary=sp_summary,
    )


class StatefulMcpSessionStore:
    """Per-session in-memory cache storing CanonicalIR, rustworkx scores, and SP-Posets."""

    def __init__(self) -> None:
        self._sessions: dict[str, _SessionCache] = {}

    def _session(self, session_id: str) -> _SessionCache:
        key = session_id.strip() or "default"
        cache = self._sessions.get(key)
        if cache is None:
            cache = _SessionCache()
            self._sessions[key] = cache
        return cache

    def get_or_load(
        self,
        resolved_path: Path,
        display_path: str,
        *,
        session_id: str = "default",
        ir_loader: Callable[[Path], CanonicalIR],
    ) -> tuple[CachedIRArtifact, bool]:
        """Return `(CachedIRArtifact, cached)` keyed by session, allowlisted path, and digest."""
        cache = self._session(session_id)
        path_key = str(resolved_path)
        fingerprint = _compute_stat_fingerprint(resolved_path)
        existing = cache.by_path.get(path_key)
        if existing is not None and existing.stat_fingerprint == fingerprint:
            return existing, True

        ir = ir_loader(resolved_path)
        digest_sha = hashlib.sha256(ir.model_dump_json().encode("utf-8")).hexdigest()
        digest_entry = cache.by_digest.get((path_key, digest_sha))
        if digest_entry is not None:
            refreshed = CachedIRArtifact(
                resolved_path=digest_entry.resolved_path,
                display_path=display_path,
                stat_fingerprint=fingerprint,
                ir_digest_sha256=digest_sha,
                ir=digest_entry.ir,
                rx_graph=digest_entry.rx_graph,
                sorted_nodes=digest_entry.sorted_nodes,
                sym_to_idx=digest_entry.sym_to_idx,
                node_meta=digest_entry.node_meta,
                raw_edges=digest_entry.raw_edges,
                pagerank_scores=digest_entry.pagerank_scores,
                in_degrees=digest_entry.in_degrees,
                out_degrees=digest_entry.out_degrees,
                containers=digest_entry.containers,
                container_of=digest_entry.container_of,
                sp_poset=digest_entry.sp_poset,
                sp_poset_summary=digest_entry.sp_poset_summary,
            )
            cache.by_path[path_key] = refreshed
            return refreshed, True

        artifact = _build_cached_artifact(resolved_path, display_path, fingerprint, digest_sha, ir)
        cache.by_path[path_key] = artifact
        cache.by_digest[(path_key, digest_sha)] = artifact
        return artifact, False

    def reset(self, session_id: str | None = None) -> None:
        """Clear cached graph and SP-Poset entries for one session or all sessions."""
        if session_id is None:
            self._sessions.clear()
            return
        self._sessions.pop(session_id.strip() or "default", None)

    def cached_entry_count(self, session_id: str = "default") -> int:
        """Return number of cached artifacts currently held for `session_id`."""
        cache = self._sessions.get(session_id.strip() or "default")
        return len(cache.by_path) if cache is not None else 0


_DEFAULT_SESSION_STORE = StatefulMcpSessionStore()


def _node_rank_key(artifact: CachedIRArtifact, sym_id: str) -> tuple[float, int, str]:
    pr = artifact.pagerank_scores.get(sym_id, 0.0)
    deg = artifact.in_degrees.get(sym_id, 0) + artifact.out_degrees.get(sym_id, 0)
    return (-pr, -deg, sym_id)


def _matches_scope_text(sym_id: str, label: str, needle: str, *, is_glob: bool) -> bool:
    if is_glob:
        return matches_glob(sym_id, needle) or matches_glob(label, needle)
    needle_lower = needle.lower()
    return needle_lower in sym_id.lower() or needle_lower in label.lower()


def _match_scope_nodes(artifact: CachedIRArtifact, scope: str) -> list[str]:
    needle = scope.strip()
    is_glob = any(ch in needle for ch in ("*", "?", "["))
    if is_glob:
        matched = [
            sym_id
            for sym_id in artifact.sorted_nodes
            if _matches_scope_text(sym_id, artifact.node_meta[sym_id].label, needle, is_glob=True)
        ]
        matched.sort(key=lambda sym: _node_rank_key(artifact, sym))
        return matched

    exact = [sym_id for sym_id in artifact.sorted_nodes if sym_id == needle]
    partial = [
        sym_id
        for sym_id in artifact.sorted_nodes
        if sym_id != needle
        and _matches_scope_text(sym_id, artifact.node_meta[sym_id].label, needle, is_glob=False)
    ]
    partial.sort(key=lambda sym: _node_rank_key(artifact, sym))
    return [*exact, *partial]


def _bfs_undirected_distances(
    artifact: CachedIRArtifact,
    seeds: Sequence[str],
    max_depth: int,
) -> dict[str, int]:
    distances: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque()
    for sym_id in seeds:
        if sym_id not in distances:
            distances[sym_id] = 0
            queue.append((sym_id, 0))
    if max_depth <= 0:
        return distances

    graph = artifact.rx_graph
    while queue:
        curr, dist = queue.popleft()
        if dist >= max_depth:
            continue
        idx = artifact.sym_to_idx[curr]
        neighbors = set(graph.predecessor_indices(idx)) | set(graph.successor_indices(idx))
        for nbr_idx in neighbors:
            nbr_id = graph[nbr_idx]
            if nbr_id not in distances:
                distances[nbr_id] = dist + 1
                queue.append((nbr_id, dist + 1))
    return distances


def _target_budget_cap(raw_count: int, max_nodes: int, has_scope: bool) -> int:
    if raw_count <= max_nodes:
        return raw_count
    if has_scope:
        return max_nodes
    if max_nodes >= _CORE_DEFAULT_MIN:
        return min(max_nodes, _CORE_DEFAULT_MAX)
    return max_nodes


def _select_focused_nodes(
    artifact: CachedIRArtifact,
    scope: str | None,
    depth: int,
    max_nodes: int,
) -> tuple[tuple[str, ...], str]:
    raw_count = len(artifact.sorted_nodes)
    if raw_count == 0:
        return (), "Source IR contains 0 nodes."

    clean_scope = scope.strip() if scope is not None else ""
    cap = _target_budget_cap(raw_count, max_nodes, has_scope=bool(clean_scope))
    if not clean_scope:
        ranked = sorted(artifact.sorted_nodes, key=lambda sym: _node_rank_key(artifact, sym))
        focused = tuple(ranked[:cap])
        note = (
            f"Projected top {len(focused)}/{raw_count} core nodes by PageRank/degree "
            f"(max_nodes={max_nodes})."
            if len(focused) < raw_count
            else ""
        )
        return focused, note

    seeds = _match_scope_nodes(artifact, clean_scope)
    if not seeds:
        return (), (
            f"No symbols matched scope {clean_scope!r} across {raw_count} raw nodes; "
            "widen scope or omit scope for top core hubs."
        )

    distances = _bfs_undirected_distances(artifact, seeds, depth)
    ranked_scope = sorted(
        distances,
        key=lambda sym: (distances[sym], *_node_rank_key(artifact, sym)),
    )
    focused = tuple(ranked_scope[:cap])
    note = (
        f"Scope {clean_scope!r} (depth={depth}) matched {len(ranked_scope)} nodes; "
        f"truncated to {len(focused)} (max_nodes={max_nodes})."
        if len(focused) < len(ranked_scope)
        else ""
    )
    return focused, note


def _build_projected_nodes(
    artifact: CachedIRArtifact,
    focused_ids: tuple[str, ...],
) -> tuple[ProjectedNode, ...]:
    nodes: list[ProjectedNode] = []
    for sym_id in focused_ids:
        meta = artifact.node_meta[sym_id]
        members = artifact.containers.get(sym_id, ())
        nodes.append(
            ProjectedNode(
                node_id=sym_id,
                label=meta.label,
                kind=meta.kind,
                parent_id=meta.parent_id,
                score=artifact.pagerank_scores.get(sym_id, 0.0),
                in_degree=artifact.in_degrees.get(sym_id, 0),
                out_degree=artifact.out_degrees.get(sym_id, 0),
                is_container=bool(members),
                member_count=max(1, len(members)),
                top_signatures=meta.signatures,
            )
        )
    return tuple(nodes)


def _resolve_focused_endpoint(
    sym_id: str,
    focused_set: frozenset[str],
    artifact: CachedIRArtifact,
) -> str | None:
    if sym_id in focused_set:
        return sym_id
    cursor = artifact.node_meta[sym_id].parent_id
    while cursor is not None:
        if cursor in focused_set:
            return cursor
        parent_meta = artifact.node_meta.get(cursor)
        cursor = parent_meta.parent_id if parent_meta is not None else None
    container = artifact.container_of.get(sym_id)
    if container is not None and container in focused_set:
        return container
    return None


def _build_projected_edges(
    artifact: CachedIRArtifact,
    focused_set: frozenset[str],
    *,
    include_container_rollups: bool,
) -> tuple[ProjectedEdge, ...]:
    grouped: dict[tuple[str, str, str, SyncKind], list[_RawEdgeMeta]] = defaultdict(list)
    for edge in artifact.raw_edges:
        if edge.source in focused_set and edge.target in focused_set:
            src, dst = edge.source, edge.target
        elif include_container_rollups:
            resolved_src = _resolve_focused_endpoint(edge.source, focused_set, artifact)
            resolved_dst = _resolve_focused_endpoint(edge.target, focused_set, artifact)
            if resolved_src is None or resolved_dst is None or resolved_src == resolved_dst:
                continue
            src, dst = resolved_src, resolved_dst
        else:
            continue
        grouped[(src, dst, edge.relation, edge.sync_kind)].append(edge)

    projected: list[ProjectedEdge] = []
    for (src, dst, rel, sync_kind), items in sorted(grouped.items()):
        sigs = tuple(dict.fromkeys(e.signature for e in items if e.signature))[:3]
        projected.append(
            ProjectedEdge(
                source=src,
                target=dst,
                relation=rel,
                edge_count=len(items),
                weight=round(sum(e.weight for e in items), 6),
                sync_kind=sync_kind,
                sample_signatures=sigs,
            )
        )
    return tuple(projected)


def _build_node_card_rollups(
    artifact: CachedIRArtifact,
    focused_set: frozenset[str],
) -> tuple[ContainerNodeCardRollup, ...]:
    edge_counts_by_cid: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for edge in artifact.raw_edges:
        src_c = artifact.container_of.get(edge.source)
        dst_c = artifact.container_of.get(edge.target)
        if src_c is not None:
            edge_counts_by_cid[src_c][edge.relation] += 1
        if dst_c is not None and dst_c != src_c:
            edge_counts_by_cid[dst_c][edge.relation] += 1

    cards: list[ContainerNodeCardRollup] = []
    for cid, members in artifact.containers.items():
        hidden = tuple(m for m in members if m not in focused_set)
        ranked_members = sorted(members, key=lambda sym: _node_rank_key(artifact, sym))
        sigs: list[str] = []
        for member_id in ranked_members:
            for sig in artifact.node_meta[member_id].signatures:
                if sig not in sigs:
                    sigs.append(sig)
                if len(sigs) >= _MAX_SIGNATURES_PER_CARD:
                    break
            if len(sigs) >= _MAX_SIGNATURES_PER_CARD:
                break
        cards.append(
            ContainerNodeCardRollup(
                container_id=cid,
                member_count=len(members),
                hidden_member_ids=hidden,
                edge_count_by_relation=dict(sorted(edge_counts_by_cid.get(cid, {}).items())),
                top_signatures=tuple(sigs),
            )
        )

    cards.sort(key=lambda c: (-len(c.hidden_member_ids), -c.member_count, c.container_id))
    return tuple(cards[:_MAX_NODE_CARDS])


def _project_error_response(
    request: ProjectRequest,
    *,
    error_code: str,
    message: str,
    repair_hint: str,
) -> ProjectedGraphResponse:
    return ProjectedGraphResponse(
        passed=False,
        error_code=error_code,
        message=message,
        repair_hint=repair_hint,
        session_id=request.session_id,
        scope=request.scope,
        depth=request.depth,
        max_nodes=request.max_nodes,
        quality=request.quality,
    )


def project_allowlisted_graph(
    request: ProjectRequest,
    *,
    allowed_roots: Sequence[Path | str] | None = None,
    session_store: StatefulMcpSessionStore | None = None,
    ir_loader: Callable[[Path], CanonicalIR],
) -> ProjectedGraphResponse:
    """Load/cache Canonical IR for `request.source_path` and project bounded nodes & Node Cards."""
    store = session_store if session_store is not None else _DEFAULT_SESSION_STORE
    try:
        roots = normalize_allowed_roots(allowed_roots)
        resolved = resolve_allowlisted_path(request.source_path, roots, must_exist=True)
        display_path = display_relative_path(resolved, roots)
        artifact, cached = store.get_or_load(
            resolved,
            display_path,
            session_id=request.session_id,
            ir_loader=ir_loader,
        )
    except FileNotFoundError as exc:
        return _project_error_response(
            request,
            error_code="SOURCE_NOT_FOUND",
            message=str(exc),
            repair_hint="Provide an existing source file or directory inside the allowlisted root.",
        )
    except (ValueError, OSError, SyntaxError, ValidationError) as exc:
        return _project_error_response(
            request,
            error_code="SOURCE_EXTRACTION_REJECTED",
            message=str(exc),
            repair_hint=(
                "Pass a valid source path strictly inside the allowlisted root "
                "(no '..' traversal or escaping symlinks)."
            ),
        )

    focused_ids, truncation_note = _select_focused_nodes(
        artifact,
        request.scope,
        request.depth,
        request.max_nodes,
    )
    focused_set = frozenset(focused_ids)
    nodes = _build_projected_nodes(artifact, focused_ids)
    edges = _build_projected_edges(
        artifact,
        focused_set,
        include_container_rollups=request.include_edge_rollups,
    )
    node_cards = (
        _build_node_card_rollups(artifact, focused_set) if request.include_edge_rollups else ()
    )
    provenance = ProjectionProvenance(
        source_path=artifact.display_path,
        ir_mode=artifact.ir.ir_mode,
        ir_digest_sha256=artifact.ir_digest_sha256,
        cached=cached,
        raw_node_count=len(artifact.sorted_nodes),
        raw_edge_count=len(artifact.raw_edges),
        projected_node_count=len(nodes),
        projected_edge_count=len(edges),
    )
    return ProjectedGraphResponse(
        passed=True,
        session_id=request.session_id,
        scope=request.scope,
        depth=request.depth,
        max_nodes=request.max_nodes,
        quality=request.quality,
        nodes=nodes,
        edges=edges,
        node_cards=node_cards,
        sp_poset=artifact.sp_poset_summary,
        provenance=provenance,
        truncation_note=truncation_note,
    )


def validate_project_inputs(  # noqa: PLR0913, PLR0917
    source_path: str,
    scope: str | None = None,
    depth: int = 2,
    max_nodes: int = 12,
    session_id: str = "default",
    include_edge_rollups: bool = True,
    quality: QualityProfile | str | None = None,
) -> ProjectRequest | ProjectedGraphResponse:
    """Validate raw MCP tool arguments into a `ProjectRequest` or structured error response."""
    try:
        resolved_quality = resolve_quality_profile(quality)
        return ProjectRequest(
            source_path=source_path,
            scope=scope,
            depth=depth,
            max_nodes=max_nodes,
            session_id=session_id,
            include_edge_rollups=include_edge_rollups,
            quality=resolved_quality,
        )
    except (ValueError, ValidationError) as exc:
        return ProjectedGraphResponse(
            passed=False,
            error_code="INVALID_PROJECT_REQUEST",
            message=str(exc),
            repair_hint=(
                "Pass valid source_path, depth (0..6), max_nodes (1..50), "
                "and quality ('draft', 'strict', or null)."
            ),
            session_id=session_id,
            scope=scope,
        )


def reset_default_session_store(session_id: str | None = None) -> None:
    """Reset the default module-level `StatefulMcpSessionStore`."""
    _DEFAULT_SESSION_STORE.reset(session_id)


__all__ = [
    "DEFAULT_MCP_HOST",
    "DEFAULT_MCP_PORT",
    "CachedIRArtifact",
    "ContainerNodeCardRollup",
    "McpTransport",
    "ProjectRequest",
    "ProjectedEdge",
    "ProjectedGraphResponse",
    "ProjectedNode",
    "ProjectionProvenance",
    "SPPosetSummary",
    "StatefulMcpSessionStore",
    "display_relative_path",
    "normalize_allowed_roots",
    "project_allowlisted_graph",
    "reset_default_session_store",
    "resolve_allowlisted_path",
    "validate_project_inputs",
]
