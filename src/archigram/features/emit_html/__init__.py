"""Offline interactive HTML+SVG emitter (<300 KB, pinned IDs, foldable SP-Posets)."""

from __future__ import annotations

from archigram.features.emit_html.emitter import (
    HTML_BYTE_BUDGET,
    HtmlAnchorManifest,
    HtmlCompileResult,
    HtmlInteractiveEmitter,
    PinnedNodeAnchor,
    ThemeMode,
    compile_interactive_html,
    load_anchor_manifest,
    parse_canonical_ir_json,
    pinned_dom_id,
    render_interactive_html,
    save_anchor_manifest,
    write_interactive_html,
)

__all__ = [
    "HTML_BYTE_BUDGET",
    "HtmlAnchorManifest",
    "HtmlCompileResult",
    "HtmlInteractiveEmitter",
    "PinnedNodeAnchor",
    "ThemeMode",
    "compile_interactive_html",
    "load_anchor_manifest",
    "parse_canonical_ir_json",
    "pinned_dom_id",
    "render_interactive_html",
    "save_anchor_manifest",
    "write_interactive_html",
]
