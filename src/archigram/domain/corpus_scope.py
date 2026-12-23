"""Corpus-scope `--exclude` path globs applied before (or immediately after) IR construction.

Corpus scope is NOT semantic curation: it only decides which source artifacts (tests, vendor,
node_modules, generated code) enter the Canonical IR. Every semantic abstraction stays post-IR in
CurationSpecV1 so the 5 Gates keep verifying against the unmodified Canonical IR.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TYPE_CHECKING

from archigram.domain.ir import IRNode, StructuralGraphIR

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "filter_structural_ir_by_corpus_scope",
    "matches_corpus_path",
    "normalize_corpus_excludes",
]


def _normalize_pattern(pattern: str) -> str:
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def normalize_corpus_excludes(patterns: Iterable[str]) -> tuple[str, ...]:
    """Validate, normalize, de-duplicate, and sort corpus-scope exclude globs."""
    normalized: set[str] = set()
    for raw in patterns:
        cleaned = _normalize_pattern(raw)
        if not cleaned:
            msg = f"Invalid --exclude glob {raw!r}: must not be blank or only path separators"
            raise ValueError(msg)
        normalized.add(cleaned)
    return tuple(sorted(normalized))


@lru_cache(maxsize=512)
def _compile_path_glob(pattern: str) -> re.Pattern[str]:
    parts: list[str] = []
    idx = 0
    length = len(pattern)
    while idx < length:
        if pattern.startswith("**/", idx):
            parts.append("(?:.*/)?")
            idx += 3
        elif pattern.startswith("**", idx):
            parts.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            parts.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            parts.append("[^/]")
            idx += 1
        else:
            parts.append(re.escape(pattern[idx]))
            idx += 1
    return re.compile("".join(parts), re.DOTALL)


def _matches_single(segments: tuple[str, ...], pattern: str) -> bool:
    regex = _compile_path_glob(pattern)
    if "/" not in pattern:
        # gitignore-like: a slash-free pattern matches any single path segment.
        return any(regex.fullmatch(segment) for segment in segments)
    # A slashed pattern matches the full path or any ancestor directory prefix.
    return any(regex.fullmatch("/".join(segments[:end])) for end in range(len(segments), 0, -1))


def matches_corpus_path(rel_path: str, patterns: Iterable[str]) -> bool:
    """Return True if a repository-relative POSIX path falls inside any exclude glob."""
    cleaned = _normalize_pattern(rel_path)
    if not cleaned:
        return False
    segments = tuple(seg for seg in cleaned.split("/") if seg)
    return any(_matches_single(segments, _normalize_pattern(p)) for p in patterns if p.strip())


def _nearest_surviving_parent(node: IRNode, nodes: dict[str, IRNode], kept: set[str]) -> str | None:
    parent = node.parent_id
    visited: set[str] = set()
    while parent is not None and parent not in kept and parent not in visited:
        visited.add(parent)
        parent_node = nodes.get(parent)
        parent = parent_node.parent_id if parent_node is not None else None
    return parent if parent in kept else None


def filter_structural_ir_by_corpus_scope(
    ir: StructuralGraphIR,
    patterns: Iterable[str],
) -> StructuralGraphIR:
    """Drop nodes whose provenance file_path matches an exclude glob, plus their incident edges.

    Nodes without a provenance file_path are always retained. Surviving children of a removed
    container are re-parented to their nearest surviving ancestor so the containment forest stays
    valid.
    """
    globs = normalize_corpus_excludes(patterns)
    if not globs:
        return ir
    kept = {
        node_id
        for node_id, node in ir.nodes.items()
        if node.provenance.file_path is None
        or not matches_corpus_path(node.provenance.file_path, globs)
    }
    if len(kept) == len(ir.nodes):
        return ir
    new_nodes: dict[str, IRNode] = {}
    for node_id, node in ir.nodes.items():
        if node_id not in kept:
            continue
        parent = _nearest_surviving_parent(node, ir.nodes, kept)
        new_nodes[node_id] = (
            node if parent == node.parent_id else node.model_copy(update={"parent_id": parent})
        )
    new_edges = tuple(edge for edge in ir.edges if edge.source in kept and edge.target in kept)
    metadata = {**ir.metadata, "corpus_excludes": ",".join(globs)}
    return StructuralGraphIR(
        graph_id=ir.graph_id,
        nodes=new_nodes,
        edges=new_edges,
        metadata=metadata,
    )
