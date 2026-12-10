"""Immutable domain models for Static-vs.-Runtime Drift Audit findings and reports."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from archigram.domain import NonBlankStr
from archigram.domain.diagnostics import DiagnosticSeverity

if TYPE_CHECKING:
    from collections.abc import Sequence

_VALID_EVIDENCE_GRADES = frozenset({"observed", "illustrative"})
_RUNTIME_TYPES = (NonBlankStr, DiagnosticSeverity)

__all__ = [
    "DiagnosticSeverity",
    "DriftAuditReport",
    "DriftCitation",
    "DriftFinding",
    "DriftKind",
]


def _validate_evidence_grade(value: str) -> str:
    normalized = value.strip().lower()
    if normalized not in _VALID_EVIDENCE_GRADES:
        msg = f"Invalid evidence grade {value!r}: expected 'observed' or 'illustrative'"
        raise ValueError(msg)
    return normalized


def _validate_optional_line_span(
    line_span: tuple[int, int] | None,
) -> tuple[int, int] | None:
    if line_span is None:
        return None
    start_line, end_line = line_span
    if start_line < 1 or end_line < start_line:
        msg = f"Invalid line_span {line_span!r}: expected 1 <= start <= end"
        raise ValueError(msg)
    return line_span


EvidenceGradeStr = Annotated[str, AfterValidator(_validate_evidence_grade)]
OptionalLineSpan = Annotated[tuple[int, int] | None, AfterValidator(_validate_optional_line_span)]


class DriftKind(StrEnum):
    """Canonical classification for static-vs.-runtime architectural drift anomalies."""

    SHADOW_RUNTIME_EDGE = "shadow_runtime_edge"
    DEAD_STATIC_COUPLING = "dead_static_coupling"
    FALSE_PARALLEL_BOTTLENECK = "false_parallel_bottleneck"


class DriftCitation(BaseModel):
    """Source code and runtime span citation anchoring a drift finding to factual evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file_path: str | None = None
    line_span: OptionalLineSpan = None
    span_id: str | None = None
    trace_id: str | None = None
    evidence: EvidenceGradeStr = "observed"


class DriftFinding(BaseModel):
    """Immutable finding describing a single shadow edge, dead coupling, or false-parallel stall."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    finding_id: NonBlankStr
    kind: DriftKind
    severity: DiagnosticSeverity
    source_id: NonBlankStr
    target_id: NonBlankStr
    message: NonBlankStr
    affected_node_ids: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    citations: tuple[DriftCitation, ...] = Field(default_factory=tuple)
    remediation: NonBlankStr


def _count_findings_by_kind(findings: Sequence[DriftFinding]) -> tuple[int, int, int]:
    shadow = 0
    dead = 0
    false_parallel = 0
    for finding in findings:
        if finding.kind is DriftKind.SHADOW_RUNTIME_EDGE:
            shadow += 1
        elif finding.kind is DriftKind.DEAD_STATIC_COUPLING:
            dead += 1
        elif finding.kind is DriftKind.FALSE_PARALLEL_BOTTLENECK:
            false_parallel += 1
    return shadow, dead, false_parallel


class DriftAuditReport(BaseModel):
    """Aggregated static-vs.-runtime drift audit report with deterministic anomaly counts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    findings: tuple[DriftFinding, ...] = Field(default_factory=tuple)
    shadow_edge_count: int = Field(default=0, ge=0)
    dead_coupling_count: int = Field(default=0, ge=0)
    false_parallel_count: int = Field(default=0, ge=0)
    has_anomalies: bool = False
    evidence_grade: EvidenceGradeStr = "observed"
    git_sha: str | None = None

    @model_validator(mode="after")
    def _sync_and_validate_counts(self) -> DriftAuditReport:
        shadow, dead, false_parallel = _count_findings_by_kind(self.findings)
        expected_anomalies = len(self.findings) > 0
        expected_map = {
            "shadow_edge_count": shadow,
            "dead_coupling_count": dead,
            "false_parallel_count": false_parallel,
        }
        for field_name, expected_val in expected_map.items():
            if field_name not in self.model_fields_set:
                object.__setattr__(self, field_name, expected_val)
            elif getattr(self, field_name) != expected_val:
                msg = (
                    f"DriftAuditReport.{field_name} ({getattr(self, field_name)}) "
                    f"does not match findings count ({expected_val})"
                )
                raise ValueError(msg)

        if "has_anomalies" not in self.model_fields_set:
            object.__setattr__(self, "has_anomalies", expected_anomalies)
        elif self.has_anomalies != expected_anomalies:
            msg = (
                f"DriftAuditReport.has_anomalies ({self.has_anomalies}) "
                f"does not match findings presence ({expected_anomalies})"
            )
            raise ValueError(msg)
        return self

    @classmethod
    def from_findings(
        cls,
        findings: Sequence[DriftFinding],
        *,
        evidence_grade: str = "observed",
        git_sha: str | None = None,
    ) -> DriftAuditReport:
        """Build a validated DriftAuditReport computing counts and has_anomalies."""
        items = tuple(findings)
        shadow, dead, false_parallel = _count_findings_by_kind(items)
        return cls(
            findings=items,
            shadow_edge_count=shadow,
            dead_coupling_count=dead,
            false_parallel_count=false_parallel,
            has_anomalies=bool(items),
            evidence_grade=evidence_grade,
            git_sha=git_sha,
        )
