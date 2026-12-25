"""Hypothesis fuzz suite for the generator-adapter front door (`--from`, `archigram adapters`).

Properties: the `--from` registry is total over every advertised name (any casing, `_`/`-`,
surrounding whitespace), deterministic, and round-trips to the `--format` + `--dot-profile`
selector it aliases; conflicting explicit selectors are rejected instead of silently
overridden; and the checked-in recipes under `examples/recipes/` (used here as seeds) stay
reproducible through `archigram apply --check`. Two ingest fixes the recipes rely on are fuzzed
too: protojson camelCase SCIP keys and Terraform `(close)` bookkeeping nodes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from archigram.entrypoints.cli.adapters import (
    GENERATOR_ADAPTERS,
    TOOL_ALIASES,
    adapter_for_selection,
    known_tool_names,
    normalize_tool_name,
    resolve_from_tool,
    resolve_input_selection,
)
from archigram.entrypoints.cli.app import app
from archigram.entrypoints.cli.pipeline import InputFormat, load_canonical_ir
from archigram.features.ingest_dot import DotProfile, DotStructuralIngestor
from archigram.features.ingest_scip import ScipStructuralIngestor

if TYPE_CHECKING:
    from archigram.domain.ir import StructuralGraphIR

_RECIPES_DIR = Path(__file__).resolve().parents[2] / "examples" / "recipes"
_RECIPES: list[dict[str, Any]] = yaml.safe_load(
    (_RECIPES_DIR / "recipes.yaml").read_text(encoding="utf-8")
)["recipes"]
_SLOW = settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_KNOWN = known_tool_names()
_CANONICAL = {normalize_tool_name(n) for n in _KNOWN}
_RUNNER = CliRunner()


@st.composite
def _spelled(draw: st.DrawFn, name: str) -> str:
    """Re-spell a tool name the way users type it: random case, `_` for `-`, padding."""
    chars = [draw(st.sampled_from([c.lower(), c.upper()])) for c in name]
    spelled = "".join(chars)
    if draw(st.booleans()):
        spelled = spelled.replace("-", "_")
    pad = st.sampled_from(["", " ", "\t"])
    return f"{draw(pad)}{spelled}{draw(pad)}"


@st.composite
def _any_known_spelling(draw: st.DrawFn) -> tuple[str, str]:
    name = draw(st.sampled_from(_KNOWN))
    return name, draw(_spelled(name))


@given(_any_known_spelling())
def test_from_alias_is_total_and_deterministic(pair: tuple[str, str]) -> None:
    name, spelled = pair
    adapter = resolve_from_tool(spelled)
    assert adapter is resolve_from_tool(spelled)
    assert adapter is resolve_from_tool(name)
    assert adapter.tool == TOOL_ALIASES.get(name, name)


@given(st.text(min_size=0, max_size=24))
def test_unknown_tools_are_rejected_with_discovery_hint(raw: str) -> None:
    if normalize_tool_name(raw) in _CANONICAL:
        assert resolve_from_tool(raw).tool in {a.tool for a in GENERATOR_ADAPTERS}
        return
    with pytest.raises(ValueError, match="archigram adapters"):
        resolve_from_tool(raw)


@given(st.sampled_from(GENERATOR_ADAPTERS))
def test_from_round_trips_to_format_and_profile(adapter: Any) -> None:
    fmt, profile = resolve_input_selection(adapter.tool, InputFormat.AUTO, DotProfile.AUTO)
    assert (fmt, profile) == (adapter.input_format, adapter.dot_profile)
    # Spelling the selector out by hand is the identity: --from is pure sugar.
    assert resolve_input_selection(None, fmt, profile) == (fmt, profile)
    # Explicitly repeating the same selector next to --from is accepted, not a conflict.
    assert resolve_input_selection(adapter.tool, fmt, profile) == (fmt, profile)
    reverse = adapter_for_selection(fmt, profile)
    assert reverse is not None
    assert (reverse.input_format, reverse.dot_profile) == (fmt, profile)


@given(
    st.sampled_from(GENERATOR_ADAPTERS),
    st.sampled_from(list(InputFormat)),
    st.sampled_from(list(DotProfile)),
)
def test_conflicting_explicit_selectors_never_get_overridden(
    adapter: Any, fmt: InputFormat, profile: DotProfile
) -> None:
    try:
        got_fmt, got_profile = resolve_input_selection(adapter.tool, fmt, profile)
    except ValueError as exc:
        assert "--from" in str(exc)
        return
    assert got_fmt is adapter.input_format
    assert fmt in {InputFormat.AUTO, got_fmt}
    assert profile in {DotProfile.AUTO, got_profile}


@given(st.sampled_from([p for p in DotProfile if p is not DotProfile.AUTO]))
def test_every_dot_profile_is_reachable_from_some_tool(profile: DotProfile) -> None:
    adapter = adapter_for_selection(InputFormat.DOT, profile)
    assert adapter is not None
    assert resolve_from_tool(adapter.tool).dot_profile is profile


@_SLOW
@given(st.sampled_from(GENERATOR_ADAPTERS))
def test_adapters_command_lists_every_tool(adapter: Any) -> None:
    as_json = _RUNNER.invoke(app, ["adapters", "--json"])
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    rows = {row["tool"]: row for row in payload["adapters"]}
    assert rows[adapter.tool] == adapter.to_json_dict()
    assert payload["aliases"] == dict(sorted(TOOL_ALIASES.items()))
    table = _RUNNER.invoke(app, ["adapters"])
    assert table.exit_code == 0
    assert re.search(rf"^{re.escape(adapter.tool)}\s", table.output, re.MULTILINE)


@_SLOW
@given(st.sampled_from(_RECIPES), st.data())
def test_recipes_reproduce_through_from_alias(recipe: dict[str, Any], data: st.DataObject) -> None:
    folder = _RECIPES_DIR / recipe["id"]
    spelled = data.draw(_spelled(recipe["from"]))
    args = [
        "apply",
        str(folder / recipe["input"]),
        "--from",
        spelled,
        "--spec",
        str(folder / "views.yaml"),
        "--out-dir",
        str(folder / "diagrams"),
        "--check",
        *recipe["flags"],
    ]
    result = _RUNNER.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "PASSED" in result.output


@_SLOW
@given(st.sampled_from(_RECIPES))
def test_from_alias_loads_the_same_ir_as_explicit_selector(recipe: dict[str, Any]) -> None:
    source = _RECIPES_DIR / recipe["id"] / recipe["input"]
    adapter = resolve_from_tool(recipe["from"])
    fmt, profile = resolve_input_selection(recipe["from"], InputFormat.AUTO, DotProfile.AUTO)
    via_alias = load_canonical_ir(source, fmt, profile)
    explicit = load_canonical_ir(source, adapter.input_format, adapter.dot_profile)
    assert via_alias.model_dump_json() == explicit.model_dump_json()


def _camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part.title() for part in rest)


def _camelize(value: Any) -> Any:
    if isinstance(value, dict):
        return {_camel(k): _camelize(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    if isinstance(value, list):
        return [_camelize(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


_PKG = st.from_regex(r"^[a-z]{2,6}$", fullmatch=True)
_FN = st.from_regex(r"^[A-Z][a-z]{1,6}$", fullmatch=True)


@st.composite
def _scip_payload(draw: st.DrawFn) -> dict[str, Any]:
    """A snake_case SCIP JSON export whose definitions carry body `enclosing_range`s."""
    pkgs = draw(st.lists(_PKG, min_size=2, max_size=4, unique=True))
    syms = [f"scip-go gomod ex v1 `ex/{p}`/{draw(_FN)}()." for p in pkgs]
    documents: list[dict[str, Any]] = []
    for idx, (pkg, sym) in enumerate(zip(pkgs, syms, strict=True)):
        occurrences: list[dict[str, Any]] = [
            {"range": [1, 5, 9], "symbol": sym, "symbol_roles": 1, "enclosing_range": [1, 0, 9, 1]}
        ]
        callees = draw(st.lists(st.sampled_from(syms), max_size=3))
        occurrences += [
            {"range": [2 + n, 4, 8], "symbol": callee}
            for n, callee in enumerate(callees)
            if callee != sym
        ]
        documents.append(
            {
                "relative_path": f"{pkg}/f{idx}.go",
                "occurrences": occurrences,
                "symbols": [{"symbol": sym, "display_name": sym.rsplit("/", 1)[1], "kind": 17}],
            }
        )
    return {"documents": documents}


def _shape(ir: StructuralGraphIR) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    nodes = sorted((k, n.kind.value) for k, n in ir.nodes.items())
    edges = sorted((e.source, e.target, e.relation.value) for e in ir.edges)
    return nodes, edges


@given(_scip_payload())
def test_scip_protojson_camel_case_ingests_like_snake_case(payload: dict[str, Any]) -> None:
    ingestor = ScipStructuralIngestor()
    snake = ingestor.ingest(json.dumps(payload))
    camel = ingestor.ingest(json.dumps(_camelize(payload)))
    assert _shape(snake) == _shape(camel)
    calls = {
        (o["symbol"], d["symbols"][0]["symbol"])
        for d in payload["documents"]
        for o in d["occurrences"][1:]
    }
    got = {(t, s) for s, t, _ in _shape(snake)[1]}
    assert got == calls


@given(st.lists(_PKG, min_size=1, max_size=5, unique=True))
def test_terraform_close_nodes_never_create_reverse_edges(names: list[str]) -> None:
    provider = r"provider[\"registry.terraform.io/hashicorp/aws\"]"
    lines = ["digraph {", '\tsubgraph "root" {']
    lines.append(f'\t\t"[root] {provider}" [label = "{provider}", shape = "diamond"]')
    for name in names:
        res = f"[root] aws_instance.{name} (expand)"
        lines.append(f'\t\t"{res}" [label = "aws_instance.{name}", shape = "box"]')
        lines.append(f'\t\t"{res}" -> "[root] {provider}"')
        lines.append(f'\t\t"[root] {provider} (close)" -> "{res}"')
    lines += ["\t}", "}"]
    ir = DotStructuralIngestor(DotProfile.TERRAFORM).ingest("\n".join(lines))
    edges = {(e.source, e.target) for e in ir.edges}
    assert edges == {(f"aws_instance.{n}", "provider.hashicorp/aws") for n in names}
