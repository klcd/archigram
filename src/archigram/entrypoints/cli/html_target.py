"""CLI adapter for the standalone offline interactive HTML+SVG compiler target."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from archigram.domain.drift import DriftAuditReport
from archigram.features.emit_html import (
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

EXIT_USAGE_ERROR = 2
_TYPER_RUNTIME_TYPES = (Path,)

html_app = typer.Typer(
    name="html-target",
    help="Render a standalone offline interactive HTML+SVG viewer (<300 KB) from Canonical IR.",
    add_completion=False,
    no_args_is_help=True,
)


@html_app.command("render")
def render_html_cmd(
    ir_path: Annotated[
        Path,
        typer.Argument(
            help="Path to a Canonical IR JSON file (structural_graph or interaction_trace)."
        ),
    ],
    out: Annotated[
        Path,
        typer.Option("--out", "-o", help="Destination standalone HTML file path."),
    ],
    anchors: Annotated[
        Path | None,
        typer.Option(
            "--anchors", "-a", help="Optional JSON sidecar path for pinned layout anchors."
        ),
    ] = None,
    theme: Annotated[
        ThemeMode,
        typer.Option("--theme", help="Initial color theme: dark, light, or auto."),
    ] = ThemeMode.AUTO,
    title: Annotated[
        str | None,
        typer.Option("--title", "-t", help="Optional custom HTML page title."),
    ] = None,
    audit_json: Annotated[
        Path | None,
        typer.Option(
            "--audit-json",
            help="Optional DriftAuditReport JSON path to render the self-hiding Audit Overlay.",
        ),
    ] = None,
) -> None:
    """Compile a Canonical IR JSON file into a standalone offline interactive HTML+SVG viewer."""
    try:
        ir = parse_canonical_ir_json(ir_path.read_text(encoding="utf-8"))
        drift_audit = (
            DriftAuditReport.model_validate_json(audit_json.read_text(encoding="utf-8"))
            if audit_json is not None
            else None
        )
        written = write_interactive_html(
            ir,
            out,
            title=title,
            anchors_path=anchors,
            theme=theme,
            drift_audit=drift_audit,
        )
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc
    typer.echo(f"Wrote offline interactive HTML: {written} ({written.stat().st_size} bytes)")


def main() -> None:
    """Standalone CLI entrypoint for rendering offline interactive HTML+SVG targets."""
    html_app()


__all__ = [
    "HTML_BYTE_BUDGET",
    "HtmlAnchorManifest",
    "HtmlCompileResult",
    "HtmlInteractiveEmitter",
    "PinnedNodeAnchor",
    "ThemeMode",
    "compile_interactive_html",
    "html_app",
    "load_anchor_manifest",
    "main",
    "parse_canonical_ir_json",
    "pinned_dom_id",
    "render_html_cmd",
    "render_interactive_html",
    "save_anchor_manifest",
    "write_interactive_html",
]
