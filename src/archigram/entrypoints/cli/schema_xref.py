"""Deterministic Pydantic v2 JSON Schema -> SKILL.md / llms.txt / MCP cross-reference gate."""

from __future__ import annotations

import asyncio
import json
import re
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import PydanticUndefined

from archigram.domain.diagnostics import LayoutDiagnosticReceipt, LintDiagnostic, QualityProfile
from archigram.domain.ir import EdgeRelation
from archigram.domain.spec import CurationSpecV1, IRMode, TargetRenderer
from archigram.entrypoints.mcp import (
    CurationMutationRequest,
    FastMCP,
    McpTransport,
    ProjectRequest,
    create_isolated_mcp_server,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mcp.types import Tool

EXIT_CLEAN = 0
EXIT_DRIFT = 1
EXIT_USAGE_ERROR = 2
_TYPER_RUNTIME_TYPES = (Path,)

CONTRACT_START_MARKER = "<!-- archigram-schema-contract:start -->"
CONTRACT_END_MARKER = "<!-- archigram-schema-contract:end -->"
COMPANION_DOC_FILES: tuple[str, ...] = ("SKILL.md", "llms.txt", "llms-full.txt")

_CANONICAL_MODELS: tuple[tuple[str, type[BaseModel]], ...] = (
    ("CurationMutationRequest", CurationMutationRequest),
    ("ProjectRequest", ProjectRequest),
    ("CurationSpecV1", CurationSpecV1),
    ("LintDiagnostic", LintDiagnostic),
    ("LayoutDiagnosticReceipt", LayoutDiagnosticReceipt),
)

_CANONICAL_ENUMS: tuple[tuple[str, type[StrEnum]], ...] = (
    ("QualityProfile", QualityProfile),
    ("TargetRenderer", TargetRenderer),
    ("IRMode", IRMode),
    ("EdgeRelation", EdgeRelation),
    ("McpTransport", McpTransport),
)

_TOOL_TO_MODEL_PAIRS: tuple[tuple[str, str], ...] = (
    ("archigram_project", "ProjectRequest"),
    ("mutate_curation_spec", "CurationMutationRequest"),
)

_JSON_FENCE_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)


class ParamContract(BaseModel):
    """Canonical parameter or model field descriptor extracted from Pydantic v2 / FastMCP."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str
    required: bool
    has_default: bool = False
    default: Any = None
    alias: str | None = None


class ModelContract(BaseModel):
    """Canonical field-level contract extracted from a Pydantic v2 BaseModel."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fields: dict[str, ParamContract]


class ToolContract(BaseModel):
    """Canonical parameter contract extracted from a live FastMCP Tool."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    required: tuple[str, ...] = Field(default_factory=tuple)
    params: dict[str, ParamContract]


class CanonicalSchemaContract(BaseModel):
    """Single-source-of-truth contract snapshot exported from Pydantic v2 and FastMCP."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enums: dict[str, tuple[str, ...]]
    models: dict[str, ModelContract]
    mcp_tools: dict[str, ToolContract]


class SchemaXrefDrift(BaseModel):
    """Actionable drift diagnostic emitted by `schema-xref` on schema/doc/MCP mismatch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: str
    kind: str
    symbol: str
    expected: str
    actual: str
    message: str


class SchemaXrefReport(BaseModel):
    """Structured cross-reference report returned by `run_schema_xref_check`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    repo_root: str
    checked_files: tuple[str, ...] = Field(default_factory=tuple)
    checked_models: tuple[str, ...] = Field(default_factory=tuple)
    checked_enums: tuple[str, ...] = Field(default_factory=tuple)
    checked_tools: tuple[str, ...] = Field(default_factory=tuple)
    drift_count: int = Field(ge=0)
    drifts: tuple[SchemaXrefDrift, ...] = Field(default_factory=tuple)


def _to_json_compatible(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return str(value.value)
    if isinstance(value, tuple):
        return [_to_json_compatible(item) for item in value]
    if isinstance(value, list):
        return [_to_json_compatible(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _to_json_compatible(v) for k, v in value.items()}
    return value


def _describe_schema_node(node: Mapping[str, Any]) -> str:
    result: str
    if "$ref" in node:
        result = str(node["$ref"]).rsplit("/", 1)[-1]
    elif "anyOf" in node:
        result = " | ".join(_describe_schema_node(sub) for sub in node["anyOf"])
    elif "const" in node:
        result = f"literal[{node['const']!r}]"
    elif "enum" in node:
        vals = ", ".join(repr(v) for v in node["enum"])
        result = f"enum[{vals}]"
    else:
        kind = str(node.get("type", "any"))
        if kind == "array":
            items = node.get("items")
            inner = _describe_schema_node(items) if isinstance(items, dict) else "any"
            result = f"array[{inner}]"
        else:
            result = kind
    return result


def _extract_model_contract(model_cls: type[BaseModel]) -> ModelContract:
    schema = model_cls.model_json_schema()
    props = schema.get("properties", {})
    fields: dict[str, ParamContract] = {}
    for fname in sorted(model_cls.model_fields):
        finfo = model_cls.model_fields[fname]
        alias = finfo.serialization_alias or finfo.alias
        prop_key = alias if alias and alias in props else fname
        prop_schema = props.get(prop_key, {})
        type_str = _describe_schema_node(prop_schema)
        required = finfo.is_required()
        has_default = False
        default_val: Any = None
        if not required:
            if finfo.default is not PydanticUndefined:
                has_default = True
                default_val = _to_json_compatible(finfo.default)
            elif finfo.default_factory is not None:
                has_default = True
                factory_fn: Any = finfo.default_factory
                default_val = _to_json_compatible(factory_fn())
        fields[fname] = ParamContract(
            type=type_str,
            required=required,
            has_default=has_default,
            default=default_val,
            alias=alias if alias and alias != fname else None,
        )
    return ModelContract(fields=fields)


def _list_mcp_tools_sync(server: FastMCP) -> list[Tool]:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(server.list_tools())
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, server.list_tools()).result()


def _extract_tool_contracts(server: FastMCP) -> dict[str, ToolContract]:
    tools = _list_mcp_tools_sync(server)
    contracts: dict[str, ToolContract] = {}
    for tool in sorted(tools, key=lambda item: item.name):
        schema = tool.input_schema
        props = schema.get("properties", {})
        required_list = tuple(sorted(str(r) for r in schema.get("required", ())))
        required_set = set(required_list)
        params: dict[str, ParamContract] = {}
        for pname in sorted(props):
            pnode = props[pname]
            has_default = "default" in pnode
            default_val = _to_json_compatible(pnode.get("default")) if has_default else None
            params[pname] = ParamContract(
                type=_describe_schema_node(pnode),
                required=pname in required_set,
                has_default=has_default,
                default=default_val,
            )
        contracts[tool.name] = ToolContract(required=required_list, params=params)
    return contracts


def build_canonical_schema_contract(
    *,
    mcp_server: FastMCP | None = None,
) -> CanonicalSchemaContract:
    """Extract deterministic SSOT schema contract from Pydantic v2 models and live FastMCP."""
    active_server = mcp_server if mcp_server is not None else create_isolated_mcp_server()
    enums = {
        name: tuple(member.value for member in enum_cls) for name, enum_cls in _CANONICAL_ENUMS
    }
    models = {name: _extract_model_contract(model_cls) for name, model_cls in _CANONICAL_MODELS}
    mcp_tools = _extract_tool_contracts(active_server)
    return CanonicalSchemaContract(enums=enums, models=models, mcp_tools=mcp_tools)


def render_schema_contract_json(contract: CanonicalSchemaContract) -> str:
    """Serialize a `CanonicalSchemaContract` deterministically for companion doc blocks."""
    return json.dumps(contract.model_dump(mode="json"), indent=2, sort_keys=True)


def _add_drift(
    drifts: list[SchemaXrefDrift],
    *,
    target: str,
    kind: str,
    symbol: str,
    expected: str,
    actual: str,
) -> None:
    drifts.append(
        SchemaXrefDrift(
            target=target,
            kind=kind,
            symbol=symbol,
            expected=expected,
            actual=actual,
            message=f"[{target}] {kind} on {symbol}: expected {expected}, got {actual}",
        )
    )


def _compare_param_dicts(
    drifts: list[SchemaXrefDrift],
    *,
    target: str,
    prefix: str,
    expected_params: Mapping[str, ParamContract],
    actual_params: Mapping[str, ParamContract],
    check_types: bool,
) -> None:
    for name in sorted(set(expected_params) - set(actual_params)):
        _add_drift(
            drifts,
            target=target,
            kind="missing_param",
            symbol=f"{prefix}.{name}",
            expected=repr(expected_params[name].model_dump()),
            actual="<missing>",
        )
    for name in sorted(set(actual_params) - set(expected_params)):
        _add_drift(
            drifts,
            target=target,
            kind="extra_param",
            symbol=f"{prefix}.{name}",
            expected="<absent>",
            actual=repr(actual_params[name].model_dump()),
        )
    for name in sorted(set(expected_params) & set(actual_params)):
        exp_p = expected_params[name]
        act_p = actual_params[name]
        if exp_p.required != act_p.required:
            _add_drift(
                drifts,
                target=target,
                kind="required_mismatch",
                symbol=f"{prefix}.{name}",
                expected=str(exp_p.required),
                actual=str(act_p.required),
            )
        if exp_p.has_default != act_p.has_default or exp_p.default != act_p.default:
            _add_drift(
                drifts,
                target=target,
                kind="default_mismatch",
                symbol=f"{prefix}.{name}",
                expected=repr(exp_p.default) if exp_p.has_default else "<no-default>",
                actual=repr(act_p.default) if act_p.has_default else "<no-default>",
            )
        if check_types and exp_p.type != act_p.type:
            _add_drift(
                drifts,
                target=target,
                kind="type_mismatch",
                symbol=f"{prefix}.{name}",
                expected=exp_p.type,
                actual=act_p.type,
            )


def _check_mcp_to_model_parity(
    contract: CanonicalSchemaContract,
    drifts: list[SchemaXrefDrift],
) -> None:
    for tool_name, model_name in _TOOL_TO_MODEL_PAIRS:
        model_contract = contract.models.get(model_name)
        tool_contract = contract.mcp_tools.get(tool_name)
        if model_contract is None:
            continue
        if tool_contract is None:
            _add_drift(
                drifts,
                target=f"mcp:{tool_name}",
                kind="missing_tool",
                symbol=tool_name,
                expected=f"registered FastMCP tool aligned with {model_name}",
                actual="<missing>",
            )
            continue
        _compare_param_dicts(
            drifts,
            target=f"mcp:{tool_name}",
            prefix=tool_name,
            expected_params=model_contract.fields,
            actual_params=tool_contract.params,
            check_types=False,
        )


def _extract_doc_contract(raw_text: str) -> tuple[CanonicalSchemaContract | None, str]:
    start_idx = raw_text.find(CONTRACT_START_MARKER)
    end_idx = raw_text.find(CONTRACT_END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx <= start_idx:
        return None, "Missing schema contract markers in document."
    section = raw_text[start_idx + len(CONTRACT_START_MARKER) : end_idx].strip()
    fence = _JSON_FENCE_RE.search(section)
    json_payload = fence.group(1) if fence is not None else section
    try:
        parsed = json.loads(json_payload)
        return CanonicalSchemaContract.model_validate(parsed), ""
    except Exception as exc:
        return None, f"Invalid schema contract JSON: {exc}"


def _compare_doc_enums(
    filename: str,
    expected: Mapping[str, tuple[str, ...]],
    actual: Mapping[str, tuple[str, ...]],
    drifts: list[SchemaXrefDrift],
) -> None:
    for enum_name in sorted(set(expected) - set(actual)):
        _add_drift(
            drifts,
            target=filename,
            kind="missing_enum",
            symbol=enum_name,
            expected=repr(list(expected[enum_name])),
            actual="<missing>",
        )
    for enum_name in sorted(set(actual) - set(expected)):
        _add_drift(
            drifts,
            target=filename,
            kind="extra_enum",
            symbol=enum_name,
            expected="<absent>",
            actual=repr(list(actual[enum_name])),
        )
    for enum_name in sorted(set(expected) & set(actual)):
        if expected[enum_name] != actual[enum_name]:
            _add_drift(
                drifts,
                target=filename,
                kind="enum_drift",
                symbol=enum_name,
                expected=repr(list(expected[enum_name])),
                actual=repr(list(actual[enum_name])),
            )


def _compare_doc_models(
    filename: str,
    expected: Mapping[str, ModelContract],
    actual: Mapping[str, ModelContract],
    drifts: list[SchemaXrefDrift],
) -> None:
    for model_name in sorted(set(expected) - set(actual)):
        _add_drift(
            drifts,
            target=filename,
            kind="missing_model",
            symbol=model_name,
            expected=f"fields={sorted(expected[model_name].fields)}",
            actual="<missing>",
        )
    for model_name in sorted(set(actual) - set(expected)):
        _add_drift(
            drifts,
            target=filename,
            kind="extra_model",
            symbol=model_name,
            expected="<absent>",
            actual=f"fields={sorted(actual[model_name].fields)}",
        )
    for model_name in sorted(set(expected) & set(actual)):
        _compare_param_dicts(
            drifts,
            target=filename,
            prefix=model_name,
            expected_params=expected[model_name].fields,
            actual_params=actual[model_name].fields,
            check_types=True,
        )


def _compare_doc_tools(
    filename: str,
    expected: Mapping[str, ToolContract],
    actual: Mapping[str, ToolContract],
    drifts: list[SchemaXrefDrift],
) -> None:
    for tool_name in sorted(set(expected) - set(actual)):
        _add_drift(
            drifts,
            target=filename,
            kind="missing_tool",
            symbol=tool_name,
            expected=f"params={sorted(expected[tool_name].params)}",
            actual="<missing>",
        )
    for tool_name in sorted(set(actual) - set(expected)):
        _add_drift(
            drifts,
            target=filename,
            kind="extra_tool",
            symbol=tool_name,
            expected="<absent>",
            actual=f"params={sorted(actual[tool_name].params)}",
        )
    for tool_name in sorted(set(expected) & set(actual)):
        _compare_param_dicts(
            drifts,
            target=filename,
            prefix=f"mcp.{tool_name}",
            expected_params=expected[tool_name].params,
            actual_params=actual[tool_name].params,
            check_types=True,
        )


def _check_doc_prose_tokens(
    filename: str,
    raw_text: str,
    expected: CanonicalSchemaContract,
    drifts: list[SchemaXrefDrift],
) -> None:
    start_idx = raw_text.find(CONTRACT_START_MARKER)
    prose = raw_text[:start_idx] if start_idx != -1 else raw_text
    for tool_name in sorted(expected.mcp_tools):
        if tool_name not in prose:
            _add_drift(
                drifts,
                target=filename,
                kind="missing_doc_reference",
                symbol=f"tool:{tool_name}",
                expected=f"documented mention of '{tool_name}'",
                actual="<omitted from prose>",
            )
    for enum_name in ("QualityProfile", "TargetRenderer", "IRMode"):
        for val in expected.enums.get(enum_name, ()):
            if val not in prose:
                _add_drift(
                    drifts,
                    target=filename,
                    kind="missing_doc_enum_value",
                    symbol=f"{enum_name}.{val}",
                    expected=f"documented enum value '{val}'",
                    actual="<omitted from prose>",
                )


def _validate_single_doc(
    repo_root: Path,
    filename: str,
    expected: CanonicalSchemaContract,
    drifts: list[SchemaXrefDrift],
) -> None:
    doc_path = repo_root / filename
    if not doc_path.is_file():
        _add_drift(
            drifts,
            target=filename,
            kind="missing_file",
            symbol=filename,
            expected=f"existing file at {doc_path}",
            actual="<missing>",
        )
        return
    raw_text = doc_path.read_text(encoding="utf-8")
    parsed_contract, parse_err = _extract_doc_contract(raw_text)
    if parsed_contract is None:
        _add_drift(
            drifts,
            target=filename,
            kind="missing_contract",
            symbol=filename,
            expected="valid JSON schema contract block",
            actual=parse_err,
        )
        return
    _compare_doc_enums(filename, expected.enums, parsed_contract.enums, drifts)
    _compare_doc_models(filename, expected.models, parsed_contract.models, drifts)
    _compare_doc_tools(filename, expected.mcp_tools, parsed_contract.mcp_tools, drifts)
    _check_doc_prose_tokens(filename, raw_text, expected, drifts)


def run_schema_xref_check(
    repo_root: Path,
    *,
    mcp_server: FastMCP | None = None,
) -> SchemaXrefReport:
    """Validate zero drift across Pydantic v2 schemas, FastMCP tools, and companion docs."""
    resolved_root = repo_root.resolve()
    expected = build_canonical_schema_contract(mcp_server=mcp_server)
    drifts: list[SchemaXrefDrift] = []

    _check_mcp_to_model_parity(expected, drifts)
    for filename in COMPANION_DOC_FILES:
        _validate_single_doc(resolved_root, filename, expected, drifts)

    return SchemaXrefReport(
        passed=len(drifts) == 0,
        repo_root=str(resolved_root),
        checked_files=COMPANION_DOC_FILES,
        checked_models=tuple(expected.models),
        checked_enums=tuple(expected.enums),
        checked_tools=tuple(expected.mcp_tools),
        drift_count=len(drifts),
        drifts=tuple(drifts),
    )


def format_schema_xref_report(report: SchemaXrefReport) -> str:
    """Format a human-readable summary of a `SchemaXrefReport`."""
    if report.passed:
        return (
            f"schema-xref PASSED: 0 drift(s) across {len(report.checked_files)} doc(s), "
            f"{len(report.checked_models)} model(s), {len(report.checked_enums)} enum(s), "
            f"{len(report.checked_tools)} MCP tool(s)."
        )
    lines = [f"schema-xref FAILED ({report.drift_count} drift(s)):"]
    for item in report.drifts:
        lines.append(f"  - {item.message}")
    return "\n".join(lines)


schema_xref_app = typer.Typer(
    name="schema-xref",
    help="Cross-check Pydantic v2 schemas, FastMCP tools, SKILL.md, llms.txt, and llms-full.txt.",
    add_completion=False,
)


@schema_xref_app.callback(invoke_without_command=True)
def schema_xref_cmd(
    root: Annotated[
        Path,
        typer.Option("--root", "-r", help="Repository root containing SKILL.md and llms*.txt."),
    ] = Path("."),
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured SchemaXrefReport JSON."),
    ] = False,
) -> None:
    """Verify zero parameter, default, enum, or tool drift between schemas, MCP, and docs."""
    try:
        report = run_schema_xref_check(root)
    except (OSError, ValueError) as exc:
        typer.echo(f"Schema-Xref Usage Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    if output_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_schema_xref_report(report))

    if not report.passed:
        raise typer.Exit(code=EXIT_DRIFT)


def main() -> None:
    """Standalone CLI entrypoint for `schema-xref`."""
    schema_xref_app()


__all__ = [
    "COMPANION_DOC_FILES",
    "CONTRACT_END_MARKER",
    "CONTRACT_START_MARKER",
    "CanonicalSchemaContract",
    "ModelContract",
    "ParamContract",
    "SchemaXrefDrift",
    "SchemaXrefReport",
    "ToolContract",
    "build_canonical_schema_contract",
    "format_schema_xref_report",
    "main",
    "render_schema_contract_json",
    "run_schema_xref_check",
    "schema_xref_app",
    "schema_xref_cmd",
]
