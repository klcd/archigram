"""Hypothesis property-based fuzz suite for isolated MCP mode, allowlist, and `archigram mcp`."""

from __future__ import annotations

import asyncio
import json
import string
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.types import CallToolResult, TextContent
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.edit_trace import parse_edit_trace_json
from archigram.domain.ir import (
    EdgeRelation,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
)
from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import EXIT_USAGE_ERROR, app
from archigram.entrypoints.mcp import (
    CurationMutationReport,
    CurationMutationRequest,
    IsolatedMcpConfig,
    McpSessionTraceRecorder,
    SourceDigestErrorResponse,
    SourceDigestResponse,
    apply_curation_rule_op,
    create_isolated_mcp_server,
    create_mcp_server,
    get_session_edit_trace,
    inspect_source_digest,
    resolve_allowlisted_path,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="fuzz_mcp_isolated_curation",
    input_sha256="f" * 64,
)
_TOKEN = st.text(
    alphabet=string.ascii_lowercase + string.digits,
    min_size=3,
    max_size=10,
).filter(lambda s: s[0].isalpha())


def _build_layered_ir(
    graph_id: str, root_tok: str, mid_tok: str, sink_tok: str
) -> tuple[StructuralGraphIR, str, str, str]:
    root_id = f"svc.root.{root_tok}"
    mid_id = f"svc.mid.{mid_tok}"
    sink_id = f"svc.sink.{sink_tok}"
    nodes = {
        sym: IRNode(symbol_id=sym, label=f"Node {sym}", kind=NodeKind.SERVICE, provenance=_STAMP)
        for sym in (root_id, mid_id, sink_id)
    }
    edges = (
        IREdge(
            edge_id="e0",
            source=root_id,
            target=mid_id,
            relation=EdgeRelation.CALLS,
            provenance=_STAMP,
        ),
        IREdge(
            edge_id="e1",
            source=mid_id,
            target=sink_id,
            relation=EdgeRelation.CALLS,
            provenance=_STAMP,
        ),
    )
    return StructuralGraphIR(graph_id=graph_id, nodes=nodes, edges=edges), root_id, mid_id, sink_id


@st.composite
def _layered_ir_strategy(draw: st.DrawFn) -> tuple[StructuralGraphIR, str, str, str]:
    return _build_layered_ir(draw(_TOKEN), draw(_TOKEN), draw(_TOKEN), draw(_TOKEN))


def _base_spec(root_id: str, renderer: TargetRenderer) -> CurationSpecV1:
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="arch_view",
                title="Architecture View",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=renderer,
                invariants=ViewInvariants(
                    protected_nodes=(root_id,),
                    node_budget=BudgetRange(min_count=1, max_count=20),
                    edge_budget_max=30,
                ),
            ),
        )
    )


def _extract_tool_text(result: object) -> str:
    assert isinstance(result, CallToolResult)
    assert not result.is_error
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


@settings(max_examples=25, deadline=None)
@given(
    rel_name=_TOKEN,
    bad_suffix=st.sampled_from([".dot", ".gv", ".mmd", ".d2", ".puml", ".c4", ".svg"]),
    traversal_prefix=st.sampled_from(["..", "../outside", "sub/../../escape"]),
)
def test_allowlist_rejects_traversal_symlink_escape_and_diagram_writes(
    rel_name: str,
    bad_suffix: str,
    traversal_prefix: str,
) -> None:
    """Path traversal, escaping symlinks, and direct diagram file suffixes are always blocked."""
    with tempfile.TemporaryDirectory() as ws_tmp, tempfile.TemporaryDirectory() as ext_tmp:
        ws_root = Path(ws_tmp).resolve()
        ext_root = Path(ext_tmp).resolve()
        outside_file = ext_root / f"{rel_name}.ir.json"
        outside_file.write_text("{}", encoding="utf-8")

        escape_link = ws_root / f"link_{rel_name}.ir.json"
        escape_link.symlink_to(outside_file)
        broken_link = ws_root / f"broken_{rel_name}.yaml"
        broken_link.symlink_to(ext_root / "missing.yaml")

        for bad_candidate in (
            f"{traversal_prefix}/{rel_name}.ir.json",
            str(outside_file),
            str(escape_link),
            str(broken_link),
            f"{rel_name}\x00.json",
            "   ",
        ):
            with pytest.raises(ValueError):
                resolve_allowlisted_path(bad_candidate, (ws_root,), must_exist=False)

        diagram_target = ws_root / f"{rel_name}{bad_suffix}"
        diagram_target.write_text("digraph G {}", encoding="utf-8")
        with pytest.raises(ValueError):
            resolve_allowlisted_path(
                diagram_target.name,
                (ws_root,),
                must_exist=True,
                allowed_suffixes=(".yaml", ".yml"),
            )

        err_digest = SourceDigestErrorResponse.model_validate_json(
            inspect_source_digest(escape_link.name, allowed_roots=(ws_root,))
        )
        assert not err_digest.passed
        assert err_digest.error_code == "SOURCE_EXTRACTION_REJECTED"

        server = create_isolated_mcp_server(allowed_roots=(ws_root,))
        mut_res = _extract_tool_text(
            asyncio.run(
                server.call_tool(
                    "mutate_curation_spec",
                    {
                        "spec_path": diagram_target.name,
                        "view_id": "arch_view",
                        "op": "prune_leaves",
                        "params_json": '{"id": "r1", "node_id_globs": ["svc.*"]}',
                        "dry_run": False,
                    },
                )
            )
        )
        mut_report = CurationMutationReport.model_validate_json(mut_res)
        assert not mut_report.passed
        assert not mut_report.persisted
        assert diagram_target.read_text(encoding="utf-8") == "digraph G {}"


@settings(max_examples=15, deadline=None)
@given(include_trace=st.booleans())
def test_server_factory_tool_registration_modes(include_trace: bool) -> None:
    """Default create_mcp_server keeps exact 3 tools; isolated mode registers server-side tools."""
    default_tools = {t.name for t in asyncio.run(create_mcp_server().list_tools())}
    assert default_tools == {"get_ir_digest", "validate_curation_spec", "preview_curated_views"}

    opt_in_tools = {
        t.name
        for t in asyncio.run(
            create_mcp_server(
                include_isolated_tools=True,
                include_edit_trace_tool=include_trace,
            ).list_tools()
        )
    }
    assert {
        "get_ir_digest",
        "validate_curation_spec",
        "preview_curated_views",
        "inspect_source_digest",
        "mutate_curation_spec",
    } <= opt_in_tools
    assert ("get_session_edit_trace" in opt_in_tools) is include_trace

    with tempfile.TemporaryDirectory() as ws_tmp:
        iso_server = create_isolated_mcp_server(
            allowed_roots=(ws_tmp,),
            include_edit_trace_tool=include_trace,
        )
        iso_tools = {t.name for t in asyncio.run(iso_server.list_tools())}
        expected_iso = {"archigram_project", "inspect_source_digest", "mutate_curation_spec"}
        if include_trace:
            expected_iso.add("get_session_edit_trace")
        assert iso_tools == expected_iso


@settings(max_examples=25, deadline=None)
@given(
    layered=_layered_ir_strategy(),
    max_tokens=st.integers(min_value=350, max_value=3800),
)
def test_inspect_source_digest_extracts_server_side_and_bounds_tokens(
    layered: tuple[StructuralGraphIR, str, str, str],
    max_tokens: int,
) -> None:
    """inspect_source_digest loads IR server-side without raw ir_json and bounds JSON size."""
    ir, root_id, _mid_id, _sink_id = layered
    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        ir_file = ws_root / "topology.ir.json"
        ir_file.write_text(ir.model_dump_json(), encoding="utf-8")

        recorder = McpSessionTraceRecorder()
        res_a = inspect_source_digest(
            "topology.ir.json",
            max_tokens=max_tokens,
            allowed_roots=(ws_root,),
            recorder=recorder,
            session_id="iso_s1",
        )
        res_b = inspect_source_digest(
            "topology.ir.json",
            max_tokens=max_tokens,
            allowed_roots=(ws_root,),
            recorder=recorder,
            session_id="iso_s1",
        )
        assert res_a == res_b
        assert len(res_a) <= min(12_000, max_tokens * 3)

        parsed = SourceDigestResponse.model_validate_json(res_a)
        assert parsed.passed
        assert parsed.source_path == "topology.ir.json"
        assert parsed.ir_mode == "structural_graph"
        assert "digraph" not in res_a

        trace = parse_edit_trace_json(get_session_edit_trace("iso_s1", recorder=recorder))
        assert root_id in trace.observed_symbols


@settings(max_examples=25, deadline=None)
@given(
    layered=_layered_ir_strategy(),
    bad_op=st.sampled_from(["set_invariants", "set_budget", "init_view", "write_dot", "unknown"]),
    inv_field=st.sampled_from(
        [
            "invariants",
            "protected_nodes",
            "preserve_reachability",
            "require_reachability",
            "forbid_new_cycles",
            "node_budget",
            "edge_budget_max",
            "overflow_strategy",
        ]
    ),
    extra_field=_TOKEN,
)
def test_mutate_curation_spec_rejects_extra_fields_and_invariant_tampering(
    layered: tuple[StructuralGraphIR, str, str, str],
    bad_op: str,
    inv_field: str,
    extra_field: str,
) -> None:
    """extra='forbid' unknown keys, forbidden ops, and invariant mutations never alter the spec."""
    ir, root_id, _mid_id, sink_id = layered
    spec = _base_spec(root_id, TargetRenderer.MERMAID)
    original_yaml = dump_curation_spec_yaml(spec)

    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        spec_file = ws_root / "diagram-views.yaml"
        spec_file.write_text(original_yaml, encoding="utf-8")
        ir_file = ws_root / "graph.ir.json"
        ir_file.write_text(ir.model_dump_json(), encoding="utf-8")

        recorder = McpSessionTraceRecorder()
        cfg = IsolatedMcpConfig(allowed_roots=(ws_root,), recorder=recorder, session_id="tamper")

        bad_op_rep = apply_curation_rule_op(
            CurationMutationRequest(
                spec_path="diagram-views.yaml",
                view_id="arch_view",
                op=bad_op,
                params_json="{}",
                source_path="graph.ir.json",
                dry_run=False,
            ),
            config=cfg,
        )
        assert not bad_op_rep.passed
        assert not bad_op_rep.persisted

        inv_payload = json.dumps(
            {
                "id": "r_prune",
                "node_id_globs": [sink_id],
                inv_field: [],
            }
        )
        inv_rep = apply_curation_rule_op(
            CurationMutationRequest(
                spec_path="diagram-views.yaml",
                view_id="arch_view",
                op="prune_leaves",
                params_json=inv_payload,
                source_path="graph.ir.json",
                dry_run=False,
            ),
            config=cfg,
        )
        assert not inv_rep.passed
        assert not inv_rep.persisted
        assert inv_rep.lint_report.diagnostics[0].code == "FORBIDDEN_INVARIANT_MUTATION"

        extra_payload = json.dumps(
            {
                "id": "r_prune",
                "node_id_globs": [sink_id],
                f"extra_{extra_field}": 123,
            }
        )
        extra_rep = apply_curation_rule_op(
            CurationMutationRequest(
                spec_path="diagram-views.yaml",
                view_id="arch_view",
                op="prune_leaves",
                params_json=extra_payload,
                source_path="graph.ir.json",
                dry_run=False,
            ),
            config=cfg,
        )
        assert not extra_rep.passed
        assert not extra_rep.persisted
        assert spec_file.read_text(encoding="utf-8") == original_yaml

        trace = parse_edit_trace_json(get_session_edit_trace("tamper", recorder=recorder))
        assert trace.rejected_step_count == 3


@settings(max_examples=25, deadline=None)
@given(
    layered=_layered_ir_strategy(),
    renderer=st.sampled_from([TargetRenderer.MERMAID, TargetRenderer.D2]),
    op_variant=st.sampled_from(["bypass_intermediate", "collapse_subgraphs", "set_scope"]),
)
def test_mutate_curation_spec_enforces_gates_before_persisting(
    layered: tuple[StructuralGraphIR, str, str, str],
    renderer: TargetRenderer,
    op_variant: str,
) -> None:
    """Gate 1-5 failures block disk writes; valid closed-world ops persist & preserve invariants."""
    ir, root_id, mid_id, sink_id = layered
    spec = _base_spec(root_id, renderer)
    original_yaml = dump_curation_spec_yaml(spec)

    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        spec_file = ws_root / "diagram-views.yaml"
        spec_file.write_text(original_yaml, encoding="utf-8")
        ir_file = ws_root / "graph.ir.json"
        ir_file.write_text(ir.model_dump_json(), encoding="utf-8")

        recorder = McpSessionTraceRecorder()
        server = create_isolated_mcp_server(
            allowed_roots=(ws_root,),
            default_spec_path=spec_file,
            recorder=recorder,
        )

        # Gate 2 failure (pruning internal bridge) must NOT persist even when dry_run=False
        bad_res = CurationMutationReport.model_validate_json(
            _extract_tool_text(
                asyncio.run(
                    server.call_tool(
                        "mutate_curation_spec",
                        {
                            "spec_path": "",
                            "view_id": "arch_view",
                            "op": "prune_leaves",
                            "params_json": json.dumps(
                                {"id": "bad_bridge", "node_id_globs": [mid_id], "direction": "sink"}
                            ),
                            "source_path": "graph.ir.json",
                            "dry_run": False,
                        },
                    )
                )
            )
        )
        assert not bad_res.passed
        assert not bad_res.persisted
        assert spec_file.read_text(encoding="utf-8") == original_yaml

        # Valid closed-world op in dry_run=True passes Gates 1-5 without modifying disk
        if op_variant == "bypass_intermediate":
            valid_params = json.dumps({"id": "bypass_mid", "node_id_globs": [mid_id]})
        elif op_variant == "collapse_subgraphs":
            valid_params = json.dumps(
                {
                    "id": "collapse_pair",
                    "target_node_id": "svc_cluster",
                    "label": "Service Cluster",
                    "member_globs": [mid_id, sink_id],
                }
            )
        else:
            valid_params = json.dumps(
                {
                    "mode": "k_hop_neighborhood",
                    "focal_nodes": [root_id],
                    "upstream_depth": 0,
                    "downstream_depth": 2,
                }
            )

        dry_res = CurationMutationReport.model_validate_json(
            _extract_tool_text(
                asyncio.run(
                    server.call_tool(
                        "mutate_curation_spec",
                        {
                            "spec_path": "diagram-views.yaml",
                            "view_id": "arch_view",
                            "op": op_variant,
                            "params_json": valid_params,
                            "source_path": "graph.ir.json",
                            "dry_run": True,
                        },
                    )
                )
            )
        )
        assert dry_res.passed
        assert not dry_res.persisted
        assert len(dry_res.views) == 1
        assert spec_file.read_text(encoding="utf-8") == original_yaml

        # dry_run=False persists only after Gates 1-5 pass and preserves invariants identically
        write_res = CurationMutationReport.model_validate_json(
            _extract_tool_text(
                asyncio.run(
                    server.call_tool(
                        "mutate_curation_spec",
                        {
                            "spec_path": "diagram-views.yaml",
                            "view_id": "arch_view",
                            "op": op_variant,
                            "params_json": valid_params,
                            "source_path": "graph.ir.json",
                            "dry_run": False,
                        },
                    )
                )
            )
        )
        assert write_res.passed
        assert write_res.persisted
        persisted_spec = parse_curation_spec_yaml(spec_file.read_text(encoding="utf-8"))
        assert persisted_spec.views[0].invariants == spec.views[0].invariants

        trace = parse_edit_trace_json(get_session_edit_trace("default", recorder=recorder))
        assert trace.total_turns == 3
        assert trace.rejected_step_count >= 1
        assert trace.accepted_step_count >= 1


@settings(max_examples=15, deadline=None)
@given(
    unsafe_spec=st.sampled_from(
        [
            "../outside.yaml",
            "diagram.dot",
            "diagram.mmd",
            "diagram.svg",
            "/etc/nonexistent_archigram_spec.yaml",
        ]
    ),
    isolated_flag=st.booleans(),
    trace_flag=st.booleans(),
)
def test_cli_mcp_help_allowlist_and_runner_wiring(
    unsafe_spec: str,
    isolated_flag: bool,
    trace_flag: bool,
) -> None:
    """`archigram mcp --help` works, unsafe `--spec` exits 2, and runner options propagate."""
    runner = CliRunner()
    help_res = runner.invoke(app, ["mcp", "--help"], env={"COLUMNS": "200"})
    assert help_res.exit_code == 0
    assert "--source-root" in help_res.stdout
    assert "--allowed-root" in help_res.stdout
    assert "--isolated" in help_res.stdout

    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        bad_res = runner.invoke(
            app,
            ["mcp", "--source-root", str(ws_root), "--spec", unsafe_spec],
        )
        assert bad_res.exit_code == EXIT_USAGE_ERROR

        valid_spec = ws_root / "views.yaml"
        valid_spec.write_text("schema_version: '1.0'\nviews: []\n", encoding="utf-8")

        captured: dict[str, object] = {}

        def _fake_runner(
            *,
            isolated: bool,
            include_edit_trace_tool: bool,
            allowed_roots: Sequence[Path],
            default_spec_path: Path | None,
            ir_loader: object,
        ) -> None:
            captured["isolated"] = isolated
            captured["include_edit_trace_tool"] = include_edit_trace_tool
            captured["allowed_roots"] = allowed_roots
            captured["default_spec_path"] = default_spec_path
            captured["ir_loader"] = ir_loader

        import archigram.entrypoints.mcp as mcp_pkg

        orig_runner = mcp_pkg.run_mcp_stdio_server
        mcp_pkg.run_mcp_stdio_server = _fake_runner  # type: ignore[assignment]
        try:
            args = [
                "mcp",
                "--source-root",
                str(ws_root),
                "--spec",
                str(valid_spec),
                "--isolated" if isolated_flag else "--no-isolated",
                "--include-edit-trace" if trace_flag else "--no-include-edit-trace",
            ]
            ok_res = runner.invoke(app, args)
        finally:
            mcp_pkg.run_mcp_stdio_server = orig_runner  # type: ignore[assignment]

        assert ok_res.exit_code == 0, ok_res.output
        assert captured["isolated"] is isolated_flag
        assert captured["include_edit_trace_tool"] is trace_flag
        assert captured["allowed_roots"] == (ws_root,)
        assert captured["default_spec_path"] == valid_spec
        assert callable(captured["ir_loader"])
