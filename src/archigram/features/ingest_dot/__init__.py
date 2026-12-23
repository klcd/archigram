"""Graphviz .dot structural ingestion feature slice."""

from __future__ import annotations

from archigram.features.ingest_dot.normalizer import DotStructuralIngestor
from archigram.features.ingest_dot.profiles import (
    DotProfile,
    apply_dot_profile,
    detect_dot_profile,
    resolve_dot_profile,
)

__all__ = [
    "DotProfile",
    "DotStructuralIngestor",
    "apply_dot_profile",
    "detect_dot_profile",
    "resolve_dot_profile",
]
