"""Pure rule engine that re-normalizes a generic DOT StructuralGraphIR through a tool profile.

A profile is a bundle of pure callables (`ProfileRules`) mapping tool-specific node IDs,
labels, attributes and cluster subgraphs onto hierarchical canonical IDs, `NodeKind` and
`EdgeRelation`. The engine guarantees, independent of the individual rules:

* referential integrity (edges touching dropped nodes are dropped, never left dangling),
* an acyclic containment forest (greedy, order-deterministic cycle breaking),
* idempotence (already-normalized elements carry a `_dot_profile` marker and pass through).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import (
    EdgeRelation,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
    SyncKind,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

PROFILE_MARKER = "_dot_profile"
_EMPTY: Mapping[str, str] = {}


@dataclass(frozen=True, slots=True)
class ProfileContext:
    """Graph-level facts available to node ID mapping rules."""

    graph_id: str
    metadata: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class NodeClass:
    """Classification result for a canonical node."""

    label: str
    kind: NodeKind
    attrs: Mapping[str, str] = field(default_factory=lambda: _EMPTY)


@dataclass(frozen=True, slots=True)
class EdgeClass:
    """Classification result for an edge (`None` from a rule drops the edge)."""

    relation: EdgeRelation
    sync_kind: SyncKind | None = None
    attrs: Mapping[str, str] = field(default_factory=lambda: _EMPTY)


def _no_parent(_symbol_id: str) -> str | None:
    return None


def _no_synthesis(_symbol_id: str) -> NodeClass | None:
    return None


@dataclass(frozen=True, slots=True)
class ProfileRules:
    """Pure per-tool normalization rules consumed by `normalize_with_rules`."""

    name: str
    canonical_ids: Callable[[IRNode, ProfileContext], tuple[str, ...]]
    classify_node: Callable[[str, IRNode], NodeClass]
    classify_edge: Callable[[IREdge], EdgeClass | None]
    logical_parent: Callable[[str], str | None] = _no_parent
    synthesize: Callable[[str], NodeClass | None] = _no_synthesis


def _is_marked(attrs: Mapping[str, str], rules: ProfileRules) -> bool:
    return attrs.get(PROFILE_MARKER) == rules.name


def _extractor(rules: ProfileRules) -> str:
    return f"graphviz_dot/{rules.name}"


def _node_ids(node: IRNode, rules: ProfileRules, ctx: ProfileContext) -> tuple[str, ...]:
    if _is_marked(node.attributes, rules):
        return (node.symbol_id,)
    ordered: dict[str, None] = {}
    for cid in rules.canonical_ids(node, ctx):
        stripped = cid.strip()
        if stripped:
            ordered.setdefault(stripped, None)
    return tuple(ordered)


def _build_node(cid: str, node: IRNode, rules: ProfileRules) -> IRNode:
    provenance = node.provenance.model_copy(update={"extractor": _extractor(rules)})
    if _is_marked(node.attributes, rules):
        return node.model_copy(update={"parent_id": None, "provenance": provenance})
    cls = rules.classify_node(cid, node)
    attrs = {**node.attributes, **cls.attrs, PROFILE_MARKER: rules.name}
    attrs.setdefault("_raw_id", node.symbol_id)
    return IRNode(
        symbol_id=cid,
        label=cls.label.strip() or cid,
        kind=cls.kind,
        members=node.members,
        attributes=attrs,
        provenance=provenance,
    )


def _synthesize_node(cid: str, cls: NodeClass, child: IRNode, rules: ProfileRules) -> IRNode:
    attrs = {**cls.attrs, PROFILE_MARKER: rules.name, "_synthesized": "true"}
    provenance = ProvenanceStamp(
        grade=ProvenanceGrade.DERIVED_DETERMINISTIC,
        extractor=_extractor(rules),
        input_sha256=child.provenance.input_sha256,
        file_path=child.provenance.file_path,
        rule_id=f"dot_profile:{rules.name}",
        backing_ids=(child.symbol_id,),
    )
    return IRNode(
        symbol_id=cid,
        label=cls.label.strip() or cid,
        kind=cls.kind,
        attributes=attrs,
        provenance=provenance,
    )


def _walk_logical_parent(
    cid: str,
    nodes: dict[str, IRNode],
    rules: ProfileRules,
    queue: list[str],
) -> str | None:
    """Return the nearest existing (or freshly synthesized) logical ancestor of `cid`."""
    visited: set[str] = {cid}
    candidate = rules.logical_parent(cid)
    while candidate is not None and candidate not in visited:
        if candidate in nodes:
            return candidate
        visited.add(candidate)
        synth = rules.synthesize(candidate)
        if synth is not None:
            nodes[candidate] = _synthesize_node(candidate, synth, nodes[cid], rules)
            queue.append(candidate)
            return candidate
        candidate = rules.logical_parent(candidate)
    return None


def _cluster_parents(
    ir: StructuralGraphIR,
    raw_to_ids: Mapping[str, tuple[str, ...]],
) -> dict[str, str]:
    """Translate generic cluster containment through the canonical ID mapping."""
    mapped: dict[str, str] = {}
    for raw_id, node in ir.nodes.items():
        parent_ids = raw_to_ids.get(node.parent_id, ()) if node.parent_id is not None else ()
        if not parent_ids:
            continue
        for cid in raw_to_ids.get(raw_id, ()):
            mapped.setdefault(cid, parent_ids[0])
    return mapped


def _reaches(parents: Mapping[str, str | None], start: str, target: str) -> bool:
    curr: str | None = start
    seen: set[str] = set()
    while curr is not None and curr not in seen:
        if curr == target:
            return True
        seen.add(curr)
        curr = parents.get(curr)
    return False


def _resolve_parents(
    nodes: dict[str, IRNode],
    ir: StructuralGraphIR,
    raw_to_ids: Mapping[str, tuple[str, ...]],
    rules: ProfileRules,
) -> None:
    """Assign logical-hierarchy parents (cluster fallback) as an acyclic forest, in place."""
    cluster_parent = _cluster_parents(ir, raw_to_ids)
    candidates: dict[str, str | None] = {}
    queue = list(nodes)
    idx = 0
    while idx < len(queue):
        cid = queue[idx]
        idx += 1
        logical = _walk_logical_parent(cid, nodes, rules, queue)
        candidates[cid] = logical if logical is not None else cluster_parent.get(cid)

    accepted: dict[str, str | None] = {}
    for cid in sorted(candidates):
        parent = candidates[cid]
        valid = parent is not None and parent != cid and parent in nodes
        if parent is None or not valid or _reaches(accepted, parent, cid):
            accepted[cid] = None
        else:
            accepted[cid] = parent
    for cid, parent in accepted.items():
        if nodes[cid].parent_id != parent:
            nodes[cid] = nodes[cid].model_copy(update={"parent_id": parent})


def _edge_class(edge: IREdge, rules: ProfileRules) -> EdgeClass | None:
    if _is_marked(edge.attributes, rules):
        return EdgeClass(edge.relation, edge.sync_kind)
    return rules.classify_edge(edge)


def _make_edge(
    edge: IREdge,
    edge_id: str,
    endpoints: tuple[str, str],
    cls: EdgeClass,
    rules: ProfileRules,
) -> IREdge:
    if cls.sync_kind is not None:
        sync_kind = cls.sync_kind
    elif cls.relation is EdgeRelation.ASYNC_SPAWN:
        sync_kind = SyncKind.ASYNC_FIRE_FORGET
    else:
        sync_kind = SyncKind.SYNC
    return edge.model_copy(
        update={
            "edge_id": edge_id,
            "source": endpoints[0],
            "target": endpoints[1],
            "relation": cls.relation,
            "sync_kind": sync_kind,
            "attributes": {**edge.attributes, **cls.attrs, PROFILE_MARKER: rules.name},
            "provenance": edge.provenance.model_copy(update={"extractor": _extractor(rules)}),
        }
    )


def _unique_edge_id(base: str, seen_ids: set[str]) -> str:
    candidate = base
    suffix = 1
    while candidate in seen_ids:
        candidate = f"{base}#{suffix}"
        suffix += 1
    seen_ids.add(candidate)
    return candidate


def _remap_edges(
    ir: StructuralGraphIR,
    raw_to_ids: Mapping[str, tuple[str, ...]],
    rules: ProfileRules,
) -> tuple[IREdge, ...]:
    """Fan edges out across factored endpoints; drop dangling, merge-induced loops, dupes."""
    out: list[IREdge] = []
    seen_keys: set[tuple[str, str, EdgeRelation]] = set()
    seen_ids: set[str] = set()
    for edge in ir.edges:
        cls = _edge_class(edge, rules)
        sources = raw_to_ids.get(edge.source, ())
        targets = raw_to_ids.get(edge.target, ())
        if cls is None or not sources or not targets:
            continue
        pairs = [(src, dst) for src in sources for dst in targets]
        for pos, (src, dst) in enumerate(pairs):
            key = (src, dst, cls.relation)
            merge_loop = src == dst and edge.source != edge.target
            if merge_loop or key in seen_keys:
                continue
            seen_keys.add(key)
            base_id = edge.edge_id if len(pairs) == 1 else f"{edge.edge_id}~{pos}"
            edge_id = _unique_edge_id(base_id, seen_ids)
            out.append(_make_edge(edge, edge_id, (src, dst), cls, rules))
    return tuple(out)


def normalize_with_rules(ir: StructuralGraphIR, rules: ProfileRules) -> StructuralGraphIR:
    """Apply a tool profile to a generic DOT IR, returning a new referentially-sound IR."""
    ctx = ProfileContext(graph_id=ir.graph_id, metadata=ir.metadata)
    raw_to_ids: dict[str, tuple[str, ...]] = {}
    nodes: dict[str, IRNode] = {}
    for raw_id, node in ir.nodes.items():
        ids = _node_ids(node, rules, ctx)
        raw_to_ids[raw_id] = ids
        for cid in ids:
            if cid not in nodes:
                nodes[cid] = _build_node(cid, node, rules)
    _resolve_parents(nodes, ir, raw_to_ids, rules)
    edges = _remap_edges(ir, raw_to_ids, rules)
    return StructuralGraphIR(
        graph_id=ir.graph_id,
        nodes=nodes,
        edges=edges,
        metadata={**ir.metadata, PROFILE_MARKER: rules.name},
    )
