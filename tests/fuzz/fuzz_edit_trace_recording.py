"""Hypothesis fuzz suite for AgentEditTraceIR recording across propose, MCP, and curate."""

from __future__ import annotations

import asyncio
import json
import string
import tempfile
from dataclasses import dataclass
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.types import CallToolResult, TextContent
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.concurrency import PosetModuleKind
from archigram.domain.diagnostics import GateId, LintDiagnostic
from archigram.domain.edit_trace import (
    EditConflictKind,
    EditOperation,
    dump_edit_trace_json,
    parse_edit_trace_json,
    reconstruct_edit_order,
)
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
    KHopNeighborhoodScope,
    PruneLeavesRule,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
)
from archigram.entrypoints.cli.app import app
from archigram.entrypoints.cli.curate_cli import (
    delete_view_rule,
    set_view_budget,
    set_view_scope,
    upsert_view,
    upsert_view_rule,
)
from archigram.entrypoints.cli.pipeline import load_canonical_ir
from archigram.entrypoints.mcp import (
    McpSessionTraceRecorder,
    create_mcp_server,
    get_session_edit_trace,
    repair_curation_spec_from_diagnostics,
    run_propose_cli,
    run_propose_loop,
)

_STAMP = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="fuzz_edit_trace_recording",
    input_sha256="e" * 64,
)

_TOKEN = st.text(
    alphabet=string.ascii_lowercase + string.digits,
    min_size=3,
    max_size=8,
).filter(lambda s: s[0].isalpha())


@dataclass(frozen=True, slots=True)
class _LayeredGraphFixture:
    ir: StructuralGraphIR
    roots: tuple[str, ...]
    bridges: tuple[str, ...]
    sinks: tuple[str, ...]


@st.composite
def _layered_graph_strategy(draw: st.DrawFn) -> _LayeredGraphFixture:
    r_toks = draw(st.lists(_TOKEN, min_size=1, max_size=3, unique=True))
    b_toks = draw(st.lists(_TOKEN, min_size=1, max_size=3, unique=True))
    s_toks = draw(st.lists(_TOKEN, min_size=2, max_size=4, unique=True))

    roots = tuple(f"app.root.{t}" for t in r_toks)
    bridges = tuple(f"app.mid.{t}" for t in b_toks)
    sinks = tuple(f"app.leaf.{t}" for t in s_toks)

    nodes = {
        sym: IRNode(symbol_id=sym, label=sym, kind=NodeKind.SERVICE, provenance=_STAMP)
        for sym in (*roots, *bridges, *sinks)
    }
    edges: list[IREdge] = []
    idx = 0
    for b_idx, b_id in enumerate(bridges):
        r_id = roots[b_idx % len(roots)]
        edges.append(
            IREdge(
                edge_id=f"e_{idx}",
                source=r_id,
                target=b_id,
                relation=EdgeRelation.CALLS,
                provenance=_STAMP,
            )
        )
        idx += 1
        s_id = sinks[b_idx % len(sinks)]
        edges.append(
            IREdge(
                edge_id=f"e_{idx}",
                source=b_id,
                target=s_id,
                relation=EdgeRelation.CALLS,
                provenance=_STAMP,
            )
        )
        idx += 1
    for s_id in sinks[len(bridges) :]:
        edges.append(
            IREdge(
                edge_id=f"e_{idx}",
                source=bridges[0],
                target=s_id,
                relation=EdgeRelation.CALLS,
                provenance=_STAMP,
            )
        )
        idx += 1

    graph_id = draw(_TOKEN)
    return _LayeredGraphFixture(
        ir=StructuralGraphIR(graph_id=graph_id, nodes=nodes, edges=tuple(edges)),
        roots=roots,
        bridges=bridges,
        sinks=sinks,
    )


class _MultiViewRepairProposer:
    """Turn 1: view_a fails Gate 2 while view_b passes; Turn 2: repairs view_a only."""

    def __init__(self, fixture: _LayeredGraphFixture, renderer: TargetRenderer) -> None:
        self._fixture = fixture
        self._renderer = renderer

    def _valid_view_b(self) -> DiagramViewSpec:
        return DiagramViewSpec(
            id="view_b",
            title="View B",
            ir_mode=IRMode.STRUCTURAL_GRAPH,
            target_renderer=self._renderer,
            rules=(
                PruneLeavesRule(
                    id="prune_sink_b",
                    node_id_globs=(self._fixture.sinks[-1],),
                    direction="sink",
                ),
            ),
            invariants=ViewInvariants(
                protected_nodes=(self._fixture.roots[0],),
                node_budget=BudgetRange(min_count=1, max_count=40),
                edge_budget_max=80,
            ),
        )

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str:
        _ = digest_markdown
        if turn == 1:
            spec = CurationSpecV1(
                views=(
                    DiagramViewSpec(
                        id="view_a",
                        title="View A",
                        ir_mode=IRMode.STRUCTURAL_GRAPH,
                        target_renderer=self._renderer,
                        rules=(
                            PruneLeavesRule(
                                id="bad_bridge_prune",
                                node_id_globs=(self._fixture.bridges[0],),
                                direction="sink",
                            ),
                        ),
                        invariants=ViewInvariants(
                            protected_nodes=(self._fixture.roots[0],),
                            node_budget=BudgetRange(min_count=1, max_count=40),
                            edge_budget_max=80,
                        ),
                    ),
                    self._valid_view_b(),
                )
            )
            return dump_curation_spec_yaml(spec)

        assert prior_spec_yaml is not None
        assert any(d.gate is GateId.GATE_2_BOUNDARY_LEAF for d in diagnostics)
        repaired = repair_curation_spec_from_diagnostics(
            prior_spec_yaml, diagnostics, self._fixture.ir
        )
        return dump_curation_spec_yaml(repaired)


class _SchemaThenRecoverProposer:
    """Turn 1 emits invalid YAML schema; Turn 2 repairs into a valid baseline spec."""

    def __init__(self, ir: StructuralGraphIR) -> None:
        self._ir = ir

    def propose(
        self,
        digest_markdown: str,
        prior_spec_yaml: str | None,
        diagnostics: tuple[LintDiagnostic, ...],
        turn: int,
    ) -> str:
        _ = (digest_markdown, prior_spec_yaml, diagnostics)
        if turn == 1:
            return "schema_version: '9.9'\nbad_key: true\n"
        repaired = repair_curation_spec_from_diagnostics(None, (), self._ir)
        return dump_curation_spec_yaml(repaired)


@settings(max_examples=30, deadline=None)
@given(
    fixture=_layered_graph_strategy(),
    renderer=st.sampled_from([TargetRenderer.MERMAID, TargetRenderer.D2]),
)
def test_propose_loop_records_causal_edit_trace_across_turns(
    fixture: _LayeredGraphFixture,
    renderer: TargetRenderer,
) -> None:
    """run_propose_loop records deterministic causal repair steps and || / * SP-Poset groups."""
    proposer = _MultiViewRepairProposer(fixture, renderer)
    res_a = run_propose_loop(fixture.ir, proposer, max_turns=3)
    res_b = run_propose_loop(fixture.ir, proposer, max_turns=3)

    assert res_a.succeeded
    assert res_a.turns_used == 2
    assert res_a.edit_trace is not None
    assert res_b.edit_trace is not None

    json_a = dump_edit_trace_json(res_a.edit_trace)
    json_b = dump_edit_trace_json(res_b.edit_trace)
    assert json_a == json_b
    trace = parse_edit_trace_json(json_a)
    assert trace == res_a.edit_trace

    assert trace.total_turns == 2
    assert trace.rejected_step_count >= 1
    assert trace.accepted_step_count >= 2
    assert trace.root_group is not None
    assert trace.root_group.kind is PosetModuleKind.PARALLEL

    t1_bad = next(s for s in trace.steps if s.rule_id == "bad_bridge_prune" and s.turn == 1)
    assert not t1_bad.gate_report.accepted
    t2_repairs = [s for s in trace.steps if s.turn == 2 and s.view_id == "view_a"]
    assert t2_repairs
    assert all(s.triggered_by_step_id == t1_bad.step_id for s in t2_repairs)
    assert any(
        dep.conflict_kind is EditConflictKind.DIAGNOSTIC_REPAIR_CAUSALITY
        and dep.src_step_id == t1_bad.step_id
        for dep in trace.dependencies
    )

    order = reconstruct_edit_order(trace)
    view_b_steps = [s.step_id for s in trace.steps if s.view_id == "view_b"]
    for vb_sid in view_b_steps:
        for va_sid in (t1_bad.step_id, *(s.step_id for s in t2_repairs)):
            assert (vb_sid, va_sid) not in order
            assert (va_sid, vb_sid) not in order


@settings(max_examples=20, deadline=None)
@given(fixture=_layered_graph_strategy())
def test_propose_loop_records_schema_error_and_cli_edit_trace_out(
    fixture: _LayeredGraphFixture,
) -> None:
    """Schema parse errors are recorded as rejected steps and --edit-trace-out persists JSON."""
    res = run_propose_loop(fixture.ir, _SchemaThenRecoverProposer(fixture.ir), max_turns=3)
    assert res.succeeded
    assert res.turns_used == 2
    assert res.edit_trace is not None
    assert res.edit_trace.steps[0].turn == 1
    assert not res.edit_trace.steps[0].gate_report.accepted
    assert any(
        s.turn == 2 and s.triggered_by_step_id == res.edit_trace.steps[0].step_id
        for s in res.edit_trace.steps
    )

    runner = CliRunner()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ir_path = tmp_dir / "ir.json"
        spec_path = tmp_dir / "diagram-views.yaml"
        trace_path = tmp_dir / "nested" / "propose-trace.json"
        cli_trace_path = tmp_dir / "cli-trace.json"
        ir_path.write_text(fixture.ir.model_dump_json(), encoding="utf-8")

        exit_code = run_propose_cli(
            str(ir_path),
            str(spec_path),
            max_turns=3,
            ir_loader=load_canonical_ir,
            edit_trace_out=str(trace_path),
        )
        assert exit_code == 0
        assert spec_path.is_file()
        assert trace_path.is_file()
        parsed_trace = parse_edit_trace_json(trace_path.read_text(encoding="utf-8"))
        assert parsed_trace.accepted_step_count >= 1

        cli_res = runner.invoke(
            app,
            ["propose", str(ir_path), "--edit-trace-out", str(cli_trace_path)],
        )
        assert cli_res.exit_code == 0
        assert "views:" in cli_res.stdout
        assert cli_trace_path.is_file()
        cli_trace = parse_edit_trace_json(cli_trace_path.read_text(encoding="utf-8"))
        assert cli_trace == parsed_trace


@settings(max_examples=20, deadline=None)
@given(
    fixture=_layered_graph_strategy(),
    session_a=_TOKEN,
    session_b=_TOKEN,
)
def test_mcp_session_trace_recording_isolates_sessions_and_preserves_tools(
    fixture: _LayeredGraphFixture,
    session_a: str,
    session_b: str,
) -> None:
    """MCP server records session edit traces with SP-Poset groups while keeping tool outputs."""
    ir_json = fixture.ir.model_dump_json()

    default_server = create_mcp_server()
    default_tools = {t.name for t in asyncio.run(default_server.list_tools())}
    assert default_tools == {"get_ir_digest", "validate_curation_spec", "preview_curated_views"}

    recorder = McpSessionTraceRecorder()
    trace_server = create_mcp_server(include_edit_trace_tool=True, recorder=recorder)
    trace_tools = {t.name for t in asyncio.run(trace_server.list_tools())}
    assert "get_session_edit_trace" in trace_tools

    bad_spec = dump_curation_spec_yaml(
        CurationSpecV1(
            views=(
                DiagramViewSpec(
                    id="v_alpha",
                    title="Alpha",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.MERMAID,
                    rules=(
                        PruneLeavesRule(
                            id="bad_prune",
                            node_id_globs=(fixture.bridges[0],),
                            direction="sink",
                        ),
                    ),
                    invariants=ViewInvariants(
                        protected_nodes=(fixture.roots[0],),
                        node_budget=BudgetRange(min_count=1, max_count=40),
                        edge_budget_max=80,
                    ),
                ),
            )
        )
    )
    good_spec = dump_curation_spec_yaml(
        CurationSpecV1(
            views=(
                DiagramViewSpec(
                    id="v_alpha",
                    title="Alpha",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.MERMAID,
                    rules=(),
                    invariants=ViewInvariants(
                        protected_nodes=(fixture.roots[0],),
                        node_budget=BudgetRange(min_count=1, max_count=40),
                        edge_budget_max=80,
                    ),
                ),
                DiagramViewSpec(
                    id="v_beta",
                    title="Beta",
                    ir_mode=IRMode.STRUCTURAL_GRAPH,
                    target_renderer=TargetRenderer.D2,
                    rules=(
                        PruneLeavesRule(
                            id="ok_sink_prune",
                            node_id_globs=(fixture.sinks[-1],),
                            direction="sink",
                        ),
                    ),
                    invariants=ViewInvariants(
                        protected_nodes=(fixture.roots[0],),
                        node_budget=BudgetRange(min_count=1, max_count=40),
                        edge_budget_max=80,
                    ),
                ),
            )
        )
    )

    asyncio.run(
        trace_server.call_tool(
            "get_ir_digest", {"ir_json": ir_json, "max_tokens": 1800, "session_id": session_a}
        )
    )
    lint_bad = asyncio.run(
        trace_server.call_tool(
            "validate_curation_spec",
            {"ir_json": ir_json, "spec_yaml": bad_spec, "session_id": session_a},
        )
    )
    assert isinstance(lint_bad, CallToolResult)
    assert isinstance(lint_bad.content[0], TextContent)
    assert json.loads(lint_bad.content[0].text)["passed"] is False

    preview_ok = asyncio.run(
        trace_server.call_tool(
            "preview_curated_views",
            {"ir_json": ir_json, "spec_yaml": good_spec, "session_id": session_a},
        )
    )
    assert isinstance(preview_ok, CallToolResult)
    assert isinstance(preview_ok.content[0], TextContent)
    assert json.loads(preview_ok.content[0].text)["passed"] is True

    trace_call = asyncio.run(
        trace_server.call_tool("get_session_edit_trace", {"session_id": session_a})
    )
    assert isinstance(trace_call, CallToolResult)
    assert isinstance(trace_call.content[0], TextContent)
    trace_json_via_helper = get_session_edit_trace(session_a, recorder=recorder)
    assert trace_call.content[0].text == trace_json_via_helper

    parsed_trace = parse_edit_trace_json(trace_json_via_helper)
    assert parsed_trace.total_turns == 2
    assert parsed_trace.rejected_step_count >= 1
    assert parsed_trace.accepted_step_count >= 2
    assert parsed_trace.root_group is not None
    assert parsed_trace.root_group.kind is PosetModuleKind.PARALLEL

    if session_b != session_a:
        other_trace = parse_edit_trace_json(get_session_edit_trace(session_b, recorder=recorder))
        assert other_trace.steps == ()


@settings(max_examples=20, deadline=None)
@given(
    view_a=_TOKEN,
    view_b=_TOKEN,
    min_nodes=st.integers(min_value=1, max_value=3),
    extra_nodes=st.integers(min_value=3, max_value=12),
)
def test_curate_cli_records_multistep_sp_poset_edit_trace(
    view_a: str,
    view_b: str,
    min_nodes: int,
    extra_nodes: int,
) -> None:
    """Multi-step `archigram curate --edit-trace-out` builds an SP-Poset grouped edit trace."""
    v_a = f"va_{view_a}"
    v_b = f"vb_{view_b}"
    runner = CliRunner()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        spec_path = tmp_dir / "diagram-views.yaml"
        trace_path = tmp_dir / "curate-trace.json"

        cmds = [
            [
                "curate",
                "init",
                str(spec_path),
                "--view",
                v_a,
                "--title",
                "View A",
                "--edit-trace-out",
                str(trace_path),
            ],
            [
                "curate",
                "prune-leaves",
                str(spec_path),
                "--view",
                v_a,
                "--id",
                "r_prune_a",
                "--glob",
                "pkg.leaf.*",
                "--edit-trace-out",
                str(trace_path),
            ],
            [
                "curate",
                "budget",
                str(spec_path),
                "--view",
                v_a,
                "--min-nodes",
                str(min_nodes),
                "--max-nodes",
                str(min_nodes + extra_nodes),
                "--edit-trace-out",
                str(trace_path),
            ],
            [
                "curate",
                "init",
                str(spec_path),
                "--view",
                v_b,
                "--title",
                "View B",
                "--ir-mode",
                "interaction_trace",
                "--edit-trace-out",
                str(trace_path),
            ],
            [
                "curate",
                "trace-config",
                str(spec_path),
                "--view",
                v_b,
                "--max-depth",
                "4",
                "--edit-trace-out",
                str(trace_path),
            ],
        ]
        for args in cmds:
            res = runner.invoke(app, args)
            assert res.exit_code == 0, res.stdout

        # Also exercise delete-rule failure recording followed by valid scope + delete-rule
        bad_del = runner.invoke(
            app,
            [
                "curate",
                "delete-rule",
                str(spec_path),
                "--view",
                v_a,
                "--id",
                "nonexistent_rule",
                "--edit-trace-out",
                str(trace_path),
            ],
        )
        assert bad_del.exit_code == 2

        set_view_scope(
            spec_path,
            v_a,
            KHopNeighborhoodScope(focal_nodes=("pkg.core.entry",)),
            edit_trace_out=trace_path,
        )
        delete_view_rule(spec_path, v_a, "r_prune_a", edit_trace_out=trace_path)
        upsert_view(
            spec_path,
            DiagramViewSpec(
                id=v_b,
                title="View B Reset",
                ir_mode=IRMode.INTERACTION_TRACE,
                target_renderer=TargetRenderer.MERMAID,
            ),
            edit_trace_out=trace_path,
        )
        upsert_view_rule(
            spec_path,
            v_a,
            PruneLeavesRule(id="r_prune_a2", node_id_globs=("pkg.other.*",)),
            edit_trace_out=trace_path,
        )
        set_view_budget(
            spec_path,
            v_a,
            min_nodes,
            min_nodes + extra_nodes + 1,
            50,
            edit_trace_out=trace_path,
            allow_weaken=True,
        )

        trace = parse_edit_trace_json(trace_path.read_text(encoding="utf-8"))
        assert len(trace.steps) == 11
        assert trace.rejected_step_count == 1
        assert trace.accepted_step_count == 10
        assert trace.root_group is not None
        assert trace.root_group.kind is PosetModuleKind.PARALLEL
        assert len(trace.root_group.children) == 2

        failed_step = next(s for s in trace.steps if not s.gate_report.accepted)
        assert failed_step.operation is EditOperation.DELETE_RULE
        next_va = next(
            s for s in trace.steps if s.turn == failed_step.turn + 1 and s.view_id == v_a
        )
        assert next_va.triggered_by_step_id == failed_step.step_id
