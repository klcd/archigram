"""Gate 4: Cognitive view budgets, spanning-tree overflow fallback, and orphan detection."""

from archigram.features.lint_budget.gate import (
    BipartiteMeshBurst,
    CognitiveBudgetAndOrphanGate,
    apply_spanning_tree_edge_fallback,
    detect_complete_bipartite_meshes,
)

__all__ = [
    "BipartiteMeshBurst",
    "CognitiveBudgetAndOrphanGate",
    "apply_spanning_tree_edge_fallback",
    "detect_complete_bipartite_meshes",
]
