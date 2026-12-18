"""Static-vs.-runtime drift audit slice (shadow edges, dead couplings, false parallelism)."""

from __future__ import annotations

from archigram.features.lint_drift.auditor import (
    DriftAuditor,
    audit_static_vs_runtime_drift,
)

__all__ = [
    "DriftAuditor",
    "audit_static_vs_runtime_drift",
]
