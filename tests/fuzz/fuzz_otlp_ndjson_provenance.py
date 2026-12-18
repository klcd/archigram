"""Hypothesis property-based fuzz suite for OTLP NDJSON streaming, AI-agent spans & provenance."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from archigram.domain import ProvenanceGrade
from archigram.domain.ir import NodeKind, SyncKind
from archigram.features.ingest_otel import (
    EvidenceGrade,
    OtelTraceIngestor,
    ServiceMappingConfig,
    TraceEvidenceMetadata,
    build_illustrative_trace_metadata,
    format_evidence_badge,
    load_service_mapping_config,
    resolve_git_sha,
)


@dataclass(frozen=True)
class _GeneratedNdjsonStream:
    """Mixed-format OTLP NDJSON fixture with expected span IDs and trace IDs."""

    ndjson_text: str
    expected_span_ids: frozenset[str]
    expected_trace_ids: tuple[str, ...]
    git_sha: str


def _kv(key: str, val: str | int | bool) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": val}}
    return {"key": key, "value": {"stringValue": val}}


@st.composite
def mixed_ndjson_stream_strategy(draw: st.DrawFn) -> _GeneratedNdjsonStream:
    """Generate multi-line OTLP NDJSON mixing requests, arrays, scopeSpans, and flat spans."""
    trace_a = draw(st.from_regex(r"^[0-9a-f]{16}$", fullmatch=True))
    trace_b = draw(st.from_regex(r"^[0-9a-f]{16}$", fullmatch=True))
    git_sha = draw(st.from_regex(r"^[0-9a-f]{12,40}$", fullmatch=True))
    base_ns = draw(st.integers(min_value=1_000_000, max_value=9_000_000))
    blank_count = draw(st.integers(min_value=1, max_value=3))

    line_request = json.dumps(
        {
            "resourceSpans": [
                {
                    "resource": {"attributes": [_kv("service.name", "gateway")]},
                    "scopeSpans": [
                        {
                            "scope": {"name": "otel.http"},
                            "spans": [
                                {
                                    "traceId": trace_a,
                                    "spanId": "s_01_req",
                                    "name": "HTTP POST /run",
                                    "kind": 2,
                                    "startTimeUnixNano": base_ns,
                                    "endTimeUnixNano": base_ns + 5_000,
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    )
    line_array = json.dumps(
        [
            {
                "resource": {"attributes": [_kv("service.name", "planner")]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_a,
                                "spanId": "s_02_arr",
                                "parentSpanId": "s_01_req",
                                "name": "planner.step",
                                "kind": 1,
                                "startTimeUnixNano": str(base_ns + 500),
                                "endTimeUnixNano": str(base_ns + 2_500),
                            }
                        ]
                    }
                ],
            }
        ]
    )
    line_scope = json.dumps(
        {
            "resource": {"attributes": [_kv("service.name", "executor")]},
            "scope": {"name": "otel.ai"},
            "spans": [
                {
                    "traceId": trace_b,
                    "spanId": "s_03_scope",
                    "parentSpanId": "s_02_arr",
                    "name": "executor.run",
                    "kind": 1,
                    "startTimeUnixNano": base_ns + 800,
                    "endTimeUnixNano": base_ns + 2_000,
                }
            ],
        }
    )
    line_flat = json.dumps(
        {
            "traceId": trace_b,
            "spanId": "s_04_flat",
            "parentSpanId": "s_03_scope",
            "name": "tool.search",
            "kind": 3,
            "startTimeUnixNano": base_ns + 1_000,
            "endTimeUnixNano": base_ns + 1_800,
            "service.name": "executor",
            "attributes": {"gen_ai.tool.name": "ripgrep"},
        }
    )

    lines = [line_request, *(["   "] * blank_count), line_array, "", line_scope, line_flat, ""]
    return _GeneratedNdjsonStream(
        ndjson_text="\n".join(lines),
        expected_span_ids=frozenset({"s_01_req", "s_02_arr", "s_03_scope", "s_04_flat"}),
        expected_trace_ids=tuple(sorted({trace_a, trace_b})),
        git_sha=git_sha,
    )


@settings(max_examples=25, deadline=None)
@given(stream=mixed_ndjson_stream_strategy())
def test_fuzz_ndjson_streaming_formats_and_provenance(stream: _GeneratedNdjsonStream) -> None:
    """Mixed NDJSON str, bytes, Path, and line iterables ingest equivalently with observed meta."""
    ingestor = OtelTraceIngestor()
    ir_str = ingestor.ingest_ndjson(stream.ndjson_text, git_sha=stream.git_sha)
    ir_auto = ingestor.ingest(stream.ndjson_text, git_sha=stream.git_sha)
    ir_bytes = ingestor.ingest_ndjson(stream.ndjson_text.encode("utf-8"), git_sha=stream.git_sha)
    ir_iter = ingestor.ingest(
        (line + "\n" for line in stream.ndjson_text.splitlines()),
        git_sha=stream.git_sha,
    )

    assert set(ir_str.events) == stream.expected_span_ids
    assert ir_str.metadata["source_format"] == "otlp_ndjson"
    assert ir_str.metadata["meta.evidence"] == "observed"
    assert ir_str.metadata["meta.git_sha"] == stream.git_sha
    assert ir_str.metadata["meta.trace_ids"] == ",".join(stream.expected_trace_ids)
    assert ir_str.metadata["meta.span_count"] == "4"
    assert ir_str.metadata["meta.evidence_badge"].startswith("OBSERVED (4 spans,")

    expected_sha = hashlib.sha256(stream.ndjson_text.encode("utf-8")).hexdigest()
    for other in (ir_auto, ir_bytes, ir_iter):
        assert other.metadata == ir_str.metadata
        assert list(other.events) == list(ir_str.events)
        assert list(other.participants) == list(ir_str.participants)
    for ev in ir_str.events.values():
        assert ev.provenance.grade is ProvenanceGrade.OBSERVED
        assert ev.provenance.input_sha256 == expected_sha

    with tempfile.TemporaryDirectory() as tmp:
        ndjson_path = Path(tmp) / "trace.ndjson"
        ndjson_path.write_text(stream.ndjson_text, encoding="utf-8")
        ir_file = ingestor.ingest(ndjson_path, git_sha=stream.git_sha)
        assert ir_file.metadata == ir_str.metadata
        for ev in ir_file.events.values():
            assert ev.provenance.file_path == str(ndjson_path)


@settings(max_examples=25, deadline=None)
@given(
    valid_prefix=st.integers(min_value=0, max_value=4),
    blank_lines=st.integers(min_value=0, max_value=3),
    bad_payload=st.sampled_from(['{"spanId": ', "123", '"just_a_string"', "[1, 2]", "{bad"]),
)
def test_fuzz_malformed_ndjson_raises_value_error_with_line_number(
    valid_prefix: int,
    blank_lines: int,
    bad_payload: str,
) -> None:
    """Malformed NDJSON lines always raise ValueError naming the 1-based physical line number."""
    lines: list[str] = []
    for idx in range(valid_prefix):
        lines.append(
            json.dumps(
                {
                    "traceId": "aaaa1111bbbb2222",
                    "spanId": f"ok_{idx}",
                    "name": "ok_op",
                    "startTimeUnixNano": 100 + idx,
                    "endTimeUnixNano": 200 + idx,
                }
            )
        )
    lines.extend([""] * blank_lines)
    expected_line_no = len(lines) + 1
    lines.append(bad_payload)
    payload = "\n".join(lines)

    ingestor = OtelTraceIngestor()
    raised_msg = ""
    try:
        ingestor.ingest_ndjson(payload)
    except ValueError as exc:
        raised_msg = str(exc)
    assert f"line {expected_line_no}" in raised_msg


@settings(max_examples=25, deadline=None)
@given(
    base_ns=st.integers(min_value=10_000, max_value=1_000_000),
    lineno=st.integers(min_value=1, max_value=5_000),
    retry_attempt=st.integers(min_value=1, max_value=5),
    use_backslash=st.booleans(),
)
def test_fuzz_ai_agent_spans_parallel_tools_events_and_code_provenance(
    base_ns: int,
    lineno: int,
    retry_attempt: int,
    use_backslash: bool,
) -> None:
    """AI-agent workflow, overlapping tool fan-out, events, and code attrs normalize cleanly."""
    raw_filepath = r".\src\agents\runner.py" if use_backslash else "./src/agents/runner.py"
    spans = [
        {
            "traceId": "deadbeef12345678",
            "spanId": "agent_root",
            "name": "agent.session",
            "kind": 1,
            "startTimeUnixNano": base_ns,
            "endTimeUnixNano": base_ns + 10_000,
            "service.name": "coding-agent",
            "attributes": {
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": "coding-agent",
                "gen_ai.workflow.id": "wf-42",
                "agent.session_id": "sess-9",
                "agent.task_id": "task-7",
                "code.filepath": raw_filepath,
                "code.lineno": lineno,
                "code.namespace": "agents.runner",
                "code.function": "run_session",
            },
        },
        {
            "traceId": "deadbeef12345678",
            "spanId": "llm_turn",
            "parentSpanId": "agent_root",
            "name": "llm.chat",
            "kind": 3,
            "startTimeUnixNano": base_ns + 100,
            "endTimeUnixNano": base_ns + 1_000,
            "service.name": "coding-agent",
            "attributes": {
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": "claude-sonnet-4",
            },
            "events": [
                {
                    "name": "exception",
                    "attributes": {"exception.type": "RateLimitError"},
                },
                {
                    "name": "gen_ai.retry",
                    "attributes": {"retry.attempt": retry_attempt},
                },
            ],
        },
        {
            "traceId": "deadbeef12345678",
            "spanId": "par_tool_1",
            "parentSpanId": "agent_root",
            "name": "execute_tool.search",
            "kind": 3,
            "startTimeUnixNano": base_ns + 2_000,
            "endTimeUnixNano": base_ns + 4_000,
            "service.name": "coding-agent",
            "attributes": {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "grep"},
        },
        {
            "traceId": "deadbeef12345678",
            "spanId": "par_tool_2",
            "parentSpanId": "agent_root",
            "name": "execute_tool.read",
            "kind": 3,
            "startTimeUnixNano": base_ns + 2_500,
            "endTimeUnixNano": base_ns + 4_500,
            "service.name": "coding-agent",
            "attributes": {"gen_ai.operation.name": "execute_tool", "tool.name": "read_file"},
        },
        {
            "traceId": "deadbeef12345678",
            "spanId": "seq_tool_3",
            "parentSpanId": "agent_root",
            "name": "execute_tool.write",
            "kind": 3,
            "startTimeUnixNano": base_ns + 5_000,
            "endTimeUnixNano": base_ns + 6_000,
            "service.name": "coding-agent",
            "attributes": {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "write"},
        },
    ]

    ir = OtelTraceIngestor().ingest_ndjson("\n".join(json.dumps(s) for s in spans))

    root = ir.events["agent_root"]
    assert root.provenance.file_path == "src/agents/runner.py"
    assert root.provenance.line_span == (lineno, lineno)
    assert root.attributes["code.filepath"] == "src/agents/runner.py"
    assert root.attributes["code.function"] == "run_session"
    assert root.attributes["gen_ai.workflow.id"] == "wf-42"
    assert root.attributes["agent.session_id"] == "sess-9"
    assert root.attributes["agent.task_id"] == "task-7"

    llm = ir.events["llm_turn"]
    assert llm.callee_id == "model.claude-sonnet-4"
    assert ir.participants["model.claude-sonnet-4"].kind is NodeKind.EXTERNAL
    assert llm.attributes["exception.type"] == "RateLimitError"
    assert llm.attributes["retry.attempt"] == str(retry_attempt)
    assert llm.attributes["gen_ai.retry"] == "true"

    assert ir.events["par_tool_1"].sync_kind is SyncKind.FORK_JOIN_BRANCH
    assert ir.events["par_tool_2"].sync_kind is SyncKind.FORK_JOIN_BRANCH
    assert ir.events["seq_tool_3"].sync_kind is SyncKind.SYNC
    assert ir.participants["tool.grep"].kind is NodeKind.COMPONENT
    assert ir.participants["tool.read_file"].kind is NodeKind.COMPONENT


@settings(max_examples=20, deadline=None)
@given(
    svc_name=st.from_regex(r"^[a-z]{3,8}-svc$", fullmatch=True),
    span_prefix=st.from_regex(r"^[A-Z][a-z]{2,6}\.$", fullmatch=True),
)
def test_fuzz_service_mapping_config_fallback_and_strict_schema(
    svc_name: str,
    span_prefix: str,
) -> None:
    """archigram.config.json resolves span_prefixes > service_mappings and handles omission."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        assert load_service_mapping_config(tmp_dir) == ServiceMappingConfig()

        cfg_file = tmp_dir / "archigram.config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "service_mappings": {svc_name: "/container/app/fallback.py"},
                    "span_prefixes": {span_prefix: "/container/app/handler.py"},
                    "filepath_aliases": {"/container/app/": "src/"},
                }
            ),
            encoding="utf-8",
        )
        lines = [
            json.dumps(
                {
                    "traceId": "1111222233334444",
                    "spanId": "sp_prefix",
                    "name": f"{span_prefix}Handle",
                    "service.name": svc_name,
                    "startTimeUnixNano": 100,
                    "endTimeUnixNano": 200,
                }
            ),
            json.dumps(
                {
                    "traceId": "1111222233334444",
                    "spanId": "sp_svc",
                    "name": "other.op",
                    "service.name": svc_name,
                    "startTimeUnixNano": 200,
                    "endTimeUnixNano": 300,
                }
            ),
            json.dumps(
                {
                    "traceId": "1111222233334444",
                    "spanId": "sp_explicit",
                    "name": f"{span_prefix}Override",
                    "service.name": svc_name,
                    "startTimeUnixNano": 300,
                    "endTimeUnixNano": 400,
                    "attributes": {"code.filepath": "/container/app/direct.py"},
                }
            ),
        ]
        ir = OtelTraceIngestor(config=tmp_dir).ingest_ndjson("\n".join(lines))

        assert ir.events["sp_prefix"].provenance.file_path == "src/handler.py"
        assert ir.events["sp_svc"].provenance.file_path == "src/fallback.py"
        assert ir.events["sp_explicit"].provenance.file_path == "src/direct.py"

    rejected = False
    try:
        ServiceMappingConfig.model_validate({"unknown_key": {}})
    except ValidationError:
        rejected = True
    assert rejected


@settings(max_examples=20, deadline=None)
@given(
    git_sha=st.from_regex(r"^[0-9a-f]{12,40}$", fullmatch=True),
    trace_count=st.integers(min_value=0, max_value=4),
)
def test_fuzz_illustrative_vs_observed_evidence_and_git_sha_resolution(
    git_sha: str,
    trace_count: int,
) -> None:
    """Empty OTLP inputs and build_illustrative_trace_metadata stamp illustrative badges."""
    empty_ir = OtelTraceIngestor().ingest(json.dumps({"resourceSpans": []}), git_sha=git_sha)
    assert empty_ir.metadata["meta.evidence"] == "illustrative"
    assert empty_ir.metadata["meta.span_count"] == "0"
    assert empty_ir.metadata["meta.git_sha"] == git_sha
    assert empty_ir.metadata["meta.evidence_badge"].startswith("ILLUSTRATIVE")

    illus_meta = build_illustrative_trace_metadata(git_sha=git_sha)
    assert illus_meta["meta.evidence"] == "illustrative"
    assert illus_meta["meta.git_sha"] == git_sha
    assert illus_meta["meta.evidence_badge"].startswith("ILLUSTRATIVE")

    trace_ids = tuple(f"trace_{idx:02d}" for idx in range(trace_count))
    obs_model = TraceEvidenceMetadata(
        evidence=EvidenceGrade.OBSERVED if trace_count > 0 else EvidenceGrade.ILLUSTRATIVE,
        git_sha=git_sha,
        trace_ids=trace_ids,
        span_count=trace_count * 2,
        source_format="otlp_ndjson",
    )
    badge = format_evidence_badge(obs_model)
    if trace_count > 0:
        assert badge.startswith(f"OBSERVED ({trace_count * 2} spans, {trace_count} trace(s),")
    else:
        assert badge.startswith("ILLUSTRATIVE")

    with tempfile.TemporaryDirectory() as non_git_tmp:
        prev_env = {
            k: os.environ.pop(k, None)
            for k in ("ARCHIGRAM_GIT_SHA", "GIT_COMMIT", "GITHUB_SHA", "CI_COMMIT_SHA")
        }
        try:
            assert resolve_git_sha(repo_root=Path(non_git_tmp)) == "unpinned"
            os.environ["ARCHIGRAM_GIT_SHA"] = git_sha
            assert resolve_git_sha(repo_root=Path(non_git_tmp)) == git_sha
        finally:
            os.environ.pop("ARCHIGRAM_GIT_SHA", None)
            for key, val in prev_env.items():
                if val is not None:
                    os.environ[key] = val
