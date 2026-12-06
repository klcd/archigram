"""Hypothesis fuzz suite for stateful MCP projection, HTTP transport, & schema-xref."""

from __future__ import annotations

import asyncio
import shutil
import string
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mcp.server.mcpserver import MCPServer as FastMCP
from mcp.types import CallToolResult, TextContent
from starlette.applications import Starlette
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import (
    ClassMember,
    EdgeRelation,
    EventStatus,
    InteractionTraceIR,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
    SyncKind,
    TraceEvent,
    TraceParticipant,
)
from archigram.entrypoints.cli.app import EXIT_LINT_OR_DRIFT, app
from archigram.entrypoints.cli.schema_xref import SchemaXrefReport, run_schema_xref_check
from archigram.entrypoints.mcp import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    McpTransport,
    ProjectedGraphResponse,
    StatefulMcpSessionStore,
    build_mcp_http_app,
    build_mcp_server,
    create_isolated_mcp_server,
    create_mcp_server,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNNER = CliRunner()
_SETTINGS = settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="fuzz_stateful_mcp",
    input_sha256="c" * 64,
)
_TOKEN = st.text(
    alphabet=string.ascii_lowercase + string.digits,
    min_size=3,
    max_size=8,
).filter(lambda s: s[0].isalpha())


def _build_multi_container_ir(
    graph_id: str,
    prefix: str,
    container_count: int,
    members_per_container: int,
) -> StructuralGraphIR:
    nodes: dict[str, IRNode] = {}
    ordered_syms: list[str] = []
    for c_idx in range(container_count):
        cid = f"{prefix}.mod_{c_idx}"
        for m_idx in range(members_per_container):
            sym_id = f"{cid}.fn_{m_idx}"
            ordered_syms.append(sym_id)
            nodes[sym_id] = IRNode(
                symbol_id=sym_id,
                label=f"Fn {c_idx}.{m_idx}",
                kind=NodeKind.FUNCTION if m_idx > 0 else NodeKind.SERVICE,
                members=(ClassMember(name=f"fn_{m_idx}", signature=f"fn_{m_idx}(x: str) -> int"),),
                provenance=_STAMP,
            )

    edges: list[IREdge] = []
    for idx in range(len(ordered_syms) - 1):
        rel = EdgeRelation.CALLS if idx % 2 == 0 else EdgeRelation.IMPORTS
        edges.append(
            IREdge(
                edge_id=f"e_{idx}",
                source=ordered_syms[idx],
                target=ordered_syms[idx + 1],
                relation=rel,
                provenance=_STAMP,
            )
        )
    # Connect back to module_0 hub to give non-trivial PageRank distribution.
    if len(ordered_syms) > 4:
        edges.append(
            IREdge(
                edge_id="e_hub_back",
                source=ordered_syms[-1],
                target=ordered_syms[0],
                relation=EdgeRelation.CALLS,
                provenance=_STAMP,
            )
        )
    return StructuralGraphIR(graph_id=graph_id, nodes=nodes, edges=tuple(edges))


def _build_concurrent_trace_ir(trace_id: str, branch_count: int) -> InteractionTraceIR:
    participants = {
        "gateway": TraceParticipant(
            participant_id="gateway",
            symbol_id="svc.gateway",
            label="Gateway",
            kind=NodeKind.SERVICE,
            provenance=_STAMP,
        ),
        "worker": TraceParticipant(
            participant_id="worker",
            symbol_id="svc.worker",
            label="Worker",
            kind=NodeKind.SERVICE,
            provenance=_STAMP,
        ),
        "store": TraceParticipant(
            participant_id="store",
            symbol_id="db.store",
            label="Store",
            kind=NodeKind.DATABASE,
            provenance=_STAMP,
        ),
    }
    events: dict[str, TraceEvent] = {
        "ev_root": TraceEvent(
            event_id="ev_root",
            caller_id="gateway",
            callee_id="worker",
            signature="dispatch()",
            clock_domain_id="clk_main",
            start_ns=100,
            end_ns=1000,
            sync_kind=SyncKind.SYNC,
            status=EventStatus.OK,
            provenance=_STAMP,
        )
    }
    branch_ids: list[str] = []
    for idx in range(branch_count):
        eid = f"ev_par_{idx}"
        branch_ids.append(eid)
        events[eid] = TraceEvent(
            event_id=eid,
            caller_id="worker",
            callee_id="store",
            signature=f"write_{idx}()",
            parent_event_id="ev_root",
            clock_domain_id="clk_main",
            start_ns=200 + idx * 10,
            end_ns=600 + idx * 10,
            sync_kind=SyncKind.FORK_JOIN_BRANCH,
            status=EventStatus.OK,
            provenance=_STAMP,
        )
    events["ev_join"] = TraceEvent(
        event_id="ev_join",
        caller_id="gateway",
        callee_id="store",
        signature="commit()",
        causal_links=tuple(branch_ids),
        clock_domain_id="clk_main",
        start_ns=700,
        end_ns=950,
        sync_kind=SyncKind.SYNC,
        status=EventStatus.OK,
        provenance=_STAMP,
    )
    return InteractionTraceIR(trace_id=trace_id, participants=participants, events=events)


def _call_project(server: FastMCP, args: dict[str, object]) -> ProjectedGraphResponse:
    res = asyncio.run(server.call_tool("archigram_project", args))
    assert isinstance(res, CallToolResult)
    assert not res.is_error
    block = res.content[0]
    assert isinstance(block, TextContent)
    return ProjectedGraphResponse.model_validate_json(block.text)


@st.composite
def _multi_container_strategy(draw: st.DrawFn) -> tuple[StructuralGraphIR, str]:
    graph_id = draw(_TOKEN)
    prefix = draw(_TOKEN)
    container_count = draw(st.integers(min_value=4, max_value=7))
    members_per = draw(st.integers(min_value=4, max_value=6))
    return _build_multi_container_ir(graph_id, prefix, container_count, members_per), prefix


@_SETTINGS
@given(
    ir_and_prefix=_multi_container_strategy(),
    depth=st.integers(min_value=0, max_value=3),
    max_nodes=st.sampled_from([8, 10, 12, 16]),
    use_scope=st.booleans(),
)
def test_archigram_project_cached_determinism_core_budget_and_node_cards(
    ir_and_prefix: tuple[StructuralGraphIR, str],
    depth: int,
    max_nodes: int,
    use_scope: bool,
) -> None:
    """`archigram_project` enforces max_nodes, 8-12 core defaults, Node Cards & cache hits."""
    ir, prefix = ir_and_prefix
    total_nodes = len(ir.nodes)
    with tempfile.TemporaryDirectory() as tmp_dir:
        ws_root = Path(tmp_dir).resolve()
        ir_path = ws_root / "graph.ir.json"
        ir_path.write_text(ir.model_dump_json(), encoding="utf-8")

        store = StatefulMcpSessionStore()
        server = create_isolated_mcp_server(allowed_roots=(ws_root,), session_store=store)

        first = _call_project(
            server,
            {"source_path": "graph.ir.json", "max_nodes": max_nodes, "depth": depth},
        )
        assert first.passed
        assert first.provenance is not None
        assert not first.provenance.cached
        assert first.provenance.raw_node_count == total_nodes
        assert len(first.nodes) <= max_nodes
        if total_nodes > max_nodes:
            assert 8 <= len(first.nodes) <= 12
        assert first.node_cards
        hidden_union = {hid for card in first.node_cards for hid in card.hidden_member_ids}
        focused_ids = {n.node_id for n in first.nodes}
        assert hidden_union.isdisjoint(focused_ids)
        assert len(focused_ids) + len(hidden_union) <= total_nodes

        scope_val = f"{prefix}.mod_1.*" if use_scope else f"{prefix}.mod_0"
        second = _call_project(
            server,
            {
                "source_path": "graph.ir.json",
                "scope": scope_val,
                "depth": depth,
                "max_nodes": max_nodes,
            },
        )
        assert second.passed
        assert second.provenance is not None
        assert second.provenance.cached
        assert second.provenance.ir_digest_sha256 == first.provenance.ir_digest_sha256
        assert len(second.nodes) <= max_nodes

        repeat = _call_project(
            server,
            {
                "source_path": "graph.ir.json",
                "scope": scope_val,
                "depth": depth,
                "max_nodes": max_nodes,
            },
        )
        assert repeat == second


@_SETTINGS
@given(
    trace_id=_TOKEN,
    branch_count=st.integers(min_value=2, max_value=6),
    bad_path=st.sampled_from(["../outside.json", "missing.ir.json", "bad\x00.json"]),
)
def test_archigram_project_trace_sp_poset_and_allowlist_errors(
    trace_id: str,
    branch_count: int,
    bad_path: str,
) -> None:
    """`archigram_project` computes SPPosetSummary on traces and blocks unsafe paths."""
    trace_ir = _build_concurrent_trace_ir(trace_id, branch_count)
    with tempfile.TemporaryDirectory() as tmp_dir:
        ws_root = Path(tmp_dir).resolve()
        trace_path = ws_root / "trace.ir.json"
        trace_path.write_text(trace_ir.model_dump_json(), encoding="utf-8")

        server = create_isolated_mcp_server(allowed_roots=(ws_root,))
        cold = _call_project(server, {"source_path": "trace.ir.json", "max_nodes": 12})
        assert cold.passed
        assert cold.sp_poset is not None
        assert cold.sp_poset.total_events == len(trace_ir.events)
        assert cold.sp_poset.parallel_modules >= 1
        assert cold.sp_poset.max_parallel_width >= branch_count
        assert cold.provenance is not None
        assert not cold.provenance.cached

        warm = _call_project(server, {"source_path": "trace.ir.json", "max_nodes": 12})
        assert warm.passed
        assert warm.provenance is not None
        assert warm.provenance.cached
        assert warm.sp_poset == cold.sp_poset

        err = _call_project(server, {"source_path": bad_path, "max_nodes": 12})
        assert not err.passed
        assert err.error_code in {"SOURCE_NOT_FOUND", "SOURCE_EXTRACTION_REJECTED"}


def _verify_cli_http_dispatch(transport: McpTransport, serve_flag: bool, port: int) -> None:
    captured: dict[str, object] = {}

    def _fake_http_runner(
        *,
        isolated: bool,
        include_edit_trace_tool: bool,
        transport: McpTransport,
        host: str,
        port: int,
        config: object,
    ) -> None:
        captured["isolated"] = isolated
        captured["include_edit_trace_tool"] = include_edit_trace_tool
        captured["transport"] = transport
        captured["host"] = host
        captured["port"] = port
        captured["config"] = config

    import archigram.entrypoints.mcp as mcp_pkg

    orig_http_runner = mcp_pkg.run_mcp_server
    mcp_pkg.run_mcp_server = _fake_http_runner  # type: ignore[assignment]
    try:
        with tempfile.TemporaryDirectory() as ws_tmp:
            args = ["mcp", "--source-root", ws_tmp, "--host", DEFAULT_MCP_HOST, "--port", str(port)]
            if serve_flag:
                args.append("--serve")
                expected_transport = McpTransport.STREAMABLE_HTTP
            else:
                args.extend(["--transport", transport.value])
                expected_transport = transport
            res = _RUNNER.invoke(app, args)
    finally:
        mcp_pkg.run_mcp_server = orig_http_runner  # type: ignore[assignment]

    assert res.exit_code == 0, res.output
    assert captured["transport"] is expected_transport
    assert captured["host"] == DEFAULT_MCP_HOST
    assert captured["port"] == port


@_SETTINGS
@given(
    transport=st.sampled_from([McpTransport.STREAMABLE_HTTP, McpTransport.SSE]),
    serve_flag=st.booleans(),
    port=st.integers(min_value=8000, max_value=9500),
)
def test_mcp_http_asgi_apps_and_cli_serve_wiring(
    transport: McpTransport,
    serve_flag: bool,
    port: int,
) -> None:
    """HTTP transports build Starlette ASGI apps and CLI `--serve` wires `run_mcp_server`."""
    assert DEFAULT_MCP_HOST == "127.0.0.1"
    assert DEFAULT_MCP_PORT == 8765

    default_tools = {t.name for t in asyncio.run(create_mcp_server().list_tools())}
    assert default_tools == {"get_ir_digest", "validate_curation_spec", "preview_curated_views"}

    server = build_mcp_server(isolated=True)
    iso_tools = {t.name for t in asyncio.run(server.list_tools())}
    assert {"archigram_project", "inspect_source_digest", "mutate_curation_spec"} <= iso_tools

    asgi_app = build_mcp_http_app(server, transport=transport, host=DEFAULT_MCP_HOST)
    assert isinstance(asgi_app, Starlette)
    assert len(asgi_app.routes) >= 1

    with pytest.raises(ValueError):
        build_mcp_http_app(server, transport=McpTransport.STDIO)

    help_res = _RUNNER.invoke(app, ["mcp", "--help"], env={"COLUMNS": "200"})
    assert help_res.exit_code == 0
    for flag in ("--serve", "--transport", "--host", "--port"):
        assert flag in help_res.stdout

    _verify_cli_http_dispatch(transport, serve_flag, port)


def _inject_synthetic_drift(tmp_root: Path, doc_name: str, drift_mode: str) -> None:
    doc_path = tmp_root / doc_name
    text = doc_path.read_text(encoding="utf-8")
    if drift_mode == "missing_doc_file":
        doc_path.unlink()
        return
    if drift_mode == "remove_enum_html":
        text = text.replace('"html"', '"svg_drift"')
    elif drift_mode == "mutate_quality_enum":
        text = text.replace('"strict"', '"hard_strict"')
    elif drift_mode == "mutate_max_nodes_default":
        text = text.replace('"default": 12,', '"default": 25,')
    elif drift_mode == "drop_mcp_tool":
        text = text.replace("archigram_project", "archigram_legacy_missing")
    elif drift_mode == "extra_param":
        marker = '"session_id": {'
        text = text.replace(
            marker,
            '"rogue_extra": {"alias": null, "default": 1, "has_default": true, '
            '"required": false, "type": "integer"},\n        ' + marker,
            1,
        )
    doc_path.write_text(text, encoding="utf-8")


@_SETTINGS
@given(
    doc_name=st.sampled_from(["SKILL.md", "llms.txt", "llms-full.txt"]),
    drift_mode=st.sampled_from(
        [
            "missing_doc_file",
            "remove_enum_html",
            "mutate_quality_enum",
            "mutate_max_nodes_default",
            "drop_mcp_tool",
            "extra_param",
        ]
    ),
)
def test_schema_xref_passes_clean_and_fails_on_synthetic_drift(
    doc_name: str,
    drift_mode: str,
) -> None:
    """`schema-xref` passes on repo root and fails cleanly (exit 1) on any synthetic drift."""
    clean_report = run_schema_xref_check(_REPO_ROOT)
    assert clean_report.passed, clean_report.drifts
    assert clean_report.drift_count == 0

    cli_clean = _RUNNER.invoke(app, ["schema-xref", "--root", str(_REPO_ROOT), "--json"])
    assert cli_clean.exit_code == 0, cli_clean.output
    parsed_clean = SchemaXrefReport.model_validate_json(cli_clean.stdout)
    assert parsed_clean.passed

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir).resolve()
        for fname in ("SKILL.md", "llms.txt", "llms-full.txt"):
            shutil.copy2(_REPO_ROOT / fname, tmp_root / fname)

        _inject_synthetic_drift(tmp_root, doc_name, drift_mode)
        drifted_report = run_schema_xref_check(tmp_root)
        assert not drifted_report.passed
        assert drifted_report.drift_count >= 1
        assert any(d.target == doc_name for d in drifted_report.drifts)

        cli_drift = _RUNNER.invoke(app, ["schema-xref", "--root", str(tmp_root), "--json"])
        assert cli_drift.exit_code == EXIT_LINT_OR_DRIFT
        parsed_drift = SchemaXrefReport.model_validate_json(cli_drift.stdout)
        assert not parsed_drift.passed
        assert parsed_drift.drift_count >= 1

    # Also verify synthetic MCP server tool drift triggers non-zero failure.
    empty_mcp = FastMCP("drifted")
    mcp_drift = run_schema_xref_check(_REPO_ROOT, mcp_server=empty_mcp)
    assert not mcp_drift.passed
    assert any(d.kind == "missing_tool" for d in mcp_drift.drifts)
