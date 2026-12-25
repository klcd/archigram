"""Hypothesis property-based fuzz suite for dependency-cruiser JSON ingestion."""

from __future__ import annotations

import json
import random
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from archigram.domain import ProvenanceGrade
from archigram.domain.ir import EdgeRelation, NodeKind, StructuralGraphIR
from archigram.entrypoints.cli.pipeline import InputFormat, detect_input_format
from archigram.features.ingest_depcruise import (
    DepcruiseFormatError,
    DepcruiseStructuralIngestor,
    looks_like_depcruise_payload,
)
from archigram.ports.contracts import StructuralIngestorPort

_SEGMENT = st.from_regex(r"^[a-z][a-z0-9_-]{0,7}$", fullmatch=True)
_EXT = st.sampled_from([".ts", ".tsx", ".js", ".mjs", ".d.ts", ".vue"])
_NPM_NAME = st.one_of(
    _SEGMENT,
    st.tuples(_SEGMENT, _SEGMENT).map(lambda pair: f"@{pair[0]}/{pair[1]}"),
)
_CORE = st.sampled_from(["fs", "path", "node:crypto", "events", "node:url"])
_KIND = st.sampled_from(["runtime", "dynamic", "type_only"])
_TARGET_KIND = st.sampled_from(["local", "local", "local", "npm", "core", "unresolved"])

_KIND_RANK = {"runtime": 0, "dynamic": 1, "type_only": 2}


@dataclass(frozen=True)
class _DepSpec:
    target_kind: str
    target_index: int
    npm_name: str
    core_name: str
    import_kind: str
    circular: bool


@dataclass(frozen=True)
class _Fixture:
    local_paths: tuple[str, ...]
    deps: tuple[tuple[_DepSpec, ...], ...]


@st.composite
def _local_paths(draw: st.DrawFn) -> tuple[str, ...]:
    dirs = draw(st.lists(_SEGMENT, min_size=1, max_size=3))
    names = draw(st.lists(_SEGMENT, min_size=1, max_size=12, unique=True))
    paths = {
        f"src/{draw(st.sampled_from(dirs))}/{name}{draw(_EXT)}"
        for name in names  # unique names => unique paths
    }
    return tuple(sorted(paths))


@st.composite
def _fixtures(draw: st.DrawFn) -> _Fixture:
    paths = draw(_local_paths())
    dep_spec = st.builds(
        _DepSpec,
        target_kind=_TARGET_KIND,
        target_index=st.integers(min_value=0, max_value=len(paths) - 1),
        npm_name=_NPM_NAME,
        core_name=_CORE,
        import_kind=_KIND,
        circular=st.booleans(),
    )
    deps = tuple(tuple(draw(st.lists(dep_spec, max_size=6))) for _ in range(len(paths)))
    return _Fixture(local_paths=paths, deps=deps)


def _dep_types(spec: _DepSpec) -> list[str]:
    base = {"local": ["local"], "npm": ["npm"], "core": ["core"], "unresolved": ["unknown"]}[
        spec.target_kind
    ]
    extra = {"runtime": ["import"], "dynamic": ["dynamic-import"], "type_only": ["type-only"]}
    return [*base, *extra[spec.import_kind]]


def _target_id(fixture: _Fixture, spec: _DepSpec) -> str:
    if spec.target_kind == "local":
        return fixture.local_paths[spec.target_index]
    if spec.target_kind == "npm":
        return f"npm:{spec.npm_name}"
    if spec.target_kind == "core":
        return f"core:{spec.core_name.removeprefix('node:')}"
    return f"unresolved:missing-{spec.npm_name}"


def _render_dep(fixture: _Fixture, spec: _DepSpec) -> dict[str, Any]:
    if spec.target_kind == "local":
        resolved = fixture.local_paths[spec.target_index]
        module = f"./{Path(resolved).stem}"
    elif spec.target_kind == "npm":
        module = f"{spec.npm_name}/sub"
        resolved = f"node_modules/{spec.npm_name}/dist/index.js"
    elif spec.target_kind == "core":
        module = resolved = spec.core_name
    else:
        module = resolved = f"missing-{spec.npm_name}"
    return {
        "module": module,
        "resolved": resolved,
        "moduleSystem": "es6",
        "coreModule": spec.target_kind == "core",
        "couldNotResolve": spec.target_kind == "unresolved",
        "followable": spec.target_kind == "local",
        "dynamic": spec.import_kind == "dynamic",
        "circular": spec.circular,
        "dependencyTypes": _dep_types(spec),
        "valid": True,
    }


def _render(fixture: _Fixture, *, shuffle_seed: int | None = None) -> dict[str, Any]:
    modules: list[dict[str, Any]] = []
    for path, specs in zip(fixture.local_paths, fixture.deps, strict=True):
        deps = [_render_dep(fixture, s) for s in specs]
        modules.append({"source": f"./{path}", "dependencies": deps, "valid": True})
    if shuffle_seed is not None:
        rng = random.Random(shuffle_seed)  # noqa: S311 - deterministic test shuffling
        rng.shuffle(modules)
        for module in modules:
            rng.shuffle(module["dependencies"])
    return {"modules": modules, "summary": {"violations": [], "totalCruised": len(modules)}}


def _ingest(payload: dict[str, Any], **dump_kwargs: Any) -> StructuralGraphIR:
    return DepcruiseStructuralIngestor().ingest(json.dumps(payload, **dump_kwargs))


def _without_sha(ir: StructuralGraphIR) -> dict[str, Any]:
    dumped = ir.model_dump(mode="json")
    for node in dumped["nodes"].values():
        node["provenance"]["input_sha256"] = "-"
    for edge in dumped["edges"]:
        edge["provenance"]["input_sha256"] = "-"
    return dumped


def _expected_edges(fixture: _Fixture) -> dict[tuple[str, str], tuple[str, bool]]:
    expected: dict[tuple[str, str], tuple[str, bool]] = {}
    for path, specs in zip(fixture.local_paths, fixture.deps, strict=True):
        for spec in specs:
            target = _target_id(fixture, spec)
            if target == path:
                continue
            kind, circular = expected.get((path, target), (spec.import_kind, False))
            if _KIND_RANK[spec.import_kind] < _KIND_RANK[kind]:
                kind = spec.import_kind
            expected[(path, target)] = (kind, circular or spec.circular)
    return expected


@settings(max_examples=60, deadline=None)
@given(_fixtures())
def test_valid_payload_yields_grounded_ir_without_dangling_edges(fixture: _Fixture) -> None:
    ir = _ingest(_render(fixture))
    assert isinstance(DepcruiseStructuralIngestor(), StructuralIngestorPort)
    for path in fixture.local_paths:
        node = ir.nodes[path]
        assert node.kind is NodeKind.MODULE
        assert node.attributes["file_path"] == path
        assert node.provenance.file_path == path
    for node in ir.nodes.values():
        assert node.provenance.grade is ProvenanceGrade.OBSERVED
        assert node.provenance.extractor == "dependency-cruiser-json"
        assert (node.kind is NodeKind.MODULE) == (node.attributes["origin"] == "local")
    edge_ids = {e.edge_id for e in ir.edges}
    assert len(edge_ids) == len(ir.edges)
    for edge in ir.edges:
        assert edge.source in ir.nodes
        assert edge.target in ir.nodes
        assert edge.source != edge.target
        assert edge.relation is EdgeRelation.IMPORTS
        assert edge.provenance.grade is ProvenanceGrade.OBSERVED


@settings(max_examples=60, deadline=None)
@given(_fixtures())
def test_import_kind_and_circular_flags_match_oracle(fixture: _Fixture) -> None:
    ir = _ingest(_render(fixture))
    actual = {
        (e.source, e.target): (e.attributes["import_kind"], e.attributes["circular"] == "true")
        for e in ir.edges
    }
    assert actual == _expected_edges(fixture)


@settings(max_examples=40, deadline=None)
@given(_fixtures(), st.integers(min_value=0, max_value=2**16))
def test_ingest_is_deterministic_and_order_invariant(fixture: _Fixture, seed: int) -> None:
    payload = _render(fixture)
    first = _ingest(payload)
    again = _ingest(payload)
    assert first.model_dump(mode="json") == again.model_dump(mode="json")
    shuffled = _ingest(_render(fixture, shuffle_seed=seed), indent=2)
    assert _without_sha(first) == _without_sha(shuffled)
    # Duplicated module entries are idempotent: re-listing every module adds nothing.
    doubled = dict(payload)
    doubled["modules"] = [*payload["modules"], *payload["modules"]]
    assert _without_sha(_ingest(doubled)) == _without_sha(first)


@settings(max_examples=20, deadline=None)
@given(_fixtures())
def test_path_bytes_and_text_sources_agree(fixture: _Fixture) -> None:
    text = json.dumps(_render(fixture))
    ingestor = DepcruiseStructuralIngestor()
    from_text = ingestor.ingest(text)
    from_bytes = ingestor.ingest(text.encode("utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "deps.json"
        target.write_text(text, encoding="utf-8")
        from_path = ingestor.ingest(target)
        from_path_str = ingestor.ingest(str(target))
    assert from_text == from_bytes == from_path == from_path_str
    assert looks_like_depcruise_payload(json.loads(text))
    assert detect_input_format(text) is InputFormat.DEPCRUISE


_NON_BOOL = st.one_of(st.text(max_size=4), st.integers(), st.none(), st.lists(st.booleans()))
_NON_LIST = st.one_of(st.text(max_size=4), st.integers(), st.none(), st.booleans())


def _corrupt(payload: dict[str, Any], mode: str, junk: Any) -> Any:
    module = payload["modules"][0]
    if mode == "modules_not_list":
        payload["modules"] = junk if not isinstance(junk, list) else {"x": junk}
    elif mode == "module_not_object":
        payload["modules"][0] = [junk]
    elif mode == "blank_source":
        module["source"] = " ./ "
    elif mode == "dependencies_not_list":
        module["dependencies"] = junk if not isinstance(junk, list) else {"x": junk}
    elif mode == "bad_bool":
        module["dependencies"] = [{"module": "./x", "resolved": "src/x.ts", "circular": junk}]
    elif mode == "bad_types":
        module["dependencies"] = [
            {"module": "./x", "resolved": "src/x.ts", "dependencyTypes": junk}
        ]
    elif mode == "blank_dependency":
        module["dependencies"] = [{"module": " ", "resolved": ""}]
    else:
        return [payload]
    return payload


@settings(max_examples=80, deadline=None)
@given(
    _fixtures(),
    st.sampled_from(
        [
            "modules_not_list",
            "module_not_object",
            "blank_source",
            "dependencies_not_list",
            "bad_bool",
            "bad_types",
            "blank_dependency",
            "root_not_object",
        ]
    ),
    st.one_of(_NON_BOOL, _NON_LIST),
)
def test_malformed_payloads_are_rejected_cleanly(fixture: _Fixture, mode: str, junk: Any) -> None:
    assume(not (mode == "bad_bool" and isinstance(junk, bool)))
    assume(not (mode == "bad_types" and junk == []))
    corrupted = _corrupt(_render(fixture), mode, junk)
    with pytest.raises(DepcruiseFormatError):
        DepcruiseStructuralIngestor().ingest(json.dumps(corrupted))


def _exists(text: str) -> bool:
    try:
        return Path(text.strip()).exists()
    except (OSError, ValueError):
        return False


@settings(max_examples=60, deadline=None)
@given(st.text(max_size=40).filter(lambda s: "\n" not in s and not _exists(s)))
def test_non_json_text_is_rejected_cleanly(text: str) -> None:
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("modules"), list):  # pyright: ignore[reportUnknownMemberType]
        return
    with pytest.raises(DepcruiseFormatError):
        DepcruiseStructuralIngestor().ingest(text)
