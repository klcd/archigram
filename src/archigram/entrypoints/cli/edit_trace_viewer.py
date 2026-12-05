"""Standalone offline HTML+SVG viewer for AgentEditTraceIR (Parallel || vs. Sequential *)."""

from __future__ import annotations

import html
import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from archigram.domain.concurrency import PosetModuleKind
from archigram.domain.edit_trace import (
    AgentEditStep,
    AgentEditTraceIR,
    EditConflictKind,
    EditDependency,
    EditGateStatus,
    EditGroupNode,
    format_edit_group_summary,
    parse_edit_trace_json,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

EXIT_USAGE_ERROR = 2
_TYPER_RUNTIME_TYPES = (Path,)

_LEAF_W = 232.0
_LEAF_H = 88.0
_GROUP_PAD = 14.0
_GROUP_HEADER_H = 34.0
_PARALLEL_GAP_X = 16.0
_PARALLEL_GAP_Y = 16.0
_PARALLEL_MAX_COLS = 5
_SERIES_GAP_Y = 32.0
_PRIME_GAP_X = 18.0
_PRIME_GAP_Y = 34.0
_SVG_OUTER_PAD = 18.0

_CONFLICT_SHORT_LABELS: dict[EditConflictKind, str] = {
    EditConflictKind.SAME_VIEW_RULE_ORDER: "SAME RULE",
    EditConflictKind.OVERLAPPING_SYMBOL_FOOTPRINT: "FOOTPRINT",
    EditConflictKind.SHARED_TARGET_NODE: "TARGET NODE",
    EditConflictKind.DIAGNOSTIC_REPAIR_CAUSALITY: "REPAIR CAUSAL",
    EditConflictKind.SCOPE_OR_INVARIANT_DEPENDENCY: "SCOPE / INV",
}

viewer_app = typer.Typer(
    name="edit-trace-viewer",
    help="Render a self-contained offline HTML+SVG viewer for an AgentEditTraceIR JSON file.",
    add_completion=False,
    no_args_is_help=True,
)


@dataclass(frozen=True, slots=True)
class _LayoutBox:
    """Positioned bounding box for an EditGroupNode in the SP-Poset SVG canvas."""

    node: EditGroupNode
    x: float
    y: float
    width: float
    height: float
    children: tuple[_LayoutBox, ...] = ()
    child_positions: tuple[tuple[float, float], ...] = ()


def _escape_html(text: str) -> str:
    return html.escape(text, quote=True)


def _safe_json_for_script(payload: object) -> str:
    """Serialize JSON safely for embedding inside HTML <script> tags."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: max(1, limit - 1)]}…"


def _compute_prime_layers(node: EditGroupNode) -> tuple[list[list[int]], dict[int, int]]:
    """Assign each child of a PRIME group to a deterministic topological layer."""
    count = len(node.children)
    adj: list[list[int]] = [[] for _ in range(count)]
    indegree = [0] * count
    for src, dst in node.prime_child_edges:
        adj[src].append(dst)
        indegree[dst] += 1

    depth = [0] * count
    queue: deque[int] = deque(idx for idx in range(count) if indegree[idx] == 0)
    visited = 0
    while queue:
        curr = queue.popleft()
        visited += 1
        for nxt in adj[curr]:
            depth[nxt] = max(depth[nxt], depth[curr] + 1)
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if visited < count:
        for idx in range(count):
            if indegree[idx] > 0:
                depth[idx] = max(depth) + 1

    max_layer = max(depth, default=0)
    layers: list[list[int]] = [[] for _ in range(max_layer + 1)]
    for idx, layer in enumerate(depth):
        layers[layer].append(idx)
    layer_of = {idx: layer for idx, layer in enumerate(depth)}
    return layers, layer_of


def _measure_parallel(
    child_boxes: tuple[_LayoutBox, ...],
) -> tuple[float, float, list[tuple[float, float]]]:
    rows: list[list[_LayoutBox]] = [
        list(child_boxes[idx : idx + _PARALLEL_MAX_COLS])
        for idx in range(0, len(child_boxes), _PARALLEL_MAX_COLS)
    ]
    row_widths = [
        sum(b.width for b in row) + _PARALLEL_GAP_X * max(0, len(row) - 1) for row in rows
    ]
    inner_w = max(row_widths, default=_LEAF_W)
    positions: list[tuple[float, float]] = []
    cursor_y = _GROUP_HEADER_H + _GROUP_PAD
    for row, row_w in zip(rows, row_widths, strict=True):
        row_h = max(b.height for b in row)
        cursor_x = _GROUP_PAD + (inner_w - row_w) / 2.0
        for box in row:
            positions.append((cursor_x, cursor_y))
            cursor_x += box.width + _PARALLEL_GAP_X
        cursor_y += row_h + _PARALLEL_GAP_Y
    total_w = inner_w + 2.0 * _GROUP_PAD
    total_h = cursor_y - _PARALLEL_GAP_Y + _GROUP_PAD
    return total_w, total_h, positions


def _measure_series(
    child_boxes: tuple[_LayoutBox, ...],
) -> tuple[float, float, list[tuple[float, float]]]:
    inner_w = max((b.width for b in child_boxes), default=_LEAF_W)
    positions: list[tuple[float, float]] = []
    cursor_y = _GROUP_HEADER_H + _GROUP_PAD
    for box in child_boxes:
        offset_x = _GROUP_PAD + (inner_w - box.width) / 2.0
        positions.append((offset_x, cursor_y))
        cursor_y += box.height + _SERIES_GAP_Y
    total_w = inner_w + 2.0 * _GROUP_PAD
    total_h = cursor_y - _SERIES_GAP_Y + _GROUP_PAD
    return total_w, total_h, positions


def _measure_prime(
    node: EditGroupNode,
    child_boxes: tuple[_LayoutBox, ...],
) -> tuple[float, float, list[tuple[float, float]]]:
    layers, _ = _compute_prime_layers(node)
    layer_widths = [
        sum(child_boxes[idx].width for idx in layer) + _PRIME_GAP_X * max(0, len(layer) - 1)
        for layer in layers
    ]
    inner_w = max(layer_widths, default=_LEAF_W)
    pos_by_idx: list[tuple[float, float]] = [(0.0, 0.0)] * len(child_boxes)
    cursor_y = _GROUP_HEADER_H + _GROUP_PAD
    for layer, layer_w in zip(layers, layer_widths, strict=True):
        layer_h = max(child_boxes[idx].height for idx in layer)
        cursor_x = _GROUP_PAD + (inner_w - layer_w) / 2.0
        for idx in layer:
            box = child_boxes[idx]
            pos_by_idx[idx] = (cursor_x, cursor_y)
            cursor_x += box.width + _PRIME_GAP_X
        cursor_y += layer_h + _PRIME_GAP_Y
    total_w = inner_w + 2.0 * _GROUP_PAD
    total_h = cursor_y - _PRIME_GAP_Y + _GROUP_PAD
    return total_w, total_h, pos_by_idx


def _measure_group(node: EditGroupNode) -> _LayoutBox:
    if node.kind is PosetModuleKind.LEAF:
        return _LayoutBox(node=node, x=0.0, y=0.0, width=_LEAF_W, height=_LEAF_H)

    child_boxes = tuple(_measure_group(child) for child in node.children)
    if node.kind is PosetModuleKind.PARALLEL:
        width, height, positions = _measure_parallel(child_boxes)
    elif node.kind is PosetModuleKind.SERIES:
        width, height, positions = _measure_series(child_boxes)
    else:
        width, height, positions = _measure_prime(node, child_boxes)

    return _LayoutBox(
        node=node,
        x=0.0,
        y=0.0,
        width=width,
        height=height,
        children=child_boxes,
        child_positions=tuple(positions),
    )


def _translate_layout(box: _LayoutBox, abs_x: float, abs_y: float) -> _LayoutBox:
    placed_children = tuple(
        _translate_layout(child, abs_x + rel_x, abs_y + rel_y)
        for child, (rel_x, rel_y) in zip(box.children, box.child_positions, strict=True)
    )
    return _LayoutBox(
        node=box.node,
        x=abs_x,
        y=abs_y,
        width=box.width,
        height=box.height,
        children=placed_children,
        child_positions=box.child_positions,
    )


def _find_edge_between_children(
    src_box: _LayoutBox,
    dst_box: _LayoutBox,
    dependencies: tuple[EditDependency, ...],
) -> EditDependency | None:
    src_steps = set(src_box.node.step_ids)
    dst_steps = set(dst_box.node.step_ids)
    for dep in dependencies:
        if dep.src_step_id in src_steps and dep.dst_step_id in dst_steps:
            return dep
    return None


def _render_gate_dots(step: AgentEditStep, base_x: float, base_y: float) -> str:
    statuses = step.gate_report.gate_statuses
    dots: list[str] = []
    for idx, status_key in enumerate(
        (
            "gate_1_grounding",
            "gate_2_boundary_leaf",
            "gate_3_topology_poset",
            "gate_4_budget",
            "gate_5_syntax",
        )
    ):
        status = next(
            (val for gate, val in statuses.items() if gate.value == status_key),
            EditGateStatus.PASSED,
        )
        cx = base_x + idx * 11.0
        dots.append(
            f'<circle cx="{cx:.1f}" cy="{base_y:.1f}" r="3.6" '
            f'class="et-dot et-dot-{status.value}" />'
        )
    return "".join(dots)


def _render_svg_leaf(
    box: _LayoutBox,
    step: AgentEditStep,
    step_index: int,
    out: list[str],
) -> None:
    accepted = step.gate_report.accepted
    status_cls = "et-leaf-pass" if accepted else "et-leaf-fail"
    status_label = "PASS" if accepted else "REFUSED"
    op_label = _truncate_text(
        f"{step.operation.value}{f' ({step.rule_id})' if step.rule_id else ''}",
        30,
    )
    meta_label = _truncate_text(f"#{step_index + 1} · T{step.turn} · {step.view_id}", 26)
    fp = step.footprint
    if fp.target_node_id:
        foot_label = _truncate_text(f"target: {fp.target_node_id}", 23)
    else:
        foot_label = f"R:{len(fp.read_patterns)} W:{len(fp.write_patterns)}"
    step_id_esc = _escape_html(step.step_id)
    view_esc = _escape_html(step.view_id)
    out.append(
        f'<g class="et-leaf {status_cls}" data-step-id="{step_id_esc}" '
        f'data-view="{view_esc}" data-accepted="{str(accepted).lower()}" '
        f'tabindex="0" role="button" aria-label="Step {step_id_esc}">'
        f"<title>{step_id_esc}: {_escape_html(step.summary or step.operation.value)}</title>"
        f'<rect x="{box.x:.1f}" y="{box.y:.1f}" width="{box.width:.1f}" '
        f'height="{box.height:.1f}" rx="8" class="et-leaf-box" />'
        f'<text x="{box.x + 10:.1f}" y="{box.y + 18:.1f}" class="et-leaf-meta">'
        f"{_escape_html(meta_label)}</text>"
        f'<text x="{box.x + box.width - 10:.1f}" y="{box.y + 18:.1f}" '
        f'class="et-leaf-badge {status_cls}">{status_label}</text>'
        f'<text x="{box.x + 10:.1f}" y="{box.y + 42:.1f}" class="et-leaf-op">'
        f"{_escape_html(op_label)}</text>"
        f'<text x="{box.x + 10:.1f}" y="{box.y + 68:.1f}" class="et-leaf-foot">'
        f"{_escape_html(foot_label)}</text>"
        f"{_render_gate_dots(step, box.x + box.width - 56.0, box.y + 65.0)}"
        f"</g>"
    )


def _group_header_meta(node: EditGroupNode) -> tuple[str, str, str]:
    if node.kind is PosetModuleKind.PARALLEL:
        return (
            "et-group-parallel",
            f"|| PARALLEL ({len(node.children)} lanes)",
            "concurrent · disjoint",
        )
    if node.kind is PosetModuleKind.SERIES:
        return (
            "et-group-series",
            f"* SEQUENTIAL ({len(node.children)} stages)",
            f"{len(node.dependency_edges)} conflict(s)" if node.dependency_edges else "ordered",
        )
    return (
        "et-group-prime",
        f"◇ PARTIAL ORDER ({len(node.children)} modules)",
        f"{len(node.prime_child_edges)} edges",
    )


def _render_series_arrows(
    box: _LayoutBox,
    dependencies: tuple[EditDependency, ...],
    out: list[str],
) -> None:
    for idx in range(len(box.children) - 1):
        src = box.children[idx]
        dst = box.children[idx + 1]
        x1 = src.x + src.width / 2.0
        y1 = src.y + src.height + 2.0
        x2 = dst.x + dst.width / 2.0
        y2 = dst.y - 3.0
        out.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            'class="et-dep-edge" marker-end="url(#et-arrow)" />'
        )
        dep = _find_edge_between_children(src, dst, box.node.dependency_edges or dependencies)
        if dep is not None:
            badge_text = _CONFLICT_SHORT_LABELS.get(dep.conflict_kind, "CONFLICT")
            mid_y = (y1 + y2) / 2.0
            out.append(
                f'<rect x="{x1 + 8:.1f}" y="{mid_y - 9:.1f}" width="92" height="17" '
                'rx="4" class="et-dep-pill-bg" />'
                f'<text x="{x1 + 54:.1f}" y="{mid_y + 3:.1f}" class="et-dep-pill-text">'
                f"{_escape_html(badge_text)}</text>"
            )


def _render_prime_arrows(box: _LayoutBox, out: list[str]) -> None:
    for src_idx, dst_idx in box.node.prime_child_edges:
        src = box.children[src_idx]
        dst = box.children[dst_idx]
        sx = src.x + src.width / 2.0
        sy = src.y + src.height + 2.0
        dx = dst.x + dst.width / 2.0
        dy = dst.y - 3.0
        ctrl_y = (sy + dy) / 2.0
        out.append(
            f'<path d="M{sx:.1f} {sy:.1f} C{sx:.1f} {ctrl_y:.1f} '
            f'{dx:.1f} {ctrl_y:.1f} {dx:.1f} {dy:.1f}" '
            'class="et-dep-edge" marker-end="url(#et-arrow)" />'
        )


def _render_svg_box(
    box: _LayoutBox,
    steps_by_id: Mapping[str, AgentEditStep],
    step_order: Mapping[str, int],
    dependencies: tuple[EditDependency, ...],
    out: list[str],
) -> None:
    node = box.node
    if node.kind is PosetModuleKind.LEAF and node.step_id is not None:
        _render_svg_leaf(box, steps_by_id[node.step_id], step_order[node.step_id], out)
        return

    cls_name, title_txt, sub_txt = _group_header_meta(node)
    group_id_esc = _escape_html(node.group_id)
    out.append(
        f'<g class="et-group {cls_name}" data-group-id="{group_id_esc}" '
        f'data-kind="{node.kind.value}">'
        f'<rect x="{box.x:.1f}" y="{box.y:.1f}" width="{box.width:.1f}" '
        f'height="{box.height:.1f}" rx="11" class="et-group-box" />'
        f'<g class="et-group-hit" data-select-group="{group_id_esc}" tabindex="0" '
        f'role="button" aria-label="Inspect group {_escape_html(title_txt)}">'
        f'<rect x="{box.x + 1:.1f}" y="{box.y + 1:.1f}" width="{box.width - 2:.1f}" '
        f'height="28" rx="9" class="et-group-hdr" />'
        f'<text x="{box.x + 12:.1f}" y="{box.y + 19:.1f}" class="et-group-title">'
        f"{_escape_html(title_txt)}</text>"
        f'<text x="{box.x + box.width - 12:.1f}" y="{box.y + 19:.1f}" class="et-group-sub">'
        f"{_escape_html(sub_txt)}</text>"
        "</g>"
    )
    for child in box.children:
        _render_svg_box(child, steps_by_id, step_order, dependencies, out)
    if node.kind is PosetModuleKind.SERIES:
        _render_series_arrows(box, dependencies, out)
    elif node.kind is PosetModuleKind.PRIME:
        _render_prime_arrows(box, out)
    out.append("</g>")


def _render_trace_svg(trace: AgentEditTraceIR) -> str:
    if trace.root_group is None or not trace.steps:
        return (
            '<svg id="poset-svg" viewBox="0 0 540 128" role="img" '
            'aria-label="Empty SP-Poset edit trace">'
            '<rect x="12" y="12" width="516" height="104" rx="10" class="et-group-box" />'
            '<text x="270" y="68" text-anchor="middle" class="et-leaf-op">'
            "No edit steps recorded in this trace.</text></svg>"
        )

    measured = _measure_group(trace.root_group)
    placed = _translate_layout(measured, _SVG_OUTER_PAD, _SVG_OUTER_PAD)
    total_w = placed.width + 2.0 * _SVG_OUTER_PAD
    total_h = placed.height + 2.0 * _SVG_OUTER_PAD
    steps_by_id = {step.step_id: step for step in trace.steps}
    step_order = {step.step_id: idx for idx, step in enumerate(trace.steps)}
    parts = [
        f'<svg id="poset-svg" viewBox="0 0 {total_w:.1f} {total_h:.1f}" '
        f'width="{total_w:.0f}" height="{total_h:.0f}" role="img" '
        f'aria-label="SP-Poset diagram of {_escape_html(trace.trace_id)}">',
        "<defs>"
        '<marker id="et-arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto">'
        '<path d="M0 1 L10 5 L0 9 z" class="et-arrowhead" />'
        "</marker></defs>",
    ]
    _render_svg_box(placed, steps_by_id, step_order, trace.dependencies, parts)
    parts.append("</svg>")
    return "".join(parts)


_VIEWER_CSS = """
:root {
  color-scheme: light dark;
  --bg: #faf9f5; --bg-elevated: #ffffff; --bg-subtle: #f2f0e8; --bg-code: #141821;
  --fg-code: #e6edf3; --ink: #0f172a; --ink-muted: #475569; --ink-faint: #64748b;
  --border: #e2dfd5; --border-strong: #cbc6b8;
  --accent: #0f766e; --accent-soft: rgba(15, 118, 110, 0.11);
  --emerald: #059669; --emerald-soft: rgba(5, 150, 105, 0.13);
  --amber: #d97706; --amber-soft: rgba(217, 119, 6, 0.13);
  --crimson: #dc2626; --crimson-soft: rgba(220, 38, 38, 0.12);
  --violet: #7c3aed; --violet-soft: rgba(124, 58, 237, 0.12);
  --font-sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0b0f19; --bg-elevated: #111827; --bg-subtle: #161f33; --bg-code: #070a12;
    --fg-code: #e2e8f0; --ink: #f1f5f9; --ink-muted: #94a3b8; --ink-faint: #64748b;
    --border: #1e293b; --border-strong: #334155;
    --accent: #2dd4bf; --accent-soft: rgba(45, 212, 191, 0.14);
    --emerald: #34d399; --emerald-soft: rgba(52, 211, 153, 0.14);
    --amber: #fbbf24; --amber-soft: rgba(251, 191, 36, 0.15);
    --crimson: #f87171; --crimson-soft: rgba(248, 113, 113, 0.16);
    --violet: #a78bfa; --violet-soft: rgba(167, 139, 250, 0.16);
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #0b0f19; --bg-elevated: #111827; --bg-subtle: #161f33; --bg-code: #070a12;
  --fg-code: #e2e8f0; --ink: #f1f5f9; --ink-muted: #94a3b8; --ink-faint: #64748b;
  --border: #1e293b; --border-strong: #334155;
  --accent: #2dd4bf; --accent-soft: rgba(45, 212, 191, 0.14);
  --emerald: #34d399; --emerald-soft: rgba(52, 211, 153, 0.14);
  --amber: #fbbf24; --amber-soft: rgba(251, 191, 36, 0.15);
  --crimson: #f87171; --crimson-soft: rgba(248, 113, 113, 0.16);
  --violet: #a78bfa; --violet-soft: rgba(167, 139, 250, 0.16);
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: var(--font-sans); line-height: 1.5;
}
.et-header {
  border-bottom: 1px solid var(--border); background: var(--bg-elevated);
  padding: 0.9rem 1.4rem;
}
.et-header-top {
  max-width: 1440px; margin: 0 auto; display: flex; flex-wrap: wrap;
  justify-content: space-between; align-items: center; gap: 0.8rem;
}
.et-title-block h1 { margin: 0; font-size: 1.25rem; letter-spacing: -0.01em; }
.et-meta-row {
  display: flex; flex-wrap: wrap; gap: 0.5rem; margin-top: 0.35rem;
  font-family: var(--font-mono); font-size: 0.74rem; color: var(--ink-muted);
}
.et-pill {
  display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.14rem 0.55rem;
  border-radius: 999px; border: 1px solid var(--border); background: var(--bg-subtle);
  font-family: var(--font-mono); font-size: 0.72rem;
}
.et-pill.par { color: var(--emerald); background: var(--emerald-soft); border-color: transparent; }
.et-pill.seq { color: var(--amber); background: var(--amber-soft); border-color: transparent; }
.et-pill.bad { color: var(--crimson); background: var(--crimson-soft); border-color: transparent; }
.et-controls {
  max-width: 1440px; margin: 0.75rem auto 0; display: flex; flex-wrap: wrap;
  align-items: center; justify-content: space-between; gap: 0.6rem;
}
.et-btn-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem; }
.et-btn {
  border: 1px solid var(--border-strong); background: var(--bg); color: var(--ink);
  border-radius: 7px; padding: 0.3rem 0.65rem; font-family: var(--font-mono);
  font-size: 0.75rem; cursor: pointer;
}
.et-btn:hover { border-color: var(--accent); }
.et-btn[aria-pressed="true"] {
  background: var(--accent-soft); border-color: var(--accent);
  color: var(--accent); font-weight: 600;
}
.et-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.et-search {
  border: 1px solid var(--border-strong); background: var(--bg); color: var(--ink);
  border-radius: 7px; padding: 0.3rem 0.65rem; font-family: var(--font-mono);
  font-size: 0.76rem; min-width: 220px;
}
.et-formula {
  max-width: 1440px; margin: 0.65rem auto 0; padding: 0.45rem 0.75rem;
  border-radius: 7px; background: var(--bg-subtle); border: 1px solid var(--border);
  font-family: var(--font-mono); font-size: 0.74rem; color: var(--ink-muted);
  overflow-x: auto; white-space: nowrap;
}
.et-layout {
  max-width: 1440px; margin: 0 auto; padding: 1rem 1.4rem 1.6rem;
  display: grid; grid-template-columns: 270px minmax(0, 1.4fr) minmax(320px, 1fr);
  gap: 1rem; align-items: start;
}
.et-panel {
  background: var(--bg-elevated); border: 1px solid var(--border);
  border-radius: 12px; overflow: hidden;
}
.et-panel-hd {
  padding: 0.65rem 0.9rem; border-bottom: 1px solid var(--border);
  font-family: var(--font-mono); font-size: 0.72rem; text-transform: uppercase;
  letter-spacing: 0.06em; color: var(--ink-faint);
  display: flex; justify-content: space-between; align-items: center;
}
.et-step-list {
  list-style: none; margin: 0; padding: 0.5rem; display: flex; flex-direction: column;
  gap: 0.4rem; max-height: 74vh; overflow-y: auto;
}
.et-step-item {
  width: 100%; text-align: left; border: 1px solid var(--border);
  background: var(--bg); color: var(--ink); border-radius: 8px;
  padding: 0.5rem 0.65rem; cursor: pointer; font-family: var(--font-sans);
}
.et-step-item:hover { border-color: var(--border-strong); }
.et-step-item[aria-current="step"] {
  border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent);
  background: var(--accent-soft);
}
.et-step-item.dimmed { opacity: 0.35; }
.et-step-top {
  display: flex; justify-content: space-between; font-family: var(--font-mono);
  font-size: 0.69rem; color: var(--ink-muted);
}
.et-step-name { font-weight: 600; font-size: 0.85rem; margin-top: 0.15rem; }
.et-step-view { font-family: var(--font-mono); font-size: 0.7rem; color: var(--ink-faint); }
.et-canvas { padding: 0.75rem; overflow: auto; max-height: 76vh; background: var(--bg); }
.et-canvas svg { display: block; max-width: 100%; height: auto; }
.et-inspector {
  padding: 0.85rem 1rem; display: flex; flex-direction: column;
  gap: 0.9rem; max-height: 76vh; overflow-y: auto;
}
.et-sec-h {
  font-family: var(--font-mono); font-size: 0.7rem; text-transform: uppercase;
  letter-spacing: 0.07em; color: var(--ink-faint); margin: 0 0 0.35rem;
}
.et-code {
  margin: 0; background: var(--bg-code); color: var(--fg-code); border-radius: 8px;
  padding: 0.65rem 0.75rem; font-family: var(--font-mono); font-size: 0.73rem;
  overflow-x: auto; white-space: pre-wrap; word-break: break-word;
}
.et-diff-add { color: #34d399; } .et-diff-del { color: #f87171; }
.et-dep-card {
  border: 1px solid var(--border); border-left: 3px solid var(--amber);
  border-radius: 8px; padding: 0.55rem 0.7rem; background: var(--bg-subtle);
  font-size: 0.82rem; margin-bottom: 0.45rem;
}
.et-diag-card {
  border: 1px solid var(--border); border-left: 3px solid var(--crimson);
  border-radius: 8px; padding: 0.55rem 0.7rem; background: var(--crimson-soft);
  font-size: 0.8rem; margin-bottom: 0.45rem;
}
.et-chips { display: flex; flex-wrap: wrap; gap: 0.35rem; }
.et-gate-row { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 0.3rem; }
.et-gate-chip {
  text-align: center; padding: 0.25rem 0.2rem; border-radius: 6px;
  font-family: var(--font-mono); font-size: 0.68rem; border: 1px solid var(--border);
}
.et-gate-passed {
  background: var(--emerald-soft); color: var(--emerald); border-color: transparent;
}
.et-gate-failed {
  background: var(--crimson-soft); color: var(--crimson);
  border-color: transparent; font-weight: 600;
}
.et-gate-warned { background: var(--amber-soft); color: var(--amber); border-color: transparent; }
.et-gate-skipped { opacity: 0.55; }
.et-group-box { fill: var(--bg-elevated); stroke: var(--border-strong); stroke-width: 1.4; }
.et-group-parallel > .et-group-box {
  stroke: var(--emerald); stroke-dasharray: 6 4;
  fill: var(--emerald-soft); fill-opacity: 0.22;
}
.et-group-series > .et-group-box {
  stroke: var(--amber); fill: var(--amber-soft); fill-opacity: 0.16;
}
.et-group-prime > .et-group-box {
  stroke: var(--violet); fill: var(--violet-soft); fill-opacity: 0.16;
}
.et-group-hdr { fill: var(--bg-subtle); opacity: 0.9; cursor: pointer; }
.et-group-title {
  font-family: var(--font-mono); font-size: 11px; font-weight: 700;
  fill: var(--ink); pointer-events: none;
}
.et-group-sub {
  font-family: var(--font-mono); font-size: 10px; fill: var(--ink-muted);
  text-anchor: end; pointer-events: none;
}
.et-leaf { cursor: pointer; transition: opacity 0.15s ease; }
.et-leaf.dimmed { opacity: 0.24; }
.et-leaf-box { fill: var(--bg-elevated); stroke: var(--border-strong); stroke-width: 1.5; }
.et-leaf-pass .et-leaf-box { stroke: var(--emerald); }
.et-leaf-fail .et-leaf-box { stroke: var(--crimson); fill: var(--crimson-soft); }
.et-leaf.active .et-leaf-box { stroke: var(--accent); stroke-width: 2.8; }
.et-group-selected > .et-group-box { stroke-width: 2.6; stroke: var(--accent); }
.et-leaf-meta { font-family: var(--font-mono); font-size: 10px; fill: var(--ink-muted); }
.et-leaf-op {
  font-family: var(--font-mono); font-size: 11.5px; font-weight: 600; fill: var(--ink);
}
.et-leaf-foot { font-family: var(--font-mono); font-size: 9.5px; fill: var(--ink-faint); }
.et-leaf-badge {
  font-family: var(--font-mono); font-size: 9.5px; font-weight: 700; text-anchor: end;
}
.et-leaf-badge.et-leaf-pass { fill: var(--emerald); }
.et-leaf-badge.et-leaf-fail { fill: var(--crimson); }
.et-dot-passed { fill: var(--emerald); } .et-dot-failed { fill: var(--crimson); }
.et-dot-warned { fill: var(--amber); } .et-dot-skipped { fill: var(--ink-faint); }
.et-dep-edge { fill: none; stroke: var(--amber); stroke-width: 1.8; }
.et-arrowhead { fill: var(--amber); }
.et-dep-pill-bg { fill: var(--bg-elevated); stroke: var(--amber); stroke-width: 1; }
.et-dep-pill-text {
  font-family: var(--font-mono); font-size: 9px; font-weight: 600;
  fill: var(--amber); text-anchor: middle;
}
@media (max-width: 1100px) {
  .et-layout { grid-template-columns: 1fr; }
  .et-canvas, .et-step-list, .et-inspector { max-height: none; }
}
"""

_VIEWER_JS = """
(function () {
  const dataEl = document.getElementById("edit-trace-data");
  if (!dataEl) return;
  const trace = JSON.parse(dataEl.textContent);
  const steps = trace.steps || [];
  const deps = trace.dependencies || [];
  const stepById = Object.fromEntries(steps.map((s) => [s.step_id, s]));
  const groupById = {};
  const parallelPeers = Object.fromEntries(steps.map((s) => [s.step_id, new Set()]));
  const hasSeqParent = new Set();

  function walkGroup(g) {
    if (!g) return;
    groupById[g.group_id] = g;
    if (g.kind === "parallel") {
      for (let i = 0; i < g.children.length; i++) {
        for (let j = i + 1; j < g.children.length; j++) {
          for (const a of g.children[i].step_ids) {
            for (const b of g.children[j].step_ids) {
              parallelPeers[a].add(b);
              parallelPeers[b].add(a);
            }
          }
        }
      }
    }
    if (g.kind === "series" || g.kind === "prime") {
      for (const sid of g.step_ids) hasSeqParent.add(sid);
    }
    for (const c of g.children || []) walkGroup(c);
  }
  walkGroup(trace.root_group);

  const incoming = Object.fromEntries(steps.map((s) => [s.step_id, []]));
  const outgoing = Object.fromEntries(steps.map((s) => [s.step_id, []]));
  for (const d of deps) {
    if (incoming[d.dst_step_id]) incoming[d.dst_step_id].push(d);
    if (outgoing[d.src_step_id]) outgoing[d.src_step_id].push(d);
  }

  let activeFilter = "all";
  let searchQuery = "";
  let selectedStepId = steps.length ? steps[0].step_id : null;
  let selectedGroupId = null;

  const listEl = document.getElementById("et-step-list");
  const inspEl = document.getElementById("et-inspector");
  const counterEl = document.getElementById("et-counter");
  const prevBtn = document.getElementById("et-prev");
  const nextBtn = document.getElementById("et-next");
  const searchEl = document.getElementById("et-search");
  const filterBtns = [...document.querySelectorAll("[data-et-filter]")];
  const themeBtns = [...document.querySelectorAll("[data-et-theme]")];

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function stepMatches(s) {
    const accepted = !s.gate_report || s.gate_report.accepted !== false;
    const fp = s.footprint || {};
    if (activeFilter === "parallel" && parallelPeers[s.step_id].size === 0) return false;
    if (activeFilter === "sequential" && !hasSeqParent.has(s.step_id)) return false;
    if (activeFilter === "refused" && accepted) return false;
    if (!searchQuery) return true;
    const hay = [
      s.step_id, s.view_id, s.operation, s.rule_id || "", s.summary || "",
      fp.target_node_id || "",
      ...(fp.read_patterns || []),
      ...(fp.write_patterns || []),
    ].join(" ").toLowerCase();
    return hay.includes(searchQuery.toLowerCase());
  }

  function filteredIds() {
    return steps.filter(stepMatches).map((s) => s.step_id);
  }

  function renderRuleDelta(step) {
    const pre = el("pre", "et-code");
    const b = step.rule_before;
    const a = step.rule_after;
    if (!b && !a) {
      pre.textContent = "(no rule_before / rule_after diff recorded)";
      return pre;
    }
    const keys = [...new Set([
      ...(b ? Object.keys(b) : []),
      ...(a ? Object.keys(a) : []),
    ])].sort();
    keys.forEach((k) => {
      const hasB = b && Object.prototype.hasOwnProperty.call(b, k);
      const hasA = a && Object.prototype.hasOwnProperty.call(a, k);
      const vb = hasB ? JSON.stringify(b[k]) : "";
      const va = hasA ? JSON.stringify(a[k]) : "";
      if (hasB && hasA && vb === va) {
        pre.appendChild(el("div", "", `  ${k}: ${va}`));
      } else {
        if (hasB) pre.appendChild(el("div", "et-diff-del", `- ${k}: ${vb}`));
        if (hasA) pre.appendChild(el("div", "et-diff-add", `+ ${k}: ${va}`));
      }
    });
    return pre;
  }

  function renderDepsSection(title, depList, dirLabel) {
    const box = el("div");
    box.appendChild(el("h4", "et-sec-h", title));
    if (!depList.length) {
      box.appendChild(el("div", "et-pill par", "No blocking dependencies — safe to parallelize"));
      return box;
    }
    depList.forEach((d) => {
      const card = el("div", "et-dep-card");
      const hdr = `${dirLabel} ${d.src_step_id} -> ${d.dst_step_id} [${d.conflict_kind}]`;
      card.appendChild(el("div", "", hdr));
      card.appendChild(el("div", "", d.reason));
      if ((d.shared_symbols || []).length) {
        const chips = el("div", "et-chips");
        d.shared_symbols.forEach((sym) => chips.appendChild(el("span", "et-pill", sym)));
        card.appendChild(chips);
      }
      box.appendChild(card);
    });
    return box;
  }

  function renderInspector() {
    if (selectedGroupId && groupById[selectedGroupId]) {
      const g = groupById[selectedGroupId];
      const nodes = [
        el("h4", "et-sec-h", `SP-Poset Group · ${g.kind.toUpperCase()}`),
        el("div", "", g.label),
      ];
      const chips = el("div", "et-chips");
      const modeCls = g.kind === "parallel" ? "et-pill par" : "et-pill seq";
      chips.appendChild(el("span", modeCls, g.concurrency_mode));
      g.step_ids.forEach((sid) => chips.appendChild(el("span", "et-pill", sid)));
      nodes.push(chips);
      if (g.kind === "parallel") {
        nodes.push(el(
          "div",
          "et-dep-card",
          "Independent lanes: zero pairwise symbol, rule, or diagnostic conflicts. "
          + "All child branches commute and can apply concurrently."
        ));
      } else {
        const edgeDeps = g.dependency_edges || [];
        nodes.push(renderDepsSection("Why sequential / coupled", edgeDeps, "Edge:"));
      }
      inspEl.replaceChildren(...nodes);
      return;
    }

    const step = selectedStepId ? stepById[selectedStepId] : null;
    if (!step) {
      inspEl.replaceChildren(el("p", "", "Select a step or SP-Poset group to inspect."));
      return;
    }

    const gr = step.gate_report || {};
    const accepted = gr.accepted !== false;
    const head = el("div");
    const stepHdr = `Step ${step.step_id} · Turn ${step.turn} · ${step.view_id}`;
    head.appendChild(el("h4", "et-sec-h", stepHdr));
    const headChips = el("div", "et-chips");
    const accCls = accepted ? "et-pill par" : "et-pill bad";
    headChips.appendChild(el("span", accCls, accepted ? "ACCEPTED" : "REFUSED"));
    headChips.appendChild(el("span", "et-pill", step.operation));
    if (step.rule_id) headChips.appendChild(el("span", "et-pill", `rule:${step.rule_id}`));
    if (step.triggered_by_step_id) {
      headChips.appendChild(el("span", "et-pill seq", `repairs:${step.triggered_by_step_id}`));
    }
    head.appendChild(headChips);
    if (step.summary) head.appendChild(el("p", "", step.summary));

    const deltaBox = el("div");
    deltaBox.appendChild(el("h4", "et-sec-h", "Rule Delta (rule_before -> rule_after)"));
    deltaBox.appendChild(renderRuleDelta(step));

    const fpBox = el("div");
    fpBox.appendChild(el("h4", "et-sec-h", "Footprint & Affected Symbols"));
    const fpChips = el("div", "et-chips");
    const fp = step.footprint || {};
    if (fp.target_node_id) {
      fpChips.appendChild(el("span", "et-pill", `target:${fp.target_node_id}`));
    }
    (fp.read_patterns || []).forEach((p) => {
      fpChips.appendChild(el("span", "et-pill", `read:${p}`));
    });
    (fp.write_patterns || []).forEach((p) => {
      fpChips.appendChild(el("span", "et-pill", `write:${p}`));
    });
    (fp.invariants_touched || []).forEach((inv) => {
      fpChips.appendChild(el("span", "et-pill seq", `inv:${inv}`));
    });
    if (!fpChips.childNodes.length) {
      fpChips.appendChild(el("span", "et-pill", "no symbol patterns"));
    }
    fpBox.appendChild(fpChips);

    const gatesBox = el("div");
    gatesBox.appendChild(el("h4", "et-sec-h", "Gate 1-5 Receipts"));
    const gateRow = el("div", "et-gate-row");
    const gateNames = [
      ["gate_1_grounding", "G1 Ground"],
      ["gate_2_boundary_leaf", "G2 Bound"],
      ["gate_3_topology_poset", "G3 Topo"],
      ["gate_4_budget", "G4 Budget"],
      ["gate_5_syntax", "G5 Syntax"],
    ];
    gateNames.forEach(([key, label]) => {
      const st = (gr.gate_statuses || {})[key] || "passed";
      gateRow.appendChild(el("div", `et-gate-chip et-gate-${st}`, `${label}: ${st}`));
    });
    gatesBox.appendChild(gateRow);
    const diags = (gr.lint_report && gr.lint_report.diagnostics) || [];
    diags.forEach((d) => {
      const card = el("div", "et-diag-card");
      card.appendChild(el("div", "", `[${d.gate}] ${d.code}: ${d.message}`));
      if ((d.offending_symbols || []).length) {
        card.appendChild(el("div", "", `Symbols: ${d.offending_symbols.join(", ")}`));
      }
      if ((d.witness_path || []).length) {
        card.appendChild(el("div", "", `Witness: ${d.witness_path.join(" -> ")}`));
      }
      if (d.repair_hint) card.appendChild(el("div", "", `Hint: ${d.repair_hint}`));
      gatesBox.appendChild(card);
    });

    const peers = [...parallelPeers[step.step_id]];
    const peerBox = el("div");
    peerBox.appendChild(el("h4", "et-sec-h", `Parallel Peers (${peers.length})`));
    const peerChips = el("div", "et-chips");
    if (peers.length) {
      peers.slice(0, 12).forEach((pid) => {
        peerChips.appendChild(el("span", "et-pill par", `|| ${pid}`));
      });
    } else {
      peerChips.appendChild(el("span", "et-pill", "None (fully ordered in trace)"));
    }
    peerBox.appendChild(peerChips);

    const allDeps = [...incoming[step.step_id], ...outgoing[step.step_id]];
    inspEl.replaceChildren(
      head,
      deltaBox,
      fpBox,
      gatesBox,
      renderDepsSection(`Why Sequential / Dependencies (${allDeps.length})`, allDeps, "Dep:"),
      peerBox
    );
  }

  function renderStepList() {
    const visibleSet = new Set(filteredIds());
    const items = steps.map((s, idx) => {
      const btn = el("button", "et-step-item");
      btn.type = "button";
      if (!visibleSet.has(s.step_id)) btn.classList.add("dimmed");
      if (s.step_id === selectedStepId && !selectedGroupId) {
        btn.setAttribute("aria-current", "step");
      }
      const top = el("div", "et-step-top");
      top.appendChild(el("span", "", `#${idx + 1} · T${s.turn}`));
      const accepted = !s.gate_report || s.gate_report.accepted !== false;
      const badgeCls = accepted ? "" : "et-diff-del";
      top.appendChild(el("span", badgeCls, accepted ? "PASS" : "REFUSED"));
      btn.appendChild(top);
      const nameTxt = `${s.operation}${s.rule_id ? " (" + s.rule_id + ")" : ""}`;
      btn.appendChild(el("div", "et-step-name", nameTxt));
      btn.appendChild(el("div", "et-step-view", `${s.view_id} · ${s.step_id}`));
      btn.addEventListener("click", () => selectStep(s.step_id));
      return btn;
    });
    listEl.replaceChildren(...items);
  }

  function syncSvgAndChrome() {
    const visible = filteredIds();
    const visibleSet = new Set(visible);
    document.querySelectorAll("#poset-svg .et-leaf").forEach((g) => {
      const sid = g.getAttribute("data-step-id");
      g.classList.toggle("dimmed", !visibleSet.has(sid));
      g.classList.toggle("active", !selectedGroupId && sid === selectedStepId);
    });
    document.querySelectorAll("#poset-svg .et-group").forEach((g) => {
      g.classList.toggle("et-group-selected", g.getAttribute("data-group-id") === selectedGroupId);
    });
    const idx = visible.indexOf(selectedStepId);
    counterEl.textContent = visible.length
      ? `${idx >= 0 ? idx + 1 : 0} / ${visible.length}`
      : "0 / 0";
    prevBtn.disabled = visible.length === 0 || idx <= 0;
    nextBtn.disabled = visible.length === 0 || idx >= visible.length - 1;
    renderStepList();
    renderInspector();
  }

  function selectStep(sid) {
    selectedStepId = sid;
    selectedGroupId = null;
    syncSvgAndChrome();
    const esc = window.CSS && CSS.escape ? CSS.escape(sid) : sid.replace(/"/g, '\\"');
    const svgLeaf = document.querySelector(`#poset-svg .et-leaf[data-step-id="${esc}"]`);
    if (svgLeaf && svgLeaf.scrollIntoView) {
      svgLeaf.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  function selectGroup(gid) {
    selectedGroupId = gid;
    syncSvgAndChrome();
  }

  function stepDelta(delta) {
    const visible = filteredIds();
    if (!visible.length) return;
    const idx = visible.indexOf(selectedStepId);
    const nextIdx = idx === -1 ? 0 : Math.max(0, Math.min(visible.length - 1, idx + delta));
    selectStep(visible[nextIdx]);
  }

  document.querySelectorAll("#poset-svg .et-leaf").forEach((g) => {
    const pick = (e) => { e.stopPropagation(); selectStep(g.getAttribute("data-step-id")); };
    g.addEventListener("click", pick);
    g.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(e); }
    });
  });
  document.querySelectorAll("#poset-svg [data-select-group]").forEach((g) => {
    const pick = (e) => { e.stopPropagation(); selectGroup(g.getAttribute("data-select-group")); };
    g.addEventListener("click", pick);
    g.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(e); }
    });
  });

  prevBtn.addEventListener("click", () => stepDelta(-1));
  nextBtn.addEventListener("click", () => stepDelta(1));
  searchEl.addEventListener("input", () => {
    searchQuery = searchEl.value.trim();
    const visible = filteredIds();
    if (visible.length && !visible.includes(selectedStepId)) selectedStepId = visible[0];
    syncSvgAndChrome();
  });
  filterBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      activeFilter = btn.getAttribute("data-et-filter");
      filterBtns.forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
      const visible = filteredIds();
      if (visible.length && !visible.includes(selectedStepId)) selectedStepId = visible[0];
      syncSvgAndChrome();
    });
  });

  function applyTheme(choice) {
    if (choice === "auto") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", choice);
    themeBtns.forEach((b) => {
      b.setAttribute("aria-pressed", String(b.getAttribute("data-et-theme") === choice));
    });
  }
  themeBtns.forEach((btn) => {
    btn.addEventListener("click", () => applyTheme(btn.getAttribute("data-et-theme")));
  });

  window.addEventListener("keydown", (e) => {
    if (e.target === searchEl) {
      if (e.key === "Escape") {
        searchEl.value = "";
        searchQuery = "";
        searchEl.blur();
        syncSvgAndChrome();
      }
      return;
    }
    if (e.key === "/") { e.preventDefault(); searchEl.focus(); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); stepDelta(-1); }
    else if (e.key === "ArrowRight") { e.preventDefault(); stepDelta(1); }
  });

  syncSvgAndChrome();
})();
"""


def _build_viewer_payload(trace: AgentEditTraceIR) -> dict[str, object]:
    payload = trace.model_dump(mode="json", exclude_defaults=True)
    payload["sp_summary"] = (
        format_edit_group_summary(trace.root_group) if trace.root_group is not None else "empty"
    )
    return payload


def render_edit_trace_html(trace: AgentEditTraceIR, *, title: str | None = None) -> str:
    """Render a deterministic, self-contained offline HTML+SVG viewer for an AgentEditTraceIR."""
    resolved_title = (
        title if title is not None and title.strip() else f"Edit Trace · {trace.trace_id}"
    )
    title_esc = _escape_html(resolved_title)
    trace_id_esc = _escape_html(trace.trace_id)
    spec_esc = _escape_html(trace.spec_id or "unspecified")
    sp_summary = (
        format_edit_group_summary(trace.root_group) if trace.root_group is not None else "(empty)"
    )
    sp_esc = _escape_html(sp_summary)
    svg_markup = _render_trace_svg(trace)
    json_payload = _safe_json_for_script(_build_viewer_payload(trace))

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"  <title>{title_esc}</title>\n"
        f"  <style>{_VIEWER_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '  <header class="et-header">\n'
        '    <div class="et-header-top">\n'
        '      <div class="et-title-block">\n'
        f"        <h1>{title_esc}</h1>\n"
        '        <div class="et-meta-row">\n'
        f'          <span class="et-pill">trace: {trace_id_esc}</span>\n'
        f'          <span class="et-pill">spec: {spec_esc}</span>\n'
        f'          <span class="et-pill">{len(trace.steps)} steps · '
        f"{trace.total_turns} turns</span>\n"
        f'          <span class="et-pill par">|| {trace.parallel_group_count} '
        "parallel groups</span>\n"
        f'          <span class="et-pill seq">* {trace.sequential_group_count} '
        "sequential groups</span>\n"
        f'          <span class="et-pill bad">{trace.rejected_step_count} refused</span>\n'
        "        </div>\n"
        "      </div>\n"
        '      <div class="et-btn-row" role="group" aria-label="Theme toggle">\n'
        '        <button class="et-btn" type="button" data-et-theme="auto" '
        'aria-pressed="true">Auto</button>\n'
        '        <button class="et-btn" type="button" data-et-theme="light" '
        'aria-pressed="false">Light</button>\n'
        '        <button class="et-btn" type="button" data-et-theme="dark" '
        'aria-pressed="false">Dark</button>\n'
        "      </div>\n"
        "    </div>\n"
        '    <div class="et-controls">\n'
        '      <div class="et-btn-row" role="group" aria-label="Step filter">\n'
        '        <button class="et-btn" type="button" data-et-filter="all" '
        'aria-pressed="true">All</button>\n'
        '        <button class="et-btn" type="button" data-et-filter="parallel" '
        'aria-pressed="false">Parallel (||)</button>\n'
        '        <button class="et-btn" type="button" data-et-filter="sequential" '
        'aria-pressed="false">Sequential (*)</button>\n'
        '        <button class="et-btn" type="button" data-et-filter="refused" '
        'aria-pressed="false">Refused</button>\n'
        '        <input id="et-search" class="et-search" type="search" '
        'placeholder="Search symbol, view, rule (/)" aria-label="Search steps" />\n'
        "      </div>\n"
        '      <div class="et-btn-row" role="group" aria-label="Step navigation">\n'
        '        <button id="et-prev" class="et-btn" type="button">← Prev</button>\n'
        '        <span id="et-counter" class="et-pill">0 / 0</span>\n'
        '        <button id="et-next" class="et-btn" type="button">Next →</button>\n'
        "      </div>\n"
        "    </div>\n"
        f'    <div class="et-formula" title="SP-Poset Cotree Formula">'
        f"SP-Poset: {sp_esc}</div>\n"
        "  </header>\n"
        '  <main class="et-layout">\n'
        '    <section class="et-panel">\n'
        '      <div class="et-panel-hd"><span>Timeline</span>'
        "<span>Keys: ← / → / /</span></div>\n"
        '      <ol id="et-step-list" class="et-step-list"></ol>\n'
        "    </section>\n"
        '    <section class="et-panel">\n'
        '      <div class="et-panel-hd">'
        "<span>SP-Poset Timeline (|| Parallel vs. * Sequential)</span>"
        "<span>Click step or group</span></div>\n"
        f'      <div class="et-canvas">{svg_markup}</div>\n'
        "    </section>\n"
        '    <section class="et-panel">\n'
        '      <div class="et-panel-hd"><span>Step &amp; Conflict Inspector</span></div>\n'
        '      <div id="et-inspector" class="et-inspector"></div>\n'
        "    </section>\n"
        "  </main>\n"
        f'  <script type="application/json" id="edit-trace-data">{json_payload}</script>\n'
        f"  <script>{_VIEWER_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )


def write_edit_trace_html(
    trace: AgentEditTraceIR,
    out_path: Path,
    *,
    title: str | None = None,
) -> Path:
    """Write a standalone offline HTML+SVG viewer for `trace` to `out_path`."""
    html_text = render_edit_trace_html(trace, title=title)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_text, encoding="utf-8")
    return out_path


@viewer_app.command("render")
def render_edit_trace_cmd(
    trace_path: Annotated[
        Path,
        typer.Argument(help="Path to an AgentEditTraceIR JSON file."),
    ],
    out: Annotated[
        Path,
        typer.Option("--out", "-o", help="Destination HTML file path."),
    ],
    title: Annotated[
        str | None,
        typer.Option("--title", "-t", help="Optional custom HTML page title."),
    ] = None,
) -> None:
    """Render a standalone offline HTML+SVG SP-Poset edit-trace viewer."""
    try:
        raw_json = trace_path.read_text(encoding="utf-8")
        trace = parse_edit_trace_json(raw_json)
        written = write_edit_trace_html(trace, out, title=title)
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc
    typer.echo(f"Wrote offline edit-trace viewer: {written} ({written.stat().st_size} bytes)")


def main() -> None:
    """Standalone CLI entrypoint for rendering AgentEditTraceIR HTML viewers."""
    viewer_app()


if __name__ == "__main__":
    main()
