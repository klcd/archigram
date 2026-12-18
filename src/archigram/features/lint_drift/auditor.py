"""Static-vs.-runtime drift auditor (shadow edges, dead couplings, false parallelism)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from archigram.domain.concurrency import (
    ConcurrencyMode,
    SpanInterval,
    cluster_overlapping_siblings,
)
from archigram.domain.drift import (
    DiagnosticSeverity,
    DriftAuditReport,
    DriftCitation,
    DriftFinding,
    DriftKind,
)
from archigram.domain.ir import (
    EdgeRelation,
    InteractionTraceIR,
    IRNode,
    NodeKind,
    StructuralGraphIR,
    SyncKind,
    TraceEvent,
    TraceParticipant,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_CODE_SUFFIXES = (
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
)
_MODULE_BOUNDARY_KINDS = frozenset({NodeKind.MODULE, NodeKind.SERVICE})
_CONCURRENT_ATTR_TOKENS = frozenset(
    {
        "fork_join",
        "fork_join_branch",
        "parallel",
        "fan_out",
        "parallel_fan_out",
        "async",
        "async_fire_forget",
        "fire_and_forget",
        "concurrent",
        "true",
        "1",
    }
)
_LOCK_ATTR_KEYS = (
    "archigram.lock_id",
    "lock.id",
    "lock.name",
    "mutex.name",
    "thread.lock",
    "bottleneck.reason",
)
_NON_TRAVERSAL_RELATIONS = frozenset({EdgeRelation.INHERITS, EdgeRelation.IMPLEMENTS})
_SYNTHETIC_PREFIXES = ("db.", "queue.", "ext.", "tool.", "model.")
_EXTERNAL_SYNTHETIC_PREFIXES = ("db.", "queue.", "ext.", "model.")
_MAX_CITATIONS_PER_FINDING = 5


def _normalize_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _strip_code_ext(path_val: str) -> str:
    for suffix in _CODE_SUFFIXES:
        if path_val.endswith(suffix):
            return path_val[: -len(suffix)]
    return path_val


def _dotted_module_from_path(path_val: str) -> str:
    stem = _strip_code_ext(_normalize_path(path_val))
    for tail in ("/__init__", "/index"):
        if stem.endswith(tail):
            stem = stem[: -len(tail)]
    return stem.replace("/", ".")


def _norm_token(raw: str) -> str:
    return raw.strip().lower().replace("-", "_")


def _finding_digest(kind: DriftKind, source_id: str, target_id: str, extra: str = "") -> str:
    payload = f"{kind.value}|{source_id}|{target_id}|{extra}".encode()
    return f"drift:{kind.value}:{hashlib.sha256(payload).hexdigest()[:10]}"


def _format_ns(duration_ns: int) -> str:
    if duration_ns < 1_000:
        return f"{duration_ns}ns"
    if duration_ns < 1_000_000:
        return f"{duration_ns / 1_000:.1f}us"
    if duration_ns < 1_000_000_000:
        return f"{duration_ns / 1_000_000:.2f}ms"
    return f"{duration_ns / 1_000_000_000:.2f}s"


@dataclass(frozen=True, slots=True)
class _ResolvedEndpoint:
    raw_id: str
    static_id: str | None
    module_id: str | None
    is_symbol_level: bool


@dataclass(slots=True)
class _StaticIndex:
    """Normalized symbol, file, and edge lookup tables derived from StructuralGraphIR."""

    ir: StructuralGraphIR
    aliases: dict[str, str]
    module_of: dict[str, str] = field(default_factory=dict)
    by_filepath: dict[str, str] = field(default_factory=dict)
    by_dotted_mod: dict[str, str] = field(default_factory=dict)
    by_file_sym: dict[tuple[str, str], str] = field(default_factory=dict)
    by_unique_label: dict[str, str] = field(default_factory=dict)
    by_unique_norm: dict[str, str] = field(default_factory=dict)
    direct_edges: set[tuple[str, str]] = field(default_factory=set)
    module_edges: set[tuple[str, str]] = field(default_factory=set)
    concurrent_sources: set[str] = field(default_factory=set)
    concurrent_pairs: set[tuple[str, str]] = field(default_factory=set)


def _find_enclosing_module(symbol_id: str, nodes: Mapping[str, IRNode]) -> str:
    curr = symbol_id
    visited: set[str] = set()
    while curr not in visited:
        visited.add(curr)
        node = nodes[curr]
        if node.kind in _MODULE_BOUNDARY_KINDS or node.parent_id is None:
            return curr
        curr = node.parent_id
    return symbol_id


def _register_unique(
    target_map: dict[str, str],
    ambiguous: set[str],
    key: str,
    symbol_id: str,
) -> None:
    if not key or key in ambiguous:
        return
    prev = target_map.get(key)
    if prev is None:
        target_map[key] = symbol_id
    elif prev != symbol_id:
        target_map.pop(key, None)
        ambiguous.add(key)


def _index_node_file_and_symbols(
    nid: str,
    node: IRNode,
    mod_id: str,
    index: _StaticIndex,
) -> None:
    raw_file = node.provenance.file_path or (nid if node.kind is NodeKind.MODULE else None)
    if raw_file:
        norm_file = _normalize_path(raw_file)
        if node.kind is NodeKind.MODULE or (mod_id == nid and node.kind is not NodeKind.PACKAGE):
            index.by_filepath.setdefault(norm_file, nid)
            dotted = _dotted_module_from_path(norm_file)
            if dotted:
                index.by_dotted_mod.setdefault(dotted, nid)
        if "::" in nid:
            local_part = nid.split("::", 1)[1]
            index.by_file_sym[(norm_file, local_part)] = nid
            index.by_file_sym[(norm_file, local_part.rsplit(".", 1)[-1])] = nid
        elif node.kind not in {NodeKind.MODULE, NodeKind.PACKAGE}:
            index.by_file_sym[(norm_file, node.label)] = nid
    if node.kind is NodeKind.MODULE:
        index.by_dotted_mod.setdefault(_dotted_module_from_path(nid), nid)


def _has_node_concurrency_attr(node: IRNode) -> bool:
    for key in ("archigram.concurrency_mode", "concurrency_mode", "concurrency.mode", "fork_join"):
        val = node.attributes.get(key, "").strip().lower()
        if val in _CONCURRENT_ATTR_TOKENS:
            return True
    return False


def _build_static_index(
    static_ir: StructuralGraphIR,
    symbol_aliases: Mapping[str, str] | None,
) -> _StaticIndex:
    alias_map: dict[str, str] = {}
    if symbol_aliases:
        for k, v in symbol_aliases.items():
            alias_map[k] = v
            alias_map[_normalize_path(k)] = v

    index = _StaticIndex(ir=static_ir, aliases=alias_map)
    ambiguous_lbl: set[str] = set()
    ambiguous_norm: set[str] = set()

    for nid in sorted(static_ir.nodes):
        node = static_ir.nodes[nid]
        mod_id = _find_enclosing_module(nid, static_ir.nodes)
        index.module_of[nid] = mod_id
        _index_node_file_and_symbols(nid, node, mod_id, index)
        _register_unique(index.by_unique_label, ambiguous_lbl, node.label, nid)
        _register_unique(index.by_unique_norm, ambiguous_norm, _norm_token(node.label), nid)
        if node.kind in _MODULE_BOUNDARY_KINDS:
            stem = _strip_code_ext(_normalize_path(nid)).rsplit("/", 1)[-1].rsplit(".", 1)[-1]
            _register_unique(index.by_unique_norm, ambiguous_norm, _norm_token(stem), nid)
        if _has_node_concurrency_attr(node):
            index.concurrent_sources.add(nid)
            index.concurrent_sources.add(mod_id)

    for edge in static_ir.edges:
        index.direct_edges.add((edge.source, edge.target))
        src_mod = index.module_of[edge.source]
        dst_mod = index.module_of[edge.target]
        index.module_edges.add((src_mod, dst_mod))
        if (
            edge.relation in {EdgeRelation.FORK_JOIN, EdgeRelation.ASYNC_SPAWN}
            or edge.sync_kind in {SyncKind.FORK_JOIN_BRANCH, SyncKind.ASYNC_FIRE_FORGET}
            or edge.parallel_region_id is not None
        ):
            index.concurrent_sources.add(edge.source)
            index.concurrent_sources.add(src_mod)
            index.concurrent_pairs.add((edge.source, edge.target))
            index.concurrent_pairs.add((src_mod, dst_mod))

    return index


def _resolve_direct_token(token: str, index: _StaticIndex) -> str | None:
    cleaned = token.strip()
    if not cleaned:
        return None
    norm_path = _normalize_path(cleaned)
    dotted = _dotted_module_from_path(norm_path)
    hit: str | None = None
    if cleaned in index.ir.nodes:
        hit = cleaned
    elif norm_path in index.ir.nodes:
        hit = norm_path
    elif norm_path in index.by_filepath:
        hit = index.by_filepath[norm_path]
    elif dotted in index.by_dotted_mod:
        hit = index.by_dotted_mod[dotted]
    return hit


def _resolve_alias_target(token: str, index: _StaticIndex) -> str | None:
    mapped = index.aliases.get(token) or index.aliases.get(_normalize_path(token))
    if mapped is None:
        return None
    return _resolve_direct_token(mapped, index) or index.by_unique_label.get(mapped)


def _resolve_token_with_fallback(
    token: str,
    index: _StaticIndex,
    *,
    allow_fuzzy: bool,
) -> str | None:
    aliased = _resolve_alias_target(token, index)
    if aliased is not None:
        return aliased
    direct = _resolve_direct_token(token, index)
    if direct is not None:
        return direct
    if not allow_fuzzy or token.startswith(_SYNTHETIC_PREFIXES):
        return None
    if token in index.by_unique_label:
        return index.by_unique_label[token]
    return index.by_unique_norm.get(_norm_token(token))


def _resolve_participant(
    pid: str,
    participants: Mapping[str, TraceParticipant],
    index: _StaticIndex,
) -> tuple[str | None, str | None]:
    part = participants.get(pid)
    candidates: list[str] = [pid]
    if part is not None:
        candidates = [part.symbol_id, pid, part.label]
    for allow_fuzzy in (False, True):
        for cand in candidates:
            hit = _resolve_token_with_fallback(cand, index, allow_fuzzy=allow_fuzzy)
            if hit is not None:
                return hit, index.module_of[hit]
    return None, None


def _extract_event_code_filepath(ev: TraceEvent, index: _StaticIndex) -> str | None:
    raw = (ev.attributes.get("code.filepath") or ev.attributes.get("code.file.path") or "").strip()
    if raw:
        return _normalize_path(raw)
    prov_file = ev.provenance.file_path
    if prov_file:
        norm = _normalize_path(prov_file)
        if norm in index.by_filepath:
            return norm
    return None


def _resolve_external_synthetic_callee(
    callee_id: str,
    index: _StaticIndex,
) -> _ResolvedEndpoint:
    hit = _resolve_alias_target(callee_id, index) or (
        callee_id if callee_id in index.ir.nodes else None
    )
    if hit is not None:
        is_sym = index.ir.nodes[hit].kind not in _MODULE_BOUNDARY_KINDS
        return _ResolvedEndpoint(callee_id, hit, index.module_of[hit], is_sym)
    return _ResolvedEndpoint(callee_id, None, None, False)


def _resolve_event_callee(
    ev: TraceEvent,
    participants: Mapping[str, TraceParticipant],
    index: _StaticIndex,
) -> _ResolvedEndpoint:
    if ev.callee_id.startswith(_EXTERNAL_SYNTHETIC_PREFIXES):
        return _resolve_external_synthetic_callee(ev.callee_id, index)

    code_file = _extract_event_code_filepath(ev, index)
    code_func = (
        ev.attributes.get("code.function") or ev.attributes.get("code.function.name") or ""
    ).strip()
    mapped_target = ev.attributes.get("archigram.mapped_target", "").strip()

    if code_file and code_func:
        combo = f"{code_file}::{code_func}"
        hit = _resolve_alias_target(combo, index) or index.by_file_sym.get((code_file, code_func))
        if hit is not None:
            return _ResolvedEndpoint(ev.callee_id, hit, index.module_of[hit], True)

    for cand in (ev.signature, mapped_target):
        if cand:
            hit = _resolve_token_with_fallback(cand, index, allow_fuzzy=False)
            if hit is not None:
                is_sym = index.ir.nodes[hit].kind not in _MODULE_BOUNDARY_KINDS
                return _ResolvedEndpoint(ev.callee_id, hit, index.module_of[hit], is_sym)

    if code_file:
        hit = _resolve_token_with_fallback(code_file, index, allow_fuzzy=False)
        if hit is not None:
            return _ResolvedEndpoint(ev.callee_id, hit, index.module_of[hit], False)

    p_sym, p_mod = _resolve_participant(ev.callee_id, participants, index)
    is_sym = p_sym is not None and index.ir.nodes[p_sym].kind not in _MODULE_BOUNDARY_KINDS
    return _ResolvedEndpoint(ev.callee_id, p_sym, p_mod, is_sym)


def _resolve_event_caller(
    ev: TraceEvent,
    events: Mapping[str, TraceEvent],
    callee_by_event: Mapping[str, _ResolvedEndpoint],
    participants: Mapping[str, TraceParticipant],
    index: _StaticIndex,
) -> _ResolvedEndpoint:
    parent_ev = events.get(ev.parent_event_id) if ev.parent_event_id is not None else None
    if parent_ev is not None and ev.caller_id in (ev.callee_id, parent_ev.callee_id):
        parent_ep = callee_by_event[parent_ev.event_id]
        if parent_ep.static_id is not None:
            return parent_ep
    p_sym, p_mod = _resolve_participant(ev.caller_id, participants, index)
    is_sym = p_sym is not None and index.ir.nodes[p_sym].kind not in _MODULE_BOUNDARY_KINDS
    return _ResolvedEndpoint(ev.caller_id, p_sym, p_mod, is_sym)


def _has_explicit_external_call_attr(ev: TraceEvent) -> bool:
    attrs = ev.attributes
    return any(
        bool(attrs.get(k, "").strip())
        for k in (
            "peer.service",
            "db.system",
            "messaging.system",
            "rpc.system",
            "http.method",
            "gen_ai.tool.name",
            "tool.name",
        )
    )


def _is_trivial_self_span(
    ev: TraceEvent,
    caller_ep: _ResolvedEndpoint,
    callee_ep: _ResolvedEndpoint,
) -> bool:
    if ev.caller_id != ev.callee_id:
        return False
    if caller_ep.static_id is not None and callee_ep.static_id is not None:
        if caller_ep.static_id != callee_ep.static_id:
            return False
        if caller_ep.is_symbol_level and callee_ep.is_symbol_level:
            return True
    return not _has_explicit_external_call_attr(ev)


def _is_edge_statically_covered(
    caller_ep: _ResolvedEndpoint,
    callee_ep: _ResolvedEndpoint,
    index: _StaticIndex,
) -> bool:
    u_sym, u_mod = caller_ep.static_id, caller_ep.module_id
    v_sym, v_mod = callee_ep.static_id, callee_ep.module_id
    if u_sym is None or v_sym is None:
        return False
    if u_sym == v_sym or (u_sym, v_sym) in index.direct_edges:
        return True
    if u_mod is None or v_mod is None:
        return False
    same_mod_diff_sym = (
        u_mod == v_mod
        and u_sym != v_sym
        and caller_ep.is_symbol_level
        and callee_ep.is_symbol_level
    )
    if same_mod_diff_sym:
        return False
    return (
        (u_mod, v_mod) in index.module_edges
        or (u_sym, v_mod) in index.direct_edges
        or (u_mod, v_sym) in index.direct_edges
    )


def _build_runtime_citation(
    ev: TraceEvent,
    trace_ir: InteractionTraceIR,
    evidence_grade: str,
    index: _StaticIndex,
) -> DriftCitation:
    code_file = _extract_event_code_filepath(ev, index) or ev.provenance.file_path
    return DriftCitation(
        file_path=code_file,
        line_span=ev.provenance.line_span,
        span_id=ev.event_id,
        trace_id=trace_ir.trace_id,
        evidence=evidence_grade,
    )


def _canonical_endpoint_label(ep: _ResolvedEndpoint) -> str:
    return ep.static_id if ep.static_id is not None else ep.raw_id


@dataclass(slots=True)
class _TraceCorrelation:
    shadow_buckets: dict[
        tuple[str, str], list[tuple[TraceEvent, _ResolvedEndpoint, _ResolvedEndpoint]]
    ]
    covered_nodes: set[str]
    covered_modules: set[str]
    observed_direct_pairs: set[tuple[str, str]]
    observed_module_pairs: set[tuple[str, str]]
    observed_coarse_module_pairs: set[tuple[str, str]]
    callee_by_event: dict[str, _ResolvedEndpoint]
    caller_by_event: dict[str, _ResolvedEndpoint]


def _record_endpoint_coverage(
    ep: _ResolvedEndpoint,
    covered_nodes: set[str],
    covered_modules: set[str],
) -> None:
    if ep.static_id is not None:
        covered_nodes.add(ep.static_id)
    if ep.module_id is not None:
        covered_modules.add(ep.module_id)


def _seed_participant_coverage(
    trace_ir: InteractionTraceIR,
    index: _StaticIndex,
) -> tuple[set[str], set[str]]:
    covered_nodes: set[str] = set()
    covered_modules: set[str] = set()
    for pid in sorted(trace_ir.participants):
        p_sym, p_mod = _resolve_participant(pid, trace_ir.participants, index)
        if p_sym is not None:
            covered_nodes.add(p_sym)
        if p_mod is not None:
            covered_modules.add(p_mod)
    return covered_nodes, covered_modules


def _correlate_trace_events(
    trace_ir: InteractionTraceIR,
    index: _StaticIndex,
) -> _TraceCorrelation:
    callee_by_event = {
        eid: _resolve_event_callee(trace_ir.events[eid], trace_ir.participants, index)
        for eid in sorted(trace_ir.events)
    }
    covered_nodes, covered_modules = _seed_participant_coverage(trace_ir, index)
    caller_by_event: dict[str, _ResolvedEndpoint] = {}
    observed_direct: set[tuple[str, str]] = set()
    observed_mod: set[tuple[str, str]] = set()
    observed_coarse: set[tuple[str, str]] = set()
    shadow_buckets: dict[
        tuple[str, str], list[tuple[TraceEvent, _ResolvedEndpoint, _ResolvedEndpoint]]
    ] = {}

    for eid in sorted(trace_ir.events):
        ev = trace_ir.events[eid]
        c_ep = callee_by_event[eid]
        u_ep = _resolve_event_caller(
            ev, trace_ir.events, callee_by_event, trace_ir.participants, index
        )
        caller_by_event[eid] = u_ep
        _record_endpoint_coverage(u_ep, covered_nodes, covered_modules)
        _record_endpoint_coverage(c_ep, covered_nodes, covered_modules)
        if _is_trivial_self_span(ev, u_ep, c_ep):
            continue
        _record_observed_pairs(u_ep, c_ep, observed_direct, observed_mod, observed_coarse)
        if not _is_edge_statically_covered(u_ep, c_ep, index):
            key = (_canonical_endpoint_label(u_ep), _canonical_endpoint_label(c_ep))
            shadow_buckets.setdefault(key, []).append((ev, u_ep, c_ep))

    return _TraceCorrelation(
        shadow_buckets=shadow_buckets,
        covered_nodes=covered_nodes,
        covered_modules=covered_modules,
        observed_direct_pairs=observed_direct,
        observed_module_pairs=observed_mod,
        observed_coarse_module_pairs=observed_coarse,
        callee_by_event=callee_by_event,
        caller_by_event=caller_by_event,
    )


def _record_observed_pairs(
    u_ep: _ResolvedEndpoint,
    c_ep: _ResolvedEndpoint,
    observed_direct: set[tuple[str, str]],
    observed_mod: set[tuple[str, str]],
    observed_coarse: set[tuple[str, str]],
) -> None:
    if u_ep.static_id is not None and c_ep.static_id is not None:
        observed_direct.add((u_ep.static_id, c_ep.static_id))
    if u_ep.module_id is not None and c_ep.module_id is not None:
        observed_mod.add((u_ep.module_id, c_ep.module_id))
        if not (u_ep.is_symbol_level and c_ep.is_symbol_level):
            observed_coarse.add((u_ep.module_id, c_ep.module_id))


def _build_shadow_findings(
    corr: _TraceCorrelation,
    trace_ir: InteractionTraceIR,
    evidence_grade: str,
    index: _StaticIndex,
) -> list[DriftFinding]:
    findings: list[DriftFinding] = []
    for src_id, dst_id in sorted(corr.shadow_buckets):
        items = corr.shadow_buckets[(src_id, dst_id)]
        citations = tuple(
            _build_runtime_citation(ev, trace_ir, evidence_grade, index)
            for ev, _, _ in items[:_MAX_CITATIONS_PER_FINDING]
        )
        affected: list[str] = []
        for _, u_ep, c_ep in items:
            for cand in (u_ep.static_id, c_ep.static_id, items[0][0].event_id):
                if cand and cand not in affected:
                    affected.append(cand)
        for ev, _, _ in items[:_MAX_CITATIONS_PER_FINDING]:
            if ev.event_id not in affected:
                affected.append(ev.event_id)
        span_note = f" ({len(items)} span(s))" if len(items) > 1 else ""
        findings.append(
            DriftFinding(
                finding_id=_finding_digest(DriftKind.SHADOW_RUNTIME_EDGE, src_id, dst_id),
                kind=DriftKind.SHADOW_RUNTIME_EDGE,
                severity=DiagnosticSeverity.ERROR,
                source_id=src_id,
                target_id=dst_id,
                message=(
                    f"Shadow runtime edge '{src_id} -> {dst_id}' observed{span_note} "
                    "with no corresponding static dependency in StructuralGraphIR."
                ),
                affected_node_ids=tuple(affected),
                citations=citations,
                remediation=(
                    f"Declare an explicit static dependency or typed client call from "
                    f"'{src_id}' to '{dst_id}', or remove the undocumented runtime hop."
                ),
            )
        )
    return findings


def _is_static_edge_traversed(
    source: str,
    target: str,
    relation: EdgeRelation,
    corr: _TraceCorrelation,
    index: _StaticIndex,
) -> bool:
    if (source, target) in corr.observed_direct_pairs:
        return True
    src_mod = index.module_of[source]
    dst_mod = index.module_of[target]
    if relation is EdgeRelation.IMPORTS:
        return (src_mod, dst_mod) in corr.observed_module_pairs
    return (src_mod, dst_mod) in corr.observed_coarse_module_pairs


def _build_dead_coupling_findings(
    corr: _TraceCorrelation,
    evidence_grade: str,
    index: _StaticIndex,
) -> list[DriftFinding]:
    if not index.ir.edges or not corr.covered_modules:
        return []
    findings: list[DriftFinding] = []
    seen_pairs: set[tuple[str, str]] = set()
    dead_mod_pairs: set[tuple[str, str]] = set()
    sorted_edges = sorted(
        index.ir.edges,
        key=lambda e: (
            1 if e.relation is EdgeRelation.IMPORTS else 0,
            e.source,
            e.target,
            e.edge_id,
        ),
    )
    for edge in sorted_edges:
        if edge.relation in _NON_TRAVERSAL_RELATIONS:
            continue
        src_mod = index.module_of[edge.source]
        dst_mod = index.module_of[edge.target]
        if src_mod not in corr.covered_modules or dst_mod not in corr.covered_modules:
            continue
        if _is_static_edge_traversed(edge.source, edge.target, edge.relation, corr, index):
            continue
        if edge.relation is EdgeRelation.IMPORTS and (src_mod, dst_mod) in dead_mod_pairs:
            continue
        pair = (edge.source, edge.target)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        dead_mod_pairs.add((src_mod, dst_mod))
        citation = DriftCitation(
            file_path=edge.provenance.file_path,
            line_span=edge.provenance.line_span,
            span_id=None,
            trace_id=None,
            evidence=evidence_grade,
        )
        findings.append(
            DriftFinding(
                finding_id=_finding_digest(
                    DriftKind.DEAD_STATIC_COUPLING, edge.source, edge.target
                ),
                kind=DriftKind.DEAD_STATIC_COUPLING,
                severity=DiagnosticSeverity.WARNING,
                source_id=edge.source,
                target_id=edge.target,
                message=(
                    f"Dead static coupling '{edge.source} -[{edge.relation.value}]-> "
                    f"{edge.target}': both endpoints were covered in runtime trace with "
                    "zero observed traversal."
                ),
                affected_node_ids=(edge.source, edge.target),
                citations=(citation,),
                remediation=(
                    f"Verify whether coupling '{edge.source} -> {edge.target}' is obsolete "
                    "and can be pruned, or add trace coverage exercising this code path."
                ),
            )
        )
    return findings


def _has_concurrent_attr(attrs: Mapping[str, str]) -> bool:
    for key in (
        "archigram.concurrency_mode",
        "concurrency.mode",
        "archigram.sync_kind",
        "sync_kind",
        "fork_join",
        "async",
        "tool.parallel",
        "gen_ai.parallel",
    ):
        if attrs.get(key, "").strip().lower() in _CONCURRENT_ATTR_TOKENS:
            return True
    return any(bool(attrs.get(k, "").strip()) for k in _LOCK_ATTR_KEYS)


def _event_concurrency_intent(
    ev: TraceEvent,
    parent_ev: TraceEvent | None,
    corr: _TraceCorrelation,
    index: _StaticIndex,
) -> bool:
    if ev.sync_kind in {SyncKind.FORK_JOIN_BRANCH, SyncKind.ASYNC_FIRE_FORGET}:
        return True
    if _has_concurrent_attr(ev.attributes):
        return True
    if parent_ev is not None and _event_concurrency_intent(parent_ev, None, corr, index):
        return True
    caller_ep = corr.caller_by_event[ev.event_id]
    callee_ep = corr.callee_by_event[ev.event_id]
    has_static_src = (
        caller_ep.static_id in index.concurrent_sources
        or caller_ep.module_id in index.concurrent_sources
    )
    has_static_pair = (
        caller_ep.static_id is not None
        and callee_ep.static_id is not None
        and (caller_ep.static_id, callee_ep.static_id) in index.concurrent_pairs
    )
    return has_static_src or has_static_pair


def _group_concurrent_siblings(
    trace_ir: InteractionTraceIR,
    corr: _TraceCorrelation,
    index: _StaticIndex,
) -> dict[tuple[str, str, str], list[TraceEvent]]:
    groups: dict[tuple[str, str, str], list[TraceEvent]] = {}
    for eid in sorted(trace_ir.events):
        ev = trace_ir.events[eid]
        parent_ev = trace_ir.events.get(ev.parent_event_id) if ev.parent_event_id else None
        if not _event_concurrency_intent(ev, parent_ev, corr, index):
            continue
        if ev.parent_event_id is not None:
            scope_kind, scope_id = "parent", ev.parent_event_id
        else:
            sess = (
                ev.attributes.get("agent.session_id")
                or ev.attributes.get("gen_ai.workflow.id")
                or ev.attributes.get("archigram.parallel_group")
                or ev.attributes.get("parallel_group")
            )
            if not sess:
                continue
            scope_kind, scope_id = "session", sess
        groups.setdefault((scope_kind, scope_id, ev.clock_domain_id), []).append(ev)
    return groups


def _lock_label(siblings: Sequence[TraceEvent]) -> str:
    for ev in siblings:
        for key in _LOCK_ATTR_KEYS:
            val = ev.attributes.get(key, "").strip()
            if val:
                return f" (serialized on {key}={val})"
    return ""


@dataclass(frozen=True, slots=True)
class _AuditContext:
    trace_ir: InteractionTraceIR
    corr: _TraceCorrelation
    evidence_grade: str
    index: _StaticIndex


def _build_false_parallel_findings(ctx: _AuditContext) -> list[DriftFinding]:
    groups = _group_concurrent_siblings(ctx.trace_ir, ctx.corr, ctx.index)
    findings: list[DriftFinding] = []
    for (scope_kind, scope_id, _clock_id), siblings in sorted(groups.items()):
        if len(siblings) < 2:
            continue
        ordered = sorted(siblings, key=lambda e: (e.start_ns, e.end_ns, e.event_id))
        intervals = [
            SpanInterval(
                event_id=ev.event_id,
                parent_event_id=ev.parent_event_id,
                clock_domain_id=ev.clock_domain_id,
                start_ns=ev.start_ns,
                end_ns=ev.end_ns,
                callee_id=ev.callee_id,
                signature=ev.signature,
                concurrency_mode=ConcurrencyMode.FORK_JOIN,
            )
            for ev in ordered
        ]
        if cluster_overlapping_siblings(intervals, epsilon_ns=0):
            continue
        if not any(ev.end_ns > ev.start_ns for ev in ordered):
            continue

        findings.append(_assemble_false_parallel_finding(scope_kind, scope_id, ordered, ctx))
    return findings


def _assemble_false_parallel_finding(
    scope_kind: str,
    scope_id: str,
    ordered: Sequence[TraceEvent],
    ctx: _AuditContext,
) -> DriftFinding:
    parent_ep = ctx.corr.callee_by_event.get(scope_id) if scope_kind == "parent" else None
    src_id = (
        parent_ep.static_id
        if parent_ep is not None and parent_ep.static_id is not None
        else (ctx.corr.caller_by_event[ordered[0].event_id].static_id or ordered[0].caller_id)
    )
    first_callee = ctx.corr.callee_by_event[ordered[0].event_id]
    dst_id = first_callee.static_id or ordered[0].callee_id

    affected: list[str] = [src_id]
    for ev in ordered:
        c_ep = ctx.corr.callee_by_event[ev.event_id]
        for cand in (c_ep.static_id, ev.event_id):
            if cand and cand not in affected:
                affected.append(cand)
    if scope_kind == "parent" and scope_id not in affected:
        affected.append(scope_id)

    span_parts = [f"{ev.event_id} ({_format_ns(ev.end_ns - ev.start_ns)})" for ev in ordered[:6]]
    total_ns = sum(max(0, ev.end_ns - ev.start_ns) for ev in ordered)
    max_ns = max((ev.end_ns - ev.start_ns for ev in ordered), default=0)
    citations = tuple(
        _build_runtime_citation(ev, ctx.trace_ir, ctx.evidence_grade, ctx.index)
        for ev in ordered[:_MAX_CITATIONS_PER_FINDING]
    )
    return DriftFinding(
        finding_id=_finding_digest(
            DriftKind.FALSE_PARALLEL_BOTTLENECK,
            src_id,
            dst_id,
            ",".join(ev.event_id for ev in ordered),
        ),
        kind=DriftKind.FALSE_PARALLEL_BOTTLENECK,
        severity=DiagnosticSeverity.WARNING,
        source_id=src_id,
        target_id=dst_id,
        message=(
            f"False-parallel bottleneck under {scope_kind} '{scope_id}'{_lock_label(ordered)}: "
            f"{len(ordered)} concurrent-intended spans executed strictly sequentially "
            f"(P1 * P2): {', '.join(span_parts)}; total={_format_ns(total_ns)} vs "
            f"ideal={_format_ns(max_ns)}."
        ),
        affected_node_ids=tuple(affected),
        citations=citations,
        remediation=(
            f"Remove blocking locks or await-inside-loop serialization under '{scope_id}' "
            "so concurrent branches execute with overlapping runtime intervals."
        ),
    )


class DriftAuditor:
    """Deterministic auditor correlating StructuralGraphIR against InteractionTraceIR."""

    def __init__(self, *, symbol_aliases: Mapping[str, str] | None = None) -> None:
        self._default_aliases = dict(symbol_aliases) if symbol_aliases is not None else None

    def audit(
        self,
        static_ir: StructuralGraphIR,
        trace_ir: InteractionTraceIR,
        *,
        symbol_aliases: Mapping[str, str] | None = None,
    ) -> DriftAuditReport:
        """Correlate static graph and runtime trace to detect shadow, dead, and serialized drift."""
        merged_aliases: dict[str, str] = {}
        if self._default_aliases:
            merged_aliases.update(self._default_aliases)
        if symbol_aliases:
            merged_aliases.update(symbol_aliases)

        index = _build_static_index(static_ir, merged_aliases or None)
        raw_evidence = trace_ir.metadata.get("meta.evidence", "observed").strip().lower()
        evidence_grade = (
            raw_evidence if raw_evidence in {"observed", "illustrative"} else "observed"
        )
        raw_sha = trace_ir.metadata.get("meta.git_sha", "").strip()
        git_sha = raw_sha if raw_sha and raw_sha != "unpinned" else None

        corr = _correlate_trace_events(trace_ir, index)
        ctx = _AuditContext(
            trace_ir=trace_ir,
            corr=corr,
            evidence_grade=evidence_grade,
            index=index,
        )
        findings: list[DriftFinding] = []
        findings.extend(_build_shadow_findings(corr, trace_ir, evidence_grade, index))
        findings.extend(_build_dead_coupling_findings(corr, evidence_grade, index))
        findings.extend(_build_false_parallel_findings(ctx))
        findings.sort(key=lambda f: (f.kind.value, f.source_id, f.target_id, f.finding_id))

        return DriftAuditReport.from_findings(
            findings,
            evidence_grade=evidence_grade,
            git_sha=git_sha,
        )


def audit_static_vs_runtime_drift(
    static_ir: StructuralGraphIR,
    trace_ir: InteractionTraceIR,
    *,
    symbol_aliases: Mapping[str, str] | None = None,
) -> DriftAuditReport:
    """Detect shadow runtime edges, dead static couplings, and false-parallel bottlenecks."""
    return DriftAuditor().audit(static_ir, trace_ir, symbol_aliases=symbol_aliases)
