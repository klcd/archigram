"""Git-blob-SHA AST summary cache for incremental multi-language Tree-Sitter ingestion."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind

if TYPE_CHECKING:
    from collections.abc import Iterable

_CACHE_SCHEMA_VERSION = 1
_EXTRACTOR_NAME = "treesitter-ast-v1"


def compute_git_blob_sha(raw_bytes: bytes) -> str:
    """Compute Git-compatible blob SHA-1 digest without triggering Bandit S324."""
    header = f"blob {len(raw_bytes)}\0".encode("ascii")
    return hashlib.sha1(header + raw_bytes, usedforsecurity=False).hexdigest()


def compute_content_sha256(raw_bytes: bytes) -> str:
    """Compute SHA-256 hex digest of raw file bytes for ProvenanceStamp.input_sha256."""
    return hashlib.sha256(raw_bytes).hexdigest()


def compute_corpus_sha256(entries: Iterable[tuple[str, str]]) -> str:
    """Compute a deterministic corpus SHA-256 across sorted (rel_posix_path, sha256) pairs."""
    return compute_corpus_sha256_presorted(sorted(entries))


def compute_corpus_sha256_presorted(entries: Iterable[tuple[str, str]]) -> str:
    """Compute a deterministic corpus SHA-256 across already-sorted (path, sha256) pairs."""
    digest = hashlib.sha256()
    for rel_path, content_sha256 in entries:
        digest.update(rel_path.encode("utf-8"))
        digest.update(b":")
        digest.update(content_sha256.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class CacheStats:
    """Per-run cache hit/miss telemetry for incremental Tree-Sitter indexing."""

    total_files: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    reused_by_blob_sha: int = 0
    evicted: int = 0


@dataclass(frozen=True, slots=True)
class CachedSymbolRecord:
    """Serializable extracted symbol summary prior to IRNode construction."""

    symbol_id: str
    label: str
    kind: NodeKind
    parent_id: str | None
    line_span: tuple[int, int]
    language: str
    construct: str
    local_name: str


@dataclass(frozen=True, slots=True)
class CachedImportRecord:
    """Serializable extracted import/use directive for cross-file resolution."""

    raw_specifier: str
    imported_names: tuple[str, ...]
    aliases: tuple[tuple[str, str], ...]
    line_span: tuple[int, int]
    is_relative: bool = False


@dataclass(frozen=True, slots=True)
class CachedCallRecord:
    """Serializable extracted call-site record for cross-file call resolution."""

    source_symbol_id: str
    callee_expr: str
    receiver_name: str | None
    callee_name: str
    line_span: tuple[int, int]


@dataclass(frozen=True, slots=True)
class CachedHeritageRecord:
    """Serializable extracted inheritance/implementation relationship."""

    source_symbol_id: str
    target_name: str
    relation: EdgeRelation
    line_span: tuple[int, int]


@dataclass(frozen=True, slots=True)
class ParsedFileSummary:
    """Cached per-file Tree-Sitter extraction summary keyed by Git blob SHA-1."""

    rel_posix_path: str
    blob_sha: str
    content_sha256: str
    language: str
    package_name: str | None
    symbols: tuple[CachedSymbolRecord, ...]
    imports: tuple[CachedImportRecord, ...]
    calls: tuple[CachedCallRecord, ...]
    heritage: tuple[CachedHeritageRecord, ...]
    local_var_types: tuple[tuple[str, str], ...] = ()
    mtime_ns: int = 0
    size: int = 0


def _symbol_to_dict(rec: CachedSymbolRecord) -> dict[str, Any]:
    return {
        "symbol_id": rec.symbol_id,
        "label": rec.label,
        "kind": rec.kind.value,
        "parent_id": rec.parent_id,
        "line_span": [rec.line_span[0], rec.line_span[1]],
        "language": rec.language,
        "construct": rec.construct,
        "local_name": rec.local_name,
    }


def _symbol_from_dict(data: dict[str, Any]) -> CachedSymbolRecord:
    span = data["line_span"]
    return CachedSymbolRecord(
        symbol_id=str(data["symbol_id"]),
        label=str(data["label"]),
        kind=NodeKind(str(data["kind"])),
        parent_id=str(data["parent_id"]) if data.get("parent_id") is not None else None,
        line_span=(int(span[0]), int(span[1])),
        language=str(data["language"]),
        construct=str(data["construct"]),
        local_name=str(data["local_name"]),
    )


def _import_to_dict(rec: CachedImportRecord) -> dict[str, Any]:
    return {
        "raw_specifier": rec.raw_specifier,
        "imported_names": list(rec.imported_names),
        "aliases": [[k, v] for k, v in rec.aliases],
        "line_span": [rec.line_span[0], rec.line_span[1]],
        "is_relative": rec.is_relative,
    }


def _import_from_dict(data: dict[str, Any]) -> CachedImportRecord:
    span = data["line_span"]
    return CachedImportRecord(
        raw_specifier=str(data["raw_specifier"]),
        imported_names=tuple(str(x) for x in data.get("imported_names", ())),
        aliases=tuple((str(pair[0]), str(pair[1])) for pair in data.get("aliases", ())),
        line_span=(int(span[0]), int(span[1])),
        is_relative=bool(data.get("is_relative", False)),
    )


def _call_to_dict(rec: CachedCallRecord) -> dict[str, Any]:
    return {
        "source_symbol_id": rec.source_symbol_id,
        "callee_expr": rec.callee_expr,
        "receiver_name": rec.receiver_name,
        "callee_name": rec.callee_name,
        "line_span": [rec.line_span[0], rec.line_span[1]],
    }


def _call_from_dict(data: dict[str, Any]) -> CachedCallRecord:
    span = data["line_span"]
    recv = data.get("receiver_name")
    return CachedCallRecord(
        source_symbol_id=str(data["source_symbol_id"]),
        callee_expr=str(data["callee_expr"]),
        receiver_name=str(recv) if recv is not None else None,
        callee_name=str(data["callee_name"]),
        line_span=(int(span[0]), int(span[1])),
    )


def _heritage_to_dict(rec: CachedHeritageRecord) -> dict[str, Any]:
    return {
        "source_symbol_id": rec.source_symbol_id,
        "target_name": rec.target_name,
        "relation": rec.relation.value,
        "line_span": [rec.line_span[0], rec.line_span[1]],
    }


def _heritage_from_dict(data: dict[str, Any]) -> CachedHeritageRecord:
    span = data["line_span"]
    return CachedHeritageRecord(
        source_symbol_id=str(data["source_symbol_id"]),
        target_name=str(data["target_name"]),
        relation=EdgeRelation(str(data["relation"])),
        line_span=(int(span[0]), int(span[1])),
    )


def summary_to_dict(summary: ParsedFileSummary) -> dict[str, Any]:
    """Serialize a ParsedFileSummary into a JSON-compatible dictionary."""
    return {
        "rel_posix_path": summary.rel_posix_path,
        "blob_sha": summary.blob_sha,
        "content_sha256": summary.content_sha256,
        "language": summary.language,
        "package_name": summary.package_name,
        "symbols": [_symbol_to_dict(s) for s in summary.symbols],
        "imports": [_import_to_dict(i) for i in summary.imports],
        "calls": [_call_to_dict(c) for c in summary.calls],
        "heritage": [_heritage_to_dict(h) for h in summary.heritage],
        "local_var_types": [[k, v] for k, v in summary.local_var_types],
        "mtime_ns": summary.mtime_ns,
        "size": summary.size,
    }


def summary_from_dict(data: dict[str, Any]) -> ParsedFileSummary:
    """Deserialize a ParsedFileSummary from a JSON dictionary."""
    pkg = data.get("package_name")
    return ParsedFileSummary(
        rel_posix_path=str(data["rel_posix_path"]),
        blob_sha=str(data["blob_sha"]),
        content_sha256=str(data["content_sha256"]),
        language=str(data["language"]),
        package_name=str(pkg) if pkg is not None else None,
        symbols=tuple(_symbol_from_dict(s) for s in data.get("symbols", ())),
        imports=tuple(_import_from_dict(i) for i in data.get("imports", ())),
        calls=tuple(_call_from_dict(c) for c in data.get("calls", ())),
        heritage=tuple(_heritage_from_dict(h) for h in data.get("heritage", ())),
        local_var_types=tuple(
            (str(pair[0]), str(pair[1])) for pair in data.get("local_var_types", ())
        ),
        mtime_ns=int(data.get("mtime_ns", 0)),
        size=int(data.get("size", 0)),
    )


def _read_valid_cache_entries(target: Path | None) -> dict[object, object] | None:
    if target is None or not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if (
        payload.get("schema_version") != _CACHE_SCHEMA_VERSION
        or payload.get("extractor") != _EXTRACTOR_NAME
    ):
        return None
    raw_entries = payload.get("entries")
    return raw_entries if isinstance(raw_entries, dict) else None


class TreeSitterBlobCache:
    """In-memory and optional JSON-persisted AST summary cache keyed by Git blob SHA-1."""

    def __init__(self, cache_path: Path | str | None = None) -> None:
        self._cache_path: Path | None = Path(cache_path) if cache_path is not None else None
        self._entries: dict[str, ParsedFileSummary] = {}
        self._node_cache: dict[str, tuple[str, tuple[IRNode, ...]]] = {}
        self._edge_cache: dict[str, tuple[IREdge, ...]] = {}
        self._file_deps: dict[str, tuple[str, ...]] = {}
        self._reverse_deps: dict[str, set[str]] = {}
        self._unresolved_importers: set[str] = set()
        self._last_root_key: str | None = None
        self._last_stats = CacheStats()
        if self._cache_path is not None and self._cache_path.is_file():
            self.load()

    @property
    def cache_path(self) -> Path | None:
        return self._cache_path

    @property
    def last_stats(self) -> CacheStats:
        return self._last_stats

    @property
    def cache_hits(self) -> int:
        return self._last_stats.cache_hits

    @property
    def cache_misses(self) -> int:
        return self._last_stats.cache_misses

    @property
    def last_root_key(self) -> str | None:
        return self._last_root_key

    def set_last_root_key(self, root_key: str) -> None:
        self._last_root_key = root_key

    def record_stats(self, stats: CacheStats) -> None:
        self._last_stats = stats

    def __len__(self) -> int:
        return len(self._entries)

    def tracked_paths(self) -> tuple[str, ...]:
        """Return sorted relative POSIX paths currently held in the cache."""
        return tuple(sorted(self._entries))

    def get(self, rel_posix_path: str) -> ParsedFileSummary | None:
        """Return cached ParsedFileSummary for a path regardless of digest."""
        return self._entries.get(rel_posix_path)

    def get_if_stat_matches(
        self,
        rel_posix_path: str,
        mtime_ns: int,
        size: int,
    ) -> ParsedFileSummary | None:
        """Fast stat-based cache lookup avoiding disk reads when mtime_ns and size match."""
        entry = self._entries.get(rel_posix_path)
        if entry is None or entry.mtime_ns == 0:
            return None
        if entry.mtime_ns == mtime_ns and entry.size == size:
            return entry
        return None

    def get_if_blob_matches(
        self,
        rel_posix_path: str,
        blob_sha: str,
    ) -> ParsedFileSummary | None:
        """Return cached summary iff the Git blob SHA-1 digest matches."""
        entry = self._entries.get(rel_posix_path)
        if entry is not None and entry.blob_sha == blob_sha:
            return entry
        return None

    def update_stat(
        self, rel_posix_path: str, mtime_ns: int, size: int
    ) -> ParsedFileSummary | None:
        """Update cached mtime_ns/size after a blob-SHA match without re-parsing."""
        entry = self._entries.get(rel_posix_path)
        if entry is None:
            return None
        updated = ParsedFileSummary(
            rel_posix_path=entry.rel_posix_path,
            blob_sha=entry.blob_sha,
            content_sha256=entry.content_sha256,
            language=entry.language,
            package_name=entry.package_name,
            symbols=entry.symbols,
            imports=entry.imports,
            calls=entry.calls,
            heritage=entry.heritage,
            local_var_types=entry.local_var_types,
            mtime_ns=mtime_ns,
            size=size,
        )
        self._entries[rel_posix_path] = updated
        return updated

    def put(
        self,
        summary: ParsedFileSummary,
        nodes: tuple[IRNode, ...] | None = None,
    ) -> None:
        """Store or replace a file's ParsedFileSummary and optional pre-built IRNodes."""
        self._entries[summary.rel_posix_path] = summary
        if nodes is not None:
            self._node_cache[summary.rel_posix_path] = (summary.blob_sha, nodes)
        else:
            self._node_cache.pop(summary.rel_posix_path, None)
        self._edge_cache.pop(summary.rel_posix_path, None)

    def get_cached_nodes(
        self,
        rel_posix_path: str,
        blob_sha: str,
    ) -> tuple[IRNode, ...] | None:
        """Return pre-built IRNode objects if blob_sha matches."""
        cached = self._node_cache.get(rel_posix_path)
        if cached is not None and cached[0] == blob_sha:
            return cached[1]
        return None

    def put_cached_nodes(
        self,
        rel_posix_path: str,
        blob_sha: str,
        nodes: tuple[IRNode, ...],
    ) -> None:
        """Cache pre-built IRNode objects for a specific file and blob SHA."""
        self._node_cache[rel_posix_path] = (blob_sha, nodes)

    def get_cached_edges(self, rel_posix_path: str) -> tuple[IREdge, ...] | None:
        """Return previously resolved outgoing IREdges for a file."""
        return self._edge_cache.get(rel_posix_path)

    def put_cached_edges(self, rel_posix_path: str, edges: tuple[IREdge, ...]) -> None:
        """Store resolved outgoing IREdges for a file."""
        self._edge_cache[rel_posix_path] = edges

    def invalidate_edges(self, rel_posix_path: str) -> None:
        """Invalidate cached outgoing edges for a file."""
        self._edge_cache.pop(rel_posix_path, None)

    def invalidate_all_edges(self) -> None:
        """Clear all cached cross-file edges while retaining parsed file summaries and nodes."""
        self._edge_cache.clear()
        self._file_deps.clear()
        self._reverse_deps.clear()
        self._unresolved_importers.clear()

    def record_file_deps(
        self,
        source_rel: str,
        target_files: Iterable[str],
        *,
        has_unresolved: bool,
    ) -> None:
        """Record cross-file edge dependencies for selective incremental invalidation."""
        for old_tgt in self._file_deps.pop(source_rel, ()):
            rev = self._reverse_deps.get(old_tgt)
            if rev is not None:
                rev.discard(source_rel)
                if not rev:
                    self._reverse_deps.pop(old_tgt, None)
        unique_targets = tuple(sorted(set(target_files)))
        if unique_targets:
            self._file_deps[source_rel] = unique_targets
            for tgt in unique_targets:
                self._reverse_deps.setdefault(tgt, set()).add(source_rel)
        if has_unresolved:
            self._unresolved_importers.add(source_rel)
        else:
            self._unresolved_importers.discard(source_rel)

    def invalidate_affected_edges(
        self,
        changed_files: Iterable[str],
        *,
        has_additions_or_deletions: bool,
    ) -> None:
        """Invalidate only edges for changed files, their dependents, and unresolved importers."""
        to_invalidate: set[str] = set()
        for changed in changed_files:
            to_invalidate.add(changed)
            to_invalidate.update(self._reverse_deps.get(changed, ()))
        if has_additions_or_deletions:
            to_invalidate.update(self._unresolved_importers)
        for rel_path in to_invalidate:
            self._edge_cache.pop(rel_path, None)

    def remove(self, rel_posix_path: str) -> bool:
        """Remove a deleted or stale file from the cache."""
        existed = self._entries.pop(rel_posix_path, None) is not None
        self._node_cache.pop(rel_posix_path, None)
        self._edge_cache.pop(rel_posix_path, None)
        for old_tgt in self._file_deps.pop(rel_posix_path, ()):
            rev = self._reverse_deps.get(old_tgt)
            if rev is not None:
                rev.discard(rel_posix_path)
                if not rev:
                    self._reverse_deps.pop(old_tgt, None)
        self._unresolved_importers.discard(rel_posix_path)
        return existed

    def clear(self) -> None:
        """Clear all cached entries, nodes, edges, and stats."""
        self._entries.clear()
        self._node_cache.clear()
        self._edge_cache.clear()
        self._file_deps.clear()
        self._reverse_deps.clear()
        self._unresolved_importers.clear()
        self._last_root_key = None
        self._last_stats = CacheStats()

    def load(self, cache_path: Path | str | None = None) -> int:
        """Load cached ParsedFileSummary entries from JSON, ignoring corrupt files safely."""
        target = Path(cache_path) if cache_path is not None else self._cache_path
        raw_entries = _read_valid_cache_entries(target)
        if raw_entries is None:
            return 0
        loaded = 0
        for rel_path, raw_item in raw_entries.items():
            if not isinstance(rel_path, str) or not isinstance(raw_item, dict):
                continue
            try:
                summary = summary_from_dict(raw_item)
            except (KeyError, TypeError, ValueError):
                continue
            self._entries[rel_path] = summary
            loaded += 1
        return loaded

    def save(self, cache_path: Path | str | None = None) -> Path | None:
        """Persist cached ParsedFileSummary entries atomically as deterministic JSON."""
        target = Path(cache_path) if cache_path is not None else self._cache_path
        if target is None:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": _CACHE_SCHEMA_VERSION,
            "extractor": _EXTRACTOR_NAME,
            "entries": {key: summary_to_dict(self._entries[key]) for key in sorted(self._entries)},
        }
        tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), "utf-8")
        os.replace(tmp_path, target)
        return target
