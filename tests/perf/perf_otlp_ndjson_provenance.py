"""Performance benchmark suite for 5,000-span OTLP NDJSON & JSON trace ingestion (< 1.0s)."""

from __future__ import annotations

import json
from typing import Any

from archigram.features.ingest_otel import OtelTraceIngestor
from tests.conftest import perf_budget


def _build_5000_span_ndjson_and_json() -> tuple[str, str]:
    """Generate 5,000 realistic AI-agent + RPC/DB spans in both OTLP NDJSON and JSON formats."""
    trace_id = "0123456789abcdef0123456789abcdef"
    ndjson_lines: list[str] = []
    resource_spans: list[dict[str, Any]] = []

    for svc_idx in range(10):
        svc_name = f"agent-worker-{svc_idx:02d}"
        host_id = f"node-{svc_idx:02d}.cluster.local"
        spans_for_json: list[dict[str, Any]] = []

        for s_idx in range(500):
            global_idx = svc_idx * 500 + s_idx
            span_id = f"sp_{global_idx:05d}"
            if global_idx == 0:
                parent_id = ""
            elif s_idx == 0:
                parent_id = f"sp_{(svc_idx - 1) * 500:05d}"
            else:
                parent_id = f"sp_{svc_idx * 500:05d}"

            start_ns = 1_700_000_000_000_000_000 + (s_idx // 4) * 50_000 + (s_idx % 4) * 5_000
            end_ns = start_ns + 25_000
            is_tool = s_idx % 3 == 1
            attrs: dict[str, Any] = {
                "code.filepath": f"src/workers/w_{svc_idx:02d}.py",
                "code.lineno": s_idx + 1,
                "gen_ai.workflow.id": f"wf-{svc_idx:02d}",
            }
            if is_tool:
                attrs["gen_ai.operation.name"] = "execute_tool"
                attrs["gen_ai.tool.name"] = f"tool_{s_idx % 6}"
            else:
                attrs["gen_ai.operation.name"] = "chat"
                attrs["gen_ai.request.model"] = "claude-sonnet-4"

            links = (
                [{"traceId": trace_id, "spanId": f"sp_{global_idx - 2:05d}"}]
                if global_idx >= 2 and s_idx % 10 == 0
                else []
            )
            flat_span = {
                "traceId": trace_id,
                "spanId": span_id,
                "parentSpanId": parent_id,
                "name": f"{svc_name}.step_{s_idx % 8}",
                "kind": 3 if is_tool else 1,
                "startTimeUnixNano": start_ns,
                "endTimeUnixNano": end_ns,
                "status": {"code": 1},
                "service.name": svc_name,
                "host.id": host_id,
                "attributes": attrs,
                "links": links,
            }
            ndjson_lines.append(json.dumps(flat_span))
            spans_for_json.append(flat_span)

        resource_spans.append(
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": svc_name}},
                        {"key": "host.id", "value": {"stringValue": host_id}},
                    ]
                },
                "scopeSpans": [{"scope": {"name": "archigram.ai.bench"}, "spans": spans_for_json}],
            }
        )

    return "\n".join(ndjson_lines), json.dumps({"resourceSpans": resource_spans})


_NDJSON_5000, _JSON_5000 = _build_5000_span_ndjson_and_json()
_INGESTOR = OtelTraceIngestor(git_sha="bench0000001")


def test_perf_ingest_5000_span_ndjson_under_1s(benchmark: Any) -> None:
    """Verify streaming 5,000 NDJSON spans ingests into InteractionTraceIR in < 1.0s."""
    ir = benchmark(_INGESTOR.ingest_ndjson, _NDJSON_5000)
    assert len(ir.events) == 5000
    assert ir.metadata["source_format"] == "otlp_ndjson"
    assert ir.metadata["meta.evidence"] == "observed"
    assert ir.metadata["meta.git_sha"] == "bench0000001"
    if benchmark.stats is not None:
        assert float(benchmark.stats["mean"]) < perf_budget(1.0)


def test_perf_ingest_5000_span_json_under_1s(benchmark: Any) -> None:
    """Verify 5,000-span OTLP JSON payload ingests into InteractionTraceIR in < 1.0s."""
    ir = benchmark(_INGESTOR.ingest, _JSON_5000)
    assert len(ir.events) == 5000
    assert ir.metadata["source_format"] == "otlp_json"
    assert ir.metadata["meta.evidence"] == "observed"
    if benchmark.stats is not None:
        assert float(benchmark.stats["mean"]) < perf_budget(1.0)
