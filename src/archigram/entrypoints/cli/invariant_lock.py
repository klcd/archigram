"""View invariant contract lockfile & anti-weakening verification (`archigram invariants`)."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import typer
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from archigram.domain.spec import (
    CurationSpecV1,
    NonBlankStr,
    ReachabilityAssertion,
    SafeViewId,
    ViewInvariants,
    parse_curation_spec_yaml,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

EXIT_CLEAN = 0
EXIT_VIOLATION = 1
EXIT_USAGE_ERROR = 2
_TYPER_RUNTIME_TYPES = (Path,)
_SHA256_HEX_RE = r"^[0-9a-f]{64}$"

invariants_app = typer.Typer(
    name="invariants",
    help="Lock and verify view invariant contracts against unauthorized agent weakening.",
    add_completion=False,
    no_args_is_help=True,
)


class InvariantViolationKind(StrEnum):
    """Canonical classification of unauthorized ViewInvariants weakening."""

    VIEW_REMOVED = "view_removed"
    PROTECTED_NODE_REMOVED = "protected_node_removed"
    PRESERVE_REACHABILITY_REMOVED = "preserve_reachability_removed"
    REQUIRE_REACHABILITY_REMOVED = "require_reachability_removed"
    PARTIAL_ORDER_WEAKENED = "partial_order_weakened"
    CYCLE_CHECK_WEAKENED = "cycle_check_weakened"
    NODE_BUDGET_MIN_LOWERED = "node_budget_min_lowered"
    NODE_BUDGET_MAX_RAISED = "node_budget_max_raised"
    EDGE_BUDGET_RAISED = "edge_budget_raised"
    OVERFLOW_STRATEGY_WEAKENED = "overflow_strategy_weakened"


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_view_invariants_digest(view_id: str, invariants: ViewInvariants) -> str:
    """Compute the deterministic canonical SHA-256 digest of a view's locked invariants."""
    encoded = _canonical_json(
        {"view_id": view_id, "invariants": invariants.model_dump(mode="json")}
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_contract_digest(entries: Sequence[InvariantLockEntry]) -> str:
    """Compute the deterministic canonical SHA-256 contract digest across locked views."""
    sorted_entries = sorted(entries, key=lambda item: item.view_id)
    payload = [
        {"view_id": entry.view_id, "invariants_sha256": entry.invariants_sha256}
        for entry in sorted_entries
    ]
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


class InvariantLockEntry(BaseModel):
    """Immutable per-view invariant lock record with tamper-evident SHA-256 digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    view_id: SafeViewId
    invariants: ViewInvariants
    invariants_sha256: Annotated[str, Field(pattern=_SHA256_HEX_RE)]

    @model_validator(mode="after")
    def _verify_entry_digest(self) -> InvariantLockEntry:
        expected = compute_view_invariants_digest(self.view_id, self.invariants)
        if self.invariants_sha256 != expected:
            msg = (
                f"Invariant lock entry digest mismatch for view '{self.view_id}': "
                f"expected {expected}, got {self.invariants_sha256}"
            )
            raise ValueError(msg)
        return self

    @classmethod
    def from_view_invariants(cls, view_id: str, invariants: ViewInvariants) -> InvariantLockEntry:
        """Construct a verified InvariantLockEntry from a view ID and ViewInvariants."""
        return cls(
            view_id=view_id,
            invariants=invariants,
            invariants_sha256=compute_view_invariants_digest(view_id, invariants),
        )


class InvariantLockFile(BaseModel):
    """Closed-world tamper-evident lockfile capturing ViewInvariants for all spec views."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    views: tuple[InvariantLockEntry, ...] = Field(default_factory=tuple)
    contract_sha256: Annotated[str, Field(pattern=_SHA256_HEX_RE)]

    @model_validator(mode="after")
    def _verify_contract_integrity(self) -> InvariantLockFile:
        seen: set[str] = set()
        for entry in self.views:
            if entry.view_id in seen:
                msg = f"Duplicate view id '{entry.view_id}' in InvariantLockFile"
                raise ValueError(msg)
            seen.add(entry.view_id)
        expected = compute_contract_digest(self.views)
        if self.contract_sha256 != expected:
            msg = (
                f"Invariant lockfile contract_sha256 mismatch: "
                f"expected {expected}, got {self.contract_sha256}"
            )
            raise ValueError(msg)
        return self

    def views_by_id(self) -> dict[str, InvariantLockEntry]:
        """Return locked entries indexed by view ID."""
        return {entry.view_id: entry for entry in self.views}

    def get_view_invariants(self, view_id: str) -> ViewInvariants | None:
        """Return locked ViewInvariants for `view_id`, or None if unlocked."""
        entry = self.views_by_id().get(view_id)
        return entry.invariants if entry is not None else None


class InvariantViolation(BaseModel):
    """Structured finding describing one unauthorized invariant contract weakening."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: InvariantViolationKind
    view_id: NonBlankStr
    field: NonBlankStr
    message: NonBlankStr
    baseline_value: str | None = None
    candidate_value: str | None = None


class InvariantCheckReport(BaseModel):
    """Deterministic verification report comparing candidate spec against baseline/lock."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    checked_view_count: int = Field(ge=0)
    baseline_digest: str | None = None
    candidate_digest: str | None = None
    violations: tuple[InvariantViolation, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def _validate_passed_flag(self) -> InvariantCheckReport:
        if self.passed and self.violations:
            msg = "InvariantCheckReport cannot have passed=True when violations are present"
            raise ValueError(msg)
        if not self.passed and not self.violations:
            msg = "InvariantCheckReport with passed=False must contain at least one violation"
            raise ValueError(msg)
        return self


class InvariantWeakeningError(ValueError):
    """Raised when a mutation weakens locked or baseline view invariants without authorization."""

    def __init__(self, report: InvariantCheckReport) -> None:
        self.report = report
        self.recorded_to_trace = False
        summary = "; ".join(f"[{v.view_id}] {v.kind.value}: {v.message}" for v in report.violations)
        super().__init__(f"Invariant contract weakening rejected: {summary}")


def _canonical_reachability_key(
    assertion: ReachabilityAssertion,
) -> tuple[str, str, tuple[str, ...]]:
    return (
        assertion.from_node,
        assertion.to_node,
        tuple(sorted(set(assertion.via_relations))),
    )


def _format_reachability(key: tuple[str, str, tuple[str, ...]]) -> str:
    from_node, to_node, via = key
    if via:
        return f"{from_node} -> {to_node} via [{', '.join(via)}]"
    return f"{from_node} -> {to_node}"


def _check_protected_nodes(
    view_id: str,
    baseline_inv: ViewInvariants,
    candidate_inv: ViewInvariants,
) -> list[InvariantViolation]:
    candidate_set = set(candidate_inv.protected_nodes)
    removed = sorted(set(baseline_inv.protected_nodes) - candidate_set)
    return [
        InvariantViolation(
            kind=InvariantViolationKind.PROTECTED_NODE_REMOVED,
            view_id=view_id,
            field="protected_nodes",
            message=f"Protected node '{node}' was removed from view '{view_id}'",
            baseline_value=node,
            candidate_value=None,
        )
        for node in removed
    ]


def _check_reachability_assertions(
    view_id: str,
    baseline_items: tuple[ReachabilityAssertion, ...],
    candidate_items: tuple[ReachabilityAssertion, ...],
    *,
    kind: InvariantViolationKind,
    field_name: str,
) -> list[InvariantViolation]:
    candidate_keys = {_canonical_reachability_key(item) for item in candidate_items}
    baseline_keys = sorted({_canonical_reachability_key(item) for item in baseline_items})
    violations: list[InvariantViolation] = []
    for key in baseline_keys:
        if key not in candidate_keys:
            formatted = _format_reachability(key)
            violations.append(
                InvariantViolation(
                    kind=kind,
                    view_id=view_id,
                    field=field_name,
                    message=(
                        f"Reachability assertion '{formatted}' was removed from "
                        f"{field_name} on view '{view_id}'"
                    ),
                    baseline_value=formatted,
                    candidate_value=None,
                )
            )
    return violations


def _check_boolean_and_overflow(
    view_id: str,
    baseline_inv: ViewInvariants,
    candidate_inv: ViewInvariants,
) -> list[InvariantViolation]:
    violations: list[InvariantViolation] = []
    if baseline_inv.preserve_partial_order and not candidate_inv.preserve_partial_order:
        violations.append(
            InvariantViolation(
                kind=InvariantViolationKind.PARTIAL_ORDER_WEAKENED,
                view_id=view_id,
                field="preserve_partial_order",
                message=f"preserve_partial_order weakened from True to False on '{view_id}'",
                baseline_value="true",
                candidate_value="false",
            )
        )
    if baseline_inv.forbid_new_cycles and not candidate_inv.forbid_new_cycles:
        violations.append(
            InvariantViolation(
                kind=InvariantViolationKind.CYCLE_CHECK_WEAKENED,
                view_id=view_id,
                field="forbid_new_cycles",
                message=f"forbid_new_cycles weakened from True to False on '{view_id}'",
                baseline_value="true",
                candidate_value="false",
            )
        )
    if baseline_inv.overflow_strategy == "fail" and candidate_inv.overflow_strategy != "fail":
        violations.append(
            InvariantViolation(
                kind=InvariantViolationKind.OVERFLOW_STRATEGY_WEAKENED,
                view_id=view_id,
                field="overflow_strategy",
                message=(
                    f"overflow_strategy weakened from 'fail' to "
                    f"'{candidate_inv.overflow_strategy}' on '{view_id}'"
                ),
                baseline_value="fail",
                candidate_value=candidate_inv.overflow_strategy,
            )
        )
    return violations


def _check_budgets(
    view_id: str,
    baseline_inv: ViewInvariants,
    candidate_inv: ViewInvariants,
) -> list[InvariantViolation]:
    violations: list[InvariantViolation] = []
    if candidate_inv.node_budget.min_count < baseline_inv.node_budget.min_count:
        violations.append(
            InvariantViolation(
                kind=InvariantViolationKind.NODE_BUDGET_MIN_LOWERED,
                view_id=view_id,
                field="node_budget.min_count",
                message=(
                    f"node_budget.min_count lowered from {baseline_inv.node_budget.min_count} "
                    f"to {candidate_inv.node_budget.min_count} on '{view_id}'"
                ),
                baseline_value=str(baseline_inv.node_budget.min_count),
                candidate_value=str(candidate_inv.node_budget.min_count),
            )
        )
    if candidate_inv.node_budget.max_count > baseline_inv.node_budget.max_count:
        violations.append(
            InvariantViolation(
                kind=InvariantViolationKind.NODE_BUDGET_MAX_RAISED,
                view_id=view_id,
                field="node_budget.max_count",
                message=(
                    f"node_budget.max_count raised from {baseline_inv.node_budget.max_count} "
                    f"to {candidate_inv.node_budget.max_count} on '{view_id}'"
                ),
                baseline_value=str(baseline_inv.node_budget.max_count),
                candidate_value=str(candidate_inv.node_budget.max_count),
            )
        )
    if candidate_inv.edge_budget_max > baseline_inv.edge_budget_max:
        violations.append(
            InvariantViolation(
                kind=InvariantViolationKind.EDGE_BUDGET_RAISED,
                view_id=view_id,
                field="edge_budget_max",
                message=(
                    f"edge_budget_max raised from {baseline_inv.edge_budget_max} "
                    f"to {candidate_inv.edge_budget_max} on '{view_id}'"
                ),
                baseline_value=str(baseline_inv.edge_budget_max),
                candidate_value=str(candidate_inv.edge_budget_max),
            )
        )
    return violations


def compare_view_invariants(
    view_id: str,
    baseline_inv: ViewInvariants,
    candidate_inv: ViewInvariants,
) -> tuple[InvariantViolation, ...]:
    """Compare baseline vs. candidate ViewInvariants and return any weakening violations."""
    violations: list[InvariantViolation] = []
    violations.extend(_check_protected_nodes(view_id, baseline_inv, candidate_inv))
    violations.extend(
        _check_reachability_assertions(
            view_id,
            baseline_inv.preserve_reachability,
            candidate_inv.preserve_reachability,
            kind=InvariantViolationKind.PRESERVE_REACHABILITY_REMOVED,
            field_name="preserve_reachability",
        )
    )
    violations.extend(
        _check_reachability_assertions(
            view_id,
            baseline_inv.require_reachability,
            candidate_inv.require_reachability,
            kind=InvariantViolationKind.REQUIRE_REACHABILITY_REMOVED,
            field_name="require_reachability",
        )
    )
    violations.extend(_check_boolean_and_overflow(view_id, baseline_inv, candidate_inv))
    violations.extend(_check_budgets(view_id, baseline_inv, candidate_inv))
    return tuple(violations)


def build_invariant_lock(spec: CurationSpecV1) -> InvariantLockFile:
    """Build a deterministic, digest-verified InvariantLockFile from a CurationSpecV1."""
    entries = tuple(
        InvariantLockEntry.from_view_invariants(view.id, view.invariants)
        for view in sorted(spec.views, key=lambda item: item.id)
    )
    return InvariantLockFile(
        schema_version="1.0",
        views=entries,
        contract_sha256=compute_contract_digest(entries),
    )


def check_invariants_not_weakened(
    baseline_spec_or_lock: CurationSpecV1 | InvariantLockFile,
    candidate_spec: CurationSpecV1,
) -> InvariantCheckReport:
    """Verify `candidate_spec` does not remove views or weaken any baseline/locked invariants."""
    baseline_lock = (
        build_invariant_lock(baseline_spec_or_lock)
        if isinstance(baseline_spec_or_lock, CurationSpecV1)
        else baseline_spec_or_lock
    )
    candidate_lock = build_invariant_lock(candidate_spec)
    candidate_by_id = candidate_lock.views_by_id()

    violations: list[InvariantViolation] = []
    for entry in baseline_lock.views:
        candidate_entry = candidate_by_id.get(entry.view_id)
        if candidate_entry is None:
            violations.append(
                InvariantViolation(
                    kind=InvariantViolationKind.VIEW_REMOVED,
                    view_id=entry.view_id,
                    field="views",
                    message=f"Locked view '{entry.view_id}' was removed from candidate spec",
                    baseline_value=entry.view_id,
                    candidate_value=None,
                )
            )
            continue
        violations.extend(
            compare_view_invariants(entry.view_id, entry.invariants, candidate_entry.invariants)
        )

    return InvariantCheckReport(
        passed=not violations,
        checked_view_count=len(baseline_lock.views),
        baseline_digest=baseline_lock.contract_sha256,
        candidate_digest=candidate_lock.contract_sha256,
        violations=tuple(violations),
    )


def dump_invariant_lock_json(lock: InvariantLockFile) -> str:
    """Deterministically serialize an InvariantLockFile to formatted JSON."""
    payload = lock.model_dump(mode="json")
    return f"{json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)}\n"


def dump_invariant_lock_yaml(lock: InvariantLockFile) -> str:
    """Deterministically serialize an InvariantLockFile to clean YAML."""
    payload = lock.model_dump(mode="json")
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def parse_invariant_lock_json(raw_json: str) -> InvariantLockFile:
    """Parse and cryptographically verify an InvariantLockFile JSON string."""
    loaded: object = json.loads(raw_json)
    return InvariantLockFile.model_validate(loaded)


def parse_invariant_lock_yaml(raw_yaml: str) -> InvariantLockFile:
    """Parse and cryptographically verify an InvariantLockFile YAML (or JSON) string."""
    loaded: object = yaml.safe_load(raw_yaml)
    return InvariantLockFile.model_validate(loaded)


def _resolve_lock_format(
    lock_path: Path, fmt: Literal["json", "yaml"] | None
) -> Literal["json", "yaml"]:
    if fmt is not None:
        return fmt
    if lock_path.suffix.lower() in {".yaml", ".yml"}:
        return "yaml"
    return "json"


def write_invariant_lock(
    spec_or_lock: CurationSpecV1 | InvariantLockFile,
    lock_path: Path,
    *,
    fmt: Literal["json", "yaml"] | None = None,
) -> InvariantLockFile:
    """Write a deterministic InvariantLockFile (JSON or YAML) to `lock_path`."""
    lock = (
        build_invariant_lock(spec_or_lock)
        if isinstance(spec_or_lock, CurationSpecV1)
        else spec_or_lock
    )
    resolved_fmt = _resolve_lock_format(lock_path, fmt)
    rendered = (
        dump_invariant_lock_yaml(lock) if resolved_fmt == "yaml" else dump_invariant_lock_json(lock)
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(rendered, encoding="utf-8")
    return lock


def load_invariant_lock(lock_path: Path) -> InvariantLockFile:
    """Load and verify integrity of an InvariantLockFile from JSON or YAML."""
    if not lock_path.is_file():
        msg = f"Invariant lockfile not found: {lock_path}"
        raise FileNotFoundError(msg)
    raw = lock_path.read_text(encoding="utf-8")
    if not raw.strip():
        msg = f"Invariant lockfile is empty: {lock_path}"
        raise ValueError(msg)
    if lock_path.suffix.lower() == ".json":
        return parse_invariant_lock_json(raw)
    return parse_invariant_lock_yaml(raw)


def _load_spec_file(spec_path: Path) -> CurationSpecV1:
    if not spec_path.is_file():
        msg = f"CurationSpecV1 file not found: {spec_path}"
        raise FileNotFoundError(msg)
    raw = spec_path.read_text(encoding="utf-8")
    return parse_curation_spec_yaml(raw)


def check_spec_against_baseline_spec(
    baseline_path: Path,
    candidate_path: Path,
) -> InvariantCheckReport:
    """Compare invariants of `candidate_path` against `baseline_path` CurationSpecV1 YAML."""
    baseline_spec = _load_spec_file(baseline_path)
    candidate_spec = _load_spec_file(candidate_path)
    return check_invariants_not_weakened(baseline_spec, candidate_spec)


def check_spec_against_lockfile(
    lock_path: Path,
    candidate_path: Path,
) -> InvariantCheckReport:
    """Compare invariants of `candidate_path` against a verified `lock_path` lockfile."""
    lock = load_invariant_lock(lock_path)
    candidate_spec = _load_spec_file(candidate_path)
    return check_invariants_not_weakened(lock, candidate_spec)


def format_invariant_check_report(report: InvariantCheckReport) -> str:
    """Render a concise human-readable summary of an InvariantCheckReport."""
    if report.passed:
        digest = report.candidate_digest[:12] if report.candidate_digest else "none"
        return (
            f"[INVARIANTS] OK: verified {report.checked_view_count} view(s) "
            f"(no weakening detected; contract={digest})"
        )
    lines = [
        f"[INVARIANTS] FAILED: detected {len(report.violations)} invariant weakening "
        f"violation(s) across {report.checked_view_count} checked view(s):"
    ]
    for violation in report.violations:
        lines.append(f"  - [{violation.view_id}] {violation.kind.value}: {violation.message}")
    return "\n".join(lines)


@invariants_app.command("lock")
def lock_cmd(
    spec_path: Annotated[
        Path,
        typer.Argument(help="Path to CurationSpecV1 YAML file (diagram-views.yaml)."),
    ],
    out: Annotated[
        Path,
        typer.Option("--out", "-o", help="Output invariant lockfile path (.json or .yaml)."),
    ],
    fmt: Annotated[
        str | None,
        typer.Option("--format", "-f", help="Optional lockfile format ('json' or 'yaml')."),
    ] = None,
) -> None:
    """Generate a tamper-evident invariant lockfile from a CurationSpecV1 YAML file."""
    if fmt is not None and fmt not in {"json", "yaml"}:
        typer.echo(
            f"Invariants Error: invalid format '{fmt}' (expected 'json' or 'yaml')", err=True
        )
        raise typer.Exit(code=EXIT_USAGE_ERROR)
    resolved_fmt: Literal["json", "yaml"] | None = (
        "json" if fmt == "json" else ("yaml" if fmt == "yaml" else None)
    )
    try:
        spec = _load_spec_file(spec_path)
        lock = write_invariant_lock(spec, out, fmt=resolved_fmt)
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Invariants Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc
    typer.echo(
        f"[INVARIANTS] Locked {len(lock.views)} view(s) -> {out} "
        f"(sha256={lock.contract_sha256[:12]})"
    )


def _run_check_inputs(
    candidate_path: Path,
    baseline: Path | None,
    lock: Path | None,
) -> InvariantCheckReport:
    if (baseline is None) == (lock is None):
        msg = "Specify exactly one of --baseline or --lock."
        raise ValueError(msg)
    if baseline is not None:
        return check_spec_against_baseline_spec(baseline, candidate_path)
    if lock is not None:
        return check_spec_against_lockfile(lock, candidate_path)
    msg = "Specify exactly one of --baseline or --lock."
    raise ValueError(msg)


@invariants_app.command("check")
def check_cmd(
    candidate_path: Annotated[
        Path,
        typer.Argument(help="Path to candidate CurationSpecV1 YAML file."),
    ],
    baseline: Annotated[
        Path | None,
        typer.Option("--baseline", "-b", help="Baseline CurationSpecV1 YAML to compare against."),
    ] = None,
    lock: Annotated[
        Path | None,
        typer.Option("--lock", "-l", help="Invariant lockfile (.json or .yaml) to verify against."),
    ] = None,
    allow_weaken: Annotated[
        bool,
        typer.Option(
            "--allow-weaken",
            help="Explicitly authorize invariant weakening and exit 0.",
        ),
    ] = False,
    output_json: Annotated[
        bool,
        typer.Option("--json", help="Emit structured InvariantCheckReport JSON."),
    ] = False,
) -> None:
    """Verify a candidate CurationSpecV1 does not weaken baseline or locked view invariants."""
    try:
        report = _run_check_inputs(candidate_path, baseline, lock)
    except (FileNotFoundError, OSError, ValueError, ValidationError) as exc:
        typer.echo(f"Invariants Error: {exc}", err=True)
        raise typer.Exit(code=EXIT_USAGE_ERROR) from exc

    if output_json:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_invariant_check_report(report))

    if not report.passed:
        if allow_weaken:
            typer.echo(
                "[INVARIANTS] WARNING: weakening authorized via --allow-weaken.",
                err=output_json,
            )
            return
        raise typer.Exit(code=EXIT_VIOLATION)


def main() -> None:
    """Standalone CLI entrypoint for `archigram invariants`."""
    invariants_app()


if __name__ == "__main__":
    main()
