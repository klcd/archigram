"""Multi-language local Tree-Sitter AST ingestor slice with git-blob-SHA cache."""

from __future__ import annotations

from archigram.features.ingest_treesitter.cache import (
    CacheStats,
    ParsedFileSummary,
    TreeSitterBlobCache,
    compute_git_blob_sha,
)
from archigram.features.ingest_treesitter.ingestor import TreeSitterStructuralIngestor

__all__ = [
    "CacheStats",
    "ParsedFileSummary",
    "TreeSitterBlobCache",
    "TreeSitterStructuralIngestor",
    "compute_git_blob_sha",
]
