"""Standalone offline interactive HTML+SVG target (<300 KB, pinned IDs, foldable SP-Posets)."""

from __future__ import annotations

import hashlib
import html
import json
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from archigram.domain.concurrency import PosetCotreeNode, PosetModuleKind, decompose_causal_poset
from archigram.domain.drift import DriftAuditReport, DriftCitation, DriftFinding, DriftKind
from archigram.domain.ir import (
    CanonicalIR,
    InteractionTraceIR,
    IREdge,
    IRNode,
    StructuralGraphIR,
    SyncKind,
    TraceEvent,
    TraceParticipant,
)
from archigram.domain.spec import NonBlankStr

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from archigram.domain.spec import DiagramViewSpec

HTML_BYTE_BUDGET = 300 * 1024
_RUNTIME_MODEL_TYPES = (NonBlankStr,)
_CANONICAL_IR_ADAPTER: TypeAdapter[CanonicalIR] = TypeAdapter(CanonicalIR)

_NODE_W = 186.0
_NODE_H = 58.0
_TRACE_LEAF_W = 210.0
_TRACE_LEAF_H = 74.0
_GROUP_PAD = 14.0
_GROUP_HDR_H = 30.0
_LAYER_GAP_X = 22.0
_LAYER_GAP_Y = 38.0
_PARALLEL_GAP_X = 14.0
_PARALLEL_GAP_Y = 14.0
_PARALLEL_MAX_COLS = 4
_SERIES_GAP_Y = 26.0
_PRIME_GAP_X = 16.0
_PRIME_GAP_Y = 28.0
_OUTER_PAD = 18.0
_SWIMLANE_BAND_H = 52.0
_MAX_LAYER_COLS = 5
_ANCHOR_GAP = 16.0


class ThemeMode(StrEnum):
    """Initial color-scheme preference for the standalone HTML viewer."""

    AUTO = "auto"
    LIGHT = "light"
    DARK = "dark"


class PinnedNodeAnchor(BaseModel):
    """Pinned deterministic layout bounding box for a rendered node or foldable container."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: NonBlankStr
    dom_id: NonBlankStr
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)
    width: float = Field(gt=0.0, allow_inf_nan=False)
    height: float = Field(gt=0.0, allow_inf_nan=False)
    pinned: bool = True
    collapsed: bool = False


class HtmlAnchorManifest(BaseModel):
    """Persistent deterministic layout-anchor sidecar keyed by canonical node/group ID."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    graph_or_trace_id: NonBlankStr = "default"
    ir_mode: Literal["structural_graph", "interaction_trace"] = "structural_graph"
    nodes: dict[str, PinnedNodeAnchor] = Field(default_factory=dict)


PinnedLayoutAnchor = PinnedNodeAnchor
HtmlAnchorMap = HtmlAnchorManifest


@dataclass(frozen=True, slots=True)
class HtmlCompileResult:
    """Compiled standalone HTML document together with its updated layout-anchor manifest."""

    html: str
    anchors: HtmlAnchorManifest


@dataclass(frozen=True, slots=True)
class _Box:
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True, slots=True)
class _RenderedNode:
    node_id: str
    dom_id: str
    label: str
    kind: str
    subtitle: str
    badge: str
    box: _Box
    parent_group_id: str | None = None
    css_class: str = "ag-n"
    meta: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _RenderedGroup:
    group_id: str
    dom_id: str
    kind: str
    title: str
    subtitle: str
    box: _Box
    collapsed: bool
    parent_group_id: str | None
    member_node_ids: tuple[str, ...]
    span_count: int
    concurrency_width: int
    p50_ns: int
    p95_ns: int
    extra_summary: str = ""


@dataclass(frozen=True, slots=True)
class _RenderedEdge:
    edge_id: str
    src_id: str
    dst_id: str
    label: str
    relation: str
    sync_kind: str
    path_d: str


@dataclass(frozen=True, slots=True)
class _RenderedParticipant:
    participant_id: str
    dom_id: str
    label: str
    kind: str
    x_center: float
    width: float


@dataclass(frozen=True, slots=True)
class _CanvasScene:
    doc_id: str
    ir_mode: Literal["structural_graph", "interaction_trace"]
    title: str
    width: float
    height: float
    nodes: tuple[_RenderedNode, ...]
    groups: tuple[_RenderedGroup, ...]
    edges: tuple[_RenderedEdge, ...]
    participants: tuple[_RenderedParticipant, ...]
    anchors: HtmlAnchorManifest
    summary_pills: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _LayoutTree:
    item_id: str
    is_group: bool
    box: _Box
    children: tuple[_LayoutTree, ...] = ()
    child_rel: tuple[tuple[float, float], ...] = ()
    cotree: PosetCotreeNode | None = None


@dataclass(frozen=True, slots=True)
class _SceneContext:
    title: str
    anchors: HtmlAnchorManifest | None
    collapsed_groups: frozenset[str]


@dataclass(frozen=True, slots=True)
class _ResolvedPlacement:
    desired: Sequence[tuple[str, _Box, bool]]
    resolved: Mapping[str, _Box]


def pinned_dom_id(node_id: str) -> str:
    """Return a deterministic, XSS-safe HTML/SVG DOM ID (`node-<12-hex>`)."""
    digest = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:12]
    return f"node-{digest}"


def load_anchor_manifest(path: Path) -> HtmlAnchorManifest:
    """Load and validate an HtmlAnchorManifest JSON file."""
    return HtmlAnchorManifest.model_validate_json(path.read_text(encoding="utf-8"))


def save_anchor_manifest(manifest: HtmlAnchorManifest, path: Path) -> Path:
    """Persist an HtmlAnchorManifest deterministically as formatted JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = manifest.model_dump(mode="json")
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def _escape_html(text: str) -> str:
    return html.escape(text, quote=True)


def _safe_json_for_script(payload: object) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_num(value: float) -> str:
    rounded = f"{value:.1f}"
    return rounded[:-2] if rounded.endswith(".0") else rounded


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: max(1, limit - 1)]}…"


def _format_duration_ns(duration_ns: int) -> str:
    if duration_ns < 1_000:
        return f"{duration_ns}ns"
    if duration_ns < 1_000_000:
        return f"{duration_ns / 1_000:.1f}µs"
    if duration_ns < 1_000_000_000:
        ms = duration_ns / 1_000_000
        return f"{ms:.1f}ms" if ms >= 10.0 else f"{ms:.2f}ms"
    return f"{duration_ns / 1_000_000_000:.2f}s"


def _percentile_ns(sorted_durations: Sequence[int], pct: int) -> int:
    if not sorted_durations:
        return 0
    if len(sorted_durations) == 1:
        return sorted_durations[0]
    idx = (pct / 100.0) * (len(sorted_durations) - 1)
    lo = int(idx)
    hi = min(len(sorted_durations) - 1, lo + 1)
    frac = idx - lo
    return round(sorted_durations[lo] * (1.0 - frac) + sorted_durations[hi] * frac)


def _boxes_overlap(first: _Box, second: _Box, pad: float = _ANCHOR_GAP) -> bool:
    return not (
        first.x + first.width + pad <= second.x
        or second.x + second.width + pad <= first.x
        or first.y + first.height + pad <= second.y
        or second.y + second.height + pad <= first.y
    )


def _place_unpinned_box(
    cand_x: float,
    cand_y: float,
    width: float,
    height: float,
    occupied: list[_Box],
) -> _Box:
    x = cand_x
    y = cand_y
    for _ in range(len(occupied) + 1):
        candidate = _Box(x=x, y=y, width=width, height=height)
        blocker = next((box for box in occupied if _boxes_overlap(candidate, box)), None)
        if blocker is None:
            return candidate
        y = blocker.y + blocker.height + _ANCHOR_GAP
    return _Box(x=x, y=y, width=width, height=height)


def _resolve_pinned_boxes(
    desired: Sequence[tuple[str, _Box, bool]],
    anchors: HtmlAnchorManifest | None,
) -> dict[str, _Box]:
    pinned_src = (
        {nid: anc for nid, anc in anchors.nodes.items() if anc.pinned}
        if anchors is not None
        else {}
    )
    resolved: dict[str, _Box] = {}
    occupied_leaves: list[_Box] = []
    occupied_groups: list[_Box] = []

    for item_id, base_box, is_group in desired:
        saved = pinned_src.get(item_id)
        if saved is not None:
            box = _Box(
                x=saved.x,
                y=saved.y,
                width=max(base_box.width, saved.width),
                height=max(base_box.height, saved.height),
            )
            resolved[item_id] = box
            (occupied_groups if is_group else occupied_leaves).append(box)

    for item_id, base_box, is_group in desired:
        if item_id in resolved:
            continue
        target_pool = occupied_groups if is_group else occupied_leaves
        box = (
            _place_unpinned_box(
                base_box.x, base_box.y, base_box.width, base_box.height, target_pool
            )
            if target_pool
            else base_box
        )
        resolved[item_id] = box
        target_pool.append(box)

    return resolved


def _is_collapsed(
    group_id: str,
    collapsed_groups: frozenset[str],
    anchors: HtmlAnchorManifest | None,
) -> bool:
    if group_id in collapsed_groups:
        return True
    if anchors is not None and group_id in anchors.nodes:
        return anchors.nodes[group_id].collapsed
    return False


def _compute_dag_layers(
    item_ids: Sequence[str],
    edges: Sequence[tuple[str, str]],
) -> list[list[str]]:
    if not item_ids:
        return []
    ordered_ids = sorted(item_ids)
    idx_of = {nid: idx for idx, nid in enumerate(ordered_ids)}
    adj: list[list[int]] = [[] for _ in ordered_ids]
    indegree = [0] * len(ordered_ids)
    seen: set[tuple[int, int]] = set()
    for src, dst in edges:
        if (
            src in idx_of
            and dst in idx_of
            and src != dst
            and (idx_of[src], idx_of[dst]) not in seen
        ):
            s_i, d_i = idx_of[src], idx_of[dst]
            seen.add((s_i, d_i))
            adj[s_i].append(d_i)
            indegree[d_i] += 1

    depth = _assign_layer_depths(len(ordered_ids), adj, indegree)
    max_depth = max(depth, default=0)
    layers: list[list[str]] = [[] for _ in range(max_depth + 1)]
    for idx, d in enumerate(depth):
        layers[d].append(ordered_ids[idx])
    return _wrap_wide_layers(layers)


def _assign_layer_depths(count: int, adj: list[list[int]], indegree: list[int]) -> list[int]:
    depth = [0] * count
    ready: deque[int] = deque(idx for idx in range(count) if indegree[idx] == 0)
    done = [False] * count
    while len(ready) > 0 or not all(done):
        if not ready:
            nxt = min((idx for idx in range(count) if not done[idx]), key=lambda i: indegree[i])
            ready.append(nxt)
        curr = ready.popleft()
        if done[curr]:
            continue
        done[curr] = True
        for dst in adj[curr]:
            if not done[dst]:
                depth[dst] = max(depth[dst], depth[curr] + 1)
                indegree[dst] = max(0, indegree[dst] - 1)
                if indegree[dst] == 0:
                    ready.append(dst)
    return depth


def _wrap_wide_layers(layers: list[list[str]]) -> list[list[str]]:
    wrapped: list[list[str]] = []
    for layer in layers:
        for start in range(0, len(layer), _MAX_LAYER_COLS):
            wrapped.append(layer[start : start + _MAX_LAYER_COLS])
    return wrapped


def _measure_layered_children(
    child_trees: Mapping[str, _LayoutTree],
    layers: Sequence[Sequence[str]],
    header_offset: float,
    pad: float,
) -> tuple[float, float, dict[str, tuple[float, float]]]:
    row_widths = [
        sum(child_trees[cid].box.width for cid in row) + _LAYER_GAP_X * max(0, len(row) - 1)
        for row in layers
    ]
    inner_w = max(row_widths, default=_NODE_W)
    rel_pos: dict[str, tuple[float, float]] = {}
    cursor_y = header_offset + pad
    for row, row_w in zip(layers, row_widths, strict=True):
        row_h = max(child_trees[cid].box.height for cid in row)
        cursor_x = pad + (inner_w - row_w) / 2.0
        for cid in row:
            tree = child_trees[cid]
            rel_pos[cid] = (cursor_x, cursor_y)
            cursor_x += tree.box.width + _LAYER_GAP_X
        cursor_y += row_h + _LAYER_GAP_Y
    total_w = max(inner_w + 2.0 * pad, _NODE_W + 2.0 * pad)
    total_h = max(cursor_y - _LAYER_GAP_Y + pad, header_offset + _NODE_H + pad)
    return total_w, total_h, rel_pos


def _build_structural_subtree(
    node_id: str,
    nodes: Mapping[str, IRNode],
    children_map: Mapping[str, list[str]],
    edges: Sequence[IREdge],
) -> _LayoutTree:
    child_ids = children_map.get(node_id, [])
    if not child_ids:
        ir_node = nodes[node_id]
        extra_h = 12.0 if ir_node.members else 0.0
        return _LayoutTree(
            item_id=node_id,
            is_group=False,
            box=_Box(0.0, 0.0, _NODE_W, _NODE_H + extra_h),
        )

    child_trees = {
        cid: _build_structural_subtree(cid, nodes, children_map, edges) for cid in child_ids
    }
    anc_map = _subtree_rep_map(child_ids, children_map)
    lifted = [
        (anc_map[e.source], anc_map[e.target])
        for e in edges
        if e.source in anc_map and e.target in anc_map and anc_map[e.source] != anc_map[e.target]
    ]
    layers = _compute_dag_layers(child_ids, lifted)
    total_w, total_h, rel_pos = _measure_layered_children(
        child_trees, layers, _GROUP_HDR_H, _GROUP_PAD
    )
    ordered_children = tuple(child_trees[cid] for cid in child_ids)
    ordered_rel = tuple(rel_pos[cid] for cid in child_ids)
    return _LayoutTree(
        item_id=node_id,
        is_group=True,
        box=_Box(0.0, 0.0, total_w, total_h),
        children=ordered_children,
        child_rel=ordered_rel,
    )


def _subtree_rep_map(
    direct_children: Sequence[str],
    children_map: Mapping[str, list[str]],
) -> dict[str, str]:
    rep: dict[str, str] = {}
    for cid in direct_children:
        stack = [cid]
        while stack:
            curr = stack.pop()
            rep[curr] = cid
            stack.extend(children_map.get(curr, ()))
    return rep


def _flatten_structural_tree(
    tree: _LayoutTree,
    abs_x: float,
    abs_y: float,
    parent_group_id: str | None,
    desired: list[tuple[str, _Box, bool]],
    meta_map: dict[str, tuple[bool, str | None, tuple[str, ...]]],
) -> None:
    box = _Box(abs_x, abs_y, tree.box.width, tree.box.height)
    desired.append((tree.item_id, box, tree.is_group))
    member_ids = _collect_layout_leaf_ids(tree)
    meta_map[tree.item_id] = (tree.is_group, parent_group_id, member_ids)
    next_parent = tree.item_id if tree.is_group else parent_group_id
    for child, (rx, ry) in zip(tree.children, tree.child_rel, strict=True):
        _flatten_structural_tree(child, abs_x + rx, abs_y + ry, next_parent, desired, meta_map)


def _collect_layout_leaf_ids(tree: _LayoutTree) -> tuple[str, ...]:
    if not tree.is_group:
        return (tree.item_id,)
    leaves: list[str] = []
    for child in tree.children:
        leaves.extend(_collect_layout_leaf_ids(child))
    return tuple(leaves)


def _build_edge_path(src: _Box, dst: _Box, edge_idx: int) -> str:
    if src == dst:
        sx = src.x + src.width
        sy = src.y + src.height * 0.35
        ey = src.y + src.height * 0.72
        return (
            f"M{_fmt_num(sx)} {_fmt_num(sy)} C{_fmt_num(sx + 36)} {_fmt_num(sy - 14)} "
            f"{_fmt_num(sx + 36)} {_fmt_num(ey + 14)} {_fmt_num(sx + 2)} {_fmt_num(ey)}"
        )

    src_cx, src_cy = src.x + src.width / 2.0, src.y + src.height / 2.0
    dst_cx, dst_cy = dst.x + dst.width / 2.0, dst.y + dst.height / 2.0
    dy = dst_cy - src_cy
    dx = dst_cx - src_cx
    jitter = ((edge_idx % 5) - 2) * 3.0

    if abs(dy) >= 24.0:
        sy = src.y + src.height if dy > 0 else src.y
        ey = dst.y - 2.0 if dy > 0 else dst.y + dst.height + 2.0
        sx = src_cx + jitter
        ex = dst_cx + jitter
        mid_y = (sy + ey) / 2.0
        return (
            f"M{_fmt_num(sx)} {_fmt_num(sy)} C{_fmt_num(sx)} {_fmt_num(mid_y)} "
            f"{_fmt_num(ex)} {_fmt_num(mid_y)} {_fmt_num(ex)} {_fmt_num(ey)}"
        )

    sx = src.x + src.width if dx >= 0 else src.x
    ex = dst.x - 2.0 if dx >= 0 else dst.x + dst.width + 2.0
    sy = src_cy + jitter
    ey = dst_cy + jitter
    arc_y = min(sy, ey) - (22.0 + (edge_idx % 3) * 8.0)
    return (
        f"M{_fmt_num(sx)} {_fmt_num(sy)} C{_fmt_num(sx + (ex - sx) * 0.35)} {_fmt_num(arc_y)} "
        f"{_fmt_num(sx + (ex - sx) * 0.65)} {_fmt_num(arc_y)} {_fmt_num(ex)} {_fmt_num(ey)}"
    )


def _build_structural_scene(
    ir: StructuralGraphIR,
    *,
    title: str,
    anchors: HtmlAnchorManifest | None,
    collapsed_groups: frozenset[str],
) -> _CanvasScene:
    if not ir.nodes:
        manifest = HtmlAnchorManifest(graph_or_trace_id=ir.graph_id, ir_mode="structural_graph")
        return _CanvasScene(
            doc_id=ir.graph_id,
            ir_mode="structural_graph",
            title=title,
            width=480.0,
            height=140.0,
            nodes=(),
            groups=(),
            edges=(),
            participants=(),
            anchors=manifest,
            summary_pills=(("nodes", "0"), ("edges", "0")),
        )

    children_map: dict[str, list[str]] = {}
    roots: list[str] = []
    for nid in sorted(ir.nodes):
        parent = ir.nodes[nid].parent_id
        if parent is None:
            roots.append(nid)
        else:
            children_map.setdefault(parent, []).append(nid)

    root_trees = {
        rid: _build_structural_subtree(rid, ir.nodes, children_map, ir.edges) for rid in roots
    }
    rep_map = _subtree_rep_map(roots, children_map)
    lifted = [
        (rep_map[e.source], rep_map[e.target])
        for e in ir.edges
        if rep_map[e.source] != rep_map[e.target]
    ]
    layers = _compute_dag_layers(roots, lifted)
    _, _, root_pos = _measure_layered_children(root_trees, layers, 0.0, _OUTER_PAD)

    desired: list[tuple[str, _Box, bool]] = []
    meta_map: dict[str, tuple[bool, str | None, tuple[str, ...]]] = {}
    for rid in roots:
        rx, ry = root_pos[rid]
        _flatten_structural_tree(root_trees[rid], rx, ry, None, desired, meta_map)

    resolved = _resolve_pinned_boxes(desired, anchors)
    return _assemble_structural_scene(
        ir,
        _ResolvedPlacement(desired=desired, resolved=resolved),
        meta_map,
        _SceneContext(title=title, anchors=anchors, collapsed_groups=collapsed_groups),
    )


def _assemble_structural_scene(
    ir: StructuralGraphIR,
    placement: _ResolvedPlacement,
    meta_map: Mapping[str, tuple[bool, str | None, tuple[str, ...]]],
    ctx: _SceneContext,
) -> _CanvasScene:
    rendered_nodes: list[_RenderedNode] = []
    rendered_groups: list[_RenderedGroup] = []
    anchor_nodes: dict[str, PinnedNodeAnchor] = {}
    resolved = placement.resolved

    for item_id, _, _ in placement.desired:
        is_group, parent_gid, member_ids = meta_map[item_id]
        box = resolved[item_id]
        ir_node = ir.nodes[item_id]
        dom_id = pinned_dom_id(item_id)
        if is_group:
            collapsed = _is_collapsed(item_id, ctx.collapsed_groups, ctx.anchors)
            group_edge_count = sum(
                1 for e in ir.edges if e.source in member_ids and e.target in member_ids
            )
            rendered_groups.append(
                _RenderedGroup(
                    group_id=item_id,
                    dom_id=dom_id,
                    kind="container",
                    title=ir_node.label,
                    subtitle=f"{ir_node.kind.value} · {len(member_ids)} nodes",
                    box=box,
                    collapsed=collapsed,
                    parent_group_id=parent_gid,
                    member_node_ids=member_ids,
                    span_count=len(member_ids),
                    concurrency_width=1,
                    p50_ns=0,
                    p95_ns=0,
                    extra_summary=f"{len(member_ids)} nodes · {group_edge_count} internal edges",
                )
            )
            anchor_nodes[item_id] = _to_anchor(item_id, dom_id, box, collapsed=collapsed)
            continue

        member_preview = ", ".join(m.name for m in ir_node.members[:3])
        sub = member_preview if member_preview else ir_node.symbol_id
        rendered_nodes.append(
            _RenderedNode(
                node_id=item_id,
                dom_id=dom_id,
                label=ir_node.label,
                kind=ir_node.kind.value,
                subtitle=sub,
                badge=ir_node.kind.value.upper()[:8],
                box=box,
                parent_group_id=parent_gid,
                meta=_structural_node_meta(ir_node),
            )
        )
        anchor_nodes[item_id] = _to_anchor(item_id, dom_id, box, collapsed=False)

    edges = tuple(
        _RenderedEdge(
            edge_id=edge.edge_id,
            src_id=edge.source,
            dst_id=edge.target,
            label=edge.relation.value,
            relation=edge.relation.value,
            sync_kind=edge.sync_kind.value,
            path_d=_build_edge_path(resolved[edge.source], resolved[edge.target], idx),
        )
        for idx, edge in enumerate(ir.edges)
    )
    max_x = max((b.x + b.width for b in resolved.values()), default=460.0) + _OUTER_PAD
    max_y = max((b.y + b.height for b in resolved.values()), default=160.0) + _OUTER_PAD
    manifest = HtmlAnchorManifest(
        graph_or_trace_id=ir.graph_id,
        ir_mode="structural_graph",
        nodes=anchor_nodes,
    )
    pills = (
        ("nodes", str(len(ir.nodes))),
        ("edges", str(len(ir.edges))),
        ("containers", str(len(rendered_groups))),
    )
    return _CanvasScene(
        doc_id=ir.graph_id,
        ir_mode="structural_graph",
        title=ctx.title,
        width=max_x,
        height=max_y,
        nodes=tuple(rendered_nodes),
        groups=tuple(rendered_groups),
        edges=edges,
        participants=(),
        anchors=manifest,
        summary_pills=pills,
    )


def _structural_node_meta(node: IRNode) -> dict[str, object]:
    meta: dict[str, object] = {"grade": node.provenance.grade.value}
    if node.parent_id is not None:
        meta["parent"] = node.parent_id
    if node.members:
        meta["members"] = [f"{m.visibility.value}{m.name}{m.signature}" for m in node.members[:10]]
    if node.attributes:
        meta["attrs"] = dict(sorted(node.attributes.items())[:6])
    return meta


def _to_anchor(
    node_id: str,
    dom_id: str,
    box: _Box,
    *,
    collapsed: bool,
) -> PinnedNodeAnchor:
    return PinnedNodeAnchor(
        node_id=node_id,
        dom_id=dom_id,
        x=round(box.x, 2),
        y=round(box.y, 2),
        width=round(box.width, 2),
        height=round(box.height, 2),
        pinned=True,
        collapsed=collapsed,
    )


def _build_trace_causal_edges(events: Mapping[str, TraceEvent]) -> list[tuple[str, str]]:
    edges: set[tuple[str, str]] = set()
    for eid in sorted(events):
        ev = events[eid]
        if ev.parent_event_id is not None and ev.parent_event_id in events:
            edges.add((ev.parent_event_id, eid))
        for link in ev.causal_links:
            if link in events:
                edges.add((link, eid))
    return sorted(edges)


def _poset_group_id(node: PosetCotreeNode) -> str:
    if node.kind is PosetModuleKind.LEAF and node.node_id is not None:
        return node.node_id
    leaves = sorted(_collect_poset_leaves(node))
    digest = hashlib.sha256("|".join(leaves).encode("utf-8")).hexdigest()[:8]
    return f"sp_{node.kind.value}_{digest}"


def _collect_poset_leaves(node: PosetCotreeNode) -> list[str]:
    if node.kind is PosetModuleKind.LEAF and node.node_id is not None:
        return [node.node_id]
    leaves: list[str] = []
    for child in node.children:
        leaves.extend(_collect_poset_leaves(child))
    return leaves


def _measure_poset_parallel(
    child_trees: tuple[_LayoutTree, ...],
) -> tuple[float, float, tuple[tuple[float, float], ...]]:
    rows = [
        child_trees[idx : idx + _PARALLEL_MAX_COLS]
        for idx in range(0, len(child_trees), _PARALLEL_MAX_COLS)
    ]
    row_widths = [
        sum(c.box.width for c in row) + _PARALLEL_GAP_X * max(0, len(row) - 1) for row in rows
    ]
    inner_w = max(row_widths, default=_TRACE_LEAF_W)
    rel: list[tuple[float, float]] = []
    cursor_y = _GROUP_HDR_H + _GROUP_PAD
    for row, row_w in zip(rows, row_widths, strict=True):
        row_h = max(c.box.height for c in row)
        cursor_x = _GROUP_PAD + (inner_w - row_w) / 2.0
        for child in row:
            rel.append((cursor_x, cursor_y))
            cursor_x += child.box.width + _PARALLEL_GAP_X
        cursor_y += row_h + _PARALLEL_GAP_Y
    total_w = max(inner_w + 2.0 * _GROUP_PAD, _TRACE_LEAF_W + 2.0 * _GROUP_PAD)
    total_h = max(cursor_y - _PARALLEL_GAP_Y + _GROUP_PAD, _GROUP_HDR_H + 86.0)
    return total_w, total_h, tuple(rel)


def _measure_poset_series(
    child_trees: tuple[_LayoutTree, ...],
) -> tuple[float, float, tuple[tuple[float, float], ...]]:
    inner_w = max((c.box.width for c in child_trees), default=_TRACE_LEAF_W)
    rel: list[tuple[float, float]] = []
    cursor_y = _GROUP_HDR_H + _GROUP_PAD
    for child in child_trees:
        rel.append((_GROUP_PAD + (inner_w - child.box.width) / 2.0, cursor_y))
        cursor_y += child.box.height + _SERIES_GAP_Y
    total_w = max(inner_w + 2.0 * _GROUP_PAD, _TRACE_LEAF_W + 2.0 * _GROUP_PAD)
    total_h = max(cursor_y - _SERIES_GAP_Y + _GROUP_PAD, _GROUP_HDR_H + 86.0)
    return total_w, total_h, tuple(rel)


def _measure_poset_prime(
    node: PosetCotreeNode,
    child_trees: tuple[_LayoutTree, ...],
) -> tuple[float, float, tuple[tuple[float, float], ...]]:
    ids = [str(idx) for idx in range(len(child_trees))]
    edges = [(str(s), str(d)) for s, d in node.prime_child_edges]
    layers = _compute_dag_layers(ids, edges)
    layer_widths = [
        sum(child_trees[int(cid)].box.width for cid in row) + _PRIME_GAP_X * max(0, len(row) - 1)
        for row in layers
    ]
    inner_w = max(layer_widths, default=_TRACE_LEAF_W)
    pos_by_idx: list[tuple[float, float]] = [(0.0, 0.0)] * len(child_trees)
    cursor_y = _GROUP_HDR_H + _GROUP_PAD
    for row, row_w in zip(layers, layer_widths, strict=True):
        row_h = max(child_trees[int(cid)].box.height for cid in row)
        cursor_x = _GROUP_PAD + (inner_w - row_w) / 2.0
        for cid in row:
            idx = int(cid)
            pos_by_idx[idx] = (cursor_x, cursor_y)
            cursor_x += child_trees[idx].box.width + _PRIME_GAP_X
        cursor_y += row_h + _PRIME_GAP_Y
    total_w = max(inner_w + 2.0 * _GROUP_PAD, _TRACE_LEAF_W + 2.0 * _GROUP_PAD)
    total_h = max(cursor_y - _PRIME_GAP_Y + _GROUP_PAD, _GROUP_HDR_H + 86.0)
    return total_w, total_h, tuple(pos_by_idx)


def _build_poset_layout(node: PosetCotreeNode) -> _LayoutTree:
    if node.kind is PosetModuleKind.LEAF and node.node_id is not None:
        return _LayoutTree(
            item_id=node.node_id,
            is_group=False,
            box=_Box(0.0, 0.0, _TRACE_LEAF_W, _TRACE_LEAF_H),
            cotree=node,
        )

    child_trees = tuple(_build_poset_layout(child) for child in node.children)
    if node.kind is PosetModuleKind.PARALLEL:
        width, height, rel = _measure_poset_parallel(child_trees)
    elif node.kind is PosetModuleKind.SERIES:
        width, height, rel = _measure_poset_series(child_trees)
    else:
        width, height, rel = _measure_poset_prime(node, child_trees)

    return _LayoutTree(
        item_id=_poset_group_id(node),
        is_group=True,
        box=_Box(0.0, 0.0, width, height),
        children=child_trees,
        child_rel=rel,
        cotree=node,
    )


def _sweep_overlap_width(spans: Sequence[TraceEvent]) -> int:
    if not spans:
        return 0
    by_domain: dict[str, list[TraceEvent]] = {}
    for ev in spans:
        by_domain.setdefault(ev.clock_domain_id, []).append(ev)

    best = 1
    for domain_spans in by_domain.values():
        points: list[tuple[int, int]] = []
        for ev in domain_spans:
            points.append((ev.start_ns, 1))
            end_pt = ev.end_ns if ev.end_ns > ev.start_ns else ev.start_ns + 1
            points.append((end_pt, -1))
        points.sort(key=lambda pt: (pt[0], pt[1]))
        active = 0
        for _, delta in points:
            active += delta
            best = max(best, active)
    return best


def _cotree_concurrency_width(node: PosetCotreeNode, events: Mapping[str, TraceEvent]) -> int:
    if node.kind is PosetModuleKind.LEAF:
        return 1
    child_widths = [_cotree_concurrency_width(child, events) for child in node.children]
    if node.kind is PosetModuleKind.PARALLEL:
        return max(len(node.children), sum(child_widths))
    if node.kind is PosetModuleKind.SERIES:
        return max(child_widths, default=1)
    leaf_events = [events[eid] for eid in _collect_poset_leaves(node) if eid in events]
    return max(2, _sweep_overlap_width(leaf_events), max(child_widths, default=1))


def _poset_group_stats(
    node: PosetCotreeNode,
    events: Mapping[str, TraceEvent],
) -> tuple[int, int, int, int]:
    leaf_ids = _collect_poset_leaves(node)
    durations = sorted(max(0, events[eid].end_ns - events[eid].start_ns) for eid in leaf_ids)
    width = _cotree_concurrency_width(node, events)
    return (
        len(leaf_ids),
        width,
        _percentile_ns(durations, 50),
        _percentile_ns(durations, 95),
    )


def _flatten_poset_tree(
    tree: _LayoutTree,
    abs_x: float,
    abs_y: float,
    parent_group_id: str | None,
    desired: list[tuple[str, _Box, bool]],
    cotree_map: dict[str, tuple[PosetCotreeNode, str | None, tuple[str, ...]]],
) -> None:
    if tree.cotree is None:
        msg = f"Layout tree node '{tree.item_id}' is missing PosetCotreeNode metadata"
        raise ValueError(msg)
    box = _Box(abs_x, abs_y, tree.box.width, tree.box.height)
    desired.append((tree.item_id, box, tree.is_group))
    leaves = tuple(_collect_poset_leaves(tree.cotree))
    cotree_map[tree.item_id] = (tree.cotree, parent_group_id, leaves)
    next_parent = tree.item_id if tree.is_group else parent_group_id
    for child, (rx, ry) in zip(tree.children, tree.child_rel, strict=True):
        _flatten_poset_tree(child, abs_x + rx, abs_y + ry, next_parent, desired, cotree_map)


def _layout_participants(
    participants: Mapping[str, TraceParticipant],
    canvas_w: float,
) -> tuple[_RenderedParticipant, ...]:
    if not participants:
        return ()
    ordered = sorted(participants)
    usable_w = max(canvas_w - 2.0 * _OUTER_PAD, float(len(ordered) * 124))
    slot_w = usable_w / len(ordered)
    pill_w = min(156.0, max(84.0, slot_w - 12.0))
    rendered: list[_RenderedParticipant] = []
    for idx, pid in enumerate(ordered):
        part = participants[pid]
        cx = _OUTER_PAD + slot_w * (idx + 0.5)
        rendered.append(
            _RenderedParticipant(
                participant_id=pid,
                dom_id=pinned_dom_id(f"participant:{pid}"),
                label=part.label,
                kind=part.kind.value,
                x_center=cx,
                width=pill_w,
            )
        )
    return tuple(rendered)


def _poset_group_label(node: PosetCotreeNode, span_count: int, width: int) -> tuple[str, str]:
    if node.kind is PosetModuleKind.PARALLEL:
        return (f"|| PARALLEL ({len(node.children)})", f"{span_count} spans · w={width}")
    if node.kind is PosetModuleKind.SERIES:
        return (f"* SERIES ({len(node.children)})", f"{span_count} spans · w={width}")
    return (f"◇ PRIME ({len(node.children)})", f"{span_count} spans · w={width}")


def _build_trace_scene(
    ir: InteractionTraceIR,
    *,
    title: str,
    anchors: HtmlAnchorManifest | None,
    collapsed_groups: frozenset[str],
) -> _CanvasScene:
    if not ir.events:
        parts = _layout_participants(ir.participants, 520.0)
        manifest = HtmlAnchorManifest(graph_or_trace_id=ir.trace_id, ir_mode="interaction_trace")
        return _CanvasScene(
            doc_id=ir.trace_id,
            ir_mode="interaction_trace",
            title=title,
            width=max(520.0, len(parts) * 136.0 + 2.0 * _OUTER_PAD),
            height=170.0,
            nodes=(),
            groups=(),
            edges=(),
            participants=parts,
            anchors=manifest,
            summary_pills=(("participants", str(len(parts))), ("spans", "0")),
        )

    causal_edges = _build_trace_causal_edges(ir.events)
    cotree = decompose_causal_poset(sorted(ir.events), causal_edges)
    layout_root = _build_poset_layout(cotree)
    top_y = _OUTER_PAD + (_SWIMLANE_BAND_H if ir.participants else 0.0)

    desired: list[tuple[str, _Box, bool]] = []
    cotree_map: dict[str, tuple[PosetCotreeNode, str | None, tuple[str, ...]]] = {}
    _flatten_poset_tree(layout_root, _OUTER_PAD, top_y, None, desired, cotree_map)
    resolved = _resolve_pinned_boxes(desired, anchors)
    return _assemble_trace_scene(
        ir,
        causal_edges,
        _ResolvedPlacement(desired=desired, resolved=resolved),
        cotree_map,
        _SceneContext(title=title, anchors=anchors, collapsed_groups=collapsed_groups),
    )


def _assemble_trace_scene(
    ir: InteractionTraceIR,
    causal_edges: Sequence[tuple[str, str]],
    placement: _ResolvedPlacement,
    cotree_map: Mapping[str, tuple[PosetCotreeNode, str | None, tuple[str, ...]]],
    ctx: _SceneContext,
) -> _CanvasScene:
    rendered_nodes: list[_RenderedNode] = []
    rendered_groups: list[_RenderedGroup] = []
    anchor_nodes: dict[str, PinnedNodeAnchor] = {}
    resolved = placement.resolved

    for item_id, _, _ in placement.desired:
        node, parent_gid, leaf_ids = cotree_map[item_id]
        box = resolved[item_id]
        dom_id = pinned_dom_id(item_id)
        if node.kind is not PosetModuleKind.LEAF:
            collapsed = _is_collapsed(item_id, ctx.collapsed_groups, ctx.anchors)
            spans, c_width, p50_ns, p95_ns = _poset_group_stats(node, ir.events)
            g_title, g_sub = _poset_group_label(node, spans, c_width)
            rendered_groups.append(
                _RenderedGroup(
                    group_id=item_id,
                    dom_id=dom_id,
                    kind=node.kind.value,
                    title=g_title,
                    subtitle=g_sub,
                    box=box,
                    collapsed=collapsed,
                    parent_group_id=parent_gid,
                    member_node_ids=leaf_ids,
                    span_count=spans,
                    concurrency_width=c_width,
                    p50_ns=p50_ns,
                    p95_ns=p95_ns,
                )
            )
            anchor_nodes[item_id] = _to_anchor(item_id, dom_id, box, collapsed=collapsed)
            continue

        ev = ir.events[item_id]
        rendered_nodes.append(_build_trace_leaf_node(ev, dom_id, box, parent_gid, ir.participants))
        anchor_nodes[item_id] = _to_anchor(item_id, dom_id, box, collapsed=False)

    edges = tuple(
        _RenderedEdge(
            edge_id=f"c_{idx}_{src}_{dst}",
            src_id=src,
            dst_id=dst,
            label=ir.events[dst].sync_kind.value,
            relation="causal",
            sync_kind=ir.events[dst].sync_kind.value,
            path_d=_build_edge_path(resolved[src], resolved[dst], idx),
        )
        for idx, (src, dst) in enumerate(causal_edges)
    )
    max_x = max((b.x + b.width for b in resolved.values()), default=500.0) + _OUTER_PAD
    parts = _layout_participants(ir.participants, max_x)
    canvas_w = max(max_x, len(parts) * 136.0 + 2.0 * _OUTER_PAD)
    max_y = max((b.y + b.height for b in resolved.values()), default=180.0) + _OUTER_PAD
    manifest = HtmlAnchorManifest(
        graph_or_trace_id=ir.trace_id,
        ir_mode="interaction_trace",
        nodes=anchor_nodes,
    )
    pills = _trace_summary_pills(ir, rendered_groups)
    return _CanvasScene(
        doc_id=ir.trace_id,
        ir_mode="interaction_trace",
        title=ctx.title,
        width=canvas_w,
        height=max_y,
        nodes=tuple(rendered_nodes),
        groups=tuple(rendered_groups),
        edges=edges,
        participants=parts,
        anchors=manifest,
        summary_pills=pills,
    )


def _build_trace_leaf_node(
    ev: TraceEvent,
    dom_id: str,
    box: _Box,
    parent_gid: str | None,
    participants: Mapping[str, TraceParticipant],
) -> _RenderedNode:
    dur_ns = max(0, ev.end_ns - ev.start_ns)
    dur_fmt = _format_duration_ns(dur_ns)
    c_lbl = participants[ev.caller_id].label if ev.caller_id in participants else ev.caller_id
    t_lbl = participants[ev.callee_id].label if ev.callee_id in participants else ev.callee_id
    sync_badge = (
        "ASYNC" if ev.sync_kind is SyncKind.ASYNC_FIRE_FORGET else ev.sync_kind.value.upper()
    )
    meta: dict[str, object] = {
        "caller": ev.caller_id,
        "callee": ev.callee_id,
        "clk": ev.clock_domain_id,
        "dur": dur_fmt,
        "sync": ev.sync_kind.value,
        "st": ev.status.value,
    }
    if ev.attributes:
        meta["attrs"] = {
            k: v
            for k, v in sorted(ev.attributes.items())[:5]
            if k not in {"poset_module", "poset_par_group", "poset_par_branch"}
        }
    return _RenderedNode(
        node_id=ev.event_id,
        dom_id=dom_id,
        label=ev.signature,
        kind="span",
        subtitle=f"{c_lbl} -> {t_lbl} · {dur_fmt}",
        badge=f"{dur_fmt} · {sync_badge[:5]}",
        box=box,
        parent_group_id=parent_gid,
        css_class=f"ag-n ag-st-{ev.status.value}",
        meta=meta,
    )


def _trace_summary_pills(
    ir: InteractionTraceIR,
    groups: Sequence[_RenderedGroup],
) -> tuple[tuple[str, str], ...]:
    par_cnt = sum(1 for g in groups if g.kind == "parallel")
    ser_cnt = sum(1 for g in groups if g.kind == "series")
    pri_cnt = sum(1 for g in groups if g.kind == "prime")
    durations = sorted(max(0, ev.end_ns - ev.start_ns) for ev in ir.events.values())
    p50 = _format_duration_ns(_percentile_ns(durations, 50))
    p95 = _format_duration_ns(_percentile_ns(durations, 95))
    return (
        ("spans", str(len(ir.events))),
        ("|| parallel", str(par_cnt)),
        ("* series", str(ser_cnt)),
        ("◇ prime", str(pri_cnt)),
        ("p50/p95", f"{p50} / {p95}"),
    )


def _render_svg_participants(scene: _CanvasScene, out: list[str]) -> None:
    if not scene.participants:
        return
    out.append('<g class="ag-lanes">')
    for part in scene.participants:
        px = part.x_center - part.width / 2.0
        pid_esc = _escape_html(part.participant_id)
        lbl_esc = _escape_html(_truncate(part.label, 18))
        out.append(
            f'<g class="ag-lane" id="{part.dom_id}" data-participant-id="{pid_esc}">'
            f'<line x1="{_fmt_num(part.x_center)}" y1="{_fmt_num(_OUTER_PAD + 30)}" '
            f'x2="{_fmt_num(part.x_center)}" y2="{_fmt_num(scene.height - _OUTER_PAD)}" '
            'class="ag-lifeline" />'
            f'<rect x="{_fmt_num(px)}" y="{_fmt_num(_OUTER_PAD)}" '
            f'width="{_fmt_num(part.width)}" height="28" rx="6" class="ag-lane-box" />'
            f'<text x="{_fmt_num(part.x_center)}" y="{_fmt_num(_OUTER_PAD + 18)}" '
            f'class="ag-lane-txt">{lbl_esc}</text></g>'
        )
    out.append("</g>")


def _render_svg_group_open(group: _RenderedGroup, out: list[str]) -> None:
    gid_esc = _escape_html(group.group_id)
    title_esc = _escape_html(_truncate(group.title, 34))
    sub_esc = _escape_html(_truncate(group.subtitle, 26))
    p50_txt = _format_duration_ns(group.p50_ns)
    p95_txt = _format_duration_ns(group.p95_ns)
    summary_line1 = (
        group.extra_summary
        if group.extra_summary
        else f"{group.span_count} spans · concurrency width: {group.concurrency_width}"
    )
    summary_line2 = (
        "Click header to expand container"
        if group.kind == "container"
        else f"p50: {p50_txt} · p95: {p95_txt}"
    )
    bx, by, bw, bh = group.box.x, group.box.y, group.box.width, group.box.height
    collapsed_str = "true" if group.collapsed else "false"
    expanded_str = "false" if group.collapsed else "true"
    sum_w = max(120.0, bw - 20.0)
    sum_h = min(68.0, max(44.0, bh - _GROUP_HDR_H - 12.0))
    out.append(
        f'<g class="ag-poset-group ag-g-{group.kind}" id="{group.dom_id}" '
        f'data-node-id="{gid_esc}" data-poset-group-id="{gid_esc}" '
        f'data-poset-kind="{group.kind}" data-collapsed="{collapsed_str}" '
        f'data-span-count="{group.span_count}" data-concurrency-width="{group.concurrency_width}" '
        f'data-p50-ns="{group.p50_ns}" data-p95-ns="{group.p95_ns}" '
        f'data-p50="{_escape_html(p50_txt)}" data-p95="{_escape_html(p95_txt)}">'
        f'<rect x="{_fmt_num(bx)}" y="{_fmt_num(by)}" width="{_fmt_num(bw)}" '
        f'height="{_fmt_num(bh)}" rx="10" class="ag-gb" />'
        f'<g class="ag-gh" data-toggle-poset="{gid_esc}" tabindex="0" role="button" '
        f'aria-expanded="{expanded_str}" aria-label="Toggle {title_esc}">'
        f'<rect x="{_fmt_num(bx + 1)}" y="{_fmt_num(by + 1)}" width="{_fmt_num(bw - 2)}" '
        f'height="26" rx="8" class="ag-gh-bg" />'
        f'<text x="{_fmt_num(bx + 10)}" y="{_fmt_num(by + 18)}" class="ag-gt">'
        f'<tspan class="ag-g-chev">{("▸" if group.collapsed else "▾")} </tspan>'
        f"{title_esc}</text>"
        f'<text x="{_fmt_num(bx + bw - 10)}" y="{_fmt_num(by + 18)}" class="ag-gs">'
        f"{sub_esc}</text></g>"
        f'<g class="ag-poset-summary">'
        f'<rect x="{_fmt_num(bx + 10)}" y="{_fmt_num(by + _GROUP_HDR_H + 4)}" '
        f'width="{_fmt_num(sum_w)}" height="{_fmt_num(sum_h)}" rx="8" class="ag-sum-box" />'
        f'<text x="{_fmt_num(bx + 20)}" y="{_fmt_num(by + _GROUP_HDR_H + 25)}" '
        f'class="ag-sum-t1">{_escape_html(summary_line1)}</text>'
        f'<text x="{_fmt_num(bx + 20)}" y="{_fmt_num(by + _GROUP_HDR_H + 44)}" '
        f'class="ag-sum-t2">{_escape_html(summary_line2)}</text></g>'
        '<g class="ag-poset-expanded">'
    )


def _render_svg_leaf(node: _RenderedNode, out: list[str]) -> None:
    nid_esc = _escape_html(node.node_id)
    lbl_esc = _escape_html(_truncate(node.label, 24))
    sub_esc = _escape_html(_truncate(node.subtitle, 28))
    badge_esc = _escape_html(_truncate(node.badge, 14))
    bx, by, bw, bh = node.box.x, node.box.y, node.box.width, node.box.height
    out.append(
        f'<g class="{node.css_class}" id="{node.dom_id}" data-node-id="{nid_esc}" '
        f'tabindex="0" role="button">'
        f'<rect x="{_fmt_num(bx)}" y="{_fmt_num(by)}" width="{_fmt_num(bw)}" '
        f'height="{_fmt_num(bh)}" rx="8" class="ag-nb"/>'
        f'<text x="{_fmt_num(bx + 9)}" y="{_fmt_num(by + 16)}" class="ag-nbadge">'
        f"{badge_esc}</text>"
        f'<text x="{_fmt_num(bx + 9)}" y="{_fmt_num(by + 34)}" class="ag-nt">'
        f"{lbl_esc}</text>"
        f'<text x="{_fmt_num(bx + 9)}" y="{_fmt_num(by + 50)}" class="ag-ns">'
        f"{sub_esc}</text></g>"
    )


def _render_group_hierarchy(
    group: _RenderedGroup,
    children_groups: Mapping[str | None, list[_RenderedGroup]],
    children_nodes: Mapping[str | None, list[_RenderedNode]],
    out: list[str],
) -> None:
    _render_svg_group_open(group, out)
    for child_g in children_groups.get(group.group_id, ()):
        _render_group_hierarchy(child_g, children_groups, children_nodes, out)
    for child_n in children_nodes.get(group.group_id, ()):
        _render_svg_leaf(child_n, out)
    out.append("</g></g>")


def _render_svg_edges(edges: Sequence[_RenderedEdge], out: list[str]) -> None:
    out.append('<g class="ag-edges">')
    for edge in edges:
        src_esc = _escape_html(edge.src_id)
        dst_esc = _escape_html(edge.dst_id)
        sync_cls = " ag-e-async" if edge.sync_kind == "async_fire_forget" else ""
        out.append(
            f'<g class="ag-e{sync_cls}" data-src="{src_esc}" data-dst="{dst_esc}">'
            f'<path d="{edge.path_d}" class="ag-eh"/>'
            f'<path d="{edge.path_d}" class="ag-el"/></g>'
        )
    out.append("</g>")


def _audit_is_active(drift_audit: DriftAuditReport | None) -> bool:
    return drift_audit is not None and drift_audit.has_anomalies


def _finding_target_node_ids(finding: DriftFinding) -> tuple[str, ...]:
    ordered: list[str] = []
    for nid in (*finding.affected_node_ids, finding.source_id, finding.target_id):
        if nid and nid not in ordered:
            ordered.append(nid)
    return tuple(ordered)


def _stamp_finding_node_rings(
    finding: DriftFinding,
    box_by_id: Mapping[str, _Box],
    seen_node_rings: set[tuple[str, str]],
    out: list[str],
) -> None:
    fid_esc = _escape_html(finding.finding_id)
    kind_cls = _escape_html(finding.kind.value)
    for nid in _finding_target_node_ids(finding):
        box = box_by_id.get(nid)
        if box is None or (nid, finding.finding_id) in seen_node_rings:
            continue
        seen_node_rings.add((nid, finding.finding_id))
        nid_esc = _escape_html(nid)
        out.append(
            f'<rect x="{_fmt_num(box.x - 4.0)}" y="{_fmt_num(box.y - 4.0)}" '
            f'width="{_fmt_num(box.width + 8.0)}" height="{_fmt_num(box.height + 8.0)}" '
            f'rx="11" class="ag-audit-ring ag-audit-{kind_cls}" '
            f'data-finding-id="{fid_esc}" data-node-id="{nid_esc}" />'
        )


def _stamp_finding_edge_rings(
    finding: DriftFinding,
    edge_idx: int,
    box_by_id: Mapping[str, _Box],
    edge_by_pair: Mapping[tuple[str, str], list[_RenderedEdge]],
    out: list[str],
) -> None:
    fid_esc = _escape_html(finding.finding_id)
    kind_cls = _escape_html(finding.kind.value)
    src_esc = _escape_html(finding.source_id)
    dst_esc = _escape_html(finding.target_id)
    matching = edge_by_pair.get((finding.source_id, finding.target_id), [])
    for edge in matching:
        out.append(
            f'<path d="{edge.path_d}" '
            f'class="ag-audit-ring ag-audit-edge-ring ag-audit-{kind_cls}" '
            f'data-finding-id="{fid_esc}" data-src="{src_esc}" data-dst="{dst_esc}" />'
        )
    if (
        finding.kind is DriftKind.SHADOW_RUNTIME_EDGE
        and not matching
        and finding.source_id in box_by_id
        and finding.target_id in box_by_id
    ):
        shadow_d = _build_edge_path(
            box_by_id[finding.source_id], box_by_id[finding.target_id], edge_idx
        )
        out.append(
            f'<path d="{shadow_d}" class="ag-audit-ring ag-audit-shadow_edge" '
            f'data-finding-id="{fid_esc}" data-src="{src_esc}" data-dst="{dst_esc}" />'
        )


def _render_svg_audit_overlay(
    scene: _CanvasScene,
    drift_audit: DriftAuditReport,
    out: list[str],
) -> None:
    box_by_id: dict[str, _Box] = {n.node_id: n.box for n in scene.nodes}
    for g in scene.groups:
        box_by_id.setdefault(g.group_id, g.box)
    edge_by_pair: dict[tuple[str, str], list[_RenderedEdge]] = {}
    for edge in scene.edges:
        edge_by_pair.setdefault((edge.src_id, edge.dst_id), []).append(edge)

    seen_node_rings: set[tuple[str, str]] = set()
    out.append('<g class="ag-audit-layer">')
    for idx, finding in enumerate(drift_audit.findings):
        _stamp_finding_node_rings(finding, box_by_id, seen_node_rings, out)
        _stamp_finding_edge_rings(finding, idx, box_by_id, edge_by_pair, out)
    out.append("</g>")


def _render_scene_svg(
    scene: _CanvasScene,
    drift_audit: DriftAuditReport | None = None,
) -> str:
    children_groups: dict[str | None, list[_RenderedGroup]] = {}
    for g in scene.groups:
        children_groups.setdefault(g.parent_group_id, []).append(g)
    children_nodes: dict[str | None, list[_RenderedNode]] = {}
    for n in scene.nodes:
        children_nodes.setdefault(n.parent_group_id, []).append(n)

    parts = [
        f'<svg id="ag-svg" viewBox="0 0 {_fmt_num(scene.width)} {_fmt_num(scene.height)}" '
        f'width="{_fmt_num(scene.width)}" height="{_fmt_num(scene.height)}" '
        f'role="img" aria-label="{_escape_html(scene.title)}">',
        "<defs>"
        '<marker id="ag-arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="6.5" markerHeight="6.5" orient="auto">'
        '<path d="M0 1 L10 5 L0 9 z" class="ag-ah" /></marker>'
        '<marker id="ag-arrow-up" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="6.5" markerHeight="6.5" orient="auto">'
        '<path d="M0 1 L10 5 L0 9 z" class="ag-ah-up" /></marker>'
        '<marker id="ag-arrow-dn" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="6.5" markerHeight="6.5" orient="auto">'
        '<path d="M0 1 L10 5 L0 9 z" class="ag-ah-dn" /></marker>'
        "</defs>",
        '<g id="ag-viewport">',
    ]
    _render_svg_participants(scene, parts)
    _render_svg_edges(scene.edges, parts)
    parts.append('<g class="ag-nodes-root">')
    for root_g in children_groups.get(None, ()):
        _render_group_hierarchy(root_g, children_groups, children_nodes, parts)
    for root_n in children_nodes.get(None, ()):
        _render_svg_leaf(root_n, parts)
    if not scene.nodes and not scene.groups:
        parts.append(
            '<text x="240" y="90" text-anchor="middle" class="ag-nt">'
            "Empty diagram (0 nodes / 0 spans).</text>"
        )
    parts.append("</g>")
    if _audit_is_active(drift_audit) and drift_audit is not None:
        _render_svg_audit_overlay(scene, drift_audit, parts)
    parts.append("</g></svg>")
    return "".join(parts)


def _build_audit_payload(drift_audit: DriftAuditReport) -> dict[str, object]:
    return {
        "has_anomalies": drift_audit.has_anomalies,
        "shadow_edge_count": drift_audit.shadow_edge_count,
        "dead_coupling_count": drift_audit.dead_coupling_count,
        "false_parallel_count": drift_audit.false_parallel_count,
        "evidence_grade": drift_audit.evidence_grade,
        "git_sha": drift_audit.git_sha,
        "findings": [
            {
                "id": f.finding_id,
                "kind": f.kind.name,
                "severity": f.severity.value,
                "src": f.source_id,
                "dst": f.target_id,
                "nodes": list(_finding_target_node_ids(f)),
                "msg": f.message,
                "remediation": f.remediation,
                "citations": [
                    {
                        "file": c.file_path,
                        "lines": list(c.line_span) if c.line_span else None,
                        "span_id": c.span_id,
                        "trace_id": c.trace_id,
                        "evidence": c.evidence,
                    }
                    for c in f.citations
                ],
            }
            for f in drift_audit.findings
        ],
    }


def _build_client_payload(
    scene: _CanvasScene,
    drift_audit: DriftAuditReport | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "doc_id": scene.doc_id,
        "ir_mode": scene.ir_mode,
        "nodes": [
            {
                "id": n.node_id,
                "dom_id": n.dom_id,
                "label": n.label,
                "kind": n.kind,
                "sub": n.subtitle,
                "x": round(n.box.x, 1),
                "y": round(n.box.y, 1),
                "w": round(n.box.width, 1),
                "h": round(n.box.height, 1),
                "meta": n.meta,
            }
            for n in scene.nodes
        ],
        "groups": [
            {
                "id": g.group_id,
                "dom_id": g.dom_id,
                "kind": g.kind,
                "title": g.title,
                "collapsed": g.collapsed,
                "members": list(g.member_node_ids),
                "spans": g.span_count,
                "width": g.concurrency_width,
                "p50": _format_duration_ns(g.p50_ns),
                "p95": _format_duration_ns(g.p95_ns),
                "x": round(g.box.x, 1),
                "y": round(g.box.y, 1),
                "w": round(g.box.width, 1),
                "h": round(g.box.height, 1),
            }
            for g in scene.groups
        ],
        "edges": [
            {
                "src": e.src_id,
                "dst": e.dst_id,
                "rel": e.relation,
            }
            for e in scene.edges
        ],
    }
    if _audit_is_active(drift_audit) and drift_audit is not None:
        payload["audit"] = _build_audit_payload(drift_audit)
    return payload


_VIEWER_CSS = """
:root{color-scheme:light dark;--bg:#ffffff;--bg-el:#f8fafc;--bg-sub:#f1f5f9;
--ink:#0f172a;--ink-m:#475569;--ink-f:#64748b;--bd:#cbd5e1;--bd-s:#94a3b8;
--acc:#0f766e;--acc-s:rgba(15,118,110,.12);--up:#2563eb;--up-s:rgba(37,99,235,.14);
--dn:#d97706;--dn-s:rgba(217,119,6,.14);--par:#059669;--par-s:rgba(5,150,105,.12);
--ser:#d97706;--ser-s:rgba(217,119,6,.12);--pri:#7c3aed;--pri-s:rgba(124,58,237,.12);
--err:#dc2626;--err-s:rgba(220,38,38,.12);
--sans:ui-sans-serif,system-ui,-apple-system,sans-serif;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media(prefers-color-scheme:dark){:root:not([data-theme="light"]){
--bg:#0b0f19;--bg-el:#111827;--bg-sub:#172136;--ink:#f1f5f9;--ink-m:#94a3b8;
--ink-f:#64748b;--bd:#1e293b;--bd-s:#334155;--acc:#2dd4bf;--acc-s:rgba(45,212,191,.15);
--up:#60a5fa;--up-s:rgba(96,165,250,.18);--dn:#fbbf24;--dn-s:rgba(251,191,36,.18);
--par:#34d399;--par-s:rgba(52,211,153,.14);--ser:#fbbf24;--ser-s:rgba(251,191,36,.14);
--pri:#a78bfa;--pri-s:rgba(167,139,250,.14);--err:#f87171;--err-s:rgba(248,113,113,.16)}}
:root[data-theme="dark"]{color-scheme:dark;--bg:#0b0f19;--bg-el:#111827;--bg-sub:#172136;
--ink:#f1f5f9;--ink-m:#94a3b8;--ink-f:#64748b;--bd:#1e293b;--bd-s:#334155;
--acc:#2dd4bf;--acc-s:rgba(45,212,191,.15);--up:#60a5fa;--up-s:rgba(96,165,250,.18);
--dn:#fbbf24;--dn-s:rgba(251,191,36,.18);--par:#34d399;--par-s:rgba(52,211,153,.14);
--ser:#fbbf24;--ser-s:rgba(251,191,36,.14);--pri:#a78bfa;--pri-s:rgba(167,139,250,.14);
--err:#f87171;--err-s:rgba(248,113,113,.16)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:var(--sans);line-height:1.45}
.ag-hd{border-bottom:1px solid var(--bd);background:var(--bg-el);padding:.75rem 1.2rem}
.ag-hd-row{max-width:1480px;margin:0 auto;display:flex;flex-wrap:wrap;gap:.7rem;
justify-content:space-between;align-items:center}
.ag-title{margin:0;font-size:1.15rem;letter-spacing:-.01em}
.ag-pills{display:flex;flex-wrap:wrap;gap:.4rem;margin-top:.3rem}
.ag-pill{display:inline-flex;align-items:center;padding:.12rem .5rem;border-radius:999px;
border:1px solid var(--bd);background:var(--bg-sub);font-family:var(--mono);font-size:.71rem;
color:var(--ink-m)}
.ag-bar{max-width:1480px;margin:.6rem auto 0;display:flex;flex-wrap:wrap;gap:.5rem;
justify-content:space-between;align-items:center}
.ag-btns{display:flex;flex-wrap:wrap;gap:.35rem;align-items:center}
.ag-btn{border:1px solid var(--bd-s);background:var(--bg);color:var(--ink);border-radius:6px;
padding:.28rem .6rem;font-family:var(--mono);font-size:.73rem;cursor:pointer}
.ag-btn:hover{border-color:var(--acc)}
.ag-btn[aria-pressed="true"]{background:var(--acc-s);border-color:var(--acc);
color:var(--acc);font-weight:600}
.ag-search{border:1px solid var(--bd-s);background:var(--bg);color:var(--ink);border-radius:6px;
padding:.3rem .6rem;font-family:var(--mono);font-size:.75rem;min-width:230px}
.ag-main{max-width:1480px;margin:0 auto;padding:.9rem 1.2rem;display:grid;
grid-template-columns:minmax(0,1fr) 330px;gap:.9rem;align-items:start}
.ag-panel{background:var(--bg-el);border:1px solid var(--bd);border-radius:10px;overflow:hidden}
.ag-panel-h{padding:.55rem .85rem;border-bottom:1px solid var(--bd);font-family:var(--mono);
font-size:.7rem;text-transform:uppercase;letter-spacing:.06em;color:var(--ink-f);
display:flex;justify-content:space-between;align-items:center}
.ag-canvas{background:var(--bg);overflow:auto;max-height:78vh;padding:.6rem}
.ag-canvas svg{display:block;max-width:100%;height:auto}
.ag-card{padding:.85rem;display:flex;flex-direction:column;gap:.75rem;max-height:78vh;
overflow-y:auto}
.ag-sec{font-family:var(--mono);font-size:.68rem;text-transform:uppercase;letter-spacing:.06em;
color:var(--ink-f);margin:0 0 .3rem}
.ag-kv{font-family:var(--mono);font-size:.75rem;background:var(--bg-sub);padding:.5rem .65rem;
border-radius:7px;border:1px solid var(--bd);word-break:break-word}
.ag-chip-btn{border:1px solid var(--bd-s);background:var(--bg);color:var(--ink);
border-radius:999px;padding:.14rem .5rem;font-family:var(--mono);font-size:.69rem;cursor:pointer}
.ag-chip-btn.up{border-color:var(--up);background:var(--up-s);color:var(--up)}
.ag-chip-btn.dn{border-color:var(--dn);background:var(--dn-s);color:var(--dn)}
.ag-lifeline{stroke:var(--bd-s);stroke-width:1;stroke-dasharray:4 4;opacity:.55}
.ag-lane-box{fill:var(--bg-sub);stroke:var(--bd-s);stroke-width:1.2}
.ag-lane-txt{font-family:var(--mono);font-size:10.5px;font-weight:600;fill:var(--ink);
text-anchor:middle}
.ag-gb{fill:var(--bg-el);fill-opacity:.7;stroke:var(--bd-s);stroke-width:1.4}
.ag-g-parallel>.ag-gb{stroke:var(--par);stroke-dasharray:6 4;fill:var(--par-s);fill-opacity:.22}
.ag-g-series>.ag-gb{stroke:var(--ser);fill:var(--ser-s);fill-opacity:.16}
.ag-g-prime>.ag-gb{stroke:var(--pri);fill:var(--pri-s);fill-opacity:.18}
.ag-g-container>.ag-gb{stroke:var(--acc);stroke-dasharray:5 3;fill:var(--acc-s);fill-opacity:.12}
.ag-gh{cursor:pointer}.ag-gh-bg{fill:var(--bg-sub);opacity:.95}
.ag-gt{font-family:var(--mono);font-size:10.5px;font-weight:700;fill:var(--ink);pointer-events:none}
.ag-gs{font-family:var(--mono);font-size:9.5px;fill:var(--ink-m);text-anchor:end;
pointer-events:none}
.ag-sum-box{fill:var(--bg-el);stroke:var(--bd-s);stroke-width:1.2;stroke-dasharray:3 2}
.ag-sum-t1{font-family:var(--mono);font-size:10.5px;font-weight:700;fill:var(--ink)}
.ag-sum-t2{font-family:var(--mono);font-size:10px;fill:var(--acc)}
.ag-poset-group[data-collapsed="true"]>.ag-poset-expanded{display:none}
.ag-poset-group[data-collapsed="false"]>.ag-poset-summary{display:none}
.ag-n{cursor:pointer;transition:opacity .12s ease}
.ag-nb{fill:var(--bg-el);stroke:var(--bd-s);stroke-width:1.5}
.ag-st-error>.ag-nb{stroke:var(--err);fill:var(--err-s)}
.ag-st-ok>.ag-nb{stroke:var(--par)}
.ag-nbadge{font-family:var(--mono);font-size:8.5px;font-weight:700;fill:var(--acc)}
.ag-nt{font-family:var(--mono);font-size:11px;font-weight:700;fill:var(--ink)}
.ag-ns{font-family:var(--mono);font-size:9.2px;fill:var(--ink-m)}
.ag-eh{fill:none;stroke:var(--bg);stroke-width:5.5;stroke-linecap:round;opacity:.92}
.ag-el{fill:none;stroke:var(--bd-s);stroke-width:1.6;marker-end:url(#ag-arrow)}
.ag-e-async .ag-el{stroke-dasharray:5 3}
.ag-ah{fill:var(--bd-s)}.ag-ah-up{fill:var(--up)}.ag-ah-dn{fill:var(--dn)}
.ag-dimmed,.ag-unrelated{opacity:.18}
.ag-n.ag-selected>.ag-nb{stroke:var(--acc);stroke-width:2.8}
.ag-n.ag-upstream>.ag-nb{stroke:var(--up);stroke-width:2.4;fill:var(--up-s)}
.ag-n.ag-downstream>.ag-nb{stroke:var(--dn);stroke-width:2.4;fill:var(--dn-s)}
.ag-e.ag-upstream .ag-el{stroke:var(--up);stroke-width:2.2;marker-end:url(#ag-arrow-up)}
.ag-e.ag-downstream .ag-el{stroke:var(--dn);stroke-width:2.2;marker-end:url(#ag-arrow-dn)}
.ag-e-hidden{display:none}
@media(max-width:1040px){.ag-main{grid-template-columns:1fr}.ag-canvas,.ag-card{max-height:none}}
""".strip()

_VIEWER_JS = """
(function(){
  const el=document.getElementById("archigram-data");
  if(!el)return;
  const data=JSON.parse(el.textContent);
  const nodes=data.nodes||[],groups=data.groups||[],edges=data.edges||[];
  const nodeById=Object.fromEntries(nodes.map(n=>[n.id,n]));
  const groupById=Object.fromEntries(groups.map(g=>[g.id,g]));
  const adj=Object.fromEntries(nodes.map(n=>[n.id,[]]));
  const rev=Object.fromEntries(nodes.map(n=>[n.id,[]]));
  edges.forEach(e=>{
    if(adj[e.src])adj[e.src].push(e.dst);
    if(rev[e.dst])rev[e.dst].push(e.src);
  });

  let selectedId=null,selectedGroupId=null,query="",zoom=1.0;
  const svg=document.getElementById("ag-svg");
  const vp=document.getElementById("ag-viewport");
  const searchEl=document.getElementById("ag-search");
  const countEl=document.getElementById("ag-search-count");
  const reachEl=document.getElementById("ag-reach-info");
  const cardEl=document.getElementById("ag-node-card");
  const themeBtns=[...document.querySelectorAll("[data-ag-theme]")];

  function mk(tag,cls,txt){
    const n=document.createElement(tag);
    if(cls)n.className=cls;
    if(txt!==undefined)n.textContent=txt;
    return n;
  }

  function bfs(start,graph){
    const vis=new Set(),q=[start];
    while(q.length){
      const cur=q.shift();
      for(const nxt of (graph[cur]||[])){
        if(!vis.has(nxt)&&nxt!==start){vis.add(nxt);q.push(nxt);}
      }
    }
    return vis;
  }

  function syncEdgeCollapseVisibility(){
    const hidden=new Set();
    document.querySelectorAll(".ag-poset-group[data-collapsed='true']").forEach(g=>{
      const gm=groupById[g.getAttribute("data-poset-group-id")];
      if(gm)(gm.members||[]).forEach(id=>hidden.add(id));
    });
    document.querySelectorAll("#ag-svg .ag-e").forEach(eg=>{
      const s=eg.getAttribute("data-src"),d=eg.getAttribute("data-dst");
      eg.classList.toggle("ag-e-hidden",hidden.has(s)&&hidden.has(d));
    });
  }

  function nodeMatches(n){
    if(!query)return true;
    const m=n.meta||{};
    const hay=[n.id,n.label,n.kind,n.sub,m.caller||"",m.callee||"",
      ...(m.members||[]),...Object.values(m.attrs||{})].join(" ").toLowerCase();
    return hay.includes(query);
  }

  function renderCard(upSet,dnSet){
    if(selectedGroupId&&groupById[selectedGroupId]){
      const g=groupById[selectedGroupId];
      const box=mk("div","ag-kv");
      box.appendChild(mk("div","","ID: "+g.id));
      box.appendChild(mk("div","","Kind: "+g.kind.toUpperCase()));
      box.appendChild(mk("div","","Spans: "+g.spans+" · Width: "+g.width));
      box.appendChild(mk("div","","p50: "+g.p50+" · p95: "+g.p95));
      box.appendChild(mk("div","","Slot: ("+g.x+", "+g.y+", "+g.w+"x"+g.h+")"));
      cardEl.replaceChildren(mk("h4","ag-sec","SP-Poset / Container Card"),box);
      return;
    }
    const n=selectedId?nodeById[selectedId]:null;
    if(!n){
      const hint="Click any node or container to inspect ID & reach. Press / to search.";
      cardEl.replaceChildren(mk("div","ag-kv",hint));
      return;
    }
    const hdr=mk("div","ag-kv");
    hdr.appendChild(mk("div","","ID: "+n.id));
    hdr.appendChild(mk("div","","DOM: #"+n.dom_id+" · Kind: "+n.kind));
    hdr.appendChild(mk("div","","Label: "+n.label));
    hdr.appendChild(mk("div","","Anchor: ("+n.x+", "+n.y+", "+n.w+"x"+n.h+")"));
    const m=n.meta||{};
    if(m.dur){
      hdr.appendChild(mk("div","","Duration: "+m.dur+" · "+m.sync+" ("+m.st+")"));
    }
    if(m.clk)hdr.appendChild(mk("div","","Clock: "+m.clk));
    if((m.members||[]).length)hdr.appendChild(mk("div","","Members: "+m.members.join(", ")));

    const reach=mk("div");
    reach.appendChild(mk("h4","ag-sec","Causal Reach · Up "+upSet.size+" / Down "+dnSet.size));
    const chips=mk("div","ag-btns");
    upSet.forEach(id=>{
      const b=mk("button","ag-chip-btn up","↑ "+id);b.type="button";
      b.onclick=()=>{selectedId=id;selectedGroupId=null;sync();};
      chips.appendChild(b);
    });
    dnSet.forEach(id=>{
      const b=mk("button","ag-chip-btn dn","↓ "+id);b.type="button";
      b.onclick=()=>{selectedId=id;selectedGroupId=null;sync();};
      chips.appendChild(b);
    });
    if(!upSet.size&&!dnSet.size){
      chips.appendChild(mk("span","ag-pill","No upstream/downstream edges"));
    }
    reach.appendChild(chips);
    cardEl.replaceChildren(mk("h4","ag-sec","Node Card"),hdr,reach);
  }

  function sync(){
    const upSet=selectedId?bfs(selectedId,rev):new Set();
    const dnSet=selectedId?bfs(selectedId,adj):new Set();
    const hasSel=Boolean(selectedId&&nodeById[selectedId]);
    let matched=0;
    nodes.forEach(n=>{
      const ok=nodeMatches(n);
      if(ok)matched++;
      const elNode=document.getElementById(n.dom_id);
      if(!elNode)return;
      elNode.classList.toggle("ag-dimmed",Boolean(query&&!ok));
      elNode.classList.toggle("ag-selected",hasSel&&n.id===selectedId);
      elNode.classList.toggle("ag-upstream",hasSel&&upSet.has(n.id));
      elNode.classList.toggle("ag-downstream",hasSel&&dnSet.has(n.id));
      const isUnrel=hasSel&&n.id!==selectedId&&!upSet.has(n.id)&&!dnSet.has(n.id);
      elNode.classList.toggle("ag-unrelated",isUnrel);
    });
    document.querySelectorAll("#ag-svg .ag-e").forEach(eg=>{
      const s=eg.getAttribute("data-src"),d=eg.getAttribute("data-dst");
      const inUp=(s===selectedId||upSet.has(s))&&(d===selectedId||upSet.has(d))&&upSet.has(s);
      const inDn=(s===selectedId||dnSet.has(s))&&(d===selectedId||dnSet.has(d))&&dnSet.has(d);
      const isUp=hasSel&&inUp,isDn=hasSel&&inDn;
      eg.classList.toggle("ag-upstream",isUp);
      eg.classList.toggle("ag-downstream",isDn);
      eg.classList.toggle("ag-unrelated",hasSel&&!isUp&&!isDn);
    });
    countEl.textContent=query?(matched+" / "+nodes.length+" match"):(nodes.length+" nodes");
    reachEl.textContent=hasSel
      ?("Selected "+selectedId+" · ↑ "+upSet.size+" upstream · ↓ "+dnSet.size+" downstream")
      :"Causal Reach: click any node";
    syncEdgeCollapseVisibility();
    renderCard(upSet,dnSet);
  }

  function setGroupCollapsed(gEl,collapsed){
    gEl.setAttribute("data-collapsed",String(collapsed));
    const btn=gEl.querySelector("[data-toggle-poset]");
    if(btn)btn.setAttribute("aria-expanded",String(!collapsed));
    const chev=gEl.querySelector(".ag-g-chev");
    if(chev)chev.textContent=collapsed?"▸ ":"▾ ";
  }

  function toggleGroup(gid){
    const esc=window.CSS&&CSS.escape?CSS.escape(gid):gid;
    const gEl=document.querySelector('.ag-poset-group[data-poset-group-id="'+esc+'"]');
    if(!gEl)return;
    setGroupCollapsed(gEl,gEl.getAttribute("data-collapsed")!=="true");
    selectedGroupId=gid;
    selectedId=null;
    sync();
  }

  document.querySelectorAll("#ag-svg .ag-n").forEach(g=>{
    const pick=e=>{
      e.stopPropagation();
      selectedId=g.getAttribute("data-node-id");
      selectedGroupId=null;
      sync();
    };
    g.addEventListener("click",pick);
    g.addEventListener("keydown",e=>{
      if(e.key==="Enter"||e.key===" "){e.preventDefault();pick(e);}
    });
  });
  document.querySelectorAll("#ag-svg [data-toggle-poset]").forEach(btn=>{
    const tog=e=>{e.stopPropagation();toggleGroup(btn.getAttribute("data-toggle-poset"));};
    btn.addEventListener("click",tog);
    btn.addEventListener("keydown",e=>{
      if(e.key==="Enter"||e.key===" "){e.preventDefault();tog(e);}
    });
  });
  searchEl.addEventListener("input",()=>{query=searchEl.value.trim().toLowerCase();sync();});
  document.getElementById("ag-clear-sel").addEventListener("click",()=>{
    selectedId=null;selectedGroupId=null;sync();
  });
  const expAll=document.getElementById("ag-expand-all");
  const colAll=document.getElementById("ag-collapse-all");
  if(expAll)expAll.addEventListener("click",()=>{
    document.querySelectorAll(".ag-poset-group").forEach(g=>setGroupCollapsed(g,false));
    sync();
  });
  if(colAll)colAll.addEventListener("click",()=>{
    document.querySelectorAll(".ag-poset-group").forEach(g=>setGroupCollapsed(g,true));
    sync();
  });
  function applyTheme(t){
    if(t==="auto")document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme",t);
    themeBtns.forEach(b=>b.setAttribute("aria-pressed",String(b.getAttribute("data-ag-theme")===t)));
  }
  themeBtns.forEach(b=>b.addEventListener("click",()=>applyTheme(b.getAttribute("data-ag-theme"))));
  function setZoom(z){
    zoom=Math.max(0.35,Math.min(2.5,z));
    vp.setAttribute("transform","scale("+zoom.toFixed(2)+")");
  }
  document.getElementById("ag-zoom-in").addEventListener("click",()=>setZoom(zoom+0.15));
  document.getElementById("ag-zoom-out").addEventListener("click",()=>setZoom(zoom-0.15));
  document.getElementById("ag-zoom-fit").addEventListener("click",()=>setZoom(1.0));

  function serializeStandaloneSvg(){
    const clone=svg.cloneNode(true);
    clone.setAttribute("xmlns",svg.namespaceURI);
    const cs=getComputedStyle(document.documentElement);
    const keys=["--bg","--bg-el","--bg-sub","--ink","--ink-m","--bd","--bd-s",
      "--acc","--up","--dn","--par","--ser","--pri","--err"];
    const vars=keys.map(v=>v+":"+cs.getPropertyValue(v)).join(";");
    const st=document.createElement("style");
    st.textContent=":root{"+vars+"}"+document.getElementById("ag-style").textContent;
    clone.insertBefore(st,clone.firstChild);
    return new XMLSerializer().serializeToString(clone);
  }
  function triggerDownload(blob,name){
    const u=URL.createObjectURL(blob),a=document.createElement("a");
    a.href=u;a.download=name;document.body.appendChild(a);a.click();a.remove();
    setTimeout(()=>URL.revokeObjectURL(u),1000);
  }
  document.getElementById("ag-export-svg").addEventListener("click",()=>{
    const blob=new Blob([serializeStandaloneSvg()],{type:"image/svg+xml;charset=utf-8"});
    triggerDownload(blob,data.doc_id+".svg");
  });
  document.getElementById("ag-export-png").addEventListener("click",()=>{
    const svgBlob=new Blob([serializeStandaloneSvg()],{type:"image/svg+xml;charset=utf-8"});
    const u=URL.createObjectURL(svgBlob),img=new Image();
    img.onload=()=>{
      const w=parseFloat(svg.getAttribute("width")||"800");
      const h=parseFloat(svg.getAttribute("height")||"600");
      const c=document.createElement("canvas");c.width=w*2;c.height=h*2;
      const ctx=c.getContext("2d");ctx.scale(2,2);ctx.drawImage(img,0,0,w,h);
      URL.revokeObjectURL(u);
      c.toBlob(b=>{if(b)triggerDownload(b,data.doc_id+".png");},"image/png");
    };
    img.src=u;
  });
  window.addEventListener("keydown",e=>{
    if(e.target===searchEl){
      if(e.key==="Escape"){searchEl.value="";query="";searchEl.blur();sync();}
      return;
    }
    if(e.key==="/"){e.preventDefault();searchEl.focus();}
    else if(e.key==="Escape"){selectedId=null;selectedGroupId=null;sync();}
  });
  sync();
})();
""".strip()


_AUDIT_CSS = """
@keyframes ag-audit-pulse{0%,100%{opacity:.95;stroke-width:2.8}50%{opacity:.35;stroke-width:4.8}}
.ag-audit-ring{fill:none;stroke:var(--err);stroke-width:2.8;pointer-events:none;
animation:ag-audit-pulse 1.8s ease-in-out infinite}
.ag-audit-ring.ag-audit-dead_static_coupling{stroke:var(--dn);stroke-dasharray:6 3}
.ag-audit-ring.ag-audit-false_parallel_bottleneck{stroke:var(--pri)}
.ag-audit-ring.ag-audit-shadow_edge{stroke:var(--err);stroke-dasharray:5 4}
.ag-audit-ring.ag-audit-focus{stroke-width:4.4;opacity:1}
@media(prefers-reduced-motion:reduce){.ag-audit-ring{animation:none;opacity:.92}}
.ag-audit-badge{border-color:var(--err);background:var(--err-s);color:var(--err);font-weight:700}
.ag-audit-drawer{grid-column:1 / -1}
.ag-audit-drawer[hidden]{display:none}
.ag-audit-list{padding:.75rem;display:flex;flex-direction:column;gap:.55rem;
max-height:36vh;overflow-y:auto}
.ag-audit-item{width:100%;text-align:left;border:1px solid var(--bd);background:var(--bg);
color:var(--ink);border-radius:8px;padding:.55rem .75rem;cursor:pointer;font-family:var(--sans);
display:flex;flex-direction:column;gap:.25rem}
.ag-audit-item:hover,.ag-audit-item.active{border-color:var(--err);background:var(--err-s)}
.ag-audit-row{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;font-family:var(--mono);
font-size:.72rem}
.ag-audit-kind{padding:.1rem .45rem;border-radius:999px;font-weight:700;border:1px solid var(--err);
color:var(--err);background:var(--err-s)}
.ag-audit-kind.dead{border-color:var(--dn);color:var(--dn);background:var(--dn-s)}
.ag-audit-kind.fp{border-color:var(--pri);color:var(--pri);background:var(--pri-s)}
.ag-audit-msg{font-size:.82rem;color:var(--ink)}
.ag-audit-cite{font-family:var(--mono);font-size:.7rem;color:var(--ink-m)}
.ag-audit-rem{font-size:.75rem;color:var(--ink-m)}
""".strip()

_AUDIT_JS = """
(function(){
  const el=document.getElementById("archigram-data");
  if(!el)return;
  const data=JSON.parse(el.textContent);
  const audit=data.audit;
  if(!audit||!audit.has_anomalies)return;
  const tog=document.getElementById("ag-audit-toggle");
  const drawer=document.getElementById("ag-audit-drawer");
  if(tog&&drawer){
    tog.addEventListener("click",()=>{
      const nextHidden=!drawer.hidden;
      drawer.hidden=nextHidden;
      tog.setAttribute("aria-expanded",String(!nextHidden));
    });
  }
  const items=[...document.querySelectorAll(".ag-audit-item[data-audit-finding]")];
  items.forEach(btn=>{
    btn.addEventListener("click",()=>{
      const fid=btn.getAttribute("data-audit-finding")||"";
      items.forEach(b=>b.classList.toggle("active",b===btn));
      document.querySelectorAll("#ag-svg .ag-audit-ring").forEach(r=>{
        r.classList.toggle("ag-audit-focus",r.getAttribute("data-finding-id")===fid);
      });
      const rawNodes=btn.getAttribute("data-audit-nodes")||"";
      const targets=rawNodes?JSON.parse(rawNodes):[];
      for(const nid of targets){
        const esc=window.CSS&&CSS.escape?CSS.escape(nid):nid;
        const nEl=document.querySelector('#ag-svg .ag-n[data-node-id="'+esc+'"]');
        if(nEl){
          nEl.dispatchEvent(new MouseEvent("click",{bubbles:true}));
          if(nEl.scrollIntoView)nEl.scrollIntoView({block:"nearest",inline:"nearest"});
          break;
        }
      }
    });
  });
})();
""".strip()


def _theme_attrs(theme: ThemeMode) -> tuple[str, dict[ThemeMode, str]]:
    html_attr = "" if theme is ThemeMode.AUTO else f' data-theme="{theme.value}"'
    pressed = {mode: ("true" if mode is theme else "false") for mode in ThemeMode}
    return html_attr, pressed


def _format_audit_citation(citation: DriftCitation) -> str:
    parts: list[str] = []
    if citation.file_path:
        if citation.line_span is not None:
            s_ln, e_ln = citation.line_span
            loc = (
                f"{citation.file_path}:{s_ln}"
                if s_ln == e_ln
                else f"{citation.file_path}:{s_ln}-{e_ln}"
            )
        else:
            loc = citation.file_path
        parts.append(loc)
    if citation.span_id:
        parts.append(f"span={citation.span_id}")
    if citation.trace_id:
        parts.append(f"trace={citation.trace_id}")
    parts.append(f"evidence={citation.evidence}")
    return " · ".join(parts)


def _audit_kind_badge_cls(kind: DriftKind) -> str:
    if kind is DriftKind.DEAD_STATIC_COUPLING:
        return " dead"
    if kind is DriftKind.FALSE_PARALLEL_BOTTLENECK:
        return " fp"
    return ""


def _render_audit_toggle_button(drift_audit: DriftAuditReport) -> str:
    total = len(drift_audit.findings)
    label = (
        f"Audit: {total} ({drift_audit.shadow_edge_count} shadow · "
        f"{drift_audit.dead_coupling_count} dead · "
        f"{drift_audit.false_parallel_count} false-par)"
    )
    return (
        '<button id="ag-audit-toggle" class="ag-btn ag-audit-badge" type="button" '
        f'aria-expanded="true" aria-controls="ag-audit-drawer">{_escape_html(label)}</button>'
    )


def _render_audit_drawer_html(drift_audit: DriftAuditReport) -> str:
    sha_txt = f" · sha:{drift_audit.git_sha[:12]}" if drift_audit.git_sha else ""
    hdr_meta = f"{drift_audit.evidence_grade}{sha_txt} · {len(drift_audit.findings)} finding(s)"
    items_html: list[str] = []
    for finding in drift_audit.findings:
        fid_esc = _escape_html(finding.finding_id)
        nodes_esc = _escape_html(json.dumps(list(_finding_target_node_ids(finding))))
        kind_cls = _audit_kind_badge_cls(finding.kind)
        cites_html = "".join(
            f'<div class="ag-audit-cite">{_escape_html(_format_audit_citation(c))}</div>'
            for c in finding.citations
        )
        items_html.append(
            f'<button type="button" class="ag-audit-item" data-audit-finding="{fid_esc}" '
            f'data-audit-nodes="{nodes_esc}">'
            f'<div class="ag-audit-row">'
            f'<span class="ag-audit-kind{kind_cls}">{_escape_html(finding.kind.name)}</span>'
            f'<span class="ag-pill">{_escape_html(finding.severity.value.upper())}</span>'
            f"<span>{_escape_html(finding.source_id)} -&gt; "
            f"{_escape_html(finding.target_id)}</span>"
            "</div>"
            f'<div class="ag-audit-msg">{_escape_html(finding.message)}</div>'
            f"{cites_html}"
            f'<div class="ag-audit-rem">Fix: {_escape_html(finding.remediation)}</div>'
            "</button>"
        )
    return (
        '\n    <section id="ag-audit-drawer" class="ag-panel ag-audit-drawer" '
        'aria-label="Drift Audit Findings">\n'
        '      <div class="ag-panel-h"><span>Drift Audit Findings</span>'
        f"<span>{_escape_html(hdr_meta)}</span></div>\n"
        f'      <div class="ag-audit-list">{"".join(items_html)}</div>\n'
        "    </section>"
    )


def _render_html_document(
    scene: _CanvasScene,
    theme: ThemeMode,
    drift_audit: DriftAuditReport | None = None,
) -> str:
    has_audit = _audit_is_active(drift_audit)
    active_audit = drift_audit if has_audit and drift_audit is not None else None
    title_esc = _escape_html(scene.title)
    doc_id_esc = _escape_html(scene.doc_id)
    svg_markup = _render_scene_svg(scene, active_audit)
    payload_json = _safe_json_for_script(_build_client_payload(scene, active_audit))
    html_theme_attr, pressed = _theme_attrs(theme)
    pills_html = "".join(
        f'<span class="ag-pill">{_escape_html(k)}: {_escape_html(v)}</span>'
        for k, v in scene.summary_pills
    )
    fold_btns = (
        '<button id="ag-expand-all" class="ag-btn" type="button">Expand All</button>'
        '<button id="ag-collapse-all" class="ag-btn" type="button">Collapse All</button>'
        if scene.groups
        else ""
    )
    style_text = f"{_VIEWER_CSS}\n{_AUDIT_CSS}" if active_audit is not None else _VIEWER_CSS
    audit_btn = (
        f"        {_render_audit_toggle_button(active_audit)}\n" if active_audit is not None else ""
    )
    audit_drawer = _render_audit_drawer_html(active_audit) if active_audit is not None else ""
    script_text = f"{_VIEWER_JS}\n{_AUDIT_JS}" if active_audit is not None else _VIEWER_JS
    return (
        "<!DOCTYPE html>\n"
        f'<html lang="en"{html_theme_attr}>\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"  <title>{title_esc}</title>\n"
        f'  <style id="ag-style">{style_text}</style>\n'
        "</head>\n"
        "<body>\n"
        '  <header class="ag-hd">\n'
        '    <div class="ag-hd-row">\n'
        "      <div>\n"
        f'        <h1 class="ag-title">{title_esc}</h1>\n'
        '        <div class="ag-pills">\n'
        f'          <span class="ag-pill">{scene.ir_mode}: {doc_id_esc}</span>'
        f"{pills_html}\n"
        "        </div>\n"
        "      </div>\n"
        '      <div class="ag-btns" role="group" aria-label="Theme and Export">\n'
        '        <button class="ag-btn" type="button" data-ag-theme="auto" '
        f'aria-pressed="{pressed[ThemeMode.AUTO]}">Auto</button>\n'
        '        <button class="ag-btn" type="button" data-ag-theme="light" '
        f'aria-pressed="{pressed[ThemeMode.LIGHT]}">Light</button>\n'
        '        <button class="ag-btn" type="button" data-ag-theme="dark" '
        f'aria-pressed="{pressed[ThemeMode.DARK]}">Dark</button>\n'
        '        <button id="ag-export-svg" class="ag-btn" type="button">Export SVG</button>\n'
        '        <button id="ag-export-png" class="ag-btn" type="button">Export PNG</button>\n'
        "      </div>\n"
        "    </div>\n"
        '    <div class="ag-bar">\n'
        '      <div class="ag-btns">\n'
        '        <input id="ag-search" class="ag-search" type="search" '
        'placeholder="Search ID, label, signature (/)" aria-label="Semantic search" />\n'
        '        <span id="ag-search-count" class="ag-pill">0 nodes</span>\n'
        f"        {fold_btns}\n"
        '        <button id="ag-clear-sel" class="ag-btn" type="button">Clear</button>\n'
        "      </div>\n"
        '      <div class="ag-btns">\n'
        f"{audit_btn}"
        '        <span id="ag-reach-info" class="ag-pill">Causal Reach: click any node</span>\n'
        '        <button id="ag-zoom-out" class="ag-btn" type="button">-</button>\n'
        '        <button id="ag-zoom-fit" class="ag-btn" type="button">Fit</button>\n'
        '        <button id="ag-zoom-in" class="ag-btn" type="button">+</button>\n'
        "      </div>\n"
        "    </div>\n"
        "  </header>\n"
        '  <main class="ag-main">\n'
        '    <section class="ag-panel">\n'
        '      <div class="ag-panel-h"><span>Interactive SVG Canvas</span>'
        "<span>Keys: / search · Esc clear</span></div>\n"
        f'      <div id="ag-canvas" class="ag-canvas">{svg_markup}</div>\n'
        "    </section>\n"
        '    <aside class="ag-panel">\n'
        '      <div class="ag-panel-h"><span>Node Card &amp; Causal Reach</span></div>\n'
        '      <div id="ag-node-card" class="ag-card"></div>\n'
        f"    </aside>{audit_drawer}\n"
        "  </main>\n"
        f'  <script type="application/json" id="archigram-data">{payload_json}</script>\n'
        f"  <script>{script_text}</script>\n"
        "</body>\n"
        "</html>\n"
    )


def _resolve_title(ir: CanonicalIR, view: DiagramViewSpec | None, title: str | None) -> str:
    if title is not None and title.strip():
        return title.strip()
    if view is not None:
        return view.title
    if isinstance(ir, StructuralGraphIR):
        return f"ArchiGram · {ir.graph_id}"
    return f"ArchiGram Trace · {ir.trace_id}"


def compile_interactive_html(  # noqa: PLR0913
    ir: CanonicalIR,
    *,
    view: DiagramViewSpec | None = None,
    title: str | None = None,
    anchors: HtmlAnchorManifest | None = None,
    theme: ThemeMode | str = ThemeMode.AUTO,
    collapsed_groups: Sequence[str] = (),
    drift_audit: DriftAuditReport | None = None,
) -> HtmlCompileResult:
    """Compile a Canonical IR into standalone offline interactive HTML+SVG and updated anchors."""
    resolved_theme = theme if isinstance(theme, ThemeMode) else ThemeMode(theme.strip().lower())
    resolved_title = _resolve_title(ir, view, title)
    collapsed = frozenset(collapsed_groups)
    if isinstance(ir, StructuralGraphIR):
        scene = _build_structural_scene(
            ir,
            title=resolved_title,
            anchors=anchors,
            collapsed_groups=collapsed,
        )
    else:
        scene = _build_trace_scene(
            ir,
            title=resolved_title,
            anchors=anchors,
            collapsed_groups=collapsed,
        )
    return HtmlCompileResult(
        html=_render_html_document(scene, resolved_theme, drift_audit=drift_audit),
        anchors=scene.anchors,
    )


def render_interactive_html(  # noqa: PLR0913
    ir: CanonicalIR,
    view: DiagramViewSpec | None = None,
    *,
    title: str | None = None,
    anchors: HtmlAnchorManifest | None = None,
    theme: ThemeMode | str = ThemeMode.AUTO,
    collapsed_groups: Sequence[str] = (),
    drift_audit: DriftAuditReport | None = None,
) -> str:
    """Render standalone offline interactive HTML+SVG (<300 KB) for any Canonical IR."""
    return compile_interactive_html(
        ir,
        view=view,
        title=title,
        anchors=anchors,
        theme=theme,
        collapsed_groups=collapsed_groups,
        drift_audit=drift_audit,
    ).html


def write_interactive_html(  # noqa: PLR0913
    ir: CanonicalIR,
    out_path: Path,
    *,
    view: DiagramViewSpec | None = None,
    title: str | None = None,
    anchors_path: Path | None = None,
    theme: ThemeMode | str = ThemeMode.AUTO,
    drift_audit: DriftAuditReport | None = None,
) -> Path:
    """Render and write standalone HTML+SVG, loading and saving persistent anchors if provided."""
    existing_anchors = (
        load_anchor_manifest(anchors_path)
        if anchors_path is not None and anchors_path.is_file()
        else None
    )
    compiled = compile_interactive_html(
        ir,
        view=view,
        title=title,
        anchors=existing_anchors,
        theme=theme,
        drift_audit=drift_audit,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(compiled.html, encoding="utf-8")
    if anchors_path is not None:
        save_anchor_manifest(compiled.anchors, anchors_path)
    return out_path


class HtmlInteractiveEmitter:
    """Deterministic offline HTML+SVG emitter implementing DiagramEmitterPort."""

    def __init__(
        self,
        *,
        theme: ThemeMode | str = ThemeMode.AUTO,
        anchors: HtmlAnchorManifest | None = None,
        title: str | None = None,
        drift_audit: DriftAuditReport | None = None,
    ) -> None:
        self._theme = theme if isinstance(theme, ThemeMode) else ThemeMode(theme.strip().lower())
        self._anchors = anchors
        self._title = title
        self._drift_audit = drift_audit

    @property
    def target_format(self) -> str:
        """Return target format identifier 'html'."""
        return "html"

    def emit(
        self,
        ir: CanonicalIR,
        view: DiagramViewSpec | None = None,
        *,
        anchors: HtmlAnchorManifest | None = None,
        title: str | None = None,
        drift_audit: DriftAuditReport | None = None,
    ) -> str:
        """Emit deterministic self-contained interactive HTML+SVG for Canonical IR."""
        return render_interactive_html(
            ir,
            view=view,
            title=title if title is not None else self._title,
            anchors=anchors if anchors is not None else self._anchors,
            theme=self._theme,
            drift_audit=drift_audit if drift_audit is not None else self._drift_audit,
        )


def parse_canonical_ir_json(raw_json: str) -> CanonicalIR:
    """Parse and validate a Canonical IR JSON payload (StructuralGraphIR or InteractionTraceIR)."""
    return _CANONICAL_IR_ADAPTER.validate_json(raw_json)
