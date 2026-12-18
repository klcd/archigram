"""Hypothesis fuzz suite for Static-vs.-Runtime Drift Audit & self-hiding HTML Audit Overlay."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from typer.testing import CliRunner

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.diagnostics import DiagnosticSeverity
from archigram.domain.drift import DriftAuditReport, DriftCitation, DriftFinding, DriftKind
from archigram.domain.ir import (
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
from archigram.entrypoints.cli.app import app
from archigram.features.emit_html import (
    HTML_BYTE_BUDGET,
    HtmlInteractiveEmitter,
    ThemeMode,
    compile_interactive_html,
    render_interactive_html,
    write_interactive_html,
)
from archigram.features.ingest_otel import OtelTraceIngestor
from archigram.features.ingest_treesitter import TreeSitterStructuralIngestor
from archigram.features.lint_drift import DriftAuditor, audit_static_vs_runtime_drift

_RUNNER = CliRunner()
_SETTINGS = settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_PROV = ProvenanceStamp(
    grade=ProvenanceGrade.OBSERVED,
    extractor="fuzz_drift",
    input_sha256="deadbeef",
)
_IDENT = st.from_regex(r"^[a-z][a-z0-9]{2,8}$", fullmatch=True)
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
    assert match is not None
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict)
    return parsed


def _assert_offline_budget(html_doc: str) -> None:
    assert len(html_doc.encode("utf-8")) < HTML_BYTE_BUDGET
    lowered = html_doc.lower()
    assert "http://" not in lowered
    assert "https://" not in lowered
    assert "//cdn" not in lowered
    assert "@import" not in lowered
    assert "<script src=" not in lowered
    assert "<link " not in lowered


def _write_mixed_ts_python_repo(root: Path, *, include_dead_coupling: bool) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "app").mkdir(parents=True, exist_ok=True)

    (root / "src" / "orders.ts").write_text(
        "export function createOrder(id: string): string {\n  return id;\n}\n",
        encoding="utf-8",
    )
    (root / "src" / "legacy.ts").write_text(
        "export function legacyAudit(): number {\n  return 1;\n}\n",
        encoding="utf-8",
    )
    if include_dead_coupling:
        api_ts = (
            "import { createOrder } from './orders';\n"
            "import { legacyAudit } from './legacy';\n"
            "export function handleApi(): string {\n"
            "  if (false) { legacyAudit(); }\n"
            "  return createOrder('ok');\n"
            "}\n"
        )
    else:
        api_ts = (
            "import { createOrder } from './orders';\n"
            "export function handleApi(): string {\n"
            "  return createOrder('ok');\n"
            "}\n"
        )
    (root / "src" / "api.ts").write_text(api_ts, encoding="utf-8")
    (root / "app" / "worker.py").write_text(
        "def run_task(item: str) -> str:\n    return item\n",
        encoding="utf-8",
    )


def _build_ndjson_trace(
    *,
    trace_id: str,
    base_ns: int,
    include_shadow: bool,
    include_dead_target_covered: bool,
    serialize_parallel: bool,
) -> str:
    spans: list[dict[str, object]] = [
        {
            "traceId": trace_id,
            "spanId": "sp_api",
            "name": "handleApi",
            "kind": 2,
            "startTimeUnixNano": base_ns,
            "endTimeUnixNano": base_ns + 50_000,
            "service.name": "api-svc",
            "attributes": {
                "code.filepath": "src/api.ts",
                "code.function": "handleApi",
                "code.lineno": 4,
            },
        },
        {
            "traceId": trace_id,
            "spanId": "sp_orders",
            "parentSpanId": "sp_api",
            "name": "createOrder",
            "kind": 3,
            "startTimeUnixNano": base_ns + 1_000,
            "endTimeUnixNano": base_ns + 6_000,
            "service.name": "orders-svc",
            "attributes": {
                "code.filepath": "src/orders.ts",
                "code.function": "createOrder",
                "code.lineno": 1,
            },
        },
    ]

    if include_dead_target_covered:
        spans.append(
            {
                "traceId": trace_id,
                "spanId": "sp_legacy_health",
                "name": "legacyAudit",
                "kind": 1,
                "startTimeUnixNano": base_ns + 7_000,
                "endTimeUnixNano": base_ns + 8_000,
                "service.name": "legacy-svc",
                "attributes": {
                    "code.filepath": "src/legacy.ts",
                    "code.function": "legacyAudit",
                    "code.lineno": 1,
                },
            }
        )

    if include_shadow:
        spans.append(
            {
                "traceId": trace_id,
                "spanId": "sp_shadow",
                "parentSpanId": "sp_api",
                "name": "POST /v2/shadow-charge",
                "kind": 3,
                "startTimeUnixNano": base_ns + 9_000,
                "endTimeUnixNano": base_ns + 12_000,
                "service.name": "api-svc",
                "attributes": {
                    "code.filepath": "src/api.ts",
                    "code.lineno": 5,
                    "peer.service": "shadow-billing",
                },
            }
        )

    worker_root_start = base_ns + 15_000
    spans.append(
        {
            "traceId": trace_id,
            "spanId": "sp_fanout",
            "name": "worker.fanout",
            "kind": 1,
            "startTimeUnixNano": worker_root_start,
            "endTimeUnixNano": worker_root_start + 30_000,
            "service.name": "worker-svc",
            "attributes": {
                "code.filepath": "app/worker.py",
                "code.function": "run_task",
                "code.lineno": 1,
                "archigram.concurrency_mode": "fork_join",
            },
        }
    )
    for idx in range(3):
        if serialize_parallel:
            s_ns = worker_root_start + 1_000 + idx * 5_000
            e_ns = s_ns + 4_000
        else:
            s_ns = worker_root_start + 1_000
            e_ns = s_ns + 4_000 + idx * 1_000
        attrs: dict[str, object] = {
            "code.filepath": "app/worker.py",
            "code.function": "run_task",
            "code.lineno": 1,
            "archigram.concurrency_mode": "fork_join",
            "gen_ai.tool.name": "run_task",
        }
        if serialize_parallel:
            attrs["archigram.lock_id"] = "global_worker_mutex"
        spans.append(
            {
                "traceId": trace_id,
                "spanId": f"sp_par_{idx}",
                "parentSpanId": "sp_fanout",
                "name": f"run_task_{idx}",
                "kind": 1,
                "startTimeUnixNano": s_ns,
                "endTimeUnixNano": e_ns,
                "service.name": "worker-svc",
                "attributes": attrs,
            }
        )

    return "\n".join(json.dumps(s) for s in spans)


@_SETTINGS
@given(
    kinds=st.lists(st.sampled_from(tuple(DriftKind)), min_size=0, max_size=8),
    severity=st.sampled_from(tuple(DiagnosticSeverity)),
    evidence=st.sampled_from(("observed", "illustrative")),
    git_sha=st.one_of(st.none(), st.from_regex(r"^[0-9a-f]{12}$", fullmatch=True)),
)
def test_fuzz_drift_models_and_report_invariants(
    kinds: list[DriftKind],
    severity: DiagnosticSeverity,
    evidence: str,
    git_sha: str | None,
) -> None:
    """DriftAuditReport counts, has_anomalies, and validation invariants hold strictly."""
    findings = [
        DriftFinding(
            finding_id=f"f_{idx}",
            kind=kind,
            severity=severity,
            source_id=f"src_{idx}",
            target_id=f"dst_{idx}",
            message=f"Drift {idx}",
            affected_node_ids=(f"src_{idx}", f"dst_{idx}"),
            citations=(
                DriftCitation(
                    file_path=f"mod_{idx}.py",
                    line_span=(idx + 1, idx + 3),
                    span_id=f"sp_{idx}",
                    trace_id="trace01",
                    evidence=evidence,
                ),
            ),
            remediation="Fix drift",
        )
        for idx, kind in enumerate(kinds)
    ]
    report = DriftAuditReport.from_findings(
        findings,
        evidence_grade=evidence,
        git_sha=git_sha,
    )
    assert report.shadow_edge_count == sum(1 for k in kinds if k is DriftKind.SHADOW_RUNTIME_EDGE)
    assert report.dead_coupling_count == sum(
        1 for k in kinds if k is DriftKind.DEAD_STATIC_COUPLING
    )
    assert report.false_parallel_count == sum(
        1 for k in kinds if k is DriftKind.FALSE_PARALLEL_BOTTLENECK
    )
    assert report.has_anomalies is bool(kinds)

    bad_raised = False
    try:
        DriftAuditReport(
            findings=tuple(findings),
            shadow_edge_count=report.shadow_edge_count,
            dead_coupling_count=report.dead_coupling_count,
            false_parallel_count=report.false_parallel_count,
            has_anomalies=not report.has_anomalies,
        )
    except ValidationError:
        bad_raised = True
    assert bad_raised

    bad_span_raised = False
    try:
        DriftCitation(line_span=(10, 5), evidence=evidence)
    except ValidationError:
        bad_span_raised = True
    assert bad_span_raised


@_SETTINGS
@given(
    trace_id=st.from_regex(r"^[0-9a-f]{16}$", fullmatch=True),
    base_ns=st.integers(min_value=1_000_000, max_value=9_000_000),
    include_shadow=st.booleans(),
    include_dead=st.booleans(),
    serialize_parallel=st.booleans(),
)
def test_fuzz_mixed_ts_python_and_otlp_ndjson_drift_detection(
    trace_id: str,
    base_ns: int,
    include_shadow: bool,
    include_dead: bool,
    serialize_parallel: bool,
) -> None:
    """Auditor detects shadow edges, dead couplings, and serialized fan-outs on mixed TS/Python."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write_mixed_ts_python_repo(root, include_dead_coupling=include_dead)
        static_ir = TreeSitterStructuralIngestor().ingest(root)
        ndjson = _build_ndjson_trace(
            trace_id=trace_id,
            base_ns=base_ns,
            include_shadow=include_shadow,
            include_dead_target_covered=include_dead,
            serialize_parallel=serialize_parallel,
        )
        trace_ir = OtelTraceIngestor().ingest_ndjson(ndjson)

    report = audit_static_vs_runtime_drift(static_ir, trace_ir)
    report_b = DriftAuditor().audit(static_ir, trace_ir)
    assert report == report_b

    expected_shadow = 1 if include_shadow else 0
    expected_dead = 1 if include_dead else 0
    expected_fp = 1 if serialize_parallel else 0

    assert report.shadow_edge_count == expected_shadow
    assert report.dead_coupling_count >= expected_dead
    if not include_dead:
        assert report.dead_coupling_count == 0
    assert report.false_parallel_count == expected_fp
    assert report.has_anomalies is (include_shadow or include_dead or serialize_parallel)

    if include_shadow:
        shadow_f = [f for f in report.findings if f.kind is DriftKind.SHADOW_RUNTIME_EDGE]
        assert any(f.target_id == "ext.shadow-billing" for f in shadow_f)
        assert any(
            c.span_id == "sp_shadow" and c.trace_id == trace_id for c in shadow_f[0].citations
        )

    if include_dead:
        dead_f = [f for f in report.findings if f.kind is DriftKind.DEAD_STATIC_COUPLING]
        assert any("legacy" in f.target_id for f in dead_f)
        assert all(c.file_path is not None and c.line_span is not None for c in dead_f[0].citations)

    if serialize_parallel:
        fp_f = [f for f in report.findings if f.kind is DriftKind.FALSE_PARALLEL_BOTTLENECK]
        assert len(fp_f) == 1
        cited_spans = {c.span_id for c in fp_f[0].citations}
        assert {"sp_par_0", "sp_par_1", "sp_par_2"}.issubset(cited_spans)


@_SETTINGS
@given(
    theme=st.sampled_from(tuple(ThemeMode)),
    has_shadow=st.booleans(),
    has_dead=st.booleans(),
    has_fp=st.booleans(),
)
def test_fuzz_self_hiding_html_audit_overlay_and_budget(
    theme: ThemeMode,
    has_shadow: bool,
    has_dead: bool,
    has_fp: bool,
) -> None:
    """Self-hiding Audit UI disappears byte-for-byte at 0 anomalies and renders cleanly when >0."""
    ir = StructuralGraphIR(
        graph_id="audit_overlay_test",
        nodes={
            "api.ts": IRNode(
                symbol_id="api.ts", label="api.ts", kind=NodeKind.MODULE, provenance=_PROV
            ),
            "db.ts": IRNode(
                symbol_id="db.ts", label="db.ts", kind=NodeKind.MODULE, provenance=_PROV
            ),
            "legacy.ts": IRNode(
                symbol_id="legacy.ts", label="legacy.ts", kind=NodeKind.MODULE, provenance=_PROV
            ),
        },
        edges=(
            IREdge(
                edge_id="e_dead",
                source="api.ts",
                target="legacy.ts",
                relation=EdgeRelation.IMPORTS,
                provenance=_PROV,
            ),
        ),
    )

    baseline_html = render_interactive_html(ir, theme=theme)
    empty_audit = DriftAuditReport()
    empty_html = render_interactive_html(ir, theme=theme, drift_audit=empty_audit)
    assert empty_html == baseline_html
    for forbidden in ("ag-audit-ring", "ag-audit-drawer", "ag-audit-toggle", "Audit:"):
        assert forbidden not in empty_html

    findings: list[DriftFinding] = []
    if has_shadow:
        findings.append(
            DriftFinding(
                finding_id="f_shadow",
                kind=DriftKind.SHADOW_RUNTIME_EDGE,
                severity=DiagnosticSeverity.ERROR,
                source_id="api.ts",
                target_id="db.ts",
                message="Undocumented call to db.ts",
                affected_node_ids=("api.ts", "db.ts"),
                citations=(
                    DriftCitation(
                        file_path="api.ts",
                        line_span=(12, 12),
                        span_id="sp_1",
                        trace_id="tr_1",
                    ),
                ),
                remediation="Add typed client import",
            )
        )
    if has_dead:
        findings.append(
            DriftFinding(
                finding_id="f_dead",
                kind=DriftKind.DEAD_STATIC_COUPLING,
                severity=DiagnosticSeverity.WARNING,
                source_id="api.ts",
                target_id="legacy.ts",
                message="Zero runtime traversal",
                affected_node_ids=("api.ts", "legacy.ts"),
                citations=(DriftCitation(file_path="api.ts", line_span=(2, 2)),),
                remediation="Remove legacy import",
            )
        )
    if has_fp:
        findings.append(
            DriftFinding(
                finding_id="f_fp",
                kind=DriftKind.FALSE_PARALLEL_BOTTLENECK,
                severity=DiagnosticSeverity.WARNING,
                source_id="api.ts",
                target_id="db.ts",
                message="Serialized fork_join spans",
                affected_node_ids=("api.ts",),
                citations=(DriftCitation(file_path="api.ts", line_span=(20, 20), span_id="sp_2"),),
                remediation="Remove mutex",
            )
        )

    report = DriftAuditReport.from_findings(findings, git_sha="abc123def456")
    compiled = compile_interactive_html(ir, theme=theme, drift_audit=report)
    _assert_offline_budget(compiled.html)

    if not report.has_anomalies:
        assert compiled.html == baseline_html
        return

    assert "ag-audit-ring" in compiled.html
    assert "ag-audit-drawer" in compiled.html
    assert "ag-audit-toggle" in compiled.html
    assert "prefers-reduced-motion:reduce" in compiled.html
    emitter_html = HtmlInteractiveEmitter(theme=theme, drift_audit=report).emit(ir)
    assert emitter_html == compiled.html

    payload = _extract_embedded_json(compiled.html)
    assert isinstance(payload.get("audit"), dict)
    for finding in report.findings:
        assert finding.kind.name in compiled.html


@_SETTINGS
@given(
    xss_a=st.sampled_from(_XSS_PAYLOADS),
    xss_b=st.sampled_from(_XSS_PAYLOADS),
)
def test_fuzz_html_audit_overlay_xss_safety(xss_a: str, xss_b: str) -> None:
    """Adversarial XSS strings in DriftFinding and DriftCitation are safely escaped."""
    ir = StructuralGraphIR(
        graph_id="xss_audit",
        nodes={
            "svc_a": IRNode(
                symbol_id="svc_a", label="svc_a", kind=NodeKind.SERVICE, provenance=_PROV
            ),
            "svc_b": IRNode(
                symbol_id="svc_b", label="svc_b", kind=NodeKind.SERVICE, provenance=_PROV
            ),
        },
    )
    report = DriftAuditReport.from_findings(
        [
            DriftFinding(
                finding_id=f"id_{xss_a}",
                kind=DriftKind.SHADOW_RUNTIME_EDGE,
                severity=DiagnosticSeverity.ERROR,
                source_id="svc_a",
                target_id=f"ext_{xss_b}",
                message=f"Msg {xss_a}",
                affected_node_ids=("svc_a",),
                citations=(
                    DriftCitation(
                        file_path=f"src/{xss_a}.ts",
                        line_span=(3, 3),
                        span_id=xss_b,
                        trace_id=xss_a,
                    ),
                ),
                remediation=f"Fix {xss_b}",
            )
        ]
    )
    html_out = render_interactive_html(ir, drift_audit=report)
    _assert_offline_budget(html_out)
    assert html_out.count("</script>") == 2
    assert "<script>alert(1)</script>" not in html_out
    assert '<img src=x onerror="alert(1)">' not in html_out
    assert "<svg onload=alert(2)>" not in html_out
    payload = _extract_embedded_json(html_out)
    assert isinstance(payload.get("audit"), dict)


@_SETTINGS
@given(
    include_drift=st.booleans(),
    fail_on_drift=st.booleans(),
    base_ns=st.integers(min_value=100_000, max_value=500_000),
)
def test_fuzz_cli_audit_and_html_target_audit_json(
    include_drift: bool,
    fail_on_drift: bool,
    base_ns: int,
) -> None:
    """CLI `archigram audit` and `archigram html render --audit-json` enforce exit & self-hiding."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        repo_dir = tmp_dir / "repo"
        _write_mixed_ts_python_repo(repo_dir, include_dead_coupling=include_drift)
        trace_path = tmp_dir / "trace.ndjson"
        trace_path.write_text(
            _build_ndjson_trace(
                trace_id="abcd1234ef567890",
                base_ns=base_ns,
                include_shadow=include_drift,
                include_dead_target_covered=include_drift,
                serialize_parallel=include_drift,
            ),
            encoding="utf-8",
        )
        out_html = tmp_dir / "audit.html"
        args = [
            "audit",
            str(repo_dir),
            str(trace_path),
            "--static-format",
            "treesitter",
            "--json",
            "--html-out",
            str(out_html),
        ]
        if fail_on_drift:
            args.append("--fail-on-drift")

        res = _RUNNER.invoke(app, args)
        expected_code = 1 if (fail_on_drift and include_drift) else 0
        assert res.exit_code == expected_code, res.output

        parsed = DriftAuditReport.model_validate_json(res.stdout)
        assert parsed.has_anomalies is include_drift
        html_text = out_html.read_text(encoding="utf-8")
        _assert_offline_budget(html_text)
        if include_drift:
            assert "ag-audit-ring" in html_text
            assert "ag-audit-drawer" in html_text
        else:
            assert "ag-audit-ring" not in html_text
            assert "ag-audit-drawer" not in html_text

        ir_json_path = tmp_dir / "trace.ir.json"
        trace_ir = OtelTraceIngestor().ingest_ndjson(trace_path)
        ir_json_path.write_text(trace_ir.model_dump_json(), encoding="utf-8")
        audit_json_path = tmp_dir / "audit.json"
        audit_json_path.write_text(parsed.model_dump_json(), encoding="utf-8")
        out_target = tmp_dir / "target.html"
        res_html = _RUNNER.invoke(
            app,
            [
                "html",
                "render",
                str(ir_json_path),
                "--out",
                str(out_target),
                "--audit-json",
                str(audit_json_path),
            ],
        )
        assert res_html.exit_code == 0, res_html.output
        target_text = out_target.read_text(encoding="utf-8")
        assert ("ag-audit-drawer" in target_text) is include_drift


@_SETTINGS
@given(alias_prefix=_IDENT)
def test_fuzz_symbol_aliases_and_empty_trace_guard(alias_prefix: str) -> None:
    """Explicit symbol_aliases map service names to modules, and empty trace skips dead coupling."""
    static_ir = StructuralGraphIR(
        graph_id="alias_graph",
        nodes={
            "src/gateway.ts": IRNode(
                symbol_id="src/gateway.ts",
                label="gateway.ts",
                kind=NodeKind.MODULE,
                provenance=_PROV,
            ),
            "src/payments.ts": IRNode(
                symbol_id="src/payments.ts",
                label="payments.ts",
                kind=NodeKind.MODULE,
                provenance=_PROV,
            ),
        },
        edges=(
            IREdge(
                edge_id="e_gw_pay",
                source="src/gateway.ts",
                target="src/payments.ts",
                relation=EdgeRelation.IMPORTS,
                provenance=_PROV,
            ),
        ),
    )
    gw_name = f"{alias_prefix}-gw"
    pay_name = f"{alias_prefix}-pay"
    trace_ir = InteractionTraceIR(
        trace_id="t_alias",
        participants={
            gw_name: TraceParticipant(
                participant_id=gw_name,
                symbol_id=gw_name,
                label=gw_name,
                kind=NodeKind.SERVICE,
                provenance=_PROV,
            ),
            pay_name: TraceParticipant(
                participant_id=pay_name,
                symbol_id=pay_name,
                label=pay_name,
                kind=NodeKind.SERVICE,
                provenance=_PROV,
            ),
        },
        events={
            "ev_1": TraceEvent(
                event_id="ev_1",
                caller_id=gw_name,
                callee_id=pay_name,
                signature="charge()",
                clock_domain_id="clk_0",
                start_ns=100,
                end_ns=200,
                sync_kind=SyncKind.SYNC,
                status=EventStatus.OK,
                provenance=_PROV,
            )
        },
    )
    clean = audit_static_vs_runtime_drift(
        static_ir,
        trace_ir,
        symbol_aliases={gw_name: "src/gateway.ts", pay_name: "src/payments.ts"},
    )
    assert not clean.has_anomalies

    empty_trace = InteractionTraceIR(trace_id="t_empty")
    empty_report = audit_static_vs_runtime_drift(static_ir, empty_trace)
    assert not empty_report.has_anomalies

    with tempfile.TemporaryDirectory() as tmp:
        out_p = Path(tmp) / "clean.html"
        write_interactive_html(static_ir, out_p, drift_audit=clean)
        assert "ag-audit-ring" not in out_p.read_text(encoding="utf-8")
