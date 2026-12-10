"""OpenTelemetry (OTLP) JSON & NDJSON causal trace ingestor with AI-agent & provenance support."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from archigram.domain import NonBlankStr, ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import (
    EventStatus,
    InteractionTraceIR,
    NodeKind,
    SyncKind,
    TraceEvent,
    TraceParticipant,
)
from archigram.ports.contracts import TraceIngestorPort

if TYPE_CHECKING:
    from collections.abc import Iterable

_PRODUCER_KINDS = frozenset({"4", "span_kind_producer", "producer"})
_CONSUMER_KINDS = frozenset({"5", "span_kind_consumer", "consumer"})
_ASYNC_KINDS = _PRODUCER_KINDS | _CONSUMER_KINDS
_CLIENT_KINDS = frozenset({"3", "span_kind_client", "client"})

_STATUS_OK_CODES = frozenset({"1", "status_code_ok", "ok"})
_STATUS_ERR_CODES = frozenset({"2", "status_code_error", "error"})

_ASYNC_SYNC_VALUES = frozenset({"async", "async_fire_forget", "fire_and_forget", "true", "1"})
_FORK_JOIN_VALUES = frozenset(
    {"fork_join", "fork_join_branch", "parallel", "fan_out", "parallel_fan_out", "true", "1"}
)
_LLM_OPERATIONS = frozenset({"chat", "text_completion", "embeddings", "generate_content"})
_CODE_FILE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt", ".rb")
_GIT_ENV_VARS = ("ARCHIGRAM_GIT_SHA", "GIT_COMMIT", "GITHUB_SHA", "CI_COMMIT_SHA")
_NDJSON_SUFFIXES = frozenset({".ndjson", ".jsonl"})
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")

_FLAT_RESOURCE_KEYS = (
    "service.name",
    "service.namespace",
    "host.id",
    "host.name",
    "k8s.pod.uid",
    "container.id",
    "process.pid",
    "service.instance.id",
    "db.system",
    "db.name",
    "messaging.system",
    "messaging.destination.name",
    "peer.service",
)
_FLAT_SPAN_ATTR_KEYS = (
    "service.name",
    "gen_ai.operation.name",
    "gen_ai.agent.name",
    "gen_ai.tool.name",
    "gen_ai.request.model",
    "gen_ai.workflow.id",
    "gen_ai.retry",
    "agent.session_id",
    "agent.task_id",
    "tool.name",
    "retry.attempt",
    "exception.type",
    "archigram.concurrency_mode",
    "archigram.sync_kind",
    "fork_join",
    "code.filepath",
    "code.file.path",
    "code.lineno",
    "code.line.number",
    "code.namespace",
    "code.function",
    "code.function.name",
    "db.system",
    "db.name",
    "messaging.system",
    "messaging.destination.name",
    "peer.service",
    "rpc.system",
    "http.method",
)


class EvidenceGrade(StrEnum):
    """Epistemic trace backing classification stamped into InteractionTraceIR metadata."""

    OBSERVED = "observed"
    ILLUSTRATIVE = "illustrative"


class ServiceMappingConfig(BaseModel):
    """Optional archigram.config.json mapping from service/span names to code targets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    service_mappings: dict[str, str] = Field(default_factory=dict)
    span_prefixes: dict[str, str] = Field(default_factory=dict)
    filepath_aliases: dict[str, str] = Field(default_factory=dict)


class TraceEvidenceMetadata(BaseModel):
    """Validated provenance metadata describing OTLP trace backing evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence: EvidenceGrade
    git_sha: NonBlankStr = "unpinned"
    trace_ids: tuple[str, ...] = Field(default_factory=tuple)
    span_count: int = Field(default=0, ge=0)
    source_format: str = "otlp_json"

    def to_ir_metadata(self) -> dict[str, str]:
        """Serialize evidence metadata into InteractionTraceIR string metadata fields."""
        return {
            "source_format": self.source_format,
            "meta.evidence": self.evidence.value,
            "meta.git_sha": self.git_sha,
            "meta.trace_ids": ",".join(self.trace_ids),
            "meta.span_count": str(self.span_count),
            "meta.evidence_badge": format_evidence_badge(self),
        }


def format_evidence_badge(metadata: TraceEvidenceMetadata) -> str:
    """Format a deterministic human/UI badge summarizing trace evidence and pinned git SHA."""
    short_sha = metadata.git_sha[:12] if metadata.git_sha != "unpinned" else "unpinned"
    if metadata.evidence is EvidenceGrade.OBSERVED and metadata.span_count > 0:
        trace_label = f"{len(metadata.trace_ids)} trace(s)" if metadata.trace_ids else "0 traces"
        return f"OBSERVED ({metadata.span_count} spans, {trace_label}, sha:{short_sha})"
    return f"ILLUSTRATIVE (no observed trace backing, sha:{short_sha})"


def _is_hex_sha(value: str) -> bool:
    return len(value) >= 7 and all(ch in _HEX_CHARS for ch in value)


def _resolve_git_dirs(start_dir: Path) -> tuple[Path, Path] | None:
    for candidate in (start_dir, *start_dir.parents):
        marker = candidate / ".git"
        if marker.is_dir():
            return marker, marker
        if marker.is_file():
            try:
                first_line = marker.read_text(encoding="utf-8").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if not first_line.startswith("gitdir:"):
                return None
            raw_dir = first_line.removeprefix("gitdir:").strip()
            git_dir = Path(raw_dir)
            if not git_dir.is_absolute():
                git_dir = (candidate / git_dir).resolve()
            common_file = git_dir / "commondir"
            if common_file.is_file():
                try:
                    rel = common_file.read_text(encoding="utf-8").strip()
                    common_dir = (git_dir / rel).resolve()
                except OSError:
                    common_dir = git_dir
            else:
                common_dir = git_dir
            return git_dir, common_dir
    return None


def _lookup_packed_ref(common_dir: Path, ref_name: str) -> str | None:
    packed = common_dir / "packed-refs"
    if not packed.is_file():
        return None
    try:
        for line in packed.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "^")):
                continue
            parts = stripped.split(" ", 1)
            if len(parts) == 2 and parts[1] == ref_name and _is_hex_sha(parts[0]):
                return parts[0]
    except OSError:
        return None
    return None


def _read_git_ref_sha(git_dir: Path, common_dir: Path, ref_name: str) -> str | None:
    for base in (git_dir, common_dir):
        ref_path = base / ref_name
        if ref_path.is_file():
            try:
                sha = ref_path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if _is_hex_sha(sha):
                return sha
    return _lookup_packed_ref(common_dir, ref_name)


def _read_git_head_sha(start_dir: Path) -> str | None:
    dirs = _resolve_git_dirs(start_dir)
    if dirs is None:
        return None
    git_dir, common_dir = dirs
    head_file = git_dir / "HEAD"
    try:
        head_text = head_file.read_text(encoding="utf-8").strip() if head_file.is_file() else ""
    except OSError:
        return None
    if _is_hex_sha(head_text):
        return head_text
    if head_text.startswith("ref:"):
        return _read_git_ref_sha(git_dir, common_dir, head_text.removeprefix("ref:").strip())
    return None


_GIT_SUBPROCESS_STRIP_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


def _run_git_rev_parse(start_dir: Path) -> str | None:
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_SUBPROCESS_STRIP_VARS}
    try:
        proc = subprocess.run(  # noqa: S603
            [git_bin, "rev-parse", "HEAD"],
            cwd=start_dir,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and _is_hex_sha(sha) else None


def resolve_git_sha(
    explicit_git_sha: str | None = None,
    repo_root: Path | None = None,
) -> str:
    """Resolve explicit, env, or repository HEAD git SHA, defaulting to 'unpinned'."""
    if explicit_git_sha is not None and explicit_git_sha.strip():
        return explicit_git_sha.strip()
    for env_key in _GIT_ENV_VARS:
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val
    start_dir = (repo_root or Path.cwd()).resolve()
    if not start_dir.exists():
        return "unpinned"
    head_sha = _read_git_head_sha(start_dir)
    if head_sha is not None:
        return head_sha
    cmd_sha = _run_git_rev_parse(start_dir)
    return cmd_sha if cmd_sha is not None else "unpinned"


def build_illustrative_trace_metadata(
    *,
    git_sha: str | None = None,
    source_format: str = "illustrative",
) -> dict[str, str]:
    """Generate explicit illustrative metadata when backing runtime trace evidence is absent."""
    meta = TraceEvidenceMetadata(
        evidence=EvidenceGrade.ILLUSTRATIVE,
        git_sha=resolve_git_sha(git_sha),
        trace_ids=(),
        span_count=0,
        source_format=source_format,
    )
    return meta.to_ir_metadata()


def load_service_mapping_config(
    config: Path | str | ServiceMappingConfig | None = None,
) -> ServiceMappingConfig:
    """Load optional archigram.config.json service/span mapping without failing if omitted."""
    if isinstance(config, ServiceMappingConfig):
        return config
    if config is None:
        candidate = Path.cwd() / "archigram.config.json"
    else:
        raw_path = Path(config)
        candidate = raw_path / "archigram.config.json" if raw_path.is_dir() else raw_path
    if not candidate.is_file():
        return ServiceMappingConfig()
    try:
        raw_text = candidate.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"Invalid service mapping config '{candidate}': {exc}"
        raise ValueError(msg) from exc
    if not isinstance(parsed, dict):
        msg = f"Service mapping config '{candidate}' must be a JSON object"
        raise ValueError(msg)
    return ServiceMappingConfig.model_validate(parsed)


def _normalize_filepath(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _apply_filepath_aliases(path_value: str, aliases: dict[str, str]) -> str:
    normalized = _normalize_filepath(path_value)
    if not normalized or not aliases:
        return normalized
    for prefix in sorted(aliases, key=len, reverse=True):
        norm_prefix = _normalize_filepath(prefix)
        if not norm_prefix:
            continue
        if normalized == norm_prefix or normalized.startswith(norm_prefix):
            replacement = _normalize_filepath(aliases[prefix])
            return replacement + normalized[len(norm_prefix) :]
    return normalized


def _looks_like_filepath(target: str) -> bool:
    return "/" in target or target.endswith(_CODE_FILE_SUFFIXES)


def _resolve_existing_file_path(source: str) -> Path | None:
    stripped = source.lstrip()
    if stripped.startswith(("{", "[")) or "\n" in source or len(source) > 1024:
        return None
    candidate = Path(source)
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def _read_trace_source(
    source: Path | str | bytes,
    source_name: str,
) -> tuple[str, str, str | None, bool]:
    """Resolve Path, JSON/NDJSON string/path, or bytes into (text, sha256, file_path, is_ndjson)."""
    default_file = None if source_name in {"", "<memory>"} else source_name
    if isinstance(source, bytes):
        return (
            source.decode("utf-8"),
            hashlib.sha256(source).hexdigest(),
            default_file,
            False,
        )
    if isinstance(source, Path):
        raw_bytes = source.read_bytes()
        return (
            raw_bytes.decode("utf-8"),
            hashlib.sha256(raw_bytes).hexdigest(),
            str(source),
            source.suffix.lower() in _NDJSON_SUFFIXES,
        )

    existing_file = _resolve_existing_file_path(source)
    if existing_file is not None:
        raw_bytes = existing_file.read_bytes()
        return (
            raw_bytes.decode("utf-8"),
            hashlib.sha256(raw_bytes).hexdigest(),
            str(existing_file),
            existing_file.suffix.lower() in _NDJSON_SUFFIXES,
        )

    raw_bytes = source.encode("utf-8")
    return source, hashlib.sha256(raw_bytes).hexdigest(), default_file, False


def _extract_otlp_any_value(val_obj: Any) -> str:
    """Unwrap an OTLP AnyValue dictionary or primitive into a flat string."""
    if not isinstance(val_obj, dict):
        return str(val_obj).strip()
    for key in ("stringValue", "string_value", "intValue", "int_value", "doubleValue", "boolValue"):
        if key in val_obj and val_obj[key] is not None:
            val = val_obj[key]
            if isinstance(val, bool):
                return "true" if val else "false"
            return str(val).strip()
    if "arrayValue" in val_obj and isinstance(val_obj["arrayValue"], dict):
        values = val_obj["arrayValue"].get("values", [])
        if isinstance(values, list):
            return ",".join(_extract_otlp_any_value(item) for item in values)
    return ""


def _parse_otlp_attributes(raw_attrs: Any) -> dict[str, str]:
    """Normalize OTLP key-value array or dict into a sorted string dictionary."""
    if not raw_attrs:
        return {}
    result: dict[str, str] = {}
    if isinstance(raw_attrs, dict):
        for k, v in raw_attrs.items():
            key = str(k).strip()
            if key and v is not None:
                result[key] = _extract_otlp_any_value(v)
    elif isinstance(raw_attrs, list):
        for item in raw_attrs:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key", "")).strip()
            if not key:
                continue
            val_raw = item.get("value", item.get("val", ""))
            result[key] = _extract_otlp_any_value(val_raw)
    return dict(sorted(result.items()))


def _compute_resource_fingerprint(res_attrs: dict[str, str], service_id: str) -> str:
    """Compute isolated host/process clock domain ID for a resource."""
    host = (
        res_attrs.get("host.id")
        or res_attrs.get("host.name")
        or res_attrs.get("k8s.pod.uid")
        or res_attrs.get("container.id")
        or "local-host"
    )
    pid = res_attrs.get("process.pid") or res_attrs.get("process.runtime.id") or "0"
    instance = (
        res_attrs.get("service.instance.id") or res_attrs.get("telemetry.sdk.instance") or "default"
    )
    return f"clk:{service_id}@{host}:{pid}:{instance}"


def _resolve_resource_identity(
    res_attrs: dict[str, str],
    fallback_idx: int,
) -> tuple[str, str, NodeKind]:
    """Determine (participant_id, label, NodeKind) for an OTLP Resource."""
    svc_name = res_attrs.get("service.name", "").strip()
    svc_ns = res_attrs.get("service.namespace", "").strip()
    agent_name = res_attrs.get("gen_ai.agent.name", "").strip()
    db_sys = res_attrs.get("db.system", "").strip()
    msg_sys = res_attrs.get("messaging.system", "").strip()
    peer_svc = res_attrs.get("peer.service", "").strip()

    if svc_name:
        pid = (
            f"{svc_ns}.{svc_name}" if svc_ns and not svc_name.startswith(f"{svc_ns}.") else svc_name
        )
        label = svc_name
    elif agent_name:
        pid = f"agent.{agent_name}"
        label = agent_name
    elif db_sys:
        db_name = res_attrs.get("db.name") or res_attrs.get("db.namespace") or db_sys
        pid = f"db.{db_sys}.{db_name}" if db_name != db_sys else f"db.{db_sys}"
        label = db_name
    elif msg_sys:
        dest = res_attrs.get("messaging.destination.name") or msg_sys
        pid = f"queue.{msg_sys}.{dest}" if dest != msg_sys else f"queue.{msg_sys}"
        label = dest
    elif peer_svc:
        pid = f"ext.{peer_svc}"
        label = peer_svc
    else:
        host = res_attrs.get("host.id") or res_attrs.get("host.name") or f"resource_{fallback_idx}"
        pid = f"service.{host}"
        label = host

    if db_sys:
        kind = NodeKind.DATABASE
    elif msg_sys:
        kind = NodeKind.QUEUE
    elif not svc_name and not agent_name and peer_svc:
        kind = NodeKind.EXTERNAL
    else:
        kind = NodeKind.SERVICE
    return pid, label, kind


def _parse_nano_timestamp(raw_val: Any, field_name: str) -> int:
    """Parse OTLP startTimeUnixNano / endTimeUnixNano (int or numeric string) into >= 0 int."""
    if raw_val is None or raw_val == "":
        return 0
    if isinstance(raw_val, bool):
        msg = f"Invalid boolean timestamp for {field_name}"
        raise ValueError(msg)
    try:
        ns = int(raw_val)
    except (ValueError, TypeError) as exc:
        msg = f"Invalid OTLP nanosecond timestamp for {field_name}: {raw_val!r}"
        raise ValueError(msg) from exc
    if ns < 0:
        msg = f"Negative OTLP nanosecond timestamp for {field_name}: {ns}"
        raise ValueError(msg)
    return ns


def _normalize_kind_token(raw_kind: Any) -> str:
    """Normalize OTLP SpanKind int or enum name to lowercase token."""
    if raw_kind is None:
        return "unspecified"
    return str(raw_kind).strip().lower()


def _resolve_sync_kind(kind_token: str, span_attrs: dict[str, str]) -> SyncKind:
    """Classify span execution synchrony into SYNC, ASYNC_FIRE_FORGET, or FORK_JOIN_BRANCH."""
    explicit_sync = (
        (
            span_attrs.get("archigram.concurrency_mode")
            or span_attrs.get("archigram.sync_kind")
            or span_attrs.get("sync_kind")
            or span_attrs.get("concurrency.mode")
            or ""
        )
        .strip()
        .lower()
    )
    if (
        explicit_sync in _FORK_JOIN_VALUES
        or span_attrs.get("fork_join", "").strip().lower() in _FORK_JOIN_VALUES
    ):
        return SyncKind.FORK_JOIN_BRANCH
    if (
        explicit_sync in _ASYNC_SYNC_VALUES
        or span_attrs.get("async", "").strip().lower() in _ASYNC_SYNC_VALUES
    ):
        return SyncKind.ASYNC_FIRE_FORGET
    if kind_token in _ASYNC_KINDS or "messaging.system" in span_attrs:
        return SyncKind.ASYNC_FIRE_FORGET
    return SyncKind.SYNC


def _resolve_event_status(raw_status: Any, span_attrs: dict[str, str]) -> EventStatus:
    """Map OTLP status object or status.code attribute into canonical EventStatus."""
    code_raw: Any = None
    if isinstance(raw_status, dict):
        code_raw = raw_status.get("code", raw_status.get("statusCode"))
    elif raw_status is not None:
        code_raw = raw_status
    if code_raw is None:
        code_raw = span_attrs.get("otel.status_code")
    token = str(code_raw or "").strip().lower()
    if token in _STATUS_OK_CODES:
        return EventStatus.OK
    if token in _STATUS_ERR_CODES:
        return EventStatus.ERROR
    return EventStatus.UNSET


@dataclass(frozen=True, slots=True)
class _RawSpanRecord:
    """Intermediate normalized OTLP span record prior to cross-span resolution."""

    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    kind_token: str
    start_ns: int
    end_ns: int
    status: EventStatus
    span_attrs: dict[str, str]
    link_span_ids: tuple[str, ...]
    resource_participant_id: str
    resource_label: str
    resource_kind: NodeKind
    resource_clock_domain_id: str
    scope_name: str
    service_name: str


def _extract_span_links(raw_links: Any, self_span_id: str) -> tuple[str, ...]:
    """Extract unique non-self linked spanIds in deterministic order."""
    if not isinstance(raw_links, list):
        return ()
    seen: set[str] = set()
    links: list[str] = []
    for item in raw_links:
        if not isinstance(item, dict):
            continue
        target = str(item.get("spanId") or item.get("span_id") or "").strip()
        if target and target != self_span_id and target not in seen:
            seen.add(target)
            links.append(target)
    return tuple(links)


def _merge_span_events(raw_events: Any, span_attrs: dict[str, str]) -> None:
    """Extract AI-agent retry, tool, and exception attributes from OTLP span events."""
    if not isinstance(raw_events, list):
        return
    for event_obj in raw_events:
        if not isinstance(event_obj, dict):
            continue
        ev_name = str(event_obj.get("name") or "").strip()
        ev_attrs = _parse_otlp_attributes(event_obj.get("attributes"))
        if ev_name == "exception" or "exception.type" in ev_attrs:
            exc_type = ev_attrs.get("exception.type", "").strip()
            if exc_type:
                span_attrs.setdefault("exception.type", exc_type)
        if "retry" in ev_name.lower() or "retry.attempt" in ev_attrs or "gen_ai.retry" in ev_attrs:
            span_attrs.setdefault("gen_ai.retry", ev_attrs.get("gen_ai.retry") or "true")
            if "retry.attempt" in ev_attrs:
                span_attrs.setdefault("retry.attempt", ev_attrs["retry.attempt"])
        for key in ("gen_ai.tool.name", "tool.name", "gen_ai.operation.name", "gen_ai.agent.name"):
            if key in ev_attrs:
                span_attrs.setdefault(key, ev_attrs[key])


def _normalize_span_code_attrs(span_attrs: dict[str, str], res_service_name: str) -> None:
    """Normalize code.filepath, code.lineno, code.function, and service.name in span_attrs."""
    if res_service_name:
        span_attrs.setdefault("service.name", res_service_name)
    raw_file = (span_attrs.get("code.filepath") or span_attrs.get("code.file.path") or "").strip()
    if raw_file:
        span_attrs["code.filepath"] = _normalize_filepath(raw_file)
    raw_func = (
        span_attrs.get("code.function") or span_attrs.get("code.function.name") or ""
    ).strip()
    if raw_func:
        span_attrs["code.function"] = raw_func
    raw_lineno = (span_attrs.get("code.lineno") or span_attrs.get("code.line.number") or "").strip()
    if raw_lineno:
        try:
            parsed_line = int(raw_lineno)
        except ValueError:
            parsed_line = 0
        if parsed_line >= 1:
            span_attrs["code.lineno"] = str(parsed_line)


@dataclass(frozen=True, slots=True)
class _ResourceIdentity:
    """Resolved OTLP resource participant and clock-domain context."""

    participant_id: str
    label: str
    kind: NodeKind
    clock_domain_id: str
    service_name: str


def _build_resource_identity(res_attrs: dict[str, str], res_idx: int) -> _ResourceIdentity:
    pid, label, kind = _resolve_resource_identity(res_attrs, res_idx)
    clock = _compute_resource_fingerprint(res_attrs, pid)
    return _ResourceIdentity(
        participant_id=pid,
        label=label,
        kind=kind,
        clock_domain_id=clock,
        service_name=res_attrs.get("service.name", "").strip(),
    )


def _parse_single_span(
    span_obj: dict[str, Any],
    res_ctx: _ResourceIdentity,
    scope_name: str,
) -> _RawSpanRecord | None:
    """Parse one OTLP span dictionary into _RawSpanRecord."""
    span_id = str(span_obj.get("spanId") or span_obj.get("span_id") or "").strip()
    if not span_id:
        return None
    trace_id = str(span_obj.get("traceId") or span_obj.get("trace_id") or "").strip()
    raw_parent = str(span_obj.get("parentSpanId") or span_obj.get("parent_span_id") or "").strip()
    parent_span_id = (
        None if not raw_parent or raw_parent == span_id or set(raw_parent) == {"0"} else raw_parent
    )

    name = str(span_obj.get("name") or "").strip() or span_id
    kind_token = _normalize_kind_token(span_obj.get("kind"))
    start_ns = _parse_nano_timestamp(
        span_obj.get("startTimeUnixNano", span_obj.get("start_time_unix_nano", 0)),
        "startTimeUnixNano",
    )
    end_ns = _parse_nano_timestamp(
        span_obj.get("endTimeUnixNano", span_obj.get("end_time_unix_nano", start_ns)),
        "endTimeUnixNano",
    )
    if end_ns < start_ns:
        msg = (
            f"OTLP span '{span_id}' has endTimeUnixNano ({end_ns}) < startTimeUnixNano ({start_ns})"
        )
        raise ValueError(msg)

    span_attrs = _parse_otlp_attributes(span_obj.get("attributes"))
    for key in _FLAT_SPAN_ATTR_KEYS:
        if key in span_obj and span_obj[key] is not None and key not in span_attrs:
            span_attrs[key] = str(span_obj[key]).strip()
    _merge_span_events(span_obj.get("events"), span_attrs)
    _normalize_span_code_attrs(span_attrs, res_ctx.service_name)
    if scope_name:
        span_attrs.setdefault("otel.scope.name", scope_name)

    status = _resolve_event_status(span_obj.get("status"), span_attrs)
    links = _extract_span_links(span_obj.get("links"), span_id)

    return _RawSpanRecord(
        span_id=span_id,
        trace_id=trace_id,
        parent_span_id=parent_span_id,
        name=name,
        kind_token=kind_token,
        start_ns=start_ns,
        end_ns=end_ns,
        status=status,
        span_attrs=dict(sorted(span_attrs.items())),
        link_span_ids=links,
        resource_participant_id=res_ctx.participant_id,
        resource_label=res_ctx.label,
        resource_kind=res_ctx.kind,
        resource_clock_domain_id=res_ctx.clock_domain_id,
        scope_name=scope_name,
        service_name=res_ctx.service_name or span_attrs.get("service.name", ""),
    )


def _collect_scope_entry_spans(
    scope_entry: dict[str, Any],
    res_idx: int,
    res_identity: _ResourceIdentity | None = None,
) -> list[_RawSpanRecord]:
    """Extract spans from a single OTLP ScopeSpans object."""
    if res_identity is None:
        res_obj = scope_entry.get("resource")
        res_attrs = _parse_otlp_attributes(
            res_obj.get("attributes") if isinstance(res_obj, dict) else None
        )
        res_identity = _build_resource_identity(res_attrs, res_idx)

    scope_obj = scope_entry.get("scope") or scope_entry.get("instrumentationLibrary")
    scope_name = str(scope_obj.get("name", "")).strip() if isinstance(scope_obj, dict) else ""
    spans_list = scope_entry.get("spans", [])
    if not isinstance(spans_list, list):
        return []
    records: list[_RawSpanRecord] = []
    for span_obj in spans_list:
        if isinstance(span_obj, dict):
            rec = _parse_single_span(span_obj, res_identity, scope_name)
            if rec is not None:
                records.append(rec)
    return records


def _collect_resource_entry_spans(
    res_entry: dict[str, Any],
    res_idx: int,
) -> list[_RawSpanRecord]:
    """Extract all valid spans from a single OTLP ResourceSpans object."""
    res_obj = res_entry.get("resource")
    res_attrs = _parse_otlp_attributes(
        res_obj.get("attributes") if isinstance(res_obj, dict) else None
    )
    res_identity = _build_resource_identity(res_attrs, res_idx)

    scope_list = (
        res_entry.get("scopeSpans")
        or res_entry.get("scope_spans")
        or res_entry.get("instrumentationLibrarySpans")
        or []
    )
    if not isinstance(scope_list, list):
        return []

    records: list[_RawSpanRecord] = []
    for scope_entry in scope_list:
        if isinstance(scope_entry, dict):
            records.extend(_collect_scope_entry_spans(scope_entry, res_idx, res_identity))
    return records


def _collect_flat_span_record(span_obj: dict[str, Any], res_idx: int) -> list[_RawSpanRecord]:
    """Extract one normalized flat span dict (with optional inline resource/scope fields)."""
    res_attrs: dict[str, str] = {}
    raw_res = span_obj.get("resource")
    if isinstance(raw_res, dict):
        inner = raw_res.get("attributes", raw_res)
        res_attrs.update(_parse_otlp_attributes(inner))
    raw_res_attrs = span_obj.get("resourceAttributes") or span_obj.get("resource_attributes")
    res_attrs.update(_parse_otlp_attributes(raw_res_attrs))

    span_inline_attrs = _parse_otlp_attributes(span_obj.get("attributes"))
    for key in _FLAT_RESOURCE_KEYS:
        if key not in res_attrs:
            if key in span_obj and span_obj[key] is not None:
                res_attrs[key] = str(span_obj[key]).strip()
            elif key in span_inline_attrs:
                res_attrs[key] = span_inline_attrs[key]
    if "service.name" not in res_attrs and "service_name" in span_obj:
        res_attrs["service.name"] = str(span_obj["service_name"]).strip()
    if "service.name" not in res_attrs and "gen_ai.agent.name" in span_inline_attrs:
        res_attrs["gen_ai.agent.name"] = span_inline_attrs["gen_ai.agent.name"]

    res_identity = _build_resource_identity(res_attrs, res_idx)
    scope_obj = span_obj.get("scope")
    scope_name = (
        str(scope_obj.get("name", "")).strip()
        if isinstance(scope_obj, dict)
        else str(span_obj.get("scopeName") or span_obj.get("scope_name") or "").strip()
    )
    rec = _parse_single_span(span_obj, res_identity, scope_name)
    return [rec] if rec is not None else []


def _collect_raw_spans(payload: dict[str, Any]) -> list[_RawSpanRecord]:
    """Traverse ExportTraceServiceRequest resourceSpans -> scopeSpans -> spans."""
    res_spans = payload.get("resourceSpans")
    if res_spans is None:
        res_spans = payload.get("resource_spans", [])
    if not isinstance(res_spans, list):
        msg = "OTLP payload 'resourceSpans' must be a JSON array"
        raise ValueError(msg)

    records: list[_RawSpanRecord] = []
    for res_idx, res_entry in enumerate(res_spans):
        if isinstance(res_entry, dict):
            records.extend(_collect_resource_entry_spans(res_entry, res_idx))
    return records


def _collect_ndjson_dict(
    parsed: dict[str, Any],
    res_counter: list[int],
) -> list[_RawSpanRecord]:
    result: list[_RawSpanRecord] = []
    if "resourceSpans" in parsed or "resource_spans" in parsed:
        result = _collect_raw_spans(parsed)
    elif (
        "scopeSpans" in parsed or "scope_spans" in parsed or "instrumentationLibrarySpans" in parsed
    ):
        idx = res_counter[0]
        res_counter[0] += 1
        result = _collect_resource_entry_spans(parsed, idx)
    elif "spans" in parsed:
        idx = res_counter[0]
        res_counter[0] += 1
        result = _collect_scope_entry_spans(parsed, idx)
    elif "spanId" in parsed or "span_id" in parsed:
        idx = res_counter[0]
        res_counter[0] += 1
        result = _collect_flat_span_record(parsed, idx)
    return result


def _collect_ndjson_object(
    parsed: Any,
    line_no: int,
    res_counter: list[int],
) -> list[_RawSpanRecord]:
    """Dispatch one parsed NDJSON line (request, resourceSpans, scopeSpans, or flat span)."""
    if isinstance(parsed, list):
        records: list[_RawSpanRecord] = []
        for item in parsed:
            if not isinstance(item, dict):
                msg = f"Invalid OTLP NDJSON at line {line_no}: array items must be JSON objects"
                raise ValueError(msg)
            records.extend(_collect_ndjson_dict(item, res_counter))
        return records

    if not isinstance(parsed, dict):
        msg = (
            f"Invalid OTLP NDJSON at line {line_no}: expected JSON object or array, "
            f"got {type(parsed).__name__}"
        )
        raise ValueError(msg)

    return _collect_ndjson_dict(parsed, res_counter)


def _infer_ai_synthetic_target(
    rec: _RawSpanRecord,
    attrs: dict[str, str],
) -> tuple[str, str, NodeKind] | None:
    tool_name = (attrs.get("gen_ai.tool.name") or attrs.get("tool.name") or "").strip()
    if tool_name:
        return f"tool.{tool_name}", tool_name, NodeKind.COMPONENT

    op_name = attrs.get("gen_ai.operation.name", "").strip().lower()
    model_name = attrs.get("gen_ai.request.model", "").strip()
    if model_name and (op_name in _LLM_OPERATIONS or op_name != "invoke_agent"):
        return f"model.{model_name}", model_name, NodeKind.EXTERNAL

    agent_name = attrs.get("gen_ai.agent.name", "").strip()
    if (
        agent_name
        and agent_name != rec.resource_label
        and f"agent.{agent_name}" != rec.resource_participant_id
        and (op_name == "invoke_agent" or rec.kind_token in _CLIENT_KINDS)
    ):
        return f"agent.{agent_name}", agent_name, NodeKind.SERVICE
    return None


def _infer_synthetic_target(
    rec: _RawSpanRecord,
) -> tuple[str, str, NodeKind] | None:
    """Detect virtual database, messaging queue, AI tool/model, or external peer target."""
    attrs = rec.span_attrs
    target: tuple[str, str, NodeKind] | None = None
    db_sys = attrs.get("db.system", "").strip()
    msg_sys = attrs.get("messaging.system", "").strip()
    msg_dest = (
        attrs.get("messaging.destination.name") or attrs.get("messaging.destination") or ""
    ).strip()

    if db_sys:
        db_name = attrs.get("db.name") or attrs.get("db.namespace") or db_sys
        pid = f"db.{db_sys}.{db_name}" if db_name != db_sys else f"db.{db_sys}"
        target = (pid, db_name, NodeKind.DATABASE)
    elif msg_sys or msg_dest or rec.kind_token in _PRODUCER_KINDS:
        if not (rec.kind_token in _CONSUMER_KINDS and not (msg_sys or msg_dest)):
            broker = msg_sys or "broker"
            dest = msg_dest or broker
            pid = f"queue.{broker}.{dest}" if dest != broker else f"queue.{broker}"
            target = (pid, dest, NodeKind.QUEUE)
    else:
        target = _infer_ai_synthetic_target(rec, attrs)
        if target is None:
            peer = (
                attrs.get("peer.service")
                or attrs.get("net.peer.name")
                or attrs.get("server.address")
                or ""
            ).strip()
            if peer and rec.kind_token in _CLIENT_KINDS:
                target = (f"ext.{peer}", peer, NodeKind.EXTERNAL)
    return target


def _uf_find(uf: dict[str, str], node: str) -> str:
    root = node
    while uf[root] != root:
        root = uf[root]
    curr = node
    while uf[curr] != root:
        nxt = uf[curr]
        uf[curr] = root
        curr = nxt
    return root


def _collect_reachable(start: str, adj: dict[str, set[str]]) -> set[str]:
    """Collect all nodes reachable from start in directed graph adj."""
    visited: set[str] = {start}
    queue: deque[str] = deque([start])
    while queue:
        curr = queue.popleft()
        for nxt in adj.get(curr, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def _sanitize_causal_dag(
    by_id: dict[str, _RawSpanRecord],
) -> tuple[dict[str, str | None], dict[str, tuple[str, ...]]]:
    """Filter missing references and deterministically break any parent or link cycles."""
    sorted_ids = sorted(by_id)
    adj: dict[str, set[str]] = {sid: set() for sid in sorted_ids}
    uf: dict[str, str] = {sid: sid for sid in sorted_ids}
    clean_parents: dict[str, str | None] = {}

    for sid in sorted_ids:
        parent = by_id[sid].parent_span_id
        if parent is not None and parent in by_id:
            r_sid = _uf_find(uf, sid)
            r_par = _uf_find(uf, parent)
            if r_sid != r_par:
                uf[r_sid] = r_par
                clean_parents[sid] = parent
                adj[parent].add(sid)
                continue
        clean_parents[sid] = None

    clean_links: dict[str, tuple[str, ...]] = {}
    for sid in sorted_ids:
        links = by_id[sid].link_span_ids
        if not links:
            clean_links[sid] = ()
            continue
        if not adj[sid]:
            accepted = [lid for lid in sorted(links) if lid in by_id and lid != sid]
            for lid in accepted:
                adj[lid].add(sid)
            clean_links[sid] = tuple(accepted)
            continue
        reachable = _collect_reachable(sid, adj)
        accepted = []
        for lid in sorted(links):
            if lid in by_id and lid != sid and lid not in reachable:
                adj[lid].add(sid)
                accepted.append(lid)
        clean_links[sid] = tuple(accepted)

    return clean_parents, clean_links


def _resolve_caller_and_callee(
    rec: _RawSpanRecord,
    parent_rec: _RawSpanRecord | None,
    participants: dict[str, TraceParticipant],
    stamp: ProvenanceStamp,
) -> tuple[str, str, str]:
    """Determine (caller_id, callee_id, clock_domain_id) enforcing caller clock isolation."""
    clock_domain_id = (
        parent_rec.resource_clock_domain_id
        if parent_rec is not None
        else rec.resource_clock_domain_id
    )
    synthetic = _infer_synthetic_target(rec)
    if synthetic is not None:
        target_pid, target_label, target_kind = synthetic
        if target_pid not in participants:
            participants[target_pid] = TraceParticipant(
                participant_id=target_pid,
                symbol_id=target_pid,
                label=target_label,
                kind=target_kind,
                provenance=stamp,
            )
        if rec.kind_token in _CONSUMER_KINDS:
            return target_pid, rec.resource_participant_id, clock_domain_id
        return rec.resource_participant_id, target_pid, clock_domain_id

    caller_id = (
        parent_rec.resource_participant_id
        if parent_rec is not None
        else rec.resource_participant_id
    )
    return caller_id, rec.resource_participant_id, clock_domain_id


def _lookup_mapped_target(
    rec: _RawSpanRecord,
    mapping: ServiceMappingConfig,
) -> tuple[str | None, str | None]:
    """Resolve optional span-prefix or service-level code target from ServiceMappingConfig."""
    span_target: str | None = None
    for prefix in sorted(mapping.span_prefixes, key=len, reverse=True):
        if rec.name.startswith(prefix):
            span_target = mapping.span_prefixes[prefix].strip()
            break

    service_target: str | None = None
    for candidate in (
        rec.service_name,
        rec.resource_participant_id,
        rec.span_attrs.get("gen_ai.agent.name", ""),
    ):
        if candidate and candidate in mapping.service_mappings:
            service_target = mapping.service_mappings[candidate].strip()
            break
    return span_target, service_target


def _resolve_span_provenance_and_attrs(
    rec: _RawSpanRecord,
    base_stamp: ProvenanceStamp,
    mapping: ServiceMappingConfig,
    stamp_cache: dict[tuple[str | None, tuple[int, int] | None], ProvenanceStamp],
) -> tuple[dict[str, str], ProvenanceStamp]:
    """Resolve normalized code attributes, config fallback targets, and event ProvenanceStamp."""
    attrs = rec.span_attrs
    raw_file = attrs.get("code.filepath", "").strip()
    span_target, service_target = _lookup_mapped_target(rec, mapping)

    resolved_file: str | None = None
    if raw_file:
        resolved_file = _apply_filepath_aliases(raw_file, mapping.filepath_aliases)
        if resolved_file != raw_file:
            attrs = {**attrs, "code.filepath": resolved_file}
    else:
        fallback_target = span_target or service_target
        if fallback_target:
            normalized_target = _apply_filepath_aliases(fallback_target, mapping.filepath_aliases)
            attrs = {**attrs, "archigram.mapped_target": normalized_target}
            if _looks_like_filepath(normalized_target):
                resolved_file = normalized_target
                attrs["code.filepath"] = normalized_target

    line_span: tuple[int, int] | None = None
    raw_lineno = attrs.get("code.lineno", "").strip()
    if raw_lineno:
        try:
            lineno = int(raw_lineno)
        except ValueError:
            lineno = 0
        if lineno >= 1:
            line_span = (lineno, lineno)

    eff_file = resolved_file if resolved_file is not None else base_stamp.file_path
    if eff_file == base_stamp.file_path and line_span is None:
        return attrs, base_stamp

    cache_key = (eff_file, line_span)
    cached = stamp_cache.get(cache_key)
    if cached is None:
        cached = base_stamp.model_copy(update={"file_path": eff_file, "line_span": line_span})
        stamp_cache[cache_key] = cached
    return attrs, cached


def _is_tool_call_record(rec: _RawSpanRecord) -> bool:
    attrs = rec.span_attrs
    return bool(
        attrs.get("gen_ai.tool.name")
        or attrs.get("tool.name")
        or attrs.get("gen_ai.operation.name", "").strip().lower() == "execute_tool"
    )


def _detect_parallel_tool_event_ids(
    by_id: dict[str, _RawSpanRecord],
    clean_parents: dict[str, str | None],
    sync_kinds: dict[str, SyncKind],
    clock_domains: dict[str, str],
) -> set[str]:
    """Identify overlapping sibling tool calls under the same parent_event_id and clock domain."""
    groups: dict[tuple[str, str], list[tuple[int, int, str]]] = {}
    for sid, rec in by_id.items():
        parent_id = clean_parents[sid]
        if (
            parent_id is None
            or sync_kinds[sid] is not SyncKind.SYNC
            or not _is_tool_call_record(rec)
        ):
            continue
        groups.setdefault((parent_id, clock_domains[sid]), []).append(
            (rec.start_ns, rec.end_ns, sid)
        )

    parallel_ids: set[str] = set()
    for intervals in groups.values():
        if len(intervals) < 2:
            continue
        intervals.sort()
        prev_start, max_end, active_id = intervals[0]
        for start_ns, end_ns, sid in intervals[1:]:
            if start_ns < max_end or start_ns == prev_start:
                parallel_ids.add(active_id)
                parallel_ids.add(sid)
            if end_ns > max_end:
                max_end = end_ns
                active_id = sid
            prev_start = start_ns
    return parallel_ids


def _build_interaction_trace(
    records: list[_RawSpanRecord],
    stamp: ProvenanceStamp,
    *,
    source_format: str = "otlp_json",
    git_sha: str | None = None,
    mapping: ServiceMappingConfig | None = None,
) -> InteractionTraceIR:
    """Assemble validated InteractionTraceIR from normalized span records."""
    effective_mapping = mapping or ServiceMappingConfig()
    by_id: dict[str, _RawSpanRecord] = {}
    for rec in sorted(records, key=lambda r: (r.start_ns, r.end_ns, r.span_id)):
        by_id.setdefault(rec.span_id, rec)

    sorted_ids = sorted(by_id)
    participants: dict[str, TraceParticipant] = {}
    for sid in sorted_ids:
        rec = by_id[sid]
        pid = rec.resource_participant_id
        if pid not in participants:
            _, svc_target = _lookup_mapped_target(rec, effective_mapping)
            symbol_id = svc_target or pid
            participants[pid] = TraceParticipant(
                participant_id=pid,
                symbol_id=symbol_id,
                label=rec.resource_label,
                kind=rec.resource_kind,
                provenance=stamp,
            )

    clean_parents, clean_links = _sanitize_causal_dag(by_id)
    resolved_edges: dict[str, tuple[str, str, str]] = {}
    sync_kinds: dict[str, SyncKind] = {}
    clock_domains: dict[str, str] = {}

    for sid in sorted_ids:
        rec = by_id[sid]
        parent_id = clean_parents[sid]
        parent_rec = by_id.get(parent_id) if parent_id is not None else None
        caller_id, callee_id, clock_domain_id = _resolve_caller_and_callee(
            rec, parent_rec, participants, stamp
        )
        resolved_edges[sid] = (caller_id, callee_id, clock_domain_id)
        sync_kinds[sid] = _resolve_sync_kind(rec.kind_token, rec.span_attrs)
        clock_domains[sid] = clock_domain_id

    parallel_tool_ids = _detect_parallel_tool_event_ids(
        by_id, clean_parents, sync_kinds, clock_domains
    )
    stamp_cache: dict[tuple[str | None, tuple[int, int] | None], ProvenanceStamp] = {}
    events: dict[str, TraceEvent] = {}
    unique_trace_ids: set[str] = set()

    for sid in sorted_ids:
        rec = by_id[sid]
        if rec.trace_id:
            unique_trace_ids.add(rec.trace_id)
        caller_id, callee_id, clock_domain_id = resolved_edges[sid]
        attrs, ev_stamp = _resolve_span_provenance_and_attrs(
            rec, stamp, effective_mapping, stamp_cache
        )
        eff_sync = SyncKind.FORK_JOIN_BRANCH if sid in parallel_tool_ids else sync_kinds[sid]
        events[sid] = TraceEvent(
            event_id=sid,
            caller_id=caller_id,
            callee_id=callee_id,
            signature=rec.name,
            parent_event_id=clean_parents[sid],
            causal_links=clean_links[sid],
            clock_domain_id=clock_domain_id,
            start_ns=rec.start_ns,
            end_ns=rec.end_ns,
            sync_kind=eff_sync,
            status=rec.status,
            attributes=attrs,
            provenance=ev_stamp,
        )

    sorted_trace_ids = tuple(sorted(unique_trace_ids))
    canonical_trace_id = sorted_trace_ids[0] if sorted_trace_ids else "default"
    evidence_meta = TraceEvidenceMetadata(
        evidence=EvidenceGrade.OBSERVED if events else EvidenceGrade.ILLUSTRATIVE,
        git_sha=resolve_git_sha(git_sha),
        trace_ids=sorted_trace_ids,
        span_count=len(events),
        source_format=source_format,
    )
    sorted_participants = {k: participants[k] for k in sorted(participants)}
    return InteractionTraceIR(
        trace_id=canonical_trace_id,
        participants=sorted_participants,
        events=events,
        metadata=evidence_meta.to_ir_metadata(),
    )


def _parse_ndjson_lines(
    lines: Iterable[str],
    hasher: Any | None = None,
) -> tuple[list[_RawSpanRecord], int]:
    """Stream-parse NDJSON lines into _RawSpanRecord objects while raising line-numbered errors."""
    records: list[_RawSpanRecord] = []
    res_counter = [0]
    non_empty_count = 0

    for line_no, raw_line in enumerate(lines, start=1):
        if hasher is not None:
            hasher.update(raw_line.encode("utf-8"))
        stripped = raw_line.strip()
        if not stripped:
            continue
        non_empty_count += 1
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            msg = f"Invalid OpenTelemetry OTLP NDJSON at line {line_no}: {exc}"
            raise ValueError(msg) from exc
        records.extend(_collect_ndjson_object(parsed, line_no, res_counter))

    if non_empty_count == 0:
        msg = "Cannot ingest empty OpenTelemetry OTLP NDJSON payload"
        raise ValueError(msg)
    return records, non_empty_count


def _stream_ndjson_source(
    source: Path | str | bytes | Iterable[str],
    source_name: str,
) -> tuple[list[_RawSpanRecord], str, str | None]:
    """Stream Path, str, bytes, or line iterable as OTLP NDJSON without double buffering."""
    default_file = None if source_name in {"", "<memory>"} else source_name
    if isinstance(source, Path):
        hasher = hashlib.sha256()
        with source.open("r", encoding="utf-8") as handle:
            records, _ = _parse_ndjson_lines(handle, hasher=hasher)
        return records, hasher.hexdigest(), str(source)

    if isinstance(source, bytes):
        text = source.decode("utf-8")
        records, _ = _parse_ndjson_lines(text.splitlines(keepends=True))
        return records, hashlib.sha256(source).hexdigest(), default_file

    if isinstance(source, str):
        existing_file = _resolve_existing_file_path(source)
        if existing_file is not None:
            hasher = hashlib.sha256()
            with existing_file.open("r", encoding="utf-8") as handle:
                records, _ = _parse_ndjson_lines(handle, hasher=hasher)
            return records, hasher.hexdigest(), str(existing_file)
        records, _ = _parse_ndjson_lines(source.splitlines(keepends=True))
        return records, hashlib.sha256(source.encode("utf-8")).hexdigest(), default_file

    hasher = hashlib.sha256()
    records, _ = _parse_ndjson_lines(source, hasher=hasher)
    return records, hasher.hexdigest(), default_file


def _parse_single_json_or_ndjson(
    json_text: str,
) -> tuple[list[_RawSpanRecord], str]:
    """Parse single OTLP JSON payload or fall back to multi-line NDJSON stream."""
    try:
        parsed = json.loads(json_text)
    except json.JSONDecodeError as exc:
        lines = json_text.splitlines(keepends=True)
        non_empty = sum(1 for ln in lines if ln.strip())
        if non_empty <= 1:
            msg = f"Invalid OpenTelemetry OTLP JSON payload (line 1): {exc}"
            raise ValueError(msg) from exc
        records, _ = _parse_ndjson_lines(lines)
        return records, "otlp_ndjson"

    if isinstance(parsed, dict):
        if "resourceSpans" in parsed or "resource_spans" in parsed:
            return _collect_raw_spans(parsed), "otlp_json"
        if "spanId" in parsed or "span_id" in parsed or "spans" in parsed:
            return _collect_ndjson_object(parsed, 1, [0]), "otlp_json"
        return _collect_raw_spans(parsed), "otlp_json"

    msg = "OpenTelemetry OTLP JSON root must be an object"
    raise ValueError(msg)


class OtelTraceIngestor(TraceIngestorPort):
    """Ingest OpenTelemetry (OTLP) JSON and NDJSON traces into Canonical InteractionTraceIR."""

    source_format: str = "otlp_json"

    def __init__(
        self,
        *,
        config: Path | str | ServiceMappingConfig | None = None,
        git_sha: str | None = None,
    ) -> None:
        self._default_config = config
        self._default_git_sha = git_sha

    @property
    def extractor_name(self) -> str:
        """Canonical extractor identifier recorded in OBSERVED provenance stamps."""
        return "otlp-json"

    def ingest_ndjson(
        self,
        source: Path | str | bytes | Iterable[str],
        *,
        source_name: str = "<memory>",
        git_sha: str | None = None,
        config: Path | str | ServiceMappingConfig | None = None,
    ) -> InteractionTraceIR:
        """Stream-ingest multi-line OTLP NDJSON (file, string, bytes, or line iterable)."""
        records, input_sha256, file_path = _stream_ndjson_source(source, source_name)
        mapping = load_service_mapping_config(
            config if config is not None else self._default_config
        )
        stamp = ProvenanceStamp(
            grade=ProvenanceGrade.OBSERVED,
            extractor=self.extractor_name,
            input_sha256=input_sha256,
            file_path=file_path,
        )
        return _build_interaction_trace(
            records,
            stamp,
            source_format="otlp_ndjson",
            git_sha=git_sha if git_sha is not None else self._default_git_sha,
            mapping=mapping,
        )

    def ingest(
        self,
        source: Path | str | bytes | Iterable[str] | None = None,
        *,
        raw_payload: Path | str | bytes | Iterable[str] | None = None,
        source_name: str = "<memory>",
        git_sha: str | None = None,
        config: Path | str | ServiceMappingConfig | None = None,
    ) -> InteractionTraceIR:
        """Parse an OTLP JSON or NDJSON trace payload/stream into InteractionTraceIR."""
        effective_source = raw_payload if raw_payload is not None else source
        if effective_source is None:
            msg = "Cannot ingest missing OpenTelemetry OTLP JSON payload"
            raise ValueError(msg)

        eff_git_sha = git_sha if git_sha is not None else self._default_git_sha
        eff_config = config if config is not None else self._default_config
        if not isinstance(effective_source, (Path, str, bytes)):
            return self.ingest_ndjson(
                effective_source,
                source_name=source_name,
                git_sha=eff_git_sha,
                config=eff_config,
            )

        if (
            isinstance(effective_source, Path)
            and effective_source.suffix.lower() in _NDJSON_SUFFIXES
        ):
            return self.ingest_ndjson(
                effective_source,
                source_name=source_name,
                git_sha=eff_git_sha,
                config=eff_config,
            )

        json_text, input_sha256, file_path, is_ndjson = _read_trace_source(
            effective_source, source_name
        )
        if not json_text.strip():
            msg = "Cannot ingest empty OpenTelemetry OTLP JSON payload"
            raise ValueError(msg)

        if is_ndjson:
            records, _ = _parse_ndjson_lines(json_text.splitlines(keepends=True))
            detected_format = "otlp_ndjson"
        else:
            records, detected_format = _parse_single_json_or_ndjson(json_text)

        mapping = load_service_mapping_config(eff_config)
        stamp = ProvenanceStamp(
            grade=ProvenanceGrade.OBSERVED,
            extractor=self.extractor_name,
            input_sha256=input_sha256,
            file_path=file_path,
        )
        return _build_interaction_trace(
            records,
            stamp,
            source_format=detected_format,
            git_sha=eff_git_sha,
            mapping=mapping,
        )
