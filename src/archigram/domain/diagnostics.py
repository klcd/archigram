"""Immutable structured diagnostic models for the 5-Gate Linter & 3-Turn MCP Repair Loop."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def _validate_non_blank(value: str) -> str:
    if not value.strip():
        msg = "Diagnostic identifier or text field must not be blank"
        raise ValueError(msg)
    return value


NonBlankStr = Annotated[str, AfterValidator(_validate_non_blank)]
type ReceiptScalarOrList = str | int | float | bool | list[str]


class GateId(StrEnum):
    """Canonical identifier for each gate in the 5-Gate ArchiGram Linter."""

    GATE_1_GROUNDING = "gate_1_grounding"
    GATE_2_BOUNDARY_LEAF = "gate_2_boundary_leaf"
    GATE_3_TOPOLOGY_POSET = "gate_3_topology_poset"
    GATE_4_BUDGET_ORPHAN = "gate_4_budget_orphan"
    GATE_5_SYNTAX = "gate_5_syntax"


class DiagnosticSeverity(StrEnum):
    """Severity level determining whether a diagnostic blocks CI / triggers MCP repair."""

    ERROR = "error"
    WARNING = "warning"


class QualityProfile(StrEnum):
    """Quality strictness profile controlling Gate 1-5 pass/fail thresholds."""

    DRAFT = "draft"
    STRICT = "strict"


_SEMANTIC_STRUCTURAL_GATES: frozenset[GateId] = frozenset(
    {
        GateId.GATE_1_GROUNDING,
        GateId.GATE_2_BOUNDARY_LEAF,
        GateId.GATE_3_TOPOLOGY_POSET,
    }
)


def resolve_quality_profile(quality: QualityProfile | str | None) -> QualityProfile | None:
    """Parse an optional quality profile string (`draft` | `strict`) deterministically."""
    if quality is None or isinstance(quality, QualityProfile):
        return quality
    normalized = quality.strip().lower()
    if normalized == QualityProfile.DRAFT.value:
        return QualityProfile.DRAFT
    if normalized == QualityProfile.STRICT.value:
        return QualityProfile.STRICT
    msg = f"Invalid quality profile {quality!r}: expected 'draft' or 'strict'."
    raise ValueError(msg)


class DiagnosticSubject(BaseModel):
    """Structured subject target identifying the view, rule, symbol, or topology."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: NonBlankStr
    id: NonBlankStr
    view_id: NonBlankStr | None = None
    rule_id: NonBlankStr | None = None


class SupportedFixAction(BaseModel):
    """Machine-actionable closed-world repair op suggested for a diagnostic receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: NonBlankStr
    op: NonBlankStr
    params: dict[str, ReceiptScalarOrList] = Field(default_factory=dict)
    description: NonBlankStr


class LintDiagnostic(BaseModel):
    """Actionable structured finding emitted by one of the 5 ArchiGram lint gates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gate: GateId
    severity: DiagnosticSeverity
    code: NonBlankStr
    message: NonBlankStr
    rule_id: NonBlankStr | None = None
    view_id: NonBlankStr | None = None
    offending_symbols: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    witness_path: tuple[NonBlankStr, ...] = Field(default_factory=tuple)
    repair_hint: NonBlankStr
    subject: DiagnosticSubject | None = None
    evidence: dict[str, ReceiptScalarOrList] = Field(default_factory=dict)
    supported_fixes: tuple[SupportedFixAction, ...] = Field(default_factory=tuple)


class LayoutDiagnosticReceipt(BaseModel):
    """Canonical structured receipt serialized by `--layout-json` and MCP tools."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    gate_id: GateId
    severity: DiagnosticSeverity
    code: NonBlankStr
    message: NonBlankStr
    subject: DiagnosticSubject
    evidence: dict[str, ReceiptScalarOrList] = Field(default_factory=dict)
    repair_hint: NonBlankStr
    supported_fixes: tuple[SupportedFixAction, ...] = Field(
        default_factory=tuple,
        validation_alias=AliasChoices("supportedFixes", "supported_fixes"),
        serialization_alias="supportedFixes",
    )


class LayoutReceiptReport(BaseModel):
    """Top-level `--layout-json` structured report containing status and diagnostic receipts."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    passed: bool
    quality: QualityProfile | None = None
    error_count: int = Field(default=0, ge=0)
    warning_count: int = Field(default=0, ge=0)
    receipts: tuple[LayoutDiagnosticReceipt, ...] = Field(default_factory=tuple)

    @classmethod
    def from_lint_report(
        cls,
        report: LintReport,
        *,
        quality: QualityProfile | None = None,
    ) -> LayoutReceiptReport:
        """Build a LayoutReceiptReport from a LintReport under an optional QualityProfile."""
        resolved_quality = quality if quality is not None else report.quality
        effective = evaluate_report_for_quality(report, resolved_quality)
        receipts = tuple(diagnostic_to_receipt(diag) for diag in effective.diagnostics)
        return cls(
            passed=effective.passed,
            quality=effective.quality,
            error_count=effective.error_count,
            warning_count=effective.warning_count,
            receipts=receipts,
        )

    def model_dump_receipt_json(self, *, indent: int = 2) -> str:
        """Serialize receipt report with canonical camelCase `supportedFixes` key."""
        return self.model_dump_json(indent=indent, by_alias=True)


def infer_diagnostic_subject(diag: LintDiagnostic) -> DiagnosticSubject:
    """Return explicit diagnostic subject or deterministically infer one from rule/view/symbol."""
    if diag.subject is not None:
        return diag.subject
    if diag.rule_id is not None:
        return DiagnosticSubject(
            kind="rule",
            id=diag.rule_id,
            view_id=diag.view_id,
            rule_id=diag.rule_id,
        )
    if diag.view_id is not None:
        kind = "topology" if diag.code == "G4_ANTI_MESH_TOPOLOGY" else "view"
        return DiagnosticSubject(kind=kind, id=diag.view_id, view_id=diag.view_id, rule_id=None)
    if diag.offending_symbols:
        return DiagnosticSubject(
            kind="symbol",
            id=diag.offending_symbols[0],
            view_id=None,
            rule_id=None,
        )
    return DiagnosticSubject(kind="layout", id=diag.code, view_id=None, rule_id=None)


def infer_diagnostic_evidence(diag: LintDiagnostic) -> dict[str, ReceiptScalarOrList]:
    """Return explicit diagnostic evidence or populate symbols/witness evidence if present."""
    if diag.evidence:
        return dict(diag.evidence)
    evidence: dict[str, ReceiptScalarOrList] = {}
    if diag.offending_symbols:
        evidence["offending_symbols"] = list(diag.offending_symbols)
    if diag.witness_path:
        evidence["witness_path"] = list(diag.witness_path)
    return evidence


def _delete_rule_fix(action: str, diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    if diag.rule_id is None:
        return ()
    return (
        SupportedFixAction(
            action=action,
            op="delete_rule",
            params={"id": diag.rule_id},
            description=diag.repair_hint,
        ),
    )


def _node_budget_fix(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    if not diag.offending_symbols:
        return ()
    view_tok = diag.view_id or "view"
    return (
        SupportedFixAction(
            action="collapse_partition",
            op="collapse_partition",
            params={
                "id": f"collapse_{view_tok}_budget",
                "target_node_id": f"super.{view_tok}_cluster",
                "label": "Collapsed Cluster",
                "member_globs": list(diag.offending_symbols[:5]),
            },
            description=diag.repair_hint,
        ),
    )


def _scope_or_rule_fix(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    if diag.rule_id is not None:
        return _delete_rule_fix("delete_blocking_rule", diag)
    return (
        SupportedFixAction(
            action="widen_scope_full",
            op="set_scope",
            params={"mode": "full"},
            description=diag.repair_hint,
        ),
    )


def _orphan_fix(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    if not diag.offending_symbols:
        return ()
    return (
        SupportedFixAction(
            action="prune_orphans",
            op="prune_leaves",
            params={"node_id_globs": list(diag.offending_symbols), "direction": "both"},
            description=diag.repair_hint,
        ),
    )


def _bridge_fix(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    if not diag.offending_symbols:
        return ()
    return (
        SupportedFixAction(
            action="bypass_bridge_vertices",
            op="bypass_vertices",
            params={"node_id_globs": list(diag.offending_symbols)},
            description=diag.repair_hint,
        ),
    )


def _simplify_fix(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    return (
        SupportedFixAction(
            action="enable_transitive_reduction",
            op="set_simplify",
            params={"condense_sccs": True, "transitive_reduction": True},
            description=diag.repair_hint,
        ),
    )


def _trace_par_fix(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    return (
        SupportedFixAction(
            action="fold_parallel_branches",
            op="set_trace_compaction",
            params={"fold_parallel_siblings": True, "fold_parallel_map": True},
            description=diag.repair_hint,
        ),
    )


_FIX_BUILDERS: dict[str, Callable[[LintDiagnostic], tuple[SupportedFixAction, ...]]] = {
    "ACCIDENTAL_ORPHAN_NODE": _orphan_fix,
    "PRUNE_INTERNAL_BRIDGE": _bridge_fix,
    "BICLIQUE_FANOUT_EXCEEDED": lambda d: _delete_rule_fix("delete_bypass_rule", d),
    "DISCONNECTED_PARTITION_MERGE": lambda d: _delete_rule_fix("delete_offending_rule", d),
    "INDUCED_PARTITION_CYCLE": lambda d: _delete_rule_fix("delete_offending_rule", d),
    "ZERO_MATCH_GLOB": lambda d: _delete_rule_fix("delete_offending_rule", d),
    "REDUCTION_RULE_CONFLICT": lambda d: _delete_rule_fix("delete_offending_rule", d),
    "NODE_BUDGET_EXCEEDED": _node_budget_fix,
    "EDGE_BUDGET_EXCEEDED": _simplify_fix,
    "EDGE_BUDGET_SPANNING_TREE_FALLBACK": _simplify_fix,
    "PAR_BRANCH_BUDGET_EXCEEDED": _trace_par_fix,
    "PROTECTED_NODE_DROPPED": _scope_or_rule_fix,
    "REACHABILITY_SEVERED": _scope_or_rule_fix,
}


def infer_supported_fixes(diag: LintDiagnostic) -> tuple[SupportedFixAction, ...]:
    """Return explicit supportedFixes or infer closed-world repair actions for known codes."""
    if diag.supported_fixes:
        return diag.supported_fixes
    builder = _FIX_BUILDERS.get(diag.code)
    return builder(diag) if builder is not None else ()


def diagnostic_to_receipt(diag: LintDiagnostic) -> LayoutDiagnosticReceipt:
    """Convert a LintDiagnostic into a canonical LayoutDiagnosticReceipt."""
    return LayoutDiagnosticReceipt(
        gate_id=diag.gate,
        severity=diag.severity,
        code=diag.code,
        message=diag.message,
        subject=infer_diagnostic_subject(diag),
        evidence=infer_diagnostic_evidence(diag),
        repair_hint=diag.repair_hint,
        supported_fixes=infer_supported_fixes(diag),
    )


def _normalize_diagnostics_for_quality(
    diagnostics: Sequence[LintDiagnostic],
    quality: QualityProfile | None,
) -> tuple[LintDiagnostic, ...]:
    if quality is not QualityProfile.DRAFT:
        return tuple(diagnostics)
    normalized: list[LintDiagnostic] = []
    for diag in diagnostics:
        if (
            diag.severity is DiagnosticSeverity.ERROR
            and diag.gate not in _SEMANTIC_STRUCTURAL_GATES
        ):
            normalized.append(diag.model_copy(update={"severity": DiagnosticSeverity.WARNING}))
        else:
            normalized.append(diag)
    return tuple(normalized)


def _has_blocking_diagnostics(
    diagnostics: Sequence[LintDiagnostic],
    quality: QualityProfile | None,
) -> bool:
    if quality is QualityProfile.STRICT:
        return len(diagnostics) > 0
    if quality is QualityProfile.DRAFT:
        return any(
            diag.severity is DiagnosticSeverity.ERROR and diag.gate in _SEMANTIC_STRUCTURAL_GATES
            for diag in diagnostics
        )
    return any(diag.severity is DiagnosticSeverity.ERROR for diag in diagnostics)


def passes_quality_profile(
    report: LintReport,
    quality: QualityProfile | str | None = None,
) -> bool:
    """Return True if `report` satisfies the requested `draft` / `strict` / default gate."""
    resolved = resolve_quality_profile(quality)
    return not _has_blocking_diagnostics(report.diagnostics, resolved)


def evaluate_report_for_quality(
    report: LintReport,
    quality: QualityProfile | str | None = None,
) -> LintReport:
    """Return a LintReport whose `passed` and diagnostic severities reflect `quality`."""
    resolved = resolve_quality_profile(quality)
    if (
        resolved is None
        and report.quality is None
        and len(report.receipts) == len(report.diagnostics)
    ):
        return report
    return LintReport.from_diagnostics(report.diagnostics, quality=resolved)


class LintReport(BaseModel):
    """Immutable aggregated lint outcome whose passed flag tracks blocking findings."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    passed: bool
    diagnostics: tuple[LintDiagnostic, ...] = Field(default_factory=tuple)
    quality: QualityProfile | None = None
    receipts: tuple[LayoutDiagnosticReceipt, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def _validate_passed_invariant(self) -> LintReport:
        has_blocking = _has_blocking_diagnostics(self.diagnostics, self.quality)
        if self.passed and has_blocking:
            msg = "LintReport cannot have passed=True when blocking diagnostics are present"
            raise ValueError(msg)
        if not self.passed and not has_blocking:
            msg = "LintReport with passed=False must contain at least one blocking diagnostic"
            raise ValueError(msg)
        return self

    @classmethod
    def from_diagnostics(
        cls,
        diagnostics: Sequence[LintDiagnostic],
        *,
        quality: QualityProfile | str | None = None,
    ) -> LintReport:
        """Construct a LintReport deriving `passed` and structured receipts under `quality`."""
        resolved = resolve_quality_profile(quality)
        items = _normalize_diagnostics_for_quality(diagnostics, resolved)
        has_blocking = _has_blocking_diagnostics(items, resolved)
        receipts = tuple(diagnostic_to_receipt(diag) for diag in items)
        return cls(
            passed=not has_blocking,
            diagnostics=items,
            quality=resolved,
            receipts=receipts,
        )

    def merge(self, other: LintReport) -> LintReport:
        """Combine two LintReports deterministically while preserving the passed invariant."""
        if self.quality is QualityProfile.STRICT or other.quality is QualityProfile.STRICT:
            merged_quality: QualityProfile | None = QualityProfile.STRICT
        elif self.quality is other.quality:
            merged_quality = self.quality
        else:
            merged_quality = self.quality or other.quality
        return LintReport.from_diagnostics(
            (*self.diagnostics, *other.diagnostics),
            quality=merged_quality,
        )

    @property
    def error_count(self) -> int:
        """Return the number of ERROR-severity diagnostics in this report."""
        return sum(1 for diag in self.diagnostics if diag.severity is DiagnosticSeverity.ERROR)

    @property
    def warning_count(self) -> int:
        """Return the number of WARNING-severity diagnostics in this report."""
        return sum(1 for diag in self.diagnostics if diag.severity is DiagnosticSeverity.WARNING)

    def by_gate(self, gate: GateId) -> tuple[LintDiagnostic, ...]:
        """Return all diagnostics emitted by the specified lint gate."""
        return tuple(diag for diag in self.diagnostics if diag.gate is gate)

    def to_receipt_report(
        self,
        *,
        quality: QualityProfile | str | None = None,
    ) -> LayoutReceiptReport:
        """Convert this LintReport into a canonical LayoutReceiptReport."""
        resolved = resolve_quality_profile(quality)
        return LayoutReceiptReport.from_lint_report(self, quality=resolved)

    def model_dump_receipt_json(
        self,
        *,
        quality: QualityProfile | str | None = None,
        indent: int = 2,
    ) -> str:
        """Serialize structured diagnostic receipts with camelCase `supportedFixes`."""
        return self.to_receipt_report(quality=quality).model_dump_receipt_json(indent=indent)
