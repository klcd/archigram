"""dependency-cruiser JSON (TS/JS module graph) structural ingestion feature slice."""

from __future__ import annotations

from archigram.features.ingest_depcruise.ingestor import (
    DepcruiseFormatError,
    DepcruiseStructuralIngestor,
    looks_like_depcruise_payload,
)

__all__ = [
    "DepcruiseFormatError",
    "DepcruiseStructuralIngestor",
    "looks_like_depcruise_payload",
]
