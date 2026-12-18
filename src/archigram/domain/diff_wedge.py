"""Pure domain models for the zero-LLM PR CI diff wedge (FR-7).

Immutable value objects for git merge-base ranges, SP-Poset trace concurrency deltas, the
deterministic materiality preflight decision, and Camo-safe delta SVG artifacts, plus the
objective-only guardrail that forbids subjective merge/risk verdict vocabulary in every
generated diff surface.
"""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from archigram.domain import NonBlankStr  # noqa: TC001  # pydantic resolves it at runtime

__all__ = [
    "FORBIDDEN_VERDICT_TERMS",
    "DeltaContextSvgArtifact",
    "DiffGovernanceMode",
    "GitFileStat",
    "GitRangeResolution",
    "MaterialityDecision",
    "SpPosetConcurrencyDelta",
    "TraceRegressionDelta",
    "contains_subjective_verdict",
    "find_subjective_verdict_terms",
    "neutralize_verdict_terms",
]

FORBIDDEN_VERDICT_TERMS: tuple[str, ...] = (
    "SAFE",
    "UNSAFE",
    "LOW RISK",
    "MEDIUM RISK",
    "HIGH RISK",
    "MERGEABLE",
    "NOT MERGEABLE",
    "APPROVE",
    "APPROVED",
    "DO NOT MERGE",
    "SHIP IT",
    "LGTM",
    "DANGEROUS",
)

_ZERO_WIDTH_SPACE = "​"


def _term_pattern(term: str) -> str:
    return r"\s+".join(re.escape(word) for word in term.split())


_VERDICT_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(_term_pattern(t) for t in sorted(FORBIDDEN_VERDICT_TERMS, key=len, reverse=True))
    + r")(?!\w)",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")


def find_subjective_verdict_terms(text: str) -> tuple[str, ...]:
    """Return the sorted canonical verdict terms found as whole words (case-insensitive)."""
    found = {_WHITESPACE_RE.sub(" ", m.group(0)).upper() for m in _VERDICT_RE.finditer(text)}
    return tuple(sorted(found))


def contains_subjective_verdict(text: str) -> bool:
    """True when ``text`` contains any forbidden subjective merge/risk verdict term."""
    return _VERDICT_RE.search(text) is not None


def neutralize_verdict_terms(text: str) -> str:
    """Break any whole-word verdict term (e.g. a node named ``safe``) with a zero-width space.

    Echoing repository-supplied names must never read as a tool-issued verdict; the visible
    text is unchanged while the whole-word match is defeated.
    """
    return _VERDICT_RE.sub(lambda m: m.group(0)[0] + _ZERO_WIDTH_SPACE + m.group(0)[1:], text)


class DiffGovernanceMode(StrEnum):
    """When ArchiGram renders diff diagrams for a PR."""

    ASK = "ask"
    ON_DEMAND = "on-demand"
    PROACTIVE = "proactive"


class GitFileStat(BaseModel):
    """One ``git diff --numstat`` row (binary files count as zero lines)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: NonBlankStr
    additions: int = Field(ge=0)
    deletions: int = Field(ge=0)

    @property
    def total_lines(self) -> int:
        """Added plus deleted line count."""
        return self.additions + self.deletions


class GitRangeResolution(BaseModel):
    """Resolved 3-dot merge-base range ``merge_base...head`` with per-file numstat."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_ref: NonBlankStr
    head_ref: NonBlankStr
    merge_base_sha: NonBlankStr
    head_sha: NonBlankStr
    diff_range: NonBlankStr
    changed_files: tuple[GitFileStat, ...] = ()


class SpPosetConcurrencyDelta(BaseModel):
    """Objective base-vs-head SP-Poset concurrency shape delta of compacted traces."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_par_groups: int
    head_par_groups: int
    par_group_delta: int
    base_parallel_events: int
    head_parallel_events: int
    parallel_event_delta: int
    base_sequential_events: int
    head_sequential_events: int
    sequential_event_delta: int
    base_parallel_maps: int
    head_parallel_maps: int
    shifted_services: tuple[str, ...] = ()
    direction_summary: str


class TraceRegressionDelta(BaseModel):
    """OTLP / InteractionTraceIR base-vs-head delta with SP-Poset concurrency shifts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_span_count: int
    head_span_count: int
    span_delta: int
    added_trace_edges: tuple[str, ...] = ()
    removed_trace_edges: tuple[str, ...] = ()
    concurrency_delta: SpPosetConcurrencyDelta
    evidence_grades: tuple[str, ...] = ()
    trace_ids_cited: tuple[str, ...] = ()


class MaterialityDecision(BaseModel):
    """Deterministic (zero-LLM) materiality preflight verdict and governance outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    material: bool
    governance_mode: DiffGovernanceMode
    should_render: bool
    suppress_reason: str | None = None
    trigger_reasons: tuple[str, ...] = ()
    changed_files_count: int = 0
    total_lines_changed: int = 0
    non_trivial_files: tuple[str, ...] = ()
    cross_layer_edges_changed: int = 0
    api_or_db_touches: tuple[str, ...] = ()
    sp_poset_concurrency_shifts: int = 0


class DeltaContextSvgArtifact(BaseModel):
    """Self-contained dual-theme delta SVG for one view (colour means change)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    view_id: str
    svg_content: str
    added_nodes: tuple[str, ...] = ()
    removed_nodes: tuple[str, ...] = ()
    added_edges: tuple[str, ...] = ()
    removed_edges: tuple[str, ...] = ()
    one_hop_context_nodes: tuple[str, ...] = ()
    camo_safe: bool = True
