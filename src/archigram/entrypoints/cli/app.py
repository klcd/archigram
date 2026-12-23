"""CLI Driving Adapter (`apply`, `lint`, `diff`, `propose`, `mcp`, `invariants`, `guardrails`)."""

from __future__ import annotations

import functools
import importlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from archigram.domain.diagnostics import QualityProfile, resolve_quality_profile
from archigram.domain.diff_wedge import DiffGovernanceMode
from archigram.domain.ir import InteractionTraceIR, StructuralGraphIR
from archigram.entrypoints.cli.adapters import FromOpt, adapters_cmd, select_input_or_exit
from archigram.entrypoints.cli.curate_cli import curate_app
from archigram.entrypoints.cli.diff_report import PrDiffSummary, compute_pr_regression_diff
from archigram.entrypoints.cli.diff_wedge import (
    compute_trace_regression_delta,
    is_git_ref,
    load_trace_ir,
    resolve_git_merge_base_snapshots,
)
from archigram.entrypoints.cli.edit_trace_viewer import viewer_app
from archigram.entrypoints.cli.guardrails import guardrails_app
from archigram.entrypoints.cli.html_target import html_app
from archigram.entrypoints.cli.inline_flags import (
    BypassOpt,
    EmitSpecOpt,
    ExcludeOpt,
    GroupOpt,
    InlineCurationOptions,
    PruneOpt,
    finalize_proposed_spec,
    resolve_inline_spec,
)
from archigram.entrypoints.cli.invariant_lock import invariants_app
from archigram.entrypoints.cli.markdown_sync import sync_markdown_views
from archigram.entrypoints.cli.pipeline import (
    ApplyCheckReport,
    ApplySyncOutcome,
    InputFormat,
    PipelineCompilationResult,
    build_apply_report,
    compile_and_lint_pipeline,
    format_lint_report_text,
    format_regeneration_command,
    load_canonical_ir,
    load_curation_spec,
    load_mermaid_theme,
    sync_compiled_artifacts,
)
from archigram.entrypoints.cli.schema_xref import schema_xref_cmd
from archigram.entrypoints.cli.triage import TriageOptions, TriageOutcome, execute_triage
from archigram.entrypoints.mcp.stateful import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    McpTransport,
)
from archigram.features.emit_html import write_interactive_html
from archigram.features.ingest_dot import DotProfile
from archigram.features.lint_drift import audit_static_vs_runtime_drift

if TYPE_CHECKING:
    from archigram.domain.diff_wedge import TraceRegressionDelta
    from archigram.domain.drift import DriftAuditReport
    from archigram.domain.ir import CanonicalIR

EXIT_CLEAN = 0
EXIT_LINT_OR_DRIFT = 1
EXIT_USAGE_ERROR = 2
_TYPER_RUNTIME_TYPES = (Path,)

app = typer.Typer(
    name="archigram",
    help="Deterministic graph projection, concurrency trace compaction, and 5-gate linter.",
    no_args_is_help=True,
)
app.add_typer(curate_app, name="curate")
app.add_typer(viewer_app, name="edit-trace-viewer")
app.add_typer(invariants_app, name="invariants")
app.add_typer(guardrails_app, name="guardrails")
app.add_typer(html_app, name="html")
app.command("adapters")(adapters_cmd)


@dataclass(frozen=True, slots=True)
class ApplyOptions:
    """Configuration options for `archigram apply`."""

    input_path: Path
    spec_path: Path
    out_dir: Path
    input_format: InputFormat = InputFormat.AUTO
    check_only: bool = False
    sync_md: Path | None = None
    mermaid_theme: Path | None = None
    quality: QualityProfile | None = None
    output_json: bool = False
    layout_json: bool = False
    inline: InlineCurationOptions = field(default_factory=InlineCurationOptions)
    dot_profile: DotProfile = DotProfile.AUTO


@dataclass(frozen=True, slots=True)
class LintOptions:
    """Configuration options for `archigram lint`."""

    input_path: Path
    spec_path: Path
    input_format: InputFormat = InputFormat.AUTO
    output_json: bool = False
    layout_json: bool = False
    mermaid_theme: Path | None = None
    quality: QualityProfile | None = None
    inline: InlineCurationOptions = field(default_factory=InlineCurationOptions)
    dot_profile: DotProfile = DotProfile.AUTO


@dataclass(frozen=True, slots=True)
class DiffOptions:
    """Configuration options for `archigram diff`."""

    base_path: Path | None
    head_path: Path
    spec_path: Path
    input_format: InputFormat = InputFormat.AUTO
    output_json: bool = False
    mermaid_theme: Path | None = None
    base_ref: str | None = None
    head_ref: str | None = None
    repo_root: Path | None = None
    traces_base: Path | None = None
    traces_head: Path | None = None
    governance_mode: DiffGovernanceMode = DiffGovernanceMode.PROACTIVE
    enable_preflight: bool | None = None
    force_material: bool = False
    svg_out_dir: Path | None = None


@app.command("version")
def version_cmd() -> None:
    """Print ArchiGram CLI version."""
    from archigram import __version__

    typer.echo(__version__)


def apply_regeneration_command(options: ApplyOptions) -> str:
    """Return the exact `archigram apply` command that regenerates committed artifacts."""
    flags: list[tuple[str, str]] = [
        ("--spec", str(options.spec_path)),
        ("--out-dir", str(options.out_dir)),
    ]
    if options.input_format is not InputFormat.AUTO:
        flags.append(("--format", options.input_format.value))
    if options.sync_md is not None:
        flags.append(("--sync-md", str(options.sync_md)))
    if options.mermaid_theme is not None:
        flags.append(("--mermaid-theme", str(options.mermaid_theme)))
    if options.quality is not None:
        flags.append(("--quality", options.quality.value))
    if options.dot_profile is not DotProfile.AUTO:
        flags.append(("--dot-profile", options.dot_profile.value))
    return format_regeneration_command("apply", options.input_path, flags)


def build_apply_check_report(outcome: ApplySyncOutcome, options: ApplyOptions) -> ApplyCheckReport:
    """Structured (JSON-serializable) `apply` outcome incl. lint report and stale artifacts."""
    return build_apply_report(outcome, regeneration_command=apply_regeneration_command(options))


def _emit_stale_footer(*, lint_passed: bool, regeneration_command: str) -> None:
    if lint_passed:
        typer.echo(f"  Regenerate stale artifacts with: {regeneration_command}")
        return
    typer.echo(
        "  Fix the lint error(s) above first; regeneration refuses to write while lint fails."
    )
    typer.echo(f"  Then regenerate stale artifacts with: {regeneration_command}")


def _emit_apply_summary(outcome: ApplySyncOutcome, options: ApplyOptions) -> None:
    report_text = format_lint_report_text(outcome.compilation.lint_report)
    typer.echo(report_text)
    if options.check_only:
        for missing in outcome.missing_files:
            typer.echo(f"  [STALE] Missing committed diagram file: {missing}")
        for drifted in outcome.drifted_files:
            typer.echo(f"  [STALE] Committed diagram file drifted from spec: {drifted}")
        if outcome.missing_files or outcome.drifted_files:
            _emit_stale_footer(
                lint_passed=outcome.compilation.lint_report.passed,
                regeneration_command=apply_regeneration_command(options),
            )
        if outcome.is_clean:
            typer.echo(
                f"Check passed: {len(outcome.compilation.views)} view(s) up-to-date byte-for-byte."
            )
        return

    for path in outcome.written_files:
        typer.echo(f"  [WROTE] {path}")


def _emit_apply_output(outcome: ApplySyncOutcome, options: ApplyOptions) -> None:
    if options.layout_json:
        typer.echo(outcome.compilation.lint_report.model_dump_receipt_json(quality=options.quality))
        return
    if options.output_json:
        typer.echo(
            build_apply_check_report(outcome, options).model_dump_json(indent=2, by_alias=True)
        )
        return
    _emit_apply_summary(outcome, options)


def execute_apply(options: ApplyOptions) -> ApplySyncOutcome:
    """Run deterministic `apply` (or `apply --check`) pipeline without Typer framing."""
    resolved_quality = resolve_quality_profile(options.quality)
    observed_ir = load_canonical_ir(
        options.input_path,
        options.input_format,
        options.dot_profile,
        exclude_globs=options.inline.exclude,
    )
    spec = resolve_inline_spec(load_curation_spec(options.spec_path), options.inline)
    theme = load_mermaid_theme(options.spec_path, options.mermaid_theme)
    compilation = compile_and_lint_pipeline(
        observed_ir,
        spec,
        mermaid_theme=theme,
        quality=resolved_quality,
    )
    return sync_compiled_artifacts(
        compilation,
        options.out_dir,
        check_only=options.check_only,
        sync_md_target=options.sync_md,
        markdown_syncer=sync_markdown_views,
    )


def execute_lint(options: LintOptions) -> PipelineCompilationResult:
    """Run deterministic 5-Gate `lint` pipeline without Typer framing."""
    resolved_quality = resolve_quality_profile(options.quality)
    observed_ir = load_canonical_ir(
        options.input_path,
        options.input_format,
        options.dot_profile,
        exclude_globs=options.inline.exclude,
    )
    spec = resolve_inline_spec(load_curation_spec(options.spec_path), options.inline)
    theme = load_mermaid_theme(options.spec_path, options.mermaid_theme)
    return compile_and_lint_pipeline(
        observed_ir,
        spec,
        mermaid_theme=theme,
        quality=resolved_quality,
    )


def _load_optional_base(
    base_path: Path | None,
    input_format: InputFormat,
) -> tuple[CanonicalIR | None, str | None]:
    """Load the baseline IR, or return `(None, reason)` when it is omitted or unusable."""
    if base_path is None:
        return None, "--base was not provided"
    try:
        return load_canonical_ir(base_path, input_format), None
    except (OSError, ValueError, SyntaxError) as exc:
        return None, f"base input '{base_path}' could not be loaded ({type(exc).__name__}: {exc})"


def _load_trace_delta(options: DiffOptions) -> TraceRegressionDelta | None:
    """Compute the OTLP / SP-Poset delta when `--traces-base` / `--traces-head` were given."""
    if options.traces_base is None and options.traces_head is None:
        return None
    base_trace = load_trace_ir(options.traces_base) if options.traces_base is not None else None
    head_trace = load_trace_ir(options.traces_head) if options.traces_head is not None else None
    return compute_trace_regression_delta(base_trace, head_trace)


def execute_diff(options: DiffOptions) -> PrDiffSummary:
    """Run deterministic baseline-vs-PR `diff` pipeline without Typer framing.

    `head` and `spec` must load (errors propagate -> usage error). An omitted or unreadable base
    degrades to head-only Gate 1-5 validation reported via `base_available=False`.

    When `head_ref` is set the inputs are git refs: the baseline is the 3-dot *merge base* of
    `base_ref` and `head_ref`, and the materiality preflight is enabled unless disabled.
    """
    spec = load_curation_spec(options.spec_path)
    theme = load_mermaid_theme(options.spec_path, options.mermaid_theme)
    git_range = None
    if options.head_ref is not None:
        snapshots = resolve_git_merge_base_snapshots(
            options.repo_root or Path.cwd(),
            options.base_ref,
            options.head_ref,
            options.input_format,
        )
        head_ir, base_ir = snapshots.head_ir, snapshots.base_ir
        reason, git_range = snapshots.base_unavailable_reason, snapshots.git_range
        preflight = options.enable_preflight is not False
    else:
        head_ir = load_canonical_ir(options.head_path, options.input_format)
        base_ir, reason = _load_optional_base(options.base_path, options.input_format)
        preflight = bool(options.enable_preflight)
    return compute_pr_regression_diff(
        base_ir,
        head_ir,
        spec,
        base_unavailable_reason=reason,
        mermaid_theme=theme,
        git_range=git_range,
        trace_delta=_load_trace_delta(options),
        enable_preflight=preflight,
        governance_mode=options.governance_mode,
        force_material=options.force_material,
        svg_out_dir=options.svg_out_dir,
    )


@app.command("apply")
def apply_cmd(  # noqa: PLR0913, PLR0917
    input_path: Annotated[
        Path,
        typer.Argument(
            help="Path to input Python directory/.py or topology/trace file (.dot, .json, .scip)."
        ),
    ],
    spec: Annotated[
        Path,
        typer.Option("--spec", "-s", help="Path to CurationSpecV1 YAML (diagram-views.yaml)."),
    ],
    out_dir: Annotated[
        Path,
        typer.Option("--out-dir", "-o", help="Directory where target diagram files are emitted."),
    ],
    input_format: Annotated[
        InputFormat,
        typer.Option(
            "--format",
            "-f",
            help="Input format (auto, ir_json, dot, scip, otlp_json, class_json, python_ast).",
        ),
    ] = InputFormat.AUTO,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Verify committed diagram outputs match freshly compiled outputs byte-for-byte.",
        ),
    ] = False,
    sync_md: Annotated[
        Path | None,
        typer.Option(
            "--sync-md",
            help="Optional Markdown file or directory to sync inline archigram diagram blocks.",
        ),
    ] = None,
    mermaid_theme: Annotated[
        Path | None,
        typer.Option(
            "--mermaid-theme",
            help="Optional path to mermaid-theme.yaml (defaults to sibling of --spec).",
        ),
    ] = None,
    quality: Annotated[
        QualityProfile | None,
        typer.Option(
            "--quality",
            help="Quality gate profile: 'draft' (Gates 1-3) or 'strict' (0 errors & warnings).",
        ),
    ] = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured ApplyCheckReport JSON with receipts."),
    ] = False,
    layout_json: Annotated[
        bool,
        typer.Option(
            "--layout-json",
            help="Emit structured diagnostic receipt JSON (with supportedFixes).",
        ),
    ] = False,
    exclude: ExcludeOpt = None,
    prune: PruneOpt = None,
    bypass: BypassOpt = None,
    group: GroupOpt = None,
    emit_spec: EmitSpecOpt = None,
    dot_profile: Annotated[
        DotProfile,
        typer.Option(
            "--dot-profile",
            help="DOT normalizer profile (auto, generic, cargo-modules, jdeps, terraform, ...).",
        ),
    ] = DotProfile.AUTO,
    from_tool: FromOpt = None,
) -> None:
    """Compile Canonical IR + CurationSpecV1 into deterministic diagram files (or --check)."""
    input_format, dot_profile = select_input_or_exit(from_tool, input_format, dot_profile)
    options = ApplyOptions(
        input_path=input_path,
        spec_path=spec,
        out_dir=out_dir,
        input_format=input_format,
        check_only=check,
        sync_md=sync_md,
        mermaid_theme=mermaid_theme,
        quality=quality,
        output_json=output_json,
        layout_json=layout_json,
        inline=InlineCurationOptions.from_cli(
            exclude=exclude, prune=prune, bypass=bypass, groups=group, emit_spec=emit_spec
        ),
        dot_profile=dot_profile,
    )
    try:
        outcome = execute_apply(options)
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    _emit_apply_output(outcome, options)
    if not outcome.is_clean:
        raise typer.Exit(code=EXIT_LINT_OR_DRIFT)


@app.command("lint")
def lint_cmd(  # noqa: PLR0913, PLR0917
    input_path: Annotated[
        Path,
        typer.Argument(help="Path to input topology/trace file (.dot, .json, .scip, .puml)."),
    ],
    spec: Annotated[
        Path,
        typer.Option("--spec", "-s", help="Path to CurationSpecV1 YAML (diagram-views.yaml)."),
    ],
    input_format: Annotated[
        InputFormat,
        typer.Option(
            "--format", "-f", help="Input format (auto, ir_json, dot, scip, otlp_json, class_json)."
        ),
    ] = InputFormat.AUTO,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured LintReport JSON instead of human text."),
    ] = False,
    layout_json: Annotated[
        bool,
        typer.Option(
            "--layout-json",
            help="Emit structured diagnostic receipt JSON (with supportedFixes).",
        ),
    ] = False,
    mermaid_theme: Annotated[
        Path | None,
        typer.Option(
            "--mermaid-theme",
            help="Optional path to mermaid-theme.yaml (defaults to sibling of --spec).",
        ),
    ] = None,
    quality: Annotated[
        QualityProfile | None,
        typer.Option(
            "--quality",
            help="Quality gate profile: 'draft' (Gates 1-3) or 'strict' (0 errors & warnings).",
        ),
    ] = None,
    exclude: ExcludeOpt = None,
    prune: PruneOpt = None,
    bypass: BypassOpt = None,
    group: GroupOpt = None,
    emit_spec: EmitSpecOpt = None,
    dot_profile: Annotated[
        DotProfile,
        typer.Option(
            "--dot-profile",
            help="DOT normalizer profile (auto, generic, cargo-modules, jdeps, terraform, ...).",
        ),
    ] = DotProfile.AUTO,
    from_tool: FromOpt = None,
) -> None:
    """Run all 5 ArchiGram Linter Gates against input topology/trace and curation spec."""
    input_format, dot_profile = select_input_or_exit(from_tool, input_format, dot_profile)
    try:
        compilation = execute_lint(
            LintOptions(
                input_path=input_path,
                spec_path=spec,
                input_format=input_format,
                output_json=output_json,
                layout_json=layout_json,
                mermaid_theme=mermaid_theme,
                quality=quality,
                inline=InlineCurationOptions.from_cli(
                    exclude=exclude, prune=prune, bypass=bypass, groups=group, emit_spec=emit_spec
                ),
                dot_profile=dot_profile,
            )
        )
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    report = compilation.lint_report
    if layout_json:
        typer.echo(report.model_dump_receipt_json(quality=quality))
    elif output_json:
        typer.echo(
            report.model_dump_json(
                indent=2,
                by_alias=True,
                exclude={"diagnostics": {"__all__": {"subject", "evidence", "supported_fixes"}}},
            )
        )
    else:
        typer.echo(format_lint_report_text(report))

    if not report.passed:
        raise typer.Exit(code=EXIT_LINT_OR_DRIFT)


def _resolve_diff_sources(
    head: str, base: str | None, repo_root: Path | None
) -> tuple[Path, Path | None, str | None, str | None]:
    """Map `--head` / `--base` onto filesystem paths or (when no such file exists) git refs.

    Returns `(head_path, base_path, head_ref, base_ref)`. An existing filesystem path always
    wins, and a non-existent `--head` that is not a resolvable git ref stays a path so it
    surfaces as a `FileNotFoundError` usage error.
    """
    head_path = Path(head)
    if not head_path.exists() and is_git_ref(repo_root or Path.cwd(), head):
        return head_path, None, head, base
    return head_path, (Path(base) if base is not None else None), None, None


@app.command("diff")
def diff_cmd(  # noqa: PLR0913, PLR0917
    head: Annotated[
        str,
        typer.Option(
            "--head",
            "--head-input",
            help="PR head input topology/trace file, or a git ref/SHA (3-dot merge-base mode).",
        ),
    ],
    spec: Annotated[
        Path,
        typer.Option("--spec", "-s", help="Path to CurationSpecV1 YAML (diagram-views.yaml)."),
    ],
    base: Annotated[
        str | None,
        typer.Option(
            "--base",
            "--base-input",
            help=(
                "Baseline input topology/trace file, or a git ref/SHA whose merge base with "
                "--head is the baseline. If omitted or unreadable, only head is "
                "validated (exit status reflects head Gates 1-5)."
            ),
        ),
    ] = None,
    input_format: Annotated[
        InputFormat,
        typer.Option(
            "--format", "-f", help="Input format (auto, ir_json, dot, scip, otlp_json, class_json)."
        ),
    ] = InputFormat.AUTO,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured PrDiffSummary JSON instead of PR Markdown."),
    ] = False,
    mermaid_theme: Annotated[
        Path | None,
        typer.Option(
            "--mermaid-theme",
            help="Optional path to mermaid-theme.yaml (defaults to sibling of --spec).",
        ),
    ] = None,
    traces_base: Annotated[
        Path | None,
        typer.Option("--traces-base", help="Baseline InteractionTraceIR / OTLP JSON|NDJSON trace."),
    ] = None,
    traces_head: Annotated[
        Path | None,
        typer.Option("--traces-head", help="PR head InteractionTraceIR / OTLP JSON|NDJSON trace."),
    ] = None,
    mode: Annotated[
        DiffGovernanceMode,
        typer.Option("--mode", help="Governance: proactive | ask | on-demand."),
    ] = DiffGovernanceMode.PROACTIVE,
    preflight: Annotated[
        bool | None,
        typer.Option(
            "--preflight/--no-preflight",
            help="Materiality preflight (default: on in git-range mode, off for file inputs).",
        ),
    ] = None,
    force_material: Annotated[
        bool,
        typer.Option("--force-material", help="Render the full diff even when not material."),
    ] = False,
    repo_root: Annotated[
        Path | None,
        typer.Option("--repo-root", help="Git repository root for ref resolution (default: cwd)."),
    ] = None,
    svg_out_dir: Annotated[
        Path | None,
        typer.Option("--svg-out-dir", help="Directory to write 1-hop delta SVG artifacts."),
    ] = None,
) -> None:
    """Compare baseline vs PR head across views and render PR Markdown regression summary."""
    try:
        head_path, base_path, head_ref, base_ref = _resolve_diff_sources(head, base, repo_root)
        summary = execute_diff(
            DiffOptions(
                base_path=base_path,
                head_path=head_path,
                spec_path=spec,
                input_format=input_format,
                output_json=output_json,
                mermaid_theme=mermaid_theme,
                base_ref=base_ref,
                head_ref=head_ref,
                repo_root=repo_root,
                traces_base=traces_base,
                traces_head=traces_head,
                governance_mode=mode,
                enable_preflight=preflight,
                force_material=force_material,
                svg_out_dir=svg_out_dir,
            )
        )
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    if not summary.base_available:
        typer.echo(
            f"Warning: base comparison unavailable ({summary.base_unavailable_reason}); "
            "validated head only.",
            err=True,
        )
    if output_json:
        typer.echo(summary.model_dump_json(indent=2))
    elif summary.markdown_report:
        typer.echo(summary.markdown_report)

    if not summary.passed:
        raise typer.Exit(code=EXIT_LINT_OR_DRIFT)


@app.command("propose")
def propose_cmd(  # noqa: PLR0913, PLR0917
    input_path: Annotated[
        Path,
        typer.Argument(help="Path to input topology/trace file to propose a CurationSpecV1 for."),
    ],
    out_spec: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="Optional path to write proposed diagram-views.yaml."),
    ] = None,
    input_format: Annotated[
        InputFormat,
        typer.Option(
            "--format", "-f", help="Input format (auto, ir_json, dot, scip, otlp_json, class_json)."
        ),
    ] = InputFormat.AUTO,
    max_turns: Annotated[
        int,
        typer.Option("--max-turns", help="Maximum 3-turn self-healing repair iterations."),
    ] = 3,
    edit_trace_out: Annotated[
        Path | None,
        typer.Option(
            "--edit-trace-out",
            help="Optional path to write AgentEditTraceIR JSON for the propose session.",
        ),
    ] = None,
    exclude: ExcludeOpt = None,
    prune: PruneOpt = None,
    bypass: BypassOpt = None,
    group: GroupOpt = None,
) -> None:
    """Delegate to the MCP/LLM control-plane `run_propose_cli` entrypoint if available."""
    try:
        mcp_mod = importlib.import_module("archigram.entrypoints.mcp")
        runner = getattr(mcp_mod, "run_propose_cli", None)
    except ImportError:
        runner = None

    if not callable(runner):
        typer.echo(
            "Control-plane 'propose' handler (archigram.entrypoints.mcp.run_propose_cli) "
            "is not installed in this environment.",
            err=True,
        )
        raise typer.Exit(code=EXIT_USAGE_ERROR)

    extra_kwargs: dict[str, object] = {}
    if edit_trace_out is not None:
        extra_kwargs["edit_trace_out"] = str(edit_trace_out)
    inline = InlineCurationOptions.from_cli(
        exclude=exclude, prune=prune, bypass=bypass, groups=group
    )
    ir_loader = functools.partial(load_canonical_ir, exclude_globs=inline.exclude)

    if out_spec is not None:
        exit_code = runner(
            input_path=str(input_path),
            out_spec_path=str(out_spec),
            max_turns=max_turns,
            ir_loader=ir_loader,
            **extra_kwargs,
        )
        if exit_code == 0:
            exit_code = finalize_proposed_spec(out_spec, input_path, input_format, inline)
    else:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_out = Path(tmp_dir) / "diagram-views.yaml"
            exit_code = runner(
                input_path=str(input_path),
                out_spec_path=str(tmp_out),
                max_turns=max_turns,
                ir_loader=ir_loader,
                **extra_kwargs,
            )
            if exit_code == 0 and tmp_out.is_file():
                exit_code = finalize_proposed_spec(tmp_out, input_path, input_format, inline)
            if exit_code == 0 and tmp_out.is_file():
                typer.echo(tmp_out.read_text(encoding="utf-8"), nl=False)

    if isinstance(exit_code, int) and exit_code != 0:
        raise typer.Exit(code=exit_code)


def triage_regeneration_command(options: TriageOptions) -> str:
    """Return the exact `archigram triage` command that regenerates committed triage files."""
    flags: list[tuple[str, str]] = [
        ("--spec", str(options.spec_path)),
        ("--view", options.view_id),
        ("--out-dir", str(options.out_dir)),
    ]
    if options.input_format is not InputFormat.AUTO:
        flags.append(("--format", options.input_format.value))
    return format_regeneration_command("triage", options.input_path, flags)


def _emit_triage_summary(outcome: TriageOutcome, options: TriageOptions) -> None:
    st = outcome.stats
    limit_note = (
        "EXCEEDS 5,000 Gitea limit -> SVG comparison required"
        if st.exceeds_gitea_mermaid_limit
        else "within 5,000 Gitea limit"
    )
    typer.echo(format_lint_report_text(outcome.compilation.lint_report))
    typer.echo(
        f"Triage [{st.view_id}]: raw={st.raw_elements} nodes/{st.raw_links} links "
        f"({st.raw_mermaid_chars} Mermaid chars: {limit_note}) -> "
        f"curated={st.curated_elements} nodes/{st.curated_links} links "
        f"({st.curated_mermaid_chars} Mermaid chars) | "
        f"keep={st.kept_count}, remove={st.removed_count}, "
        f"bypass={st.bypassed_count}, collapse={st.collapsed_count}"
    )
    if options.check_only:
        for missing in outcome.missing_files:
            typer.echo(f"  [STALE] Missing triage artifact: {missing}")
        for drifted in outcome.drifted_files:
            typer.echo(f"  [STALE] Drifted triage artifact: {drifted}")
        if outcome.missing_files or outcome.drifted_files:
            _emit_stale_footer(
                lint_passed=outcome.compilation.lint_report.passed,
                regeneration_command=triage_regeneration_command(options),
            )
        return
    for written in outcome.written_files:
        typer.echo(f"  [WROTE] {written}")


@app.command("triage")
def triage_cmd(
    input_path: Annotated[
        Path,
        typer.Argument(help="Path to program-extracted source directory, topology, or trace."),
    ],
    spec: Annotated[
        Path,
        typer.Option("--spec", "-s", help="Path to CurationSpecV1 YAML."),
    ],
    view: Annotated[
        str,
        typer.Option("--view", "-v", help="Target view ID to render 3-stage triage for."),
    ],
    out_dir: Annotated[
        Path,
        typer.Option("--out-dir", "-o", help="Directory for 1_original, 2_triage, 3_curated."),
    ],
    input_format: Annotated[
        InputFormat,
        typer.Option("--format", "-f", help="Input format (auto, python_ast, ir_json, ...)."),
    ] = InputFormat.AUTO,
    check: Annotated[
        bool,
        typer.Option("--check", help="Verify committed 3-stage triage files and SVGs match."),
    ] = False,
) -> None:
    """Render 3-stage comparison (1_original -> 2_triage diff -> 3_curated) as SVGs + Mermaid."""
    options = TriageOptions(
        input_path=input_path,
        spec_path=spec,
        view_id=view,
        out_dir=out_dir,
        input_format=input_format,
        check_only=check,
    )
    try:
        outcome = execute_triage(options)
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    _emit_triage_summary(outcome, options)
    if not outcome.is_clean:
        raise typer.Exit(code=EXIT_LINT_OR_DRIFT)


def _dispatch_mcp_server(  # noqa: PLR0913
    *,
    isolated: bool,
    include_edit_trace: bool,
    effective_transport: McpTransport,
    host: str,
    port: int,
    source_root: Path | None,
    spec: Path | None,
) -> None:
    try:
        mcp_mod = importlib.import_module("archigram.entrypoints.mcp")
        normalize_roots = getattr(mcp_mod, "normalize_allowed_roots", None)
        resolve_path = getattr(mcp_mod, "resolve_allowlisted_path", None)
        stdio_runner = getattr(mcp_mod, "run_mcp_stdio_server", None)
        http_runner = getattr(mcp_mod, "run_mcp_server", None)
        cfg_cls = getattr(mcp_mod, "IsolatedMcpConfig", None)
    except ImportError:
        normalize_roots = resolve_path = stdio_runner = http_runner = cfg_cls = None

    if not callable(normalize_roots) or not callable(resolve_path) or not callable(stdio_runner):
        typer.echo(
            "Control-plane 'mcp' handler (archigram.entrypoints.mcp.run_mcp_stdio_server) "
            "is not installed in this environment.",
            err=True,
        )
        raise typer.Exit(code=EXIT_USAGE_ERROR)

    try:
        roots = normalize_roots((source_root,) if source_root is not None else None)
        resolved_spec = (
            resolve_path(
                str(spec),
                roots,
                must_exist=True,
                allowed_suffixes=[".yaml", ".yml"],
            )
            if spec is not None
            else None
        )
    except (FileNotFoundError, OSError, ValueError) as exc:
        typer.echo(f"MCP Allowlist Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    if effective_transport is McpTransport.STDIO:
        stdio_runner(
            isolated=isolated,
            include_edit_trace_tool=include_edit_trace,
            allowed_roots=roots,
            default_spec_path=resolved_spec,
            ir_loader=load_canonical_ir,
        )
        return

    if not callable(http_runner) or not callable(cfg_cls):
        typer.echo(
            "Control-plane HTTP handler (archigram.entrypoints.mcp.run_mcp_server) "
            "is not installed in this environment.",
            err=True,
        )
        raise typer.Exit(code=EXIT_USAGE_ERROR)

    http_runner(
        isolated=isolated,
        include_edit_trace_tool=include_edit_trace,
        transport=effective_transport,
        host=host,
        port=port,
        config=cfg_cls(
            allowed_roots=roots,
            default_spec_path=resolved_spec,
            ir_loader=load_canonical_ir,
        ),
    )


@app.command("mcp")
def mcp_cmd(  # noqa: PLR0913, PLR0917
    source_root: Annotated[
        Path | None,
        typer.Option(
            "--source-root",
            "--allowed-root",
            help="Allowlisted root directory for server-side IR extraction and spec resolution.",
        ),
    ] = None,
    spec: Annotated[
        Path | None,
        typer.Option(
            "--spec",
            "-s",
            help="Optional default CurationSpecV1 YAML path inside the allowlisted root.",
        ),
    ] = None,
    isolated: Annotated[
        bool,
        typer.Option(
            "--isolated/--no-isolated",
            help="Expose server-side IR extraction and closed-world spec mutation tools.",
        ),
    ] = True,
    include_edit_trace: Annotated[
        bool,
        typer.Option(
            "--include-edit-trace/--no-include-edit-trace",
            help="Expose get_session_edit_trace tool in the MCP session.",
        ),
    ] = False,
    serve: Annotated[
        bool,
        typer.Option(
            "--serve",
            help="Serve MCP over opt-in HTTP (streamable-http by default) instead of stdio.",
        ),
    ] = False,
    transport: Annotated[
        McpTransport,
        typer.Option(
            "--transport",
            help="MCP transport protocol: stdio, streamable-http, or sse.",
        ),
    ] = McpTransport.STDIO,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help="Bind host for opt-in HTTP MCP serving (default: 127.0.0.1).",
        ),
    ] = DEFAULT_MCP_HOST,
    port: Annotated[
        int,
        typer.Option(
            "--port",
            min=1,
            max=65535,
            help="Bind port for opt-in HTTP MCP serving (default: 8765).",
        ),
    ] = DEFAULT_MCP_PORT,
) -> None:
    """Start the ArchiGram MCP server over stdio or opt-in HTTP (`--serve`)."""
    effective_transport = (
        McpTransport.STREAMABLE_HTTP if serve and transport is McpTransport.STDIO else transport
    )
    _dispatch_mcp_server(
        isolated=isolated,
        include_edit_trace=include_edit_trace,
        effective_transport=effective_transport,
        host=host,
        port=port,
        source_root=source_root,
        spec=spec,
    )


@app.command("schema-xref")
def schema_xref_subcmd(
    root: Annotated[
        Path,
        typer.Option("--root", "-r", help="Repository root containing SKILL.md and llms*.txt."),
    ] = Path("."),
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured SchemaXrefReport JSON."),
    ] = False,
) -> None:
    """Cross-check Pydantic v2 schemas, FastMCP tools, SKILL.md, llms.txt, and llms-full.txt."""
    schema_xref_cmd(root=root, output_json=output_json)


@dataclass(frozen=True, slots=True)
class AuditOptions:
    """Configuration options for `archigram audit`."""

    static_source: Path
    trace_source: Path
    static_format: InputFormat = InputFormat.AUTO
    trace_format: InputFormat = InputFormat.AUTO
    html_out: Path | None = None
    output_json: bool = False
    fail_on_drift: bool = False


def execute_audit(options: AuditOptions) -> tuple[DriftAuditReport, Path | None]:
    """Correlate static StructuralGraphIR and runtime InteractionTraceIR for drift."""
    static_ir = load_canonical_ir(options.static_source, options.static_format)
    if not isinstance(static_ir, StructuralGraphIR):
        msg = (
            f"Static source '{options.static_source}' resolved to '{static_ir.ir_mode}', "
            "expected 'structural_graph'."
        )
        raise ValueError(msg)
    trace_ir = load_canonical_ir(options.trace_source, options.trace_format)
    if not isinstance(trace_ir, InteractionTraceIR):
        msg = (
            f"Trace source '{options.trace_source}' resolved to '{trace_ir.ir_mode}', "
            "expected 'interaction_trace'."
        )
        raise ValueError(msg)
    report = audit_static_vs_runtime_drift(static_ir, trace_ir)
    written_html: Path | None = None
    if options.html_out is not None:
        target_ir: CanonicalIR = static_ir if static_ir.nodes else trace_ir
        written_html = write_interactive_html(
            target_ir,
            options.html_out,
            drift_audit=report,
        )
    return report, written_html


def _format_audit_report_text(report: DriftAuditReport, written_html: Path | None) -> str:
    status = "DRIFT DETECTED" if report.has_anomalies else "CLEAN"
    lines = [
        f"ArchiGram Drift Audit: {status} "
        f"(shadow={report.shadow_edge_count}, dead={report.dead_coupling_count}, "
        f"false_parallel={report.false_parallel_count}, evidence={report.evidence_grade})"
    ]
    for finding in report.findings:
        lines.append(
            f"  [{finding.severity.value.upper()}] {finding.kind.name} "
            f"({finding.source_id} -> {finding.target_id}): {finding.message}"
        )
        for cite in finding.citations:
            loc = cite.file_path or "-"
            if cite.line_span is not None:
                loc = f"{loc}:{cite.line_span[0]}"
            lines.append(
                f"    Cite: {loc} span={cite.span_id or '-'} "
                f"trace={cite.trace_id or '-'} ({cite.evidence})"
            )
        lines.append(f"    Fix: {finding.remediation}")
    if written_html is not None:
        lines.append(f"  [WROTE] {written_html}")
    return "\n".join(lines)


@app.command("audit")
def audit_cmd(  # noqa: PLR0913, PLR0917
    static_source: Annotated[
        Path,
        typer.Argument(help="Path to static codebase directory, AST/SCIP/DOT file, or IR JSON."),
    ],
    trace_source: Annotated[
        Path,
        typer.Argument(help="Path to runtime OTLP JSON/NDJSON or InteractionTraceIR JSON."),
    ],
    static_format: Annotated[
        InputFormat,
        typer.Option(
            "--static-format",
            help="Static input format (auto, treesitter, python_ast, scip, dot, ir_json).",
        ),
    ] = InputFormat.AUTO,
    trace_format: Annotated[
        InputFormat,
        typer.Option(
            "--trace-format",
            help="Trace input format (auto, otlp_json, python_trace, ir_json).",
        ),
    ] = InputFormat.AUTO,
    html_out: Annotated[
        Path | None,
        typer.Option(
            "--html-out",
            help="Optional path for standalone interactive HTML with self-hiding Audit Overlay.",
        ),
    ] = None,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured DriftAuditReport JSON."),
    ] = False,
    fail_on_drift: Annotated[
        bool,
        typer.Option(
            "--fail-on-drift/--no-fail-on-drift",
            help="Exit with code 1 when drift anomalies are detected.",
        ),
    ] = False,
) -> None:
    """Audit static StructuralGraphIR against runtime InteractionTraceIR for architectural drift."""
    options = AuditOptions(
        static_source=static_source,
        trace_source=trace_source,
        static_format=static_format,
        trace_format=trace_format,
        html_out=html_out,
        output_json=output_json,
        fail_on_drift=fail_on_drift,
    )
    try:
        report, written_html = execute_audit(options)
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Input/Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    if output_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(_format_audit_report_text(report, written_html))

    if fail_on_drift and report.has_anomalies:
        raise typer.Exit(code=EXIT_LINT_OR_DRIFT)


def main() -> None:
    """Entrypoint registered in pyproject.toml."""
    app()
