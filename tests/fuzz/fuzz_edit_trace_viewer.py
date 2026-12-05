"""Hypothesis property-based fuzz suite for the offline SP-Poset Agent Edit-Trace Viewer."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.concurrency import PosetModuleKind
from archigram.domain.diagnostics import DiagnosticSeverity, GateId, LintDiagnostic, LintReport
from archigram.domain.edit_trace import (
    GLOBAL_VIEW_ID,
    AgentEditStep,
    AgentEditTraceIR,
    EditFootprint,
    EditGateReceipt,
    EditGroupNode,
    EditOperation,
    build_agent_edit_trace,
    dump_edit_trace_json,
    parse_edit_trace_json,
)
from archigram.entrypoints.cli.edit_trace_viewer import (
    render_edit_trace_html,
    viewer_app,
    write_edit_trace_html,
)

_MAX_VIEWER_BYTES = 300 * 1024
_ROOT = Path(__file__).resolve().parents[2]
_SITE_HTML = _ROOT / "docs" / "index.html"
_RUNNER = CliRunner()
_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_VIEW_POOL = ("overview", "storage", "api_flow", "linters", "emitters")
_NS_POOL = ("shop", "auth", "billing", "ingest", "reduce")
_LEAF_POOL = ("api", "service", "repository", "models", "audit")
_TARGET_POOL = ("shop.storage", "auth.core", "billing.core")
_OBSERVED_SYMBOLS: tuple[str, ...] = tuple(f"{ns}.{leaf}" for ns in _NS_POOL for leaf in _LEAF_POOL)
_XSS_PAYLOADS = (
    "</script><script>alert(1)</script>",
    '<img src=x onerror="alert(1)">',
    "A & B < C > D \"E\" 'F'",
    "</STYLE><svg onload=alert(2)>",
)


def _make_failed_receipt(view_id: str, rule_id: str | None, symbol: str) -> EditGateReceipt:
    diag = LintDiagnostic(
        gate=GateId.GATE_1_GROUNDING,
        severity=DiagnosticSeverity.ERROR,
        code="ZERO_MATCH_GLOB",
        message=f"Pattern '{symbol}' matched 0 symbols.",
        rule_id=rule_id,
        view_id=view_id,
        offending_symbols=(symbol,),
        witness_path=(view_id, symbol),
        repair_hint=f"Replace '{symbol}' with an observed symbol.",
    )
    return EditGateReceipt.from_lint_report(LintReport.from_diagnostics((diag,)), accepted=False)


@st.composite
def _viewer_step_strategy(draw: st.DrawFn, idx: int) -> AgentEditStep:
    turn = draw(st.integers(min_value=1, max_value=4))
    view_id = draw(st.sampled_from((*_VIEW_POOL, GLOBAL_VIEW_ID)))
    operation = draw(st.sampled_from(tuple(EditOperation)))
    rule_id = draw(st.one_of(st.none(), st.sampled_from(("r_prune", "r_group", "r_bypass"))))
    ns = draw(st.sampled_from(_NS_POOL))
    leaf = draw(st.sampled_from(_LEAF_POOL))
    read_pats = (f"{ns}.{leaf}",) if draw(st.booleans()) else (f"{ns}.*",)
    write_pats = (f"{ns}.{leaf}",) if draw(st.booleans()) else ()
    target_node = draw(st.one_of(st.none(), st.sampled_from(_TARGET_POOL)))
    failed = draw(st.booleans())
    receipt = (
        _make_failed_receipt(view_id, rule_id, f"{ns}.missing") if failed else EditGateReceipt()
    )
    return AgentEditStep(
        step_id=f"step_{idx:02d}",
        turn=turn,
        view_id=view_id,
        operation=operation,
        rule_id=rule_id,
        rule_before={"op": operation.value, "turn": turn - 1} if turn > 1 else None,
        rule_after={"op": operation.value, "turn": turn, "globs": list(read_pats)},
        footprint=EditFootprint(
            read_patterns=read_pats,
            write_patterns=write_pats,
            target_node_id=target_node,
        ),
        gate_report=receipt,
        summary=f"Fuzzed step {idx} on {view_id}",
    )


@st.composite
def _viewer_trace_strategy(draw: st.DrawFn) -> AgentEditTraceIR:
    count = draw(st.integers(min_value=0, max_value=14))
    if count == 0:
        return build_agent_edit_trace("empty_trace", ())

    raw_steps = [draw(_viewer_step_strategy(idx)) for idx in range(count)]
    sorted_steps = sorted(raw_steps, key=lambda s: s.turn)
    patched: list[AgentEditStep] = []
    for pos, step in enumerate(sorted_steps):
        trig: str | None = None
        if pos > 0 and draw(st.integers(min_value=0, max_value=3)) == 0:
            earlier = sorted_steps[draw(st.integers(min_value=0, max_value=pos - 1))]
            if earlier.turn <= step.turn:
                trig = earlier.step_id
        patched.append(step.model_copy(update={"triggered_by_step_id": trig}))

    use_obs = draw(st.booleans())
    return build_agent_edit_trace(
        "fuzz_viewer_trace",
        patched,
        spec_id="fuzz_spec",
        observed_symbols=_OBSERVED_SYMBOLS if use_obs else (),
        provenance=ProvenanceStamp(
            grade=ProvenanceGrade.DERIVED_DETERMINISTIC,
            rule_id="fuzz_viewer",
        ),
    )


def _extract_embedded_json(html_doc: str) -> str:
    match = re.search(
        r'<script type="application/json" id="edit-trace-data">(.*?)</script>',
        html_doc,
        re.DOTALL,
    )
    assert match is not None, "Viewer HTML missing #edit-trace-data block"
    return match.group(1)


@_SETTINGS
@given(
    trace=_viewer_trace_strategy(),
    custom_title=st.one_of(st.none(), st.just("Custom Trace Title")),
)
def test_fuzz_viewer_determinism_budget_offline_and_poset_groups(
    trace: AgentEditTraceIR,
    custom_title: str | None,
) -> None:
    """Viewer is deterministic, <300 KB, offline (zero http/https), and renders || and * groups."""
    html_a = render_edit_trace_html(trace, title=custom_title)
    html_b = render_edit_trace_html(trace, title=custom_title)
    assert html_a == html_b

    encoded = html_a.encode("utf-8")
    assert len(encoded) < _MAX_VIEWER_BYTES, f"HTML exceeded 300 KB budget: {len(encoded)} bytes"
    assert "http://" not in html_a
    assert "https://" not in html_a
    assert "<script src=" not in html_a.lower()
    assert "<link " not in html_a.lower()
    assert '<svg id="poset-svg"' in html_a

    embedded_raw = _extract_embedded_json(html_a)
    parsed_payload = json.loads(embedded_raw)
    assert parsed_payload["trace_id"] == trace.trace_id
    parsed_payload.pop("sp_summary", None)
    assert parse_edit_trace_json(json.dumps(parsed_payload)) == trace

    for step in trace.steps:
        assert f'data-step-id="{step.step_id}"' in html_a

    if trace.parallel_group_count > 0:
        assert "|| PARALLEL" in html_a
    if trace.sequential_group_count > 0:
        assert "* SEQUENTIAL" in html_a
        for dep in trace.dependencies:
            assert dep.conflict_kind.value in embedded_raw


@_SETTINGS
@given(
    xss_title=st.sampled_from(_XSS_PAYLOADS),
    xss_summary=st.sampled_from(_XSS_PAYLOADS),
    xss_view=st.sampled_from(_XSS_PAYLOADS),
)
def test_fuzz_viewer_xss_and_script_escaping(
    xss_title: str,
    xss_summary: str,
    xss_view: str,
) -> None:
    """Adversarial HTML/script strings in trace fields are safely escaped without breaking JSON."""
    steps = [
        AgentEditStep(
            step_id="s_xss_1",
            turn=1,
            view_id=xss_view,
            operation=EditOperation.PRUNE_LEAVES,
            rule_id="r_xss",
            rule_before={"label": xss_summary},
            rule_after={"label": xss_title},
            footprint=EditFootprint(
                read_patterns=("shop.audit.*",), write_patterns=("shop.audit",)
            ),
            summary=xss_summary,
        ),
        AgentEditStep(
            step_id="s_xss_2",
            turn=2,
            view_id=xss_view,
            operation=EditOperation.REPAIR_OVERRIDE,
            triggered_by_step_id="s_xss_1",
            summary=xss_title,
        ),
    ]
    trace = build_agent_edit_trace("trace_<script>", steps, spec_id="spec_<xss>")
    html_out = render_edit_trace_html(trace, title=xss_title)

    assert html_out.count("</script>") == 2
    assert "<script>alert(1)</script>" not in html_out
    assert '<img src=x onerror="alert(1)">' not in html_out
    assert "<svg onload=alert(2)>" not in html_out

    embedded = json.loads(_extract_embedded_json(html_out))
    embedded.pop("sp_summary", None)
    assert parse_edit_trace_json(json.dumps(embedded)) == trace


@_SETTINGS
@given(extra_parallel=st.integers(min_value=0, max_value=3))
def test_fuzz_viewer_renders_prime_partial_order_and_cli_write(extra_parallel: int) -> None:
    """Viewer renders PRIME N-poset containers and CLI output matches render_edit_trace_html."""
    # Construct induced N-pattern (s1 -> s2, s3 -> s2, s3 -> s4) for PosetModuleKind.PRIME.
    steps: list[AgentEditStep] = [
        AgentEditStep(
            step_id="n_1",
            turn=1,
            view_id="v_prime",
            operation=EditOperation.PRUNE_LEAVES,
            footprint=EditFootprint(write_patterns=("mod.a",)),
        ),
        AgentEditStep(
            step_id="n_3",
            turn=1,
            view_id="v_prime",
            operation=EditOperation.PRUNE_LEAVES,
            footprint=EditFootprint(write_patterns=("mod.c",)),
        ),
        AgentEditStep(
            step_id="n_2",
            turn=2,
            view_id="v_prime",
            operation=EditOperation.PRUNE_LEAVES,
            footprint=EditFootprint(read_patterns=("mod.a", "mod.c")),
        ),
        AgentEditStep(
            step_id="n_4",
            turn=2,
            view_id="v_prime",
            operation=EditOperation.PRUNE_LEAVES,
            footprint=EditFootprint(read_patterns=("mod.c",)),
        ),
    ]
    for idx in range(extra_parallel):
        steps.append(
            AgentEditStep(
                step_id=f"p_{idx}",
                turn=1,
                view_id=f"v_extra_{idx}",
                operation=EditOperation.PRUNE_LEAVES,
                footprint=EditFootprint(write_patterns=(f"ext_{idx}.leaf",)),
            )
        )

    trace = build_agent_edit_trace("prime_trace", steps, observed_symbols=("mod.a", "mod.c"))
    assert trace.root_group is not None
    assert _contains_kind(trace.root_group, PosetModuleKind.PRIME)

    rendered = render_edit_trace_html(trace)
    assert "◇ PARTIAL ORDER" in rendered
    assert len(rendered.encode("utf-8")) < _MAX_VIEWER_BYTES

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        trace_path = tmp_dir / "trace.json"
        out_path = tmp_dir / "viewer.html"
        out_cli = tmp_dir / "viewer_cli.html"
        trace_path.write_text(dump_edit_trace_json(trace), encoding="utf-8")

        assert write_edit_trace_html(trace, out_path) == out_path
        assert out_path.read_text(encoding="utf-8") == rendered

        res = _RUNNER.invoke(viewer_app, [str(trace_path), "--out", str(out_cli)])
        assert res.exit_code == 0, res.output
        assert out_cli.read_text(encoding="utf-8") == rendered


def _contains_kind(node: EditGroupNode, target: PosetModuleKind) -> bool:
    if node.kind is target:
        return True
    return any(_contains_kind(child, target) for child in node.children)


@_SETTINGS
@given(seed_offset=st.integers(min_value=0, max_value=20))
def test_fuzz_docs_site_edit_trace_data_is_valid_and_reproducible(seed_offset: int) -> None:
    """`docs/index.html` #edit-trace-data parses cleanly and matches build_agent_edit_trace."""
    _ = seed_offset
    site_text = _SITE_HTML.read_text(encoding="utf-8")
    assert 'href="#edit-trace"' in site_text
    assert 'id="edit-trace"' in site_text

    embedded_raw = _extract_embedded_json(site_text)
    trace = parse_edit_trace_json(embedded_raw)
    rebuilt = build_agent_edit_trace(
        trace.trace_id,
        trace.steps,
        spec_id=trace.spec_id,
        observed_symbols=trace.observed_symbols,
        provenance=trace.provenance,
        metadata=trace.metadata,
    )
    assert rebuilt == trace
    assert trace.parallel_group_count >= 1
    assert trace.sequential_group_count >= 1
    assert trace.rejected_step_count >= 1

    standalone = render_edit_trace_html(trace)
    assert len(standalone.encode("utf-8")) < _MAX_VIEWER_BYTES
    assert "http://" not in standalone
    assert "https://" not in standalone
