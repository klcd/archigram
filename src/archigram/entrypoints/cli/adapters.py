"""Generator-adapter front door: `archigram adapters` and the `--from <tool>` alias.

ArchiGram does not re-implement language analyzers. Each row of `GENERATOR_ADAPTERS` names a
language-native generator, the command that produces its output, and the existing ingest
selector (`--format` + `--dot-profile`) that reads it. `--from <tool>` is a thin alias that
resolves to exactly that selector, so `--from jdeps` and `--format dot --dot-profile jdeps`
load byte-identical Canonical IR.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Annotated

import typer

from archigram.entrypoints.cli.pipeline import InputFormat
from archigram.features.ingest_dot import DotProfile

__all__ = [
    "GENERATOR_ADAPTERS",
    "TOOL_ALIASES",
    "FromOpt",
    "GeneratorAdapter",
    "adapter_for_selection",
    "adapters_cmd",
    "format_adapter_table",
    "known_tool_names",
    "normalize_tool_name",
    "resolve_from_tool",
    "resolve_input_selection",
    "select_input_or_exit",
]


@dataclass(frozen=True, slots=True)
class GeneratorAdapter:
    """One supported native generator and the ingest selector that reads its output."""

    tool: str
    ecosystem: str
    input_format: InputFormat
    dot_profile: DotProfile
    native_command: str

    def to_json_dict(self) -> dict[str, str]:
        """Return a JSON-friendly mapping (enum members rendered as their CLI values)."""
        raw = asdict(self)
        raw["input_format"] = self.input_format.value
        raw["dot_profile"] = self.dot_profile.value
        return raw


def _scip(tool: str, ecosystem: str, index_cmd: str) -> GeneratorAdapter:
    return GeneratorAdapter(
        tool,
        ecosystem,
        InputFormat.SCIP,
        DotProfile.AUTO,
        f"{index_cmd} && scip print --json index.scip > index.scip.json",
    )


def _dot(tool: str, ecosystem: str, profile: DotProfile, cmd: str) -> GeneratorAdapter:
    return GeneratorAdapter(tool, ecosystem, InputFormat.DOT, profile, cmd)


GENERATOR_ADAPTERS: tuple[GeneratorAdapter, ...] = (
    GeneratorAdapter(
        "depcruise",
        "TS/JS",
        InputFormat.DEPCRUISE,
        DotProfile.AUTO,
        "npx depcruise src --ts-config tsconfig.json --output-type json > deps.json",
    ),
    _scip("scip-typescript", "TS/JS", "npx @sourcegraph/scip-typescript index"),
    _dot(
        "cargo-modules",
        "Rust",
        DotProfile.CARGO_MODULES,
        "cargo modules dependencies --lib --no-externs --no-fns > modules.dot",
    ),
    _dot("cargo-depgraph", "Rust", DotProfile.CARGO_DEPGRAPH, "cargo depgraph > crates.dot"),
    _scip("rust-analyzer", "Rust", "rust-analyzer scip ."),
    _dot(
        "godepgraph", "Go", DotProfile.GODEPGRAPH, "godepgraph -s github.com/acme/app > godeps.dot"
    ),
    _dot(
        "go-callvis",
        "Go",
        DotProfile.GO_CALLVIS,
        "go-callvis -focus main -file callvis ./cmd/app  # use the written callvis.gv",
    ),
    _scip("scip-go", "Go", "scip-go"),
    _dot(
        "jdeps",
        "Java/JVM",
        DotProfile.JDEPS,
        "jdeps -verbose:package -dotoutput jdeps-out app.jar  # jdeps-out/app.jar.dot",
    ),
    _scip("scip-java", "Java/JVM", "scip-java index"),
    _dot(
        "pydeps",
        "Python",
        DotProfile.PYDEPS,
        "pydeps mypkg --show-dot --no-output --max-bacon 2 > pydeps.dot",
    ),
    GeneratorAdapter(
        "python",
        "Python",
        InputFormat.PYTHON_AST,
        DotProfile.AUTO,
        "(built in: archigram reads the package directory with the stdlib ast module)",
    ),
    _scip("scip-python", "Python", "scip-python index . --project-name mypkg"),
    GeneratorAdapter(
        "tree-sitter",
        "TS/JS, Go, Rust",
        InputFormat.TREESITTER,
        DotProfile.AUTO,
        "(built in: archigram parses the source directory with tree-sitter)",
    ),
    _scip("scip-clang", "C/C++", "scip-clang --compdb-path=build/compile_commands.json"),
    _scip("scip-dotnet", "C#", "scip-dotnet index"),
    _scip("scip-ruby", "Ruby", "scip-ruby . --index-file index.scip"),
    _dot("cmake", "C/C++ build", DotProfile.CMAKE, "cmake -B build --graphviz=build/targets.dot"),
    _dot("terraform", "Infra", DotProfile.TERRAFORM, "terraform graph > tf.dot"),
    _dot(
        "bazel",
        "Build",
        DotProfile.BAZEL,
        "bazel query 'deps(//app/...)' --output graph --nograph:factored > bazel.dot",
    ),
    _dot("graphviz", "Any", DotProfile.GENERIC, "(any hand-written or exported .dot/.gv file)"),
    GeneratorAdapter(
        "otel",
        "Runtime traces",
        InputFormat.OTLP_JSON,
        DotProfile.AUTO,
        "(OTLP JSON / NDJSON spans exported by an OpenTelemetry collector file exporter)",
    ),
)

TOOL_ALIASES: dict[str, str] = {
    "dependency-cruiser": "depcruise",
    "scip-ts": "scip-typescript",
    "scip-rust": "rust-analyzer",
    "rust-analyzer-scip": "rust-analyzer",
    "scip-kotlin": "scip-java",
    "scip-scala": "scip-java",
    "scip-csharp": "scip-dotnet",
    "scip-c": "scip-clang",
    "scip-cpp": "scip-clang",
    "python-ast": "python",
    "treesitter": "tree-sitter",
    "terraform-graph": "terraform",
    "bazel-query": "bazel",
    "dot": "graphviz",
    "generic": "graphviz",
    "otlp": "otel",
    "opentelemetry": "otel",
}

_ADAPTER_BY_TOOL: dict[str, GeneratorAdapter] = {a.tool: a for a in GENERATOR_ADAPTERS}


def normalize_tool_name(name: str) -> str:
    """Canonicalize a user-typed tool name (case, surrounding space, `_` vs `-`)."""
    return name.strip().lower().replace("_", "-")


def known_tool_names() -> tuple[str, ...]:
    """Every accepted `--from` value (canonical tools first, then aliases), sorted per group."""
    return (*sorted(_ADAPTER_BY_TOOL), *sorted(TOOL_ALIASES))


def resolve_from_tool(name: str) -> GeneratorAdapter:
    """Resolve a `--from` value (tool or alias) to its adapter, else raise `ValueError`."""
    key = normalize_tool_name(name)
    adapter = _ADAPTER_BY_TOOL.get(TOOL_ALIASES.get(key, key))
    if adapter is None:
        known = ", ".join(sorted(_ADAPTER_BY_TOOL))
        msg = f"Unknown --from tool '{name}'. Known tools: {known} (see `archigram adapters`)."
        raise ValueError(msg)
    return adapter


def resolve_input_selection(
    from_tool: str | None,
    input_format: InputFormat,
    dot_profile: DotProfile,
) -> tuple[InputFormat, DotProfile]:
    """Fold `--from` into `(--format, --dot-profile)`; explicit conflicting values are errors."""
    if from_tool is None:
        return input_format, dot_profile
    adapter = resolve_from_tool(from_tool)
    if input_format not in {InputFormat.AUTO, adapter.input_format}:
        msg = (
            f"--from {adapter.tool} reads --format {adapter.input_format.value}, "
            f"which conflicts with --format {input_format.value}"
        )
        raise ValueError(msg)
    if dot_profile is DotProfile.AUTO:
        return adapter.input_format, adapter.dot_profile
    if adapter.input_format is not InputFormat.DOT or adapter.dot_profile not in {
        DotProfile.AUTO,
        dot_profile,
    }:
        msg = f"--from {adapter.tool} conflicts with --dot-profile {dot_profile.value}"
        raise ValueError(msg)
    return adapter.input_format, dot_profile


def select_input_or_exit(
    from_tool: str | None,
    input_format: InputFormat,
    dot_profile: DotProfile,
) -> tuple[InputFormat, DotProfile]:
    """CLI wrapper for `resolve_input_selection` that turns conflicts into usage errors."""
    try:
        return resolve_input_selection(from_tool, input_format, dot_profile)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--from") from exc


def adapter_for_selection(
    input_format: InputFormat, dot_profile: DotProfile
) -> GeneratorAdapter | None:
    """Return the first registered adapter that reads `(input_format, dot_profile)`, if any."""
    for adapter in GENERATOR_ADAPTERS:
        if adapter.input_format is input_format and adapter.dot_profile is dot_profile:
            return adapter
    return None


def format_adapter_table(adapters: tuple[GeneratorAdapter, ...] = GENERATOR_ADAPTERS) -> str:
    """Render the adapter registry as an aligned plain-text table (deterministic)."""
    header = ("--from", "ecosystem", "--format", "--dot-profile", "native command")
    rows = [
        (a.tool, a.ecosystem, a.input_format.value, a.dot_profile.value, a.native_command)
        for a in adapters
    ]
    widths = [max(len(r[i]) for r in (header, *rows)) for i in range(4)]
    lines = [
        "  ".join(cell.ljust(widths[i]) if i < len(widths) else cell for i, cell in enumerate(r))
        for r in (header, *rows)
    ]
    aliases = ", ".join(f"{k}->{v}" for k, v in sorted(TOOL_ALIASES.items()))
    return "\n".join([*lines, "", f"aliases: {aliases}"])


FromOpt = Annotated[
    str | None,
    typer.Option(
        "--from",
        help="Native generator that produced the input (depcruise, cargo-modules, jdeps, "
        "godepgraph, pydeps, scip-go, terraform, bazel, ...). Alias for --format/--dot-profile; "
        "run `archigram adapters` for the full list.",
    ),
]


def adapters_cmd(
    output_json: Annotated[
        bool, typer.Option("--json", help="Emit the adapter registry as JSON.")
    ] = False,
) -> None:
    """List supported native generators, their command, and the --format/--dot-profile used."""
    if output_json:
        payload = {
            "adapters": [a.to_json_dict() for a in GENERATOR_ADAPTERS],
            "aliases": dict(sorted(TOOL_ALIASES.items())),
        }
        typer.echo(json.dumps(payload, indent=2))
        return
    typer.echo(format_adapter_table())
