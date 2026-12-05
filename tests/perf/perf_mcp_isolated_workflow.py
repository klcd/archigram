"""End-to-end performance benchmark suite for the isolated MCP-only curation workflow."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from archigram.domain.spec import (
    BudgetRange,
    CurationSpecV1,
    DiagramVariant,
    DiagramViewSpec,
    IRMode,
    ReachabilityAssertion,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.invariant_lock import (
    InvariantCheckReport,
    build_invariant_lock,
    check_invariants_not_weakened,
)
from archigram.entrypoints.mcp import (
    CurationMutationReport,
    CurationMutationRequest,
    IsolatedMcpConfig,
    McpSessionTraceRecorder,
    SourceDigestResponse,
    apply_curation_rule_op,
    inspect_source_digest,
)


def _create_bench_package(ws_root: Path) -> None:
    """Create a realistic 10-module Python package with zero .dot files."""
    pkg_dir = ws_root / "src" / "benchpkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    modules: dict[str, str] = {
        "__init__.py": '"""Benchmark package."""\n',
        "models.py": (
            "from __future__ import annotations\n\n"
            "from dataclasses import dataclass\n\n\n"
            "@dataclass(frozen=True)\n"
            "class Record:\n"
            "    record_id: str\n"
        ),
        "repository.py": (
            "from __future__ import annotations\n\n"
            "from benchpkg.models import Record\n\n\n"
            "def persist(rec: Record) -> Record:\n"
            "    return rec\n"
        ),
        "service.py": (
            "from __future__ import annotations\n\n"
            "from benchpkg import audit_0, audit_1, audit_2, repository\n"
            "from benchpkg.models import Record\n\n\n"
            "def execute(req_id: str) -> Record:\n"
            "    rec = repository.persist(Record(record_id=req_id))\n"
            "    audit_0.log(rec.record_id)\n"
            "    audit_1.log(rec.record_id)\n"
            "    audit_2.log(rec.record_id)\n"
            "    return rec\n"
        ),
        "api.py": (
            "from __future__ import annotations\n\n"
            "from benchpkg import service\n\n\n"
            "def handle(req_id: str) -> str:\n"
            "    return service.execute(req_id).record_id\n"
        ),
    }
    for idx in range(5):
        modules[f"audit_{idx}.py"] = (
            "from __future__ import annotations\n\n\n"
            "def log(val: str) -> str:\n"
            f'    return f"audit_{idx}:{{val}}"\n'
        )
    for filename, content in modules.items():
        (pkg_dir / filename).write_text(content, encoding="utf-8")


def _bench_spec() -> CurationSpecV1:
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="service_flow",
                title="Benchmark Service Flow",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                diagram_variant=DiagramVariant.ARCHITECTURE,
                invariants=ViewInvariants(
                    protected_nodes=("benchpkg.api", "benchpkg.repository", "benchpkg.models"),
                    require_reachability=(
                        ReachabilityAssertion(
                            from_node="benchpkg.api",
                            to_node="benchpkg.repository",
                            via_relations=("imports",),
                        ),
                        ReachabilityAssertion(
                            from_node="benchpkg.api.handle",
                            to_node="benchpkg.repository.persist",
                            via_relations=("calls",),
                        ),
                    ),
                    forbid_new_cycles=True,
                    node_budget=BudgetRange(min_count=3, max_count=25),
                    edge_budget_max=40,
                    overflow_strategy="fail",
                ),
            ),
        )
    )


def test_isolated_mcp_end_to_end_workflow_benchmark(benchmark: Any) -> None:
    """Benchmark digest -> failing mutation -> repaired mutation -> invariant lock check."""
    base_spec = _bench_spec()
    base_yaml = dump_curation_spec_yaml(base_spec)
    base_lock = build_invariant_lock(base_spec)

    fail_params = json.dumps(
        {
            "id": "sever_service",
            "node_id_globs": ["benchpkg.service"],
            "preserve_edge_relations": ["calls"],
        }
    )
    repair_params = json.dumps(
        {
            "id": "prune_audits",
            "node_id_globs": ["benchpkg.audit_*.log", "benchpkg.audit_*"],
            "direction": "sink",
        }
    )

    with tempfile.TemporaryDirectory() as ws_tmp:
        ws_root = Path(ws_tmp).resolve()
        _create_bench_package(ws_root)
        spec_path = ws_root / "docs" / "diagram-views.yaml"
        spec_path.parent.mkdir(parents=True, exist_ok=True)

        def _run() -> tuple[
            SourceDigestResponse,
            CurationMutationReport,
            CurationMutationReport,
            InvariantCheckReport,
        ]:
            spec_path.write_text(base_yaml, encoding="utf-8")
            recorder = McpSessionTraceRecorder()
            cfg = IsolatedMcpConfig(allowed_roots=(ws_root,), recorder=recorder)

            digest = SourceDigestResponse.model_validate_json(
                inspect_source_digest(
                    "src/benchpkg",
                    max_tokens=3200,
                    allowed_roots=(ws_root,),
                    recorder=recorder,
                )
            )
            fail_rep = apply_curation_rule_op(
                CurationMutationRequest(
                    spec_path="docs/diagram-views.yaml",
                    view_id="service_flow",
                    op="bypass_vertices",
                    params_json=fail_params,
                    source_path="src/benchpkg",
                    dry_run=False,
                ),
                config=cfg,
            )
            repair_rep = apply_curation_rule_op(
                CurationMutationRequest(
                    spec_path="docs/diagram-views.yaml",
                    view_id="service_flow",
                    op="prune_leaves",
                    params_json=repair_params,
                    source_path="src/benchpkg",
                    dry_run=False,
                ),
                config=cfg,
            )
            persisted = parse_curation_spec_yaml(spec_path.read_text(encoding="utf-8"))
            inv_report = check_invariants_not_weakened(base_lock, persisted)
            return digest, fail_rep, repair_rep, inv_report

        digest, fail_rep, repair_rep, inv_report = benchmark(_run)
        assert digest.passed
        assert not fail_rep.passed
        assert not fail_rep.persisted
        assert repair_rep.passed
        assert repair_rep.persisted
        assert inv_report.passed
        assert inv_report.baseline_digest == inv_report.candidate_digest
