"""End-to-end Hypothesis fuzz suite for the isolated MCP-only agent curation workflow."""

from __future__ import annotations

import asyncio
import hashlib
import json
import keyword
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mcp.types import CallToolResult, TextContent
from typer.testing import CliRunner

from archigram.domain.edit_trace import parse_edit_trace_json
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramVariant,
    DiagramViewSpec,
    IRMode,
    ReachabilityAssertion,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import EXIT_LINT_OR_DRIFT, EXIT_USAGE_ERROR, app
from archigram.entrypoints.cli.guardrails import (
    EXIT_VIOLATION as GUARDRAIL_EXIT_VIOLATION,
)
from archigram.entrypoints.cli.guardrails import (
    GuardrailViolationKind,
    evaluate_changed_paths,
    verify_svg_companion_hashes,
)
from archigram.entrypoints.cli.invariant_lock import (
    EXIT_VIOLATION as INVARIANT_EXIT_VIOLATION,
)
from archigram.entrypoints.cli.invariant_lock import (
    build_invariant_lock,
    check_invariants_not_weakened,
    check_spec_against_lockfile,
    write_invariant_lock,
)
from archigram.entrypoints.cli.pipeline import (
    compile_and_lint_pipeline,
    load_canonical_ir,
    sync_compiled_artifacts,
)
from archigram.entrypoints.mcp import (
    CurationMutationReport,
    McpSessionTraceRecorder,
    SourceDigestErrorResponse,
    SourceDigestResponse,
    create_isolated_mcp_server,
    get_session_edit_trace,
)

if TYPE_CHECKING:
    from archigram.entrypoints.mcp import FastMCP

_RUNNER = CliRunner()
_SETTINGS = settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.too_slow])
_PKG_NAME = st.from_regex(r"[a-z][a-z0-9_]{2,8}", fullmatch=True).filter(
    lambda name: not keyword.iskeyword(name) and name not in {"src", "docs", "test", "tests"}
)


def _write_python_package(ws_root: Path, pkg_name: str) -> Path:
    """Create a realistic multi-module Python package with zero .dot files on disk."""
    pkg_dir = ws_root / "src" / pkg_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {
        "__init__.py": f'"""Package {pkg_name}."""\n',
        "models.py": (
            "from __future__ import annotations\n\n"
            "from dataclasses import dataclass\n\n\n"
            "@dataclass(frozen=True)\n"
            "class Item:\n"
            "    item_id: str\n"
        ),
        "audit.py": (
            "from __future__ import annotations\n\n\n"
            "def emit(event: str) -> str:\n"
            '    return f"audit:{event}"\n'
        ),
        "repository.py": (
            "from __future__ import annotations\n\n"
            f"from {pkg_name}.models import Item\n\n"
            "_STORE: dict[str, Item] = {}\n\n\n"
            "def save(item: Item) -> Item:\n"
            "    _STORE[item.item_id] = item\n"
            "    return item\n"
        ),
        "service.py": (
            "from __future__ import annotations\n\n"
            f"from {pkg_name} import audit, repository\n"
            f"from {pkg_name}.models import Item\n\n\n"
            "def process(req_id: str) -> Item:\n"
            "    item = Item(item_id=req_id)\n"
            "    saved = repository.save(item)\n"
            '    audit.emit(f"ok:{saved.item_id}")\n'
            "    return saved\n"
        ),
        "api.py": (
            "from __future__ import annotations\n\n"
            f"from {pkg_name} import service\n\n\n"
            "def handle_request(req_id: str) -> str:\n"
            "    return service.process(req_id).item_id\n"
        ),
    }
    for filename, source in files.items():
        (pkg_dir / filename).write_text(source, encoding="utf-8")
    return pkg_dir


def _build_locked_spec(pkg_name: str, renderer: TargetRenderer) -> CurationSpecV1:
    """Build a CurationSpecV1 with strict locked invariants for the generated package."""
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="request_flow",
                title=f"{pkg_name} request flow",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=renderer,
                diagram_variant=DiagramVariant.ARCHITECTURE,
                invariants=ViewInvariants(
                    protected_nodes=(
                        f"{pkg_name}.api",
                        f"{pkg_name}.repository",
                        f"{pkg_name}.models",
                    ),
                    require_reachability=(
                        ReachabilityAssertion(
                            from_node=f"{pkg_name}.api",
                            to_node=f"{pkg_name}.repository",
                            via_relations=("imports",),
                        ),
                        ReachabilityAssertion(
                            from_node=f"{pkg_name}.api.handle_request",
                            to_node=f"{pkg_name}.repository.save",
                            via_relations=("calls",),
                        ),
                    ),
                    forbid_new_cycles=True,
                    node_budget=BudgetRange(min_count=3, max_count=16),
                    edge_budget_max=30,
                    overflow_strategy="fail",
                ),
            ),
        )
    )


def _call_tool_text(server: FastMCP, name: str, arguments: dict[str, object]) -> str:
    result = asyncio.run(server.call_tool(name, arguments))
    assert isinstance(result, CallToolResult)
    assert not result.is_error
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def _failing_mutation_args(pkg_name: str, fail_mode: str) -> tuple[str, str]:
    if fail_mode == "drop_protected":
        return (
            "prune_leaves",
            json.dumps(
                {
                    "id": "drop_models",
                    "node_id_globs": [f"{pkg_name}.models.Item", f"{pkg_name}.models"],
                    "direction": "sink",
                }
            ),
        )
    if fail_mode == "sever_reachability":
        return (
            "bypass_vertices",
            json.dumps(
                {
                    "id": "sever_service",
                    "node_id_globs": [f"{pkg_name}.service"],
                    "preserve_edge_relations": ["calls"],
                }
            ),
        )
    return (
        "prune_leaves",
        json.dumps(
            {
                "id": "tamper_inv",
                "node_id_globs": [f"{pkg_name}.audit"],
                "protected_nodes": [],
            }
        ),
    )


def _repair_mutation_args(pkg_name: str, repair_mode: str) -> tuple[str, str]:
    if repair_mode == "prune_audit_leaf":
        return (
            "prune_leaves",
            json.dumps(
                {
                    "id": "prune_audit_stub",
                    "node_id_globs": [f"{pkg_name}.audit.emit", f"{pkg_name}.audit"],
                    "direction": "sink",
                }
            ),
        )
    return (
        "bypass_vertices",
        json.dumps(
            {
                "id": "bypass_service_safe",
                "node_id_globs": [f"{pkg_name}.service", f"{pkg_name}.service.process"],
                "preserve_edge_relations": ["imports", "calls"],
            }
        ),
    )


def _verify_compiled_svg_and_guardrails(
    pkg_dir: Path,
    spec_path: Path,
    ws_root: Path,
    pkg_name: str,
) -> None:
    """Verify compiled outputs pass `--check`, companion SVG hashes, and `.dot` guardrails."""
    observed_ir = load_canonical_ir(pkg_dir)
    persisted_spec = parse_curation_spec_yaml(spec_path.read_text(encoding="utf-8"))
    compilation = compile_and_lint_pipeline(observed_ir, persisted_spec)
    assert compilation.lint_report.passed

    out_dir = ws_root / "docs" / "diagrams"
    write_outcome = sync_compiled_artifacts(compilation, out_dir, check_only=False)
    assert write_outcome.is_clean
    assert len(write_outcome.written_files) == 1

    check_outcome = sync_compiled_artifacts(compilation, out_dir, check_only=True)
    assert check_outcome.is_clean
    assert not check_outcome.drifted_files
    assert not check_outcome.missing_files

    cli_ok = _RUNNER.invoke(
        app,
        ["apply", str(pkg_dir), "--spec", str(spec_path), "--out-dir", str(out_dir), "--check"],
    )
    assert cli_ok.exit_code == 0, cli_ok.output

    diagram_file = write_outcome.written_files[0]
    original_diagram = diagram_file.read_text(encoding="utf-8")
    diagram_file.write_text(f"{original_diagram}\n%% hand drift\n", encoding="utf-8")
    cli_drift = _RUNNER.invoke(
        app,
        ["apply", str(pkg_dir), "--spec", str(spec_path), "--out-dir", str(out_dir), "--check"],
    )
    assert cli_drift.exit_code == EXIT_LINT_OR_DRIFT
    diagram_file.write_text(original_diagram, encoding="utf-8")

    source_sha = hashlib.sha256(diagram_file.read_bytes()).hexdigest()
    svg_path = diagram_file.with_name(f"{diagram_file.name}.svg")
    svg_path.write_text(
        f"<!-- archigram-source-sha256: {source_sha} -->\n<svg></svg>\n",
        encoding="utf-8",
    )
    assert verify_svg_companion_hashes(out_dir, repo_root=ws_root).passed

    svg_path.write_text(
        f"<!-- archigram-source-sha256: {'0' * 64} -->\n<svg></svg>\n",
        encoding="utf-8",
    )
    bad_svg = verify_svg_companion_hashes(out_dir, repo_root=ws_root)
    assert not bad_svg.passed
    assert bad_svg.violations[0].kind is GuardrailViolationKind.SVG_HASH_MISMATCH

    blocked = evaluate_changed_paths(
        ["topology.dot", f"docs/diagrams/{diagram_file.name}"],
        repo_root=ws_root,
    )
    assert not blocked.passed
    kinds = {v.kind for v in blocked.violations}
    assert GuardrailViolationKind.DIRECT_DOT_EDIT in kinds
    assert GuardrailViolationKind.COMPILED_DIAGRAM_EDIT in kinds
    assert evaluate_changed_paths([f"src/{pkg_name}/service.py"], repo_root=ws_root).passed


def _run_mcp_curation_and_repair_loop(
    server: FastMCP,
    spec_path: Path,
    base_yaml: str,
    pkg_name: str,
    fail_mode: str,
    repair_mode: str,
) -> None:
    """Execute failing mutation (no write) followed by dry-run + persisted repair."""
    fail_op, fail_params = _failing_mutation_args(pkg_name, fail_mode)
    fail_rep = CurationMutationReport.model_validate_json(
        _call_tool_text(
            server,
            "mutate_curation_spec",
            {
                "spec_path": "",
                "view_id": "request_flow",
                "op": fail_op,
                "params_json": fail_params,
                "source_path": f"src/{pkg_name}",
                "dry_run": False,
            },
        )
    )
    assert not fail_rep.passed
    assert not fail_rep.persisted
    assert spec_path.read_text(encoding="utf-8") == base_yaml

    ok_op, ok_params = _repair_mutation_args(pkg_name, repair_mode)
    dry_rep = CurationMutationReport.model_validate_json(
        _call_tool_text(
            server,
            "mutate_curation_spec",
            {
                "spec_path": "docs/diagram-views.yaml",
                "view_id": "request_flow",
                "op": ok_op,
                "params_json": ok_params,
                "source_path": f"src/{pkg_name}",
                "dry_run": True,
            },
        )
    )
    assert dry_rep.passed
    assert not dry_rep.persisted
    assert len(dry_rep.views) == 1
    assert spec_path.read_text(encoding="utf-8") == base_yaml

    write_rep = CurationMutationReport.model_validate_json(
        _call_tool_text(
            server,
            "mutate_curation_spec",
            {
                "spec_path": "docs/diagram-views.yaml",
                "view_id": "request_flow",
                "op": ok_op,
                "params_json": ok_params,
                "source_path": f"src/{pkg_name}",
                "dry_run": False,
            },
        )
    )
    assert write_rep.passed
    assert write_rep.persisted


@_SETTINGS
@given(
    pkg_name=_PKG_NAME,
    renderer=st.sampled_from([TargetRenderer.MERMAID, TargetRenderer.D2]),
    include_trace=st.booleans(),
    fail_mode=st.sampled_from(["drop_protected", "sever_reachability", "tamper_invariants"]),
    repair_mode=st.sampled_from(["prune_audit_leaf", "bypass_service_all_relations"]),
)
def test_isolated_mcp_end_to_end_curation_repair_and_guardrails(
    pkg_name: str,
    renderer: TargetRenderer,
    include_trace: bool,
    fail_mode: str,
    repair_mode: str,
) -> None:
    """Exercise MCP-only workflow: extract -> fail -> repair -> lock check -> apply --check."""
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        pkg_dir = _write_python_package(ws_root, pkg_name)
        assert not list(ws_root.rglob("*.dot"))

        base_spec = _build_locked_spec(pkg_name, renderer)
        base_yaml = dump_curation_spec_yaml(base_spec)
        spec_path = ws_root / "docs" / "diagram-views.yaml"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(base_yaml, encoding="utf-8")
        lock_path = ws_root / "docs" / "diagram-views.invariants.lock.json"
        baseline_lock = write_invariant_lock(base_spec, lock_path)

        recorder = McpSessionTraceRecorder()
        server = create_isolated_mcp_server(
            allowed_roots=(ws_root,),
            default_spec_path=spec_path,
            include_edit_trace_tool=include_trace,
            recorder=recorder,
        )
        tools = {tool.name for tool in asyncio.run(server.list_tools())}
        expected_tools = {"archigram_project", "inspect_source_digest", "mutate_curation_spec"}
        if include_trace:
            expected_tools.add("get_session_edit_trace")
        assert tools == expected_tools

        escape_digest = SourceDigestErrorResponse.model_validate_json(
            _call_tool_text(server, "inspect_source_digest", {"source_path": "../outside.py"})
        )
        assert not escape_digest.passed

        digest_json = _call_tool_text(
            server,
            "inspect_source_digest",
            {"source_path": f"src/{pkg_name}", "max_tokens": 3200},
        )
        digest = SourceDigestResponse.model_validate_json(digest_json)
        assert digest.passed
        assert digest.ir_mode == "structural_graph"
        assert digest.source_path == f"src/{pkg_name}"
        assert len(digest_json) <= 9_600

        _run_mcp_curation_and_repair_loop(
            server, spec_path, base_yaml, pkg_name, fail_mode, repair_mode
        )

        persisted_spec = parse_curation_spec_yaml(spec_path.read_text(encoding="utf-8"))
        assert check_invariants_not_weakened(base_spec, persisted_spec).passed
        assert check_spec_against_lockfile(lock_path, spec_path).passed
        assert build_invariant_lock(persisted_spec).contract_sha256 == baseline_lock.contract_sha256

        _verify_compiled_svg_and_guardrails(pkg_dir, spec_path, ws_root, pkg_name)
        assert not list(ws_root.rglob("*.dot"))

        raw_trace = (
            _call_tool_text(server, "get_session_edit_trace", {"session_id": "default"})
            if include_trace
            else get_session_edit_trace("default", recorder=recorder)
        )
        trace = parse_edit_trace_json(raw_trace)
        assert trace.total_turns >= 3
        assert trace.rejected_step_count >= 1
        assert trace.accepted_step_count >= 1
        assert any(step.triggered_by_step_id is not None for step in trace.steps)


@_SETTINGS
@given(
    pkg_name=_PKG_NAME,
    bad_spec=st.sampled_from(["../escape.yaml", "raw.dot", "diagram.mmd", "diagram.svg"]),
    raised_budget=st.integers(min_value=17, max_value=40),
)
def test_cli_invariants_guardrails_and_mcp_allowlist_enforcement(
    pkg_name: str,
    bad_spec: str,
    raised_budget: int,
) -> None:
    """CLI invariants check, guardrails check-paths, and `archigram mcp` enforce boundaries."""
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        _write_python_package(ws_root, pkg_name)
        base_spec = _build_locked_spec(pkg_name, TargetRenderer.MERMAID)

        spec_path = ws_root / "docs" / "diagram-views.yaml"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(dump_curation_spec_yaml(base_spec), encoding="utf-8")
        lock_path = ws_root / "docs" / "diagram-views.invariants.lock.json"

        lock_res = _RUNNER.invoke(
            app,
            ["invariants", "lock", str(spec_path), "--out", str(lock_path)],
        )
        assert lock_res.exit_code == 0, lock_res.output

        ok_res = _RUNNER.invoke(
            app,
            ["invariants", "check", str(spec_path), "--lock", str(lock_path)],
        )
        assert ok_res.exit_code == 0, ok_res.output

        weak_view = base_spec.views[0].model_copy(
            update={
                "invariants": base_spec.views[0].invariants.model_copy(
                    update={"node_budget": BudgetRange(min_count=3, max_count=raised_budget)}
                )
            }
        )
        weak_spec = base_spec.model_copy(update={"views": (weak_view,)})
        weak_path = ws_root / "docs" / "weak-views.yaml"
        weak_path.write_text(dump_curation_spec_yaml(weak_spec), encoding="utf-8")

        weak_res = _RUNNER.invoke(
            app,
            ["invariants", "check", str(weak_path), "--lock", str(lock_path)],
        )
        assert weak_res.exit_code == INVARIANT_EXIT_VIOLATION

        override_res = _RUNNER.invoke(
            app,
            ["invariants", "check", str(weak_path), "--lock", str(lock_path), "--allow-weaken"],
        )
        assert override_res.exit_code == 0, override_res.output

        dot_check = _RUNNER.invoke(
            app,
            ["guardrails", "check-paths", "--repo-root", str(ws_root), "docs/raw.dot"],
        )
        assert dot_check.exit_code == GUARDRAIL_EXIT_VIOLATION

        py_check = _RUNNER.invoke(
            app,
            ["guardrails", "check-paths", "--repo-root", str(ws_root), f"src/{pkg_name}/api.py"],
        )
        assert py_check.exit_code == 0, py_check.output

        mcp_bad = _RUNNER.invoke(
            app,
            ["mcp", "--source-root", str(ws_root), "--spec", bad_spec],
        )
        assert mcp_bad.exit_code == EXIT_USAGE_ERROR
