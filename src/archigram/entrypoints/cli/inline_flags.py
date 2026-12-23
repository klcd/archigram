"""Thin CLI glue for corpus-scope `--exclude` and inline `--prune/--bypass/--group` flags.

The pure flag -> CurationSpecV1 compiler lives in `archigram.domain.inline_curation`; this module
only declares reusable Typer option types, merges compiled rules into a loaded spec, optionally
persists the effective spec (`--emit-spec`), and registers `archigram curate inline`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from archigram.domain.inline_curation import (
    InlineCurationFlags,
    compile_inline_rules,
    merge_inline_rules,
)
from archigram.domain.spec import (
    CurationSpecV1,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.curate_cli import curate_app
from archigram.entrypoints.cli.pipeline import (
    InputFormat,
    compile_and_lint_pipeline,
    format_lint_report_text,
    load_canonical_ir,
    load_curation_spec,
)

if TYPE_CHECKING:
    from archigram.domain.ir import CanonicalIR

__all__ = [
    "BypassOpt",
    "EmitSpecOpt",
    "ExcludeOpt",
    "GroupOpt",
    "InlineCurationOptions",
    "PruneOpt",
    "finalize_proposed_spec",
    "resolve_inline_spec",
]

_EXIT_LINT = 1
_EXIT_USAGE = 2

ExcludeOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--exclude",
        help="Corpus-scope path glob to skip before IR construction (repeatable), "
        "e.g. 'tests/**', 'node_modules', '*_pb2.py'.",
    ),
]
PruneOpt = Annotated[
    list[str] | None,
    typer.Option("--prune", help="Inline prune_leaves node-ID glob (repeatable)."),
]
BypassOpt = Annotated[
    list[str] | None,
    typer.Option("--bypass", help="Inline bypass_vertices node-ID glob (repeatable)."),
]
GroupOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--group",
        help="Inline collapse_partition 'name=glob' (repeatable; 'name=!id' excludes an ID).",
    ),
]
EmitSpecOpt = Annotated[
    Path | None,
    typer.Option("--emit-spec", help="Write the effective compiled CurationSpecV1 YAML here."),
]


@dataclass(frozen=True, slots=True)
class InlineCurationOptions:
    """Corpus-scope excludes plus inline curation flags shared by apply/lint/propose."""

    exclude: tuple[str, ...] = ()
    prune: tuple[str, ...] = ()
    bypass: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    emit_spec: Path | None = None

    @classmethod
    def from_cli(
        cls,
        *,
        exclude: list[str] | None = None,
        prune: list[str] | None = None,
        bypass: list[str] | None = None,
        groups: list[str] | None = None,
        emit_spec: Path | None = None,
    ) -> InlineCurationOptions:
        """Build options from optional repeatable Typer list values."""
        return cls(
            exclude=tuple(exclude or ()),
            prune=tuple(prune or ()),
            bypass=tuple(bypass or ()),
            groups=tuple(groups or ()),
            emit_spec=emit_spec,
        )

    @property
    def flags(self) -> InlineCurationFlags:
        """Return the pure domain flag bundle."""
        return InlineCurationFlags(prune=self.prune, bypass=self.bypass, groups=self.groups)


def _write_spec(path: Path, spec: CurationSpecV1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_curation_spec_yaml(spec), encoding="utf-8")


def resolve_inline_spec(spec: CurationSpecV1, options: InlineCurationOptions) -> CurationSpecV1:
    """Merge compiled inline rules into `spec` and persist it when `--emit-spec` is given."""
    effective = merge_inline_rules(spec, compile_inline_rules(options.flags))
    if options.emit_spec is not None:
        _write_spec(options.emit_spec, effective)
    return effective


def finalize_proposed_spec(
    spec_path: Path,
    input_path: Path,
    input_format: InputFormat,
    options: InlineCurationOptions,
) -> int:
    """Merge inline flags into a proposed spec and re-run all 5 Gates before keeping it."""
    if options.flags.is_empty:
        return 0
    try:
        observed = load_canonical_ir(input_path, input_format, exclude_globs=options.exclude)
        proposed = parse_curation_spec_yaml(spec_path.read_text(encoding="utf-8"))
        effective = resolve_inline_spec(proposed, options)
    except (OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        return _EXIT_USAGE
    return _lint_then_write(observed, effective, spec_path)


def _lint_then_write(observed: CanonicalIR, spec: CurationSpecV1, spec_path: Path) -> int:
    report = compile_and_lint_pipeline(observed, spec).lint_report
    if not report.passed:
        typer.echo(format_lint_report_text(report), err=True)
        return _EXIT_LINT
    _write_spec(spec_path, spec)
    return 0


@curate_app.command("inline")
def curate_inline_cmd(  # noqa: PLR0913, PLR0917
    spec_path: Annotated[Path, typer.Argument(help="Path to diagram-views.yaml to update.")],
    input_path: Annotated[
        Path | None,
        typer.Option("--input", "-i", help="Optional input to run all 5 Gates before saving."),
    ] = None,
    input_format: Annotated[
        InputFormat, typer.Option("--format", "-f", help="Input format for --input.")
    ] = InputFormat.AUTO,
    exclude: ExcludeOpt = None,
    prune: PruneOpt = None,
    bypass: BypassOpt = None,
    group: GroupOpt = None,
) -> None:
    """Compile inline --prune/--bypass/--group flags into global_abstractions of a spec."""
    options = InlineCurationOptions.from_cli(
        exclude=exclude, prune=prune, bypass=bypass, groups=group
    )
    try:
        base = load_curation_spec(spec_path) if spec_path.is_file() else CurationSpecV1()
        effective = resolve_inline_spec(base, options)
        observed = (
            load_canonical_ir(input_path, input_format, exclude_globs=options.exclude)
            if input_path is not None
            else None
        )
    except (OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Curate Error: {exc}", err=True)
        raise typer.Exit(code=_EXIT_USAGE) from exc
    if observed is None:
        _write_spec(spec_path, effective)
        exit_code = 0
    else:
        exit_code = _lint_then_write(observed, effective, spec_path)
    if exit_code != 0:
        raise typer.Exit(code=exit_code)
    typer.echo(f"[CURATE] Compiled inline flags into '{spec_path}'")
