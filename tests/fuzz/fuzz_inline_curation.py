"""Hypothesis fuzz suite: inline --prune/--bypass/--group compilation and corpus --exclude scope."""

from __future__ import annotations

import string
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.corpus_scope import (
    filter_structural_ir_by_corpus_scope,
    matches_corpus_path,
    normalize_corpus_excludes,
)
from archigram.domain.diagnostics import GateId
from archigram.domain.inline_curation import (
    InlineCurationFlags,
    compile_inline_rules,
    merge_inline_rules,
    parse_group_flag,
)
from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind, StructuralGraphIR
from archigram.domain.spec import (
    BudgetRange,
    CollapsePartitionRule,
    CurationSpecV1,
    DiagramViewSpec,
    IRMode,
    TargetRenderer,
    ViewInvariants,
    dump_curation_spec_yaml,
    parse_curation_spec_yaml,
)
from archigram.entrypoints.cli.pipeline import compile_and_lint_pipeline
from archigram.features.ingest_python import PythonAstStructuralIngestor
from archigram.features.ingest_treesitter import TreeSitterStructuralIngestor


def _join_glob(head: str, tail: str) -> str:
    return f"{head}.{tail}"


def _join_group(name: str, glob: str) -> str:
    return f"{name}={glob}"


_SEG = st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=5)
_GLOB = st.builds(
    _join_glob,
    _SEG,
    st.sampled_from(["*", "**", "x", "a?"]),
)
_GROUP_NAME = st.text(alphabet=string.ascii_lowercase + "_", min_size=1, max_size=6)
_GROUP_FLAG = st.builds(_join_group, _GROUP_NAME, _GLOB)
_REL_PATH = st.lists(_SEG, min_size=1, max_size=4).map("/".join)


def _prov(file_path: str | None) -> ProvenanceStamp:
    return ProvenanceStamp(
        grade=ProvenanceGrade.OBSERVED,
        extractor="fuzz-inline-curation",
        input_sha256="c" * 64,
        file_path=file_path,
    )


def _shuffled(values: list[str], seed: int) -> list[str]:
    doubled = [*values, *values[: seed % (len(values) + 1)]]
    return sorted(doubled, key=lambda v: hash((v, seed)))


@settings(max_examples=80, deadline=None)
@given(
    prune=st.lists(_GLOB, max_size=5),
    bypass=st.lists(_GLOB, max_size=5),
    groups=st.lists(_GROUP_FLAG, max_size=5),
    seed=st.integers(min_value=0, max_value=1_000),
)
def test_compilation_is_deterministic_and_order_insensitive(
    prune: list[str], bypass: list[str], groups: list[str], seed: int
) -> None:
    """Permuting or repeating inline flags never changes the compiled rule tuple."""
    base = compile_inline_rules(
        InlineCurationFlags(prune=tuple(prune), bypass=tuple(bypass), groups=tuple(groups))
    )
    permuted = compile_inline_rules(
        InlineCurationFlags(
            prune=tuple(_shuffled(prune, seed)),
            bypass=tuple(_shuffled(bypass, seed + 1)),
            groups=tuple(_shuffled(groups, seed + 2)),
        )
    )
    assert base == permuted
    ids = [rule.id for rule in base]
    assert len(ids) == len(set(ids))
    expected = int(bool(prune)) + int(bool(bypass)) + len({g.split("=")[0] for g in groups})
    assert len(base) == expected


@settings(max_examples=60, deadline=None)
@given(
    prune=st.lists(_GLOB, max_size=4),
    bypass=st.lists(_GLOB, max_size=4),
    groups=st.lists(_GROUP_FLAG, max_size=4),
)
def test_compiled_spec_round_trips_and_merge_is_idempotent(
    prune: list[str], bypass: list[str], groups: list[str]
) -> None:
    """Merged specs survive the YAML loader unchanged and re-merging is a no-op."""
    rules = compile_inline_rules(
        InlineCurationFlags(prune=tuple(prune), bypass=tuple(bypass), groups=tuple(groups))
    )
    view = DiagramViewSpec(
        id="v",
        title="v",
        ir_mode=IRMode.STRUCTURAL_GRAPH,
        target_renderer=TargetRenderer.MERMAID,
    )
    merged = merge_inline_rules(CurationSpecV1(views=(view,)), rules)
    assert parse_curation_spec_yaml(dump_curation_spec_yaml(merged)) == merged
    assert merge_inline_rules(merged, rules) == merged
    assert merged.global_abstractions == rules


@settings(max_examples=60, deadline=None)
@given(raw=st.text(alphabet=string.ascii_lowercase + " =!.*", max_size=12))
def test_group_flag_parsing_accepts_or_raises_value_error(raw: str) -> None:
    """`--group` parsing either yields a non-blank name/glob pair or raises ValueError."""
    try:
        group = parse_group_flag(raw)
    except ValueError as exc:
        assert str(exc).startswith("Invalid --group")
        return
    assert group.name.strip()
    assert group.glob.strip()
    assert "=" in raw


def _scoped_ir(paths: list[str | None]) -> StructuralGraphIR:
    nodes = {
        f"n{i}": IRNode(
            symbol_id=f"n{i}", label=f"n{i}", kind=NodeKind.MODULE, provenance=_prov(path)
        )
        for i, path in enumerate(paths)
    }
    edges = tuple(
        IREdge(
            edge_id=f"e{i}",
            source=f"n{i}",
            target=f"n{i + 1}",
            relation=EdgeRelation.IMPORTS,
            provenance=_prov(None),
        )
        for i in range(len(paths) - 1)
    )
    return StructuralGraphIR(nodes=nodes, edges=edges)


@settings(max_examples=80, deadline=None)
@given(
    paths=st.lists(st.one_of(st.none(), _REL_PATH), min_size=1, max_size=10),
    excludes=st.lists(
        st.one_of(_SEG, _SEG.map(lambda s: f"{s}/**"), _SEG.map(lambda s: f"**/{s}")),
        min_size=1,
        max_size=3,
    ),
)
def test_exclude_never_removes_non_matching_nodes(
    paths: list[str | None], excludes: list[str]
) -> None:
    """Exclude keeps exactly the nodes whose file_path does not match, and is idempotent."""
    ir = _scoped_ir(paths)
    scoped = filter_structural_ir_by_corpus_scope(ir, excludes)
    for node_id, node in ir.nodes.items():
        path = node.provenance.file_path
        should_drop = path is not None and matches_corpus_path(path, excludes)
        assert (node_id in scoped.nodes) is not should_drop
    assert all(e.source in scoped.nodes and e.target in scoped.nodes for e in scoped.edges)
    surviving = {
        e.edge_id for e in ir.edges if e.source in scoped.nodes and e.target in scoped.nodes
    }
    assert {e.edge_id for e in scoped.edges} == surviving
    assert filter_structural_ir_by_corpus_scope(scoped, excludes).nodes == scoped.nodes
    assert normalize_corpus_excludes(reversed(excludes)) == normalize_corpus_excludes(excludes)


@settings(max_examples=60, deadline=None)
@given(
    prefix=st.lists(_SEG, max_size=2), directory=_SEG, rest=st.lists(_SEG, min_size=1, max_size=3)
)
def test_directory_and_segment_globs_cover_descendants(
    prefix: list[str], directory: str, rest: list[str]
) -> None:
    """`dir`, `**/dir` and `<full>/dir/**` all exclude every descendant path of `dir`."""
    path = "/".join([*prefix, directory, *rest])
    assert matches_corpus_path(path, [directory])
    assert matches_corpus_path(path, [f"**/{directory}"])
    assert matches_corpus_path(path, ["/".join([*prefix, directory, "**"])])


def _chain_ir(length: int) -> StructuralGraphIR:
    nodes = {
        f"app.m{i}": IRNode(
            symbol_id=f"app.m{i}", label=f"m{i}", kind=NodeKind.MODULE, provenance=_prov(None)
        )
        for i in range(length)
    }
    edges = tuple(
        IREdge(
            edge_id=f"e{i}",
            source=f"app.m{i}",
            target=f"app.m{i + 1}",
            relation=EdgeRelation.CALLS,
            provenance=_prov(None),
        )
        for i in range(length - 1)
    )
    return StructuralGraphIR(nodes=nodes, edges=edges)


def _view_spec(protected: tuple[str, ...]) -> CurationSpecV1:
    return CurationSpecV1(
        views=(
            DiagramViewSpec(
                id="v",
                title="v",
                ir_mode=IRMode.STRUCTURAL_GRAPH,
                target_renderer=TargetRenderer.MERMAID,
                invariants=ViewInvariants(
                    protected_nodes=protected,
                    node_budget=BudgetRange(min_count=0, max_count=100),
                    edge_budget_max=100,
                ),
            ),
        )
    )


def _codes(ir: StructuralGraphIR, spec: CurationSpecV1, flags: InlineCurationFlags) -> set[str]:
    merged = merge_inline_rules(spec, compile_inline_rules(flags))
    report = compile_and_lint_pipeline(ir, merged).lint_report
    return {d.code for d in report.diagnostics if d.gate is not GateId.GATE_5_SYNTAX}


@settings(max_examples=25, deadline=None)
@given(length=st.integers(min_value=3, max_value=8))
def test_inline_flags_run_through_gates_with_standard_diagnostics(length: int) -> None:
    """Protected, zero-match, and cycle-inducing inline flags yield the standard diagnostics."""
    ir = _chain_ir(length)
    sink = f"app.m{length - 1}"
    protected_codes = _codes(ir, _view_spec((sink,)), InlineCurationFlags(prune=(sink,)))
    assert "PROTECTED_NODE_DROPPED" in protected_codes
    zero_codes = _codes(ir, _view_spec(()), InlineCurationFlags(prune=("nomatch.*",)))
    assert "ZERO_MATCH_GLOB" in zero_codes
    cycle_flags = InlineCurationFlags(groups=("grp=app.m0", f"grp={sink}"))
    cycle_codes = _codes(ir, _view_spec(()), cycle_flags)
    assert "INDUCED_PARTITION_CYCLE" in cycle_codes
    rules = compile_inline_rules(cycle_flags)
    assert isinstance(rules[0], CollapsePartitionRule)


@settings(max_examples=15, deadline=None)
@given(
    kept=st.lists(_SEG, min_size=1, max_size=3, unique=True),
    excluded=st.lists(_SEG, min_size=1, max_size=3, unique=True),
)
def test_python_ingestor_skips_excluded_files_before_ir(
    kept: list[str], excluded: list[str]
) -> None:
    """Directory ingestion with --exclude equals ingestion of the tree without those files."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "skipme").mkdir()
        for name in kept:
            (root / f"k_{name}.py").write_text(f"def f_{name}():\n    return 1\n")
        for name in excluded:
            (root / "skipme" / f"x_{name}.py").write_text(f"def g_{name}():\n    return 2\n")
        scoped = PythonAstStructuralIngestor(exclude_globs=("skipme",)).ingest(root)
        files = {n.provenance.file_path for n in scoped.nodes.values()}
        assert all(path is not None and not path.startswith("skipme/") for path in files)
        assert scoped.metadata["file_count"] == str(len(kept))
        ts_scoped = TreeSitterStructuralIngestor(exclude_globs=("skipme/**",)).ingest(root)
        ts_files = {n.provenance.file_path for n in ts_scoped.nodes.values()}
        assert all(path is None or not path.startswith("skipme/") for path in ts_files)
        assert any(path is not None and path.startswith("k_") for path in ts_files)
        with pytest.raises(ValueError, match="blank"):
            PythonAstStructuralIngestor(exclude_globs=("  /",))
