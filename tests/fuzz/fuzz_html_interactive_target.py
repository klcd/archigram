"""Hypothesis property-based fuzz suite for the standalone offline interactive HTML+SVG target."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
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
    Visibility,
)
from archigram.entrypoints.cli.html_target import (
    HTML_BYTE_BUDGET,
    HtmlInteractiveEmitter,
    PinnedNodeAnchor,
    ThemeMode,
    compile_interactive_html,
    html_app,
    load_anchor_manifest,
    pinned_dom_id,
    render_interactive_html,
    save_anchor_manifest,
    write_interactive_html,
)
from archigram.ports.contracts import DiagramEmitterPort

_RUNNER = CliRunner()
_SETTINGS = settings(
    max_examples=35,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_PROV = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="fuzz_html_target",
    input_sha256="deadbeef",
)
_XSS_PAYLOADS = (
    "</script><script>alert(1)</script>",
    '<img src=x onerror="alert(1)">',
    "A & B < C > D \"E\" 'F'",
    "</STYLE><svg onload=alert(2)>",
)


def _extract_embedded_json(html_doc: str) -> dict[str, object]:
    match = re.search(
        r'<script type="application/json" id="archigram-data">(.*?)</script>',
        html_doc,
        re.DOTALL,
    )
    assert match is not None, "Missing #archigram-data JSON script block"
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict)
    return parsed


def _assert_offline_and_features(html_doc: str) -> None:
    assert len(html_doc.encode("utf-8")) < HTML_BYTE_BUDGET
    lowered = html_doc.lower()
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "//cdn" not in lowered
    assert "@import" not in lowered
    assert "<script src=" not in lowered
    assert "<link " not in lowered
    assert 'id="ag-svg"' in html_doc
    assert 'id="ag-search"' in html_doc
    assert 'id="ag-node-card"' in html_doc
    assert 'id="ag-export-svg"' in html_doc
    assert 'id="ag-export-png"' in html_doc
    assert 'data-ag-theme="light"' in html_doc
    assert 'data-ag-theme="dark"' in html_doc
    assert "#ffffff" in html_doc
    assert "#0b0f19" in html_doc
    assert "ag-upstream" in html_doc
    assert "ag-downstream" in html_doc
    assert "ag-eh" in html_doc


@st.composite
def _structural_ir_strategy(draw: st.DrawFn) -> StructuralGraphIR:
    count = draw(st.integers(min_value=0, max_value=18))
    if count == 0:
        return StructuralGraphIR(graph_id="empty_graph")

    node_ids = [f"svc_{i:02d}" for i in range(count)]
    nodes: dict[str, IRNode] = {}
    for idx, nid in enumerate(node_ids):
        parent_id: str | None = None
        if idx > 0 and draw(st.integers(min_value=0, max_value=3)) == 0:
            parent_id = node_ids[draw(st.integers(min_value=0, max_value=min(idx - 1, 2)))]
        kind = draw(
            st.sampled_from(
                (
                    NodeKind.SERVICE,
                    NodeKind.MODULE,
                    NodeKind.CLASS,
                    NodeKind.PACKAGE,
                    NodeKind.DATABASE,
                )
            )
        )
        members: tuple[ClassMember, ...] = ()
        if kind is NodeKind.CLASS and draw(st.booleans()):
            members = (
                ClassMember(
                    name="run",
                    visibility=Visibility.PUBLIC,
                    signature="() -> None",
                    is_method=True,
                ),
            )
        nodes[nid] = IRNode(
            symbol_id=nid,
            label=f"Label {nid}",
            kind=kind,
            parent_id=parent_id,
            members=members,
            attributes={"tier": "core"} if idx % 2 == 0 else {},
            provenance=_PROV,
        )

    edge_count = draw(st.integers(min_value=0, max_value=min(28, count * 2)))
    edges: list[IREdge] = []
    for e_idx in range(edge_count):
        src = node_ids[draw(st.integers(min_value=0, max_value=count - 1))]
        dst = node_ids[draw(st.integers(min_value=0, max_value=count - 1))]
        edges.append(
            IREdge(
                edge_id=f"e_{e_idx:02d}",
                source=src,
                target=dst,
                relation=draw(st.sampled_from((EdgeRelation.CALLS, EdgeRelation.IMPORTS))),
                sync_kind=draw(st.sampled_from(tuple(SyncKind))),
                provenance=_PROV,
            )
        )

    return StructuralGraphIR(
        graph_id=draw(st.sampled_from(("arch_main", "service_mesh", "class_model"))),
        nodes=nodes,
        edges=tuple(edges),
    )


@st.composite
def _trace_ir_strategy(draw: st.DrawFn) -> InteractionTraceIR:
    part_count = draw(st.integers(min_value=2, max_value=5))
    part_ids = [f"p_{i}" for i in range(part_count)]
    participants = {
        pid: TraceParticipant(
            participant_id=pid,
            symbol_id=f"svc.{pid}",
            label=f"Service {pid}",
            kind=NodeKind.SERVICE,
            provenance=_PROV,
        )
        for pid in part_ids
    }

    ev_count = draw(st.integers(min_value=0, max_value=14))
    if ev_count == 0:
        return InteractionTraceIR(trace_id="empty_trace", participants=participants, events={})

    shape = draw(st.sampled_from(("dag", "parallel", "prime_n")))
    events: dict[str, TraceEvent] = {}
    if shape == "prime_n" and ev_count >= 4:
        base_specs = [
            ("ev_0", None, ()),
            ("ev_2", None, ()),
            ("ev_1", "ev_0", ("ev_2",)),
            ("ev_3", None, ("ev_2",)),
        ]
        for idx, (eid, parent, links) in enumerate(base_specs):
            start_ns = idx * 1_000_000
            dur = draw(st.integers(min_value=10_000, max_value=8_000_000))
            events[eid] = TraceEvent(
                event_id=eid,
                caller_id=part_ids[idx % part_count],
                callee_id=part_ids[(idx + 1) % part_count],
                signature=f"op_{eid}()",
                parent_event_id=parent,
                causal_links=links,
                clock_domain_id="clk_0",
                start_ns=start_ns,
                end_ns=start_ns + dur,
                sync_kind=SyncKind.ASYNC_FIRE_FORGET if links else SyncKind.SYNC,
                status=EventStatus.OK,
                provenance=_PROV,
            )
    else:
        for idx in range(ev_count):
            eid = f"ev_{idx:02d}"
            parent: str | None = None
            links: tuple[str, ...] = ()
            if shape == "dag" and idx > 0 and draw(st.booleans()):
                parent = f"ev_{draw(st.integers(min_value=0, max_value=idx - 1)):02d}"
            if shape == "dag" and idx > 1 and draw(st.integers(min_value=0, max_value=2)) == 0:
                cand = f"ev_{draw(st.integers(min_value=0, max_value=idx - 1)):02d}"
                if cand != parent:
                    links = (cand,)
            start_ns = (idx * 250_000) if shape != "parallel" else 100_000
            dur = draw(st.integers(min_value=500, max_value=50_000_000))
            events[eid] = TraceEvent(
                event_id=eid,
                caller_id=part_ids[idx % part_count],
                callee_id=part_ids[(idx + 1) % part_count],
                signature=f"handle_{eid}",
                parent_event_id=parent,
                causal_links=links,
                clock_domain_id="clk_0",
                start_ns=start_ns,
                end_ns=start_ns + dur,
                sync_kind=draw(st.sampled_from(tuple(SyncKind))),
                status=draw(st.sampled_from(tuple(EventStatus))),
                provenance=_PROV,
            )

    return InteractionTraceIR(
        trace_id=f"trace_{shape}",
        participants=participants,
        events=events,
    )


@_SETTINGS
@given(
    ir=_structural_ir_strategy(),
    theme=st.sampled_from(tuple(ThemeMode)),
)
def test_fuzz_structural_html_determinism_budget_offline_and_features(
    ir: StructuralGraphIR,
    theme: ThemeMode,
) -> None:
    """Structural HTML is deterministic, <300 KB, offline, with all interactive features."""
    html_a = render_interactive_html(ir, theme=theme)
    html_b = render_interactive_html(ir, theme=theme)
    assert html_a == html_b
    _assert_offline_and_features(html_a)

    emitter = HtmlInteractiveEmitter(theme=theme)
    assert isinstance(emitter, DiagramEmitterPort)
    assert emitter.target_format == "html"
    assert emitter.emit(ir) == html_a

    payload = _extract_embedded_json(html_a)
    assert payload["ir_mode"] == "structural_graph"
    assert payload["doc_id"] == ir.graph_id

    for nid in ir.nodes:
        assert f'data-node-id="{nid}"' in html_a
        assert f'id="{pinned_dom_id(nid)}"' in html_a


@_SETTINGS
@given(
    ir=_trace_ir_strategy(),
    theme=st.sampled_from(tuple(ThemeMode)),
    collapse_seed=st.integers(min_value=0, max_value=15),
)
def test_fuzz_trace_sp_poset_foldable_non_jumping_and_latency_stats(
    ir: InteractionTraceIR,
    theme: ThemeMode,
    collapse_seed: int,
) -> None:
    """SP-Poset containers fold with stats without shifting surrounding node anchors."""
    expanded = compile_interactive_html(ir, theme=theme)
    _assert_offline_and_features(expanded.html)

    for pid in ir.participants:
        assert f'data-participant-id="{pid}"' in expanded.html
    for eid in ir.events:
        assert f'data-node-id="{eid}"' in expanded.html
        assert f'id="{pinned_dom_id(eid)}"' in expanded.html

    payload = _extract_embedded_json(expanded.html)
    raw_groups = payload["groups"]
    assert isinstance(raw_groups, list)
    group_ids = [str(g["id"]) for g in raw_groups if isinstance(g, dict)]

    if not group_ids:
        return

    chosen = [gid for idx, gid in enumerate(group_ids) if ((collapse_seed >> (idx % 4)) & 1) == 1]
    if not chosen:
        chosen = [group_ids[0]]

    folded = compile_interactive_html(ir, theme=theme, collapsed_groups=chosen)
    _assert_offline_and_features(folded.html)

    for gid in chosen:
        anchor = folded.anchors.nodes[gid]
        assert anchor.collapsed is True
        assert f'data-poset-group-id="{gid}"' in folded.html
        assert 'data-collapsed="true"' in folded.html
        assert "concurrency width:" in folded.html
        assert "p50:" in folded.html
        assert "p95:" in folded.html

    # Toggling collapsed containers MUST keep all node & group (x, y, width, height) invariant.
    for item_id, exp_anchor in expanded.anchors.nodes.items():
        fold_anchor = folded.anchors.nodes[item_id]
        assert (fold_anchor.x, fold_anchor.y, fold_anchor.width, fold_anchor.height) == (
            exp_anchor.x,
            exp_anchor.y,
            exp_anchor.width,
            exp_anchor.height,
        )


@_SETTINGS
@given(
    ir=_structural_ir_strategy().filter(lambda g: len(g.nodes) >= 2),
    shift_x=st.floats(min_value=25.0, max_value=320.0, allow_nan=False, allow_infinity=False),
    shift_y=st.floats(min_value=25.0, max_value=320.0, allow_nan=False, allow_infinity=False),
    new_count=st.integers(min_value=1, max_value=3),
    theme=st.sampled_from(tuple(ThemeMode)),
)
def test_fuzz_pinned_layout_anchors_preserved_across_edits_and_cli(
    ir: StructuralGraphIR,
    shift_x: float,
    shift_y: float,
    new_count: int,
    theme: ThemeMode,
) -> None:
    """Pinned nodes keep exact saved (x, y) coordinates when adding/editing nodes and via CLI."""
    initial = compile_interactive_html(ir, theme=theme)
    custom_nodes: dict[str, PinnedNodeAnchor] = {}
    for idx, (nid, anc) in enumerate(initial.anchors.nodes.items()):
        custom_nodes[nid] = anc.model_copy(
            update={"x": round(anc.x + shift_x + idx * 5.0, 2), "y": round(anc.y + shift_y, 2)}
        )
    pinned_manifest = initial.anchors.model_copy(update={"nodes": custom_nodes})

    edited_nodes = {
        nid: node.model_copy(update={"label": f"Edited {node.label}"})
        for nid, node in ir.nodes.items()
    }
    existing_ids = sorted(edited_nodes)
    edited_edges = list(ir.edges)
    for k in range(new_count):
        new_id = f"added_node_{k}"
        edited_nodes[new_id] = IRNode(
            symbol_id=new_id,
            label=f"Added {k}",
            kind=NodeKind.COMPONENT,
            provenance=_PROV,
        )
        edited_edges.append(
            IREdge(
                edge_id=f"added_edge_{k}",
                source=existing_ids[0],
                target=new_id,
                relation=EdgeRelation.CALLS,
                provenance=_PROV,
            )
        )

    edited_ir = ir.model_copy(update={"nodes": edited_nodes, "edges": tuple(edited_edges)})
    recompiled = compile_interactive_html(edited_ir, anchors=pinned_manifest, theme=theme)

    for nid, saved in custom_nodes.items():
        if nid in recompiled.anchors.nodes:
            updated = recompiled.anchors.nodes[nid]
            assert updated.x == saved.x
            assert updated.y == saved.y

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        ir_path = tmp_dir / "graph.json"
        anchors_path = tmp_dir / "anchors.json"
        out_html = tmp_dir / "out.html"
        out_cli = tmp_dir / "cli.html"

        ir_path.write_text(edited_ir.model_dump_json(), encoding="utf-8")
        save_anchor_manifest(pinned_manifest, anchors_path)

        written = write_interactive_html(
            edited_ir,
            out_html,
            anchors_path=anchors_path,
            theme=theme,
        )
        assert written == out_html
        assert out_html.read_text(encoding="utf-8") == recompiled.html
        loaded_manifest = load_anchor_manifest(anchors_path)
        assert loaded_manifest == recompiled.anchors

        res = _RUNNER.invoke(
            html_app,
            [
                str(ir_path),
                "--out",
                str(out_cli),
                "--anchors",
                str(anchors_path),
                "--theme",
                theme.value,
            ],
        )
        assert res.exit_code == 0, res.output
        assert out_cli.read_text(encoding="utf-8") == recompiled.html


@_SETTINGS
@given(
    xss_a=st.sampled_from(_XSS_PAYLOADS),
    xss_b=st.sampled_from(_XSS_PAYLOADS),
)
def test_fuzz_xss_escaping_and_safe_dom_ids(xss_a: str, xss_b: str) -> None:
    """Adversarial XSS strings in IDs, labels, and signatures are escaped safely in HTML & JSON."""
    node_id = f"id_{xss_a}"
    ir = StructuralGraphIR(
        graph_id=f"g_{xss_b}",
        nodes={
            node_id: IRNode(
                symbol_id=node_id,
                label=xss_a,
                kind=NodeKind.SERVICE,
                attributes={"note": xss_b},
                provenance=_PROV,
            ),
            "safe_target": IRNode(
                symbol_id="safe_target",
                label=xss_b,
                kind=NodeKind.DATABASE,
                provenance=_PROV,
            ),
        },
        edges=(
            IREdge(
                edge_id="e_xss",
                source=node_id,
                target="safe_target",
                relation=EdgeRelation.WRITES_DATA,
                provenance=_PROV,
            ),
        ),
    )

    html_out = render_interactive_html(ir, title=xss_a)
    _assert_offline_and_features(html_out)
    assert html_out.count("</script>") == 2
    assert "<script>alert(1)</script>" not in html_out
    assert '<img src=x onerror="alert(1)">' not in html_out
    assert "<svg onload=alert(2)>" not in html_out

    dom_id = pinned_dom_id(node_id)
    assert re.fullmatch(r"node-[0-9a-f]{12}", dom_id) is not None
    assert f'id="{dom_id}"' in html_out

    payload = _extract_embedded_json(html_out)
    assert payload["doc_id"] == ir.graph_id
