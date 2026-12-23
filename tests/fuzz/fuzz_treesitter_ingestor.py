"""Hypothesis fuzz suite for multi-language Tree-Sitter AST ingestion and blob-SHA cache."""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from archigram.domain import ProvenanceGrade
from archigram.domain.ir import EdgeRelation, NodeKind, StructuralGraphIR
from archigram.features.ingest_treesitter import (
    TreeSitterBlobCache,
    TreeSitterStructuralIngestor,
    compute_git_blob_sha,
)
from archigram.ports.contracts import StructuralIngestorPort

_LOWER_IDENT = st.from_regex(r"^[a-z][a-z0-9]{2,8}$", fullmatch=True)
_UPPER_IDENT = st.from_regex(r"^[A-Z][a-zA-Z0-9]{2,8}$", fullmatch=True)


def _assert_structural_invariants(ir: StructuralGraphIR) -> None:
    """Assert referential integrity and OBSERVED provenance invariants on StructuralGraphIR."""
    assert ir.metadata.get("extractor") == "treesitter-ast-v1"
    for sym_id, node in ir.nodes.items():
        assert sym_id == node.symbol_id
        if node.parent_id is not None:
            assert node.parent_id in ir.nodes
        assert node.provenance.grade is ProvenanceGrade.OBSERVED
        assert node.provenance.extractor == "treesitter-ast-v1"
        assert node.provenance.input_sha256 is not None
        assert node.provenance.file_path is not None
        assert "\\" not in node.provenance.file_path
        assert node.provenance.line_span is not None
        assert 1 <= node.provenance.line_span[0] <= node.provenance.line_span[1]

    seen_edges: set[str] = set()
    for edge in ir.edges:
        assert edge.edge_id not in seen_edges
        seen_edges.add(edge.edge_id)
        assert edge.source in ir.nodes
        assert edge.target in ir.nodes
        assert edge.source != edge.target
        assert edge.provenance.grade is ProvenanceGrade.OBSERVED
        assert edge.provenance.extractor == "treesitter-ast-v1"
        assert edge.provenance.file_path is not None
        assert edge.provenance.line_span is not None
        assert 1 <= edge.provenance.line_span[0] <= edge.provenance.line_span[1]


def _write_files(root: Path, files: list[tuple[str, str]]) -> None:
    for rel_path, content in files:
        dest = root / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")


def _write_ignored_noise(root: Path) -> None:
    for rel in (
        "node_modules/pkg/index.js",
        ".git/hooks/pre.py",
        ".venv/lib/mod.py",
        "__pycache__/cached.py",
        "dist/bundle.js",
        "build/gen.ts",
        "target/debug/out.rs",
    ):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("function IgnoredNoise() {}\n", encoding="utf-8")


@settings(max_examples=30, deadline=None)
@given(raw_bytes=st.binary(min_size=0, max_size=4096))
def test_fuzz_git_blob_sha_matches_canonical_sha1(raw_bytes: bytes) -> None:
    """Git blob SHA-1 digest matches git hash-object formula and detects single-byte mutations."""
    expected = hashlib.sha1(
        f"blob {len(raw_bytes)}\0".encode("ascii") + raw_bytes,
        usedforsecurity=False,
    ).hexdigest()
    actual = compute_git_blob_sha(raw_bytes)
    assert actual == expected
    assert len(actual) == 40
    mutated = raw_bytes + b"\x00"
    assert compute_git_blob_sha(mutated) != actual


@settings(max_examples=20, deadline=None)
@given(
    pkg_name=_LOWER_IDENT,
    upper_names=st.lists(_UPPER_IDENT, min_size=4, max_size=4, unique=True),
    fn_name=_LOWER_IDENT,
    reverse_write=st.booleans(),
)
def test_fuzz_treesitter_python_extraction_and_ignored_dirs(
    pkg_name: str,
    upper_names: list[str],
    fn_name: str,
    reverse_write: bool,
) -> None:
    """Python extraction captures modules, protocols, enums, inheritance, imports & calls."""
    names = [f"{upper_names[0]}E", f"{upper_names[1]}P", f"{upper_names[2]}B", f"{upper_names[3]}I"]
    models_py = (
        "from enum import Enum\n"
        "from typing import Protocol\n\n"
        f"class {names[0]}(Enum):\n"
        "    A = 1\n\n"
        f"class {names[1]}(Protocol):\n"
        "    def run(self) -> int: ...\n\n"
        f"class {names[2]}:\n"
        "    pass\n\n"
        "def helper() -> int:\n"
        "    return 1\n"
    )
    service_py = (
        f"from .models import {names[1]}, {names[2]}, helper\n\n"
        f"class {names[3]}({names[2]}, {names[1]}):\n"
        "    def run(self) -> int:\n"
        "        return helper()\n\n"
        f"def {fn_name}() -> int:\n"
        f"    svc = {names[3]}()\n"
        "    return svc.run()\n"
    )
    files = [
        (f"{pkg_name}/__init__.py", ""),
        (f"{pkg_name}/models.py", models_py),
        (f"{pkg_name}/service.py", service_py),
    ]
    ingestor = TreeSitterStructuralIngestor()
    assert isinstance(ingestor, StructuralIngestorPort)
    assert ingestor.extractor_name == "treesitter-ast-v1"

    with (
        tempfile.TemporaryDirectory() as tmp_a,
        tempfile.TemporaryDirectory() as tmp_b,
        tempfile.TemporaryDirectory() as outside_dir,
    ):
        root_a = Path(tmp_a)
        root_b = Path(tmp_b)
        _write_files(root_a, list(reversed(files)) if reverse_write else files)
        _write_files(root_b, files)
        _write_ignored_noise(root_a)

        outside_file = Path(outside_dir) / "escape.py"
        outside_file.write_text("class EscapedSymbol:\n    pass\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            os.symlink(outside_file, root_a / "escape_link.py")

        ir_a = ingestor.ingest(root_a)
        ir_b = ingestor.ingest(root_b)

    _assert_structural_invariants(ir_a)
    assert ir_a.nodes == ir_b.nodes
    assert ir_a.edges == ir_b.edges
    assert not any("IgnoredNoise" in k or "EscapedSymbol" in k for k in ir_a.nodes)

    mod_models = f"{pkg_name}/models.py"
    mod_svc = f"{pkg_name}/service.py"
    assert ir_a.nodes[mod_models].kind is NodeKind.MODULE
    assert ir_a.nodes[f"{mod_models}::{names[0]}"].kind is NodeKind.ENUM
    assert ir_a.nodes[f"{mod_models}::{names[1]}"].kind is NodeKind.INTERFACE
    assert ir_a.nodes[f"{mod_models}::{names[2]}"].kind is NodeKind.CLASS
    assert ir_a.nodes[f"{mod_svc}::{fn_name}"].kind is NodeKind.FUNCTION

    triples = {(e.source, e.target, e.relation) for e in ir_a.edges}
    assert (mod_svc, mod_models, EdgeRelation.IMPORTS) in triples
    assert (f"{mod_svc}::{names[3]}", f"{mod_models}::{names[2]}", EdgeRelation.INHERITS) in triples
    assert (
        f"{mod_svc}::{names[3]}",
        f"{mod_models}::{names[1]}",
        EdgeRelation.IMPLEMENTS,
    ) in triples
    assert (f"{mod_svc}::{names[3]}.run", f"{mod_models}::helper", EdgeRelation.CALLS) in triples
    assert (f"{mod_svc}::{fn_name}", f"{mod_svc}::{names[3]}.run", EdgeRelation.CALLS) in triples


@settings(max_examples=20, deadline=None)
@given(
    iface_name=_UPPER_IDENT,
    enum_name=_UPPER_IDENT,
    base_name=_UPPER_IDENT,
    impl_name=_UPPER_IDENT,
    fn_name=_LOWER_IDENT,
    use_tsx=st.booleans(),
)
def test_fuzz_treesitter_typescript_and_tsx_extraction(
    iface_name: str,
    enum_name: str,
    base_name: str,
    impl_name: str,
    fn_name: str,
    use_tsx: bool,
) -> None:
    """TypeScript/TSX extraction captures interfaces, enums, extends, implements & calls."""
    iface = f"I{iface_name}"
    enm = f"{enum_name}Kind"
    base = f"{base_name}Base"
    impl = f"{impl_name}Impl"
    ext = ".tsx" if use_tsx else ".ts"

    types_ts = (
        f"export interface {iface} {{ run(x: number): number; }}\n"
        f"export enum {enm} {{ Fast, Safe }}\n"
        f"export class {base} {{}}\n"
    )
    impl_ts = (
        f"import {{ {iface}, {base} }} from './types';\n"
        "export function helper(n: number): number { return n + 1; }\n"
        f"export class {impl} extends {base} implements {iface} {{\n"
        "  run(x: number): number { return helper(x); }\n"
        "}\n"
    )
    app_src = (
        f"import {{ {impl} }} from './impl';\n"
        f"export function {fn_name}() {{\n"
        f"  const svc = new {impl}();\n"
        "  return svc.run(1);\n"
        "}\n"
    )
    if use_tsx:
        app_src += "export const View = () => <main><span>ok</span></main>;\n"

    files = [
        ("src/types.ts", types_ts),
        ("src/impl.ts", impl_ts),
        (f"src/app{ext}", app_src),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        _write_files(Path(tmp), files)
        ir = TreeSitterStructuralIngestor().ingest(Path(tmp))

    _assert_structural_invariants(ir)
    assert ir.nodes[f"src/types.ts::{iface}"].kind is NodeKind.INTERFACE
    assert ir.nodes[f"src/types.ts::{enm}"].kind is NodeKind.ENUM
    assert ir.nodes[f"src/types.ts::{base}"].kind is NodeKind.CLASS
    assert ir.nodes[f"src/impl.ts::{impl}"].kind is NodeKind.CLASS
    assert ir.nodes[f"src/app{ext}::{fn_name}"].kind is NodeKind.FUNCTION

    triples = {(e.source, e.target, e.relation) for e in ir.edges}
    assert ("src/impl.ts", "src/types.ts", EdgeRelation.IMPORTS) in triples
    assert (f"src/app{ext}", "src/impl.ts", EdgeRelation.IMPORTS) in triples
    assert (f"src/impl.ts::{impl}", f"src/types.ts::{base}", EdgeRelation.INHERITS) in triples
    assert (f"src/impl.ts::{impl}", f"src/types.ts::{iface}", EdgeRelation.IMPLEMENTS) in triples
    assert (f"src/impl.ts::{impl}.run", "src/impl.ts::helper", EdgeRelation.CALLS) in triples
    assert (f"src/app{ext}::{fn_name}", f"src/impl.ts::{impl}.run", EdgeRelation.CALLS) in triples


@settings(max_examples=20, deadline=None)
@given(
    base_name=_UPPER_IDENT,
    child_name=_UPPER_IDENT,
    fn_name=_LOWER_IDENT,
    use_jsx=st.booleans(),
)
def test_fuzz_treesitter_javascript_and_jsx_extraction(
    base_name: str,
    child_name: str,
    fn_name: str,
    use_jsx: bool,
) -> None:
    """JavaScript/JSX extraction handles ES imports, require(), extends, arrow functions & calls."""
    base = f"{base_name}Base"
    child = f"{child_name}Child"
    ext = ".jsx" if use_jsx else ".js"
    lib_js = f"export class {base} {{}}\nexport function utilFn(x) {{ return x; }}\n"
    cjs_js = "const lib = require('./lib');\nmodule.exports = { lib };\n"
    app_js = (
        f"import {{ {base}, utilFn }} from './lib';\n"
        f"export class {child} extends {base} {{\n"
        "  exec(v) { return utilFn(v); }\n"
        "}\n"
        f"export const {fn_name} = (v) => utilFn(v);\n"
    )
    if use_jsx:
        app_js += "export function Card() { return <section><span /></section>; }\n"

    with tempfile.TemporaryDirectory() as tmp:
        _write_files(Path(tmp), [("lib.js", lib_js), ("cjs.js", cjs_js), (f"app{ext}", app_js)])
        ir = TreeSitterStructuralIngestor().ingest(Path(tmp))

    _assert_structural_invariants(ir)
    triples = {(e.source, e.target, e.relation) for e in ir.edges}
    assert ("cjs.js", "lib.js", EdgeRelation.IMPORTS) in triples
    assert (f"app{ext}", "lib.js", EdgeRelation.IMPORTS) in triples
    assert (f"app{ext}::{child}", f"lib.js::{base}", EdgeRelation.INHERITS) in triples
    assert (f"app{ext}::{fn_name}", "lib.js::utilFn", EdgeRelation.CALLS) in triples


@settings(max_examples=20, deadline=None)
@given(
    go_iface=_UPPER_IDENT,
    go_struct=_UPPER_IDENT,
    rs_trait=_UPPER_IDENT,
    rs_struct=_UPPER_IDENT,
    fn_name=_LOWER_IDENT,
)
def test_fuzz_treesitter_go_and_rust_extraction(
    go_iface: str,
    go_struct: str,
    rs_trait: str,
    rs_struct: str,
    fn_name: str,
) -> None:
    """Go and Rust AST extraction captures packages, traits, structs, enums, impl & calls."""
    go_iface_name = f"I{go_iface}"
    go_struct_name = f"{go_struct}Struct"
    rs_trait_name = f"T{rs_trait}"
    rs_struct_name = f"{rs_struct}Struct"
    go_sub = (
        "package sub\n"
        f"type {go_iface_name} interface {{ Work() int }}\n"
        f"type {go_struct_name} struct {{ id int }}\n"
        f"func (s *{go_struct_name}) Work() int {{ return helper() }}\n"
        "func helper() int { return 1 }\n"
    )
    go_main = (
        'package main\nimport s "example.com/app/internal/sub"\n'
        f"func {fn_name}() int {{ return s.helper() }}\n"
    )
    rs_mod = (
        f"pub trait {rs_trait_name} {{ fn run(&self) -> i32; }}\n"
        f"pub struct {rs_struct_name} {{ pub id: i32 }}\n"
        "pub enum Mode { Fast, Safe }\n"
        f"impl {rs_trait_name} for {rs_struct_name} {{\n"
        "    fn run(&self) -> i32 { leaf() }\n"
        "}\n"
        "pub fn leaf() -> i32 { 42 }\n"
    )
    rs_main = (
        f"use crate::worker::{{{rs_trait_name}, {rs_struct_name}, leaf}};\n"
        f"fn {fn_name}() -> i32 {{ leaf() }}\n"
    )
    files = [
        ("internal/sub/worker.go", go_sub),
        ("cmd/main.go", go_main),
        ("src/worker.rs", rs_mod),
        ("src/main.rs", rs_main),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        _write_files(Path(tmp), files)
        ir = TreeSitterStructuralIngestor().ingest(Path(tmp))

    _assert_structural_invariants(ir)
    assert ir.nodes[f"internal/sub/worker.go::{go_iface_name}"].kind is NodeKind.INTERFACE
    assert ir.nodes[f"internal/sub/worker.go::{go_struct_name}"].kind is NodeKind.CLASS
    assert ir.nodes[f"src/worker.rs::{rs_trait_name}"].kind is NodeKind.INTERFACE
    assert ir.nodes[f"src/worker.rs::{rs_struct_name}"].kind is NodeKind.CLASS
    assert ir.nodes["src/worker.rs::Mode"].kind is NodeKind.ENUM

    triples = {(e.source, e.target, e.relation) for e in ir.edges}
    assert ("cmd/main.go", "internal/sub/worker.go", EdgeRelation.IMPORTS) in triples
    assert (
        "cmd/main.go::" + fn_name,
        "internal/sub/worker.go::helper",
        EdgeRelation.CALLS,
    ) in triples
    assert ("src/main.rs", "src/worker.rs", EdgeRelation.IMPORTS) in triples
    assert ("src/main.rs::" + fn_name, "src/worker.rs::leaf", EdgeRelation.CALLS) in triples
    assert (
        f"src/worker.rs::{rs_struct_name}",
        f"src/worker.rs::{rs_trait_name}",
        EdgeRelation.IMPLEMENTS,
    ) in triples


@settings(max_examples=35, deadline=None)
@given(
    language=st.sampled_from(["python", "javascript", "typescript", "tsx", "vue", "go", "rust"]),
    garbage=st.text(min_size=0, max_size=300),
)
def test_fuzz_treesitter_malformed_syntax_never_crashes(
    language: str,
    garbage: str,
) -> None:
    """Arbitrary malformed/truncated text never crashes TreeSitterStructuralIngestor."""
    ingestor = TreeSitterStructuralIngestor()
    ir = ingestor.ingest_text(garbage, language=language)
    _assert_structural_invariants(ir)


def _apply_cache_mutation(
    root: Path,
    fn_b: str,
    new_fn: str,
    mutation_mode: str,
) -> list[Path]:
    target_b = root / "b.ts"
    if mutation_mode == "touch_same":
        os.utime(target_b, None)
        target_b.write_text(f"export function {fn_b}() {{ return 1; }}\n", encoding="utf-8")
        return [target_b]
    if mutation_mode == "modify_body":
        target_b.write_text(
            f"export function {fn_b}() {{ return {new_fn}(); }}\n"
            f"export function {new_fn}() {{ return 9; }}\n",
            encoding="utf-8",
        )
        return [target_b]
    if mutation_mode == "add_file":
        added = root / "d.rs"
        added.write_text(f"pub fn {new_fn}() -> i32 {{ 7 }}\n", encoding="utf-8")
        return [added]
    (root / "c.py").unlink()
    return [root / "c.py"]


@settings(max_examples=20, deadline=None)
@given(
    fn_a=_LOWER_IDENT,
    fn_b=_LOWER_IDENT,
    new_fn=_LOWER_IDENT,
    mutation_mode=st.sampled_from(["touch_same", "modify_body", "add_file", "delete_file"]),
)
def test_fuzz_treesitter_blob_cache_and_incremental_equivalence(
    fn_a: str,
    fn_b: str,
    new_fn: str,
    mutation_mode: str,
) -> None:
    """Incremental re-indexing and JSON-reloaded caches match cold parse byte-for-byte."""
    if fn_b == fn_a:
        fn_b = f"{fn_b}b"
    if new_fn in {fn_a, fn_b}:
        new_fn = f"{new_fn}c"

    initial_files = [
        (
            "a.ts",
            f"import {{ {fn_b} }} from './b';\nexport function {fn_a}() {{ return {fn_b}(); }}\n",
        ),
        ("b.ts", f"export function {fn_b}() {{ return 1; }}\n"),
        ("c.py", "def py_fn():\n    return 2\n"),
    ]
    with tempfile.TemporaryDirectory() as tmp_src, tempfile.TemporaryDirectory() as tmp_cache:
        root = Path(tmp_src)
        cache_file = Path(tmp_cache) / "ts_cache.json"
        _write_files(root, initial_files)

        cache = TreeSitterBlobCache(cache_file)
        ingestor = TreeSitterStructuralIngestor(cache=cache)
        cold_initial = TreeSitterStructuralIngestor().ingest(root)
        warm_initial = ingestor.ingest_incremental(root)
        assert cache.cache_misses == 3
        assert warm_initial.model_dump_json() == cold_initial.model_dump_json()

        warm_repeat = ingestor.ingest_incremental(root)
        assert cache.cache_hits == 3
        assert cache.cache_misses == 0
        assert warm_repeat.model_dump_json() == cold_initial.model_dump_json()

        cache.save()
        reloaded_cache = TreeSitterBlobCache(cache_file)
        assert len(reloaded_cache) == 3

        changed = _apply_cache_mutation(root, fn_b, new_fn, mutation_mode)
        inc_full = TreeSitterStructuralIngestor().ingest_incremental(root, cache=reloaded_cache)
        cold_after = TreeSitterStructuralIngestor().ingest(root)
        assert inc_full.model_dump_json() == cold_after.model_dump_json()

        if mutation_mode == "touch_same":
            assert reloaded_cache.cache_hits == 3
            assert reloaded_cache.cache_misses == 0
            assert reloaded_cache.last_stats.reused_by_blob_sha >= 1

        inc_fast = ingestor.ingest_incremental(root, changed_paths=changed)
        assert inc_fast.model_dump_json() == cold_after.model_dump_json()


@settings(max_examples=15, deadline=None)
@given(seed_bytes=st.binary(min_size=1, max_size=64))
def test_fuzz_treesitter_corrupt_json_cache_fails_safe(seed_bytes: bytes) -> None:
    """Corrupt or incompatible JSON cache files are ignored safely without crashing."""
    with tempfile.TemporaryDirectory() as tmp:
        cache_file = Path(tmp) / "bad_cache.json"
        cache_file.write_bytes(seed_bytes)
        cache = TreeSitterBlobCache(cache_file)
        assert len(cache) == 0
        src = Path(tmp) / "ok.py"
        src.write_text("def ok():\n    return 1\n", encoding="utf-8")
        ir = TreeSitterStructuralIngestor(cache=cache).ingest(src)
        _assert_structural_invariants(ir)
        assert len(cache) == 1


@settings(max_examples=20, deadline=None)
@given(
    comp_name=_UPPER_IDENT,
    child_name=_UPPER_IDENT,
    fn_name=_LOWER_IDENT,
    api_fn=_LOWER_IDENT,
    pad_lines=st.integers(min_value=1, max_value=12),
    reverse_write=st.booleans(),
)
def test_fuzz_treesitter_vue_sfc_extraction_and_line_spans(
    comp_name: str,
    child_name: str,
    fn_name: str,
    api_fn: str,
    pad_lines: int,
    reverse_write: bool,
) -> None:
    """Vue SFCs extract dual script blocks, resolve .vue/.ts edges, and keep exact line spans."""
    if child_name == comp_name:
        child_name = f"{child_name}Child"
    if api_fn == fn_name:
        api_fn = f"{api_fn}Api"
    template_pad = "\n".join(f"    <span>line {i}</span>" for i in range(pad_lines))
    # template + pad + comment + <script> block + <script setup>
    expected_import_line = 8 + pad_lines

    api_ts = f"export function {api_fn}(): string {{ return 'ok'; }}\n"
    index_ts = f"export {{ default as {comp_name} }} from './{comp_name}.vue';\n"
    child_vue = "<template>\n  <svg></svg>\n</template>\n"
    comp_vue = (
        "<template>\n"
        f"{template_pad}\n"
        "</template>\n"
        "<!-- <script setup lang=\"ts\">import Fake from './missing.ts'</script> -->\n"
        '<script lang="ts">\n'
        f"export interface {comp_name}Props {{ id: string; }}\n"
        "</script>\n"
        '<script setup lang="ts">\n'
        f"import {{ {api_fn} }} from './api';\n"
        f"import {child_name} from './{child_name}.vue';\n"
        f"function {fn_name}() {{ return {api_fn}(); }}\n"
        "</script>\n"
    )
    files = [
        ("src/api.ts", api_ts),
        ("src/index.ts", index_ts),
        (f"src/{child_name}.vue", child_vue),
        (f"src/{comp_name}.vue", comp_vue),
    ]
    if reverse_write:
        files = list(reversed(files))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write_files(root, files)
        ir = TreeSitterStructuralIngestor().ingest(root)

    _assert_structural_invariants(ir)
    comp_id = f"src/{comp_name}.vue"
    child_id = f"src/{child_name}.vue"
    assert ir.nodes[comp_id].kind is NodeKind.MODULE
    assert ir.nodes[comp_id].attributes["language"] == "vue"
    assert ir.nodes[child_id].kind is NodeKind.MODULE
    assert f"{comp_id}::{comp_name}Props" in ir.nodes
    assert ir.nodes[f"{comp_id}::{comp_name}Props"].kind is NodeKind.INTERFACE
    assert f"{comp_id}::{fn_name}" in ir.nodes
    assert f"{comp_id}::Fake" not in ir.nodes

    triples = {(e.source, e.target, e.relation) for e in ir.edges}
    assert ("src/index.ts", comp_id, EdgeRelation.IMPORTS) in triples
    assert (comp_id, "src/api.ts", EdgeRelation.IMPORTS) in triples
    assert (comp_id, child_id, EdgeRelation.IMPORTS) in triples
    assert (f"{comp_id}::{fn_name}", f"src/api.ts::{api_fn}", EdgeRelation.CALLS) in triples

    api_imp_edge = next(
        e
        for e in ir.edges
        if e.source == comp_id and e.target == "src/api.ts" and e.relation is EdgeRelation.IMPORTS
    )
    assert api_imp_edge.provenance.line_span == (expected_import_line, expected_import_line)


@settings(max_examples=15, deadline=None)
@given(
    helper_fn=_LOWER_IDENT,
    src_mode=st.sampled_from(["src_attr", "plain_js", "unknown_lang"]),
)
def test_fuzz_treesitter_vue_script_variants(helper_fn: str, src_mode: str) -> None:
    """Vue script src attributes, plain JS scripts, and unknown langs behave deterministically."""
    if src_mode == "src_attr":
        vue_code = "<template><div /></template>\n<script src='./helper.js'></script>\n"
    elif src_mode == "plain_js":
        vue_code = (
            "<template><div /></template>\n"
            "<script>\n"
            f"import {{ {helper_fn} }} from './helper';\n"
            f"export function run() {{ return {helper_fn}(); }}\n"
            "</script>\n"
        )
    else:
        vue_code = "<template><div /></template>\n<script lang='coffee'>\nfoo = -> 42\n</script>\n"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write_files(
            root,
            [
                ("helper.js", f"export function {helper_fn}() {{ return 1; }}\n"),
                ("Comp.vue", vue_code),
            ],
        )
        ir = TreeSitterStructuralIngestor().ingest(root)

    _assert_structural_invariants(ir)
    triples = {(e.source, e.target, e.relation) for e in ir.edges}
    if src_mode in {"src_attr", "plain_js"}:
        assert ("Comp.vue", "helper.js", EdgeRelation.IMPORTS) in triples
    else:
        assert ("Comp.vue", "helper.js", EdgeRelation.IMPORTS) not in triples
    if src_mode == "plain_js":
        assert ("Comp.vue::run", f"helper.js::{helper_fn}", EdgeRelation.CALLS) in triples
