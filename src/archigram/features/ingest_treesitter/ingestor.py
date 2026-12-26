"""Multi-language local Tree-Sitter static AST structural ingestor."""

from __future__ import annotations

import os
import posixpath
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING

import tree_sitter_go
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_rust
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.corpus_scope import matches_corpus_path, normalize_corpus_excludes
from archigram.domain.ir import (
    EdgeRelation,
    IREdge,
    IRNode,
    NodeKind,
    StructuralGraphIR,
    SyncKind,
)
from archigram.ports.contracts import StructuralIngestorPort

from .cache import (
    CachedCallRecord,
    CachedHeritageRecord,
    CachedImportRecord,
    CachedSymbolRecord,
    CacheStats,
    ParsedFileSummary,
    TreeSitterBlobCache,
    compute_content_sha256,
    compute_corpus_sha256_presorted,
    compute_git_blob_sha,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

_EXTRACTOR_NAME = "treesitter-ast-v1"
_SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        ".venv",
        "__pycache__",
        "dist",
        "build",
        "target",
    }
)
_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".vue": "vue",
    ".go": "go",
    ".rs": "rust",
}
_VUE_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_VUE_SCRIPT_RE = re.compile(
    r"<script\b([^>]*)>(.*?)(?:</script\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_VUE_LANG_ATTR_RE = re.compile(
    r"""\blang\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_VUE_SRC_ATTR_RE = re.compile(
    r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_VUE_SCRIPT_LANGS: dict[str, str] = {
    "ts": "typescript",
    "typescript": "typescript",
    "tsx": "tsx",
    "js": "javascript",
    "javascript": "javascript",
    "jsx": "javascript",
}
_JS_TS_RESOLVE_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_JS_EXT_TO_TS = {
    ".js": (".ts", ".tsx", ".js"),
    ".jsx": (".tsx", ".jsx"),
    ".mjs": (".mts", ".mjs"),
    ".cjs": (".cts", ".cjs"),
}
_PY_ENUM_BASES = frozenset({"Enum", "StrEnum", "IntEnum", "Flag", "IntFlag"})
_PY_INTERFACE_BASES = frozenset({"Protocol", "ABC"})
_CALL_TARGET_KINDS = frozenset(
    {NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM}
)
_CLASS_TARGET_KINDS = frozenset({NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM})

_PARSER_TLS = threading.local()
_LANGUAGE_FACTORIES: dict[str, Callable[[], object]] = {
    "python": tree_sitter_python.language,
    "javascript": tree_sitter_javascript.language,
    "typescript": tree_sitter_typescript.language_typescript,
    "tsx": tree_sitter_typescript.language_tsx,
    "go": tree_sitter_go.language,
    "rust": tree_sitter_rust.language,
}
_MEMBER_FIELD_PAIRS: dict[str, tuple[str, str]] = {
    "attribute": ("object", "attribute"),
    "member_expression": ("object", "property"),
    "selector_expression": ("operand", "field"),
    "field_expression": ("value", "field"),
}


def _get_language_capsule(language: str) -> object:
    """Return the native Tree-Sitter C-ABI language capsule for a supported language."""
    factory = _LANGUAGE_FACTORIES.get(language)
    if factory is None:
        msg = f"Unsupported Tree-Sitter language: {language}"
        raise ValueError(msg)
    return factory()


def _get_parser(language: str) -> Parser:
    """Return a thread-local cached Tree-Sitter Parser configured for language."""
    cache: dict[str, Parser] | None = getattr(_PARSER_TLS, "parsers", None)
    if cache is None:
        cache = {}
        _PARSER_TLS.parsers = cache
    parser = cache.get(language)
    if parser is None:
        lang = Language(_get_language_capsule(language))
        parser = Parser(lang)
        cache[language] = parser
    return parser


def _node_text(node: Node | None) -> str:
    """Safely decode UTF-8 text from a Tree-Sitter node."""
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace").strip()


def _line_span(node: Node) -> tuple[int, int]:
    """Convert 0-based Tree-Sitter points into a valid 1-based inclusive line span."""
    start_line = max(1, node.start_point.row + 1)
    end_line = max(start_line, node.end_point.row + 1)
    return (start_line, end_line)


def _strip_quotes(raw: str) -> str:
    """Strip surrounding JS/TS/Go string literal quotes or backticks."""
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"', "`"}:
        return raw[1:-1]
    return raw


def _unwrap_type_name(node: Node | None) -> str:
    """Extract the base type identifier from pointer, generic, or scoped type AST nodes."""
    cur = node
    while cur is not None:
        if cur.type in {"type_identifier", "identifier"}:
            return _node_text(cur)
        if cur.type == "pointer_type":
            named = [c for c in cur.named_children if c.type != "comment"]
            cur = named[0] if named else None
            continue
        if cur.type == "generic_type":
            cur = cur.child_by_field_name("type") or (
                cur.named_children[0] if cur.named_children else None
            )
            continue
        if cur.type in {"scoped_type_identifier", "nested_type_identifier", "qualified_type"}:
            name_child = cur.child_by_field_name("name")
            return _node_text(name_child) if name_child is not None else _node_text(cur)
        if cur.type in {"member_expression", "attribute"}:
            return _node_text(cur)
        return _node_text(cur)
    return ""


@dataclass(slots=True)
class _ExtractionContext:
    """Per-file AST extraction accumulator guaranteeing unique symbol IDs."""

    rel_path: str
    language: str
    package_name: str | None = None
    symbols: list[CachedSymbolRecord] = field(default_factory=list)
    seen_ids: set[str] = field(default_factory=set)
    imports: list[CachedImportRecord] = field(default_factory=list)
    calls: list[CachedCallRecord] = field(default_factory=list)
    heritage: list[CachedHeritageRecord] = field(default_factory=list)
    local_var_types: dict[str, str] = field(default_factory=dict)

    def add_module(self, line_count: int) -> None:
        if not self.rel_path.strip() or self.rel_path in self.seen_ids:
            return
        self.seen_ids.add(self.rel_path)
        self.symbols.append(
            CachedSymbolRecord(
                symbol_id=self.rel_path,
                label=self.rel_path,
                kind=NodeKind.MODULE,
                parent_id=None,
                line_span=(1, max(1, line_count)),
                language=self.language,
                construct="module",
                local_name=posixpath.splitext(posixpath.basename(self.rel_path))[0],
            )
        )

    def add_symbol(
        self,
        local_name: str,
        *,
        kind: NodeKind,
        line_span: tuple[int, int],
        construct: str,
        parent_id: str | None = None,
    ) -> str | None:
        cleaned = local_name.strip()
        if not cleaned:
            return None
        symbol_id = f"{self.rel_path}::{cleaned}"
        if symbol_id in self.seen_ids:
            return None
        target_parent = parent_id if parent_id is not None else self.rel_path
        resolved_parent = target_parent if target_parent in self.seen_ids else self.rel_path
        self.seen_ids.add(symbol_id)
        self.symbols.append(
            CachedSymbolRecord(
                symbol_id=symbol_id,
                label=cleaned,
                kind=kind,
                parent_id=resolved_parent,
                line_span=line_span,
                language=self.language,
                construct=construct,
                local_name=cleaned,
            )
        )
        return symbol_id


def _split_call_target(callee_node: Node | None) -> tuple[str, str | None, str] | None:
    """Extract (full_expr, receiver_or_none, leaf_name) from a call target AST node."""
    if callee_node is None:
        return None
    ntype = callee_node.type
    if ntype in {"identifier", "type_identifier", "field_identifier"}:
        name = _node_text(callee_node)
        return (name, None, name) if name else None
    if ntype in _MEMBER_FIELD_PAIRS:
        obj_field, prop_field = _MEMBER_FIELD_PAIRS[ntype]
        obj = _node_text(callee_node.child_by_field_name(obj_field))
        prop = _node_text(callee_node.child_by_field_name(prop_field))
        return (f"{obj}.{prop}", obj, prop) if obj and prop else None
    if ntype == "scoped_identifier":
        path_txt = _node_text(callee_node.child_by_field_name("path"))
        name_txt = _node_text(callee_node.child_by_field_name("name"))
        if path_txt and name_txt:
            return (f"{path_txt}::{name_txt}", path_txt, name_txt)
    return None


def _record_call_node(
    node: Node,
    owner_id: str,
    ctx: _ExtractionContext,
) -> None:
    """Record a call_expression, call, or new_expression AST node if resolvable."""
    target_node = (
        node.child_by_field_name("constructor")
        if node.type == "new_expression"
        else node.child_by_field_name("function")
    )
    parsed = _split_call_target(target_node)
    if parsed is None:
        return
    callee_expr, receiver, callee_name = parsed
    ctx.calls.append(
        CachedCallRecord(
            source_symbol_id=owner_id,
            callee_expr=callee_expr,
            receiver_name=receiver,
            callee_name=callee_name,
            line_span=_line_span(node),
        )
    )


def _record_local_binding(node: Node, ctx: _ExtractionContext) -> None:
    """Capture simple `x = Foo(...)` / `const x = new Foo()` / `x := Foo{}` bindings."""
    if node.type == "assignment":
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if (
            left is not None
            and left.type == "identifier"
            and right is not None
            and right.type == "call"
        ):
            var_name = _node_text(left)
            fn_name = _node_text(right.child_by_field_name("function"))
            if var_name and fn_name:
                ctx.local_var_types.setdefault(var_name, fn_name)
    elif node.type == "variable_declarator":
        name_node = node.child_by_field_name("name")
        val_node = node.child_by_field_name("value")
        if name_node is not None and name_node.type == "identifier" and val_node is not None:
            var_name = _node_text(name_node)
            if val_node.type in {"new_expression", "call_expression"}:
                ctor = val_node.child_by_field_name("constructor") or val_node.child_by_field_name(
                    "function"
                )
                ctor_name = _node_text(ctor)
                if var_name and ctor_name:
                    ctx.local_var_types.setdefault(var_name, ctor_name)


def _walk_calls_iterative(
    root: Node,
    owner_id: str,
    ctx: _ExtractionContext,
    *,
    skip_types: frozenset[str],
) -> None:
    """Iteratively extract calls inside a scope without descending into nested definitions."""
    stack: list[Node] = [root]
    while stack:
        cur = stack.pop()
        if cur.type in skip_types or cur.is_error:
            continue
        if cur.type in {"call", "call_expression", "new_expression"}:
            _record_call_node(cur, owner_id, ctx)
        elif cur.type in {"assignment", "variable_declarator"}:
            _record_local_binding(cur, ctx)
        stack.extend(reversed(cur.named_children))


# ---------------------------------------------------------------------------
# Python extraction
# ---------------------------------------------------------------------------


def _py_dotted_module_name(rel_posix_path: str) -> str:
    parts = list(Path(rel_posix_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(p for p in parts if p)


def _extract_py_import_stmt(node: Node, span: tuple[int, int], ctx: _ExtractionContext) -> None:
    for child in node.children_by_field_name("name"):
        if child.type == "aliased_import":
            mod_name = _node_text(child.child_by_field_name("name"))
            alias = _node_text(child.child_by_field_name("alias"))
            if mod_name:
                aliases = ((alias, mod_name),) if alias else ()
                ctx.imports.append(CachedImportRecord(mod_name, (), aliases, span, False))
        else:
            mod_name = _node_text(child)
            if mod_name:
                ctx.imports.append(CachedImportRecord(mod_name, (), (), span, False))


def _extract_py_import(node: Node, ctx: _ExtractionContext) -> None:
    span = _line_span(node)
    if node.type == "import_statement":
        _extract_py_import_stmt(node, span, ctx)
        return
    raw_spec = _node_text(node.child_by_field_name("module_name"))
    if not raw_spec:
        return
    names: list[str] = []
    aliases_list: list[tuple[str, str]] = []
    for child in node.children_by_field_name("name"):
        if child.type == "aliased_import":
            orig = _node_text(child.child_by_field_name("name"))
            alias = _node_text(child.child_by_field_name("alias"))
            if orig:
                names.append(orig)
                if alias:
                    aliases_list.append((alias, orig))
        else:
            orig = _node_text(child)
            if orig:
                names.append(orig)
    ctx.imports.append(
        CachedImportRecord(
            raw_spec, tuple(names), tuple(aliases_list), span, raw_spec.startswith(".")
        )
    )


def _py_base_names(cls_node: Node) -> list[str]:
    supers = cls_node.child_by_field_name("superclasses")
    if supers is None:
        return []
    bases: list[str] = []
    for child in supers.named_children:
        if child.type == "keyword_argument":
            continue
        target = child.child_by_field_name("value") if child.type == "subscript" else child
        txt = _node_text(target)
        if txt:
            bases.append(txt)
    return bases


def _extract_py_class(cls_node: Node, ctx: _ExtractionContext) -> None:
    name = _node_text(cls_node.child_by_field_name("name"))
    if not name:
        return
    bases = _py_base_names(cls_node)
    short_bases = {b.rsplit(".", 1)[-1] for b in bases}
    if short_bases & _PY_ENUM_BASES:
        kind, construct = NodeKind.ENUM, "enum"
    elif short_bases & _PY_INTERFACE_BASES:
        kind, construct = NodeKind.INTERFACE, "protocol"
    else:
        kind, construct = NodeKind.CLASS, "class"

    cls_id = ctx.add_symbol(
        name,
        kind=kind,
        line_span=_line_span(cls_node),
        construct=construct,
    )
    if cls_id is None:
        return
    for base in bases:
        rel = (
            EdgeRelation.IMPLEMENTS
            if base.rsplit(".", 1)[-1] in _PY_INTERFACE_BASES
            else EdgeRelation.INHERITS
        )
        ctx.heritage.append(CachedHeritageRecord(cls_id, base, rel, _line_span(cls_node)))

    body = cls_node.child_by_field_name("body")
    if body is None:
        return
    for stmt in body.named_children:
        fn_node = _unwrap_py_decorated(stmt)
        if fn_node is not None and fn_node.type == "function_definition":
            _extract_py_function(fn_node, ctx, owner_id=cls_id, owner_name=name)


def _unwrap_py_decorated(node: Node) -> Node | None:
    if node.type == "decorated_definition":
        return node.child_by_field_name("definition")
    return node


def _extract_py_function(
    fn_node: Node,
    ctx: _ExtractionContext,
    *,
    owner_id: str | None = None,
    owner_name: str | None = None,
) -> None:
    fn_name = _node_text(fn_node.child_by_field_name("name"))
    if not fn_name:
        return
    if owner_id is not None and owner_name is not None:
        parent_id = owner_id
        local_name = f"{owner_name}.{fn_name}"
    else:
        parent_id = ctx.rel_path
        local_name = fn_name

    created = ctx.add_symbol(
        local_name,
        kind=NodeKind.FUNCTION,
        line_span=_line_span(fn_node),
        construct="method" if owner_id is not None else "function",
        parent_id=parent_id,
    )
    body = fn_node.child_by_field_name("body")
    if created is not None and body is not None:
        _walk_calls_iterative(
            body,
            created,
            ctx,
            skip_types=frozenset({"class_definition", "function_definition"}),
        )


def _extract_python_file(root: Node, ctx: _ExtractionContext) -> None:
    ctx.package_name = _py_dotted_module_name(ctx.rel_path)
    skip = frozenset({"class_definition", "function_definition", "decorated_definition"})
    for stmt in root.named_children:
        inner = _unwrap_py_decorated(stmt)
        if inner is None or inner.is_error:
            continue
        if inner.type in {"import_statement", "import_from_statement"}:
            _extract_py_import(inner, ctx)
        elif inner.type == "class_definition":
            _extract_py_class(inner, ctx)
        elif inner.type == "function_definition":
            _extract_py_function(inner, ctx)
        else:
            _walk_calls_iterative(inner, ctx.rel_path, ctx, skip_types=skip)


# ---------------------------------------------------------------------------
# JavaScript / TypeScript / TSX extraction
# ---------------------------------------------------------------------------


def _collect_jsts_named_imports(
    named_node: Node,
    names: list[str],
    aliases: list[tuple[str, str]],
) -> None:
    for spec in named_node.named_children:
        if spec.type != "import_specifier":
            continue
        orig = _node_text(spec.child_by_field_name("name"))
        alias = _node_text(spec.child_by_field_name("alias"))
        if orig:
            names.append(orig)
            if alias:
                aliases.append((alias, orig))


def _collect_jsts_import_clause(clause: Node | None) -> tuple[list[str], list[tuple[str, str]]]:
    if clause is None:
        return [], []
    names: list[str] = []
    aliases: list[tuple[str, str]] = []
    for child in clause.named_children:
        if child.type == "identifier":
            ident = _node_text(child)
            if ident:
                names.append(ident)
                aliases.append((ident, "default"))
        elif child.type == "namespace_import":
            ns = child.named_children[0] if child.named_children else None
            ident = _node_text(ns)
            if ident:
                aliases.append((ident, "*"))
        elif child.type == "named_imports":
            _collect_jsts_named_imports(child, names, aliases)
    return names, aliases


def _extract_jsts_import(stmt: Node, ctx: _ExtractionContext) -> None:
    src_node = stmt.child_by_field_name("source")
    raw_spec = _strip_quotes(_node_text(src_node))
    if not raw_spec:
        return
    clause = next((c for c in stmt.named_children if c.type == "import_clause"), None)
    names, aliases = _collect_jsts_import_clause(clause)
    is_rel = raw_spec.startswith(".")
    ctx.imports.append(
        CachedImportRecord(raw_spec, tuple(names), tuple(aliases), _line_span(stmt), is_rel)
    )


def _extract_jsts_require_from_decl(decl: Node, ctx: _ExtractionContext) -> None:
    for child in decl.named_children:
        if child.type != "variable_declarator":
            continue
        val = child.child_by_field_name("value")
        if val is None or val.type != "call_expression":
            continue
        if _node_text(val.child_by_field_name("function")) != "require":
            continue
        args = val.child_by_field_name("arguments")
        if args is None or not args.named_children:
            continue
        spec = _strip_quotes(_node_text(args.named_children[0]))
        if not spec:
            continue
        local_name = _node_text(child.child_by_field_name("name"))
        aliases = ((local_name, "*"),) if local_name else ()
        ctx.imports.append(
            CachedImportRecord(spec, (), aliases, _line_span(decl), spec.startswith("."))
        )


def _extract_jsts_heritage(cls_node: Node, cls_id: str, ctx: _ExtractionContext) -> None:
    span = _line_span(cls_node)
    for child in cls_node.named_children:
        if child.type == "class_heritage":
            _parse_jsts_heritage_node(child, cls_id, span, ctx)
        elif child.type == "extends_type_clause":
            for tnode in child.named_children:
                tname = _unwrap_type_name(tnode)
                if tname:
                    ctx.heritage.append(
                        CachedHeritageRecord(cls_id, tname, EdgeRelation.INHERITS, span)
                    )


def _parse_jsts_heritage_node(
    heritage_node: Node,
    cls_id: str,
    span: tuple[int, int],
    ctx: _ExtractionContext,
) -> None:
    for clause in heritage_node.named_children:
        if clause.type == "extends_clause":
            val = clause.child_by_field_name("value")
            tname = _unwrap_type_name(val)
            if tname:
                ctx.heritage.append(
                    CachedHeritageRecord(cls_id, tname, EdgeRelation.INHERITS, span)
                )
        elif clause.type == "implements_clause":
            for impl_child in clause.named_children:
                tname = _unwrap_type_name(impl_child)
                if tname:
                    ctx.heritage.append(
                        CachedHeritageRecord(cls_id, tname, EdgeRelation.IMPLEMENTS, span)
                    )
        else:
            tname = _unwrap_type_name(clause)
            if tname:
                ctx.heritage.append(
                    CachedHeritageRecord(cls_id, tname, EdgeRelation.INHERITS, span)
                )


def _extract_jsts_class(cls_node: Node, ctx: _ExtractionContext) -> None:
    name = _node_text(cls_node.child_by_field_name("name"))
    if not name:
        return
    if cls_node.type == "interface_declaration":
        kind, construct = NodeKind.INTERFACE, "interface"
    elif cls_node.type == "enum_declaration":
        kind, construct = NodeKind.ENUM, "enum"
    else:
        kind, construct = NodeKind.CLASS, "class"

    cls_id = ctx.add_symbol(
        name,
        kind=kind,
        line_span=_line_span(cls_node),
        construct=construct,
    )
    if cls_id is None:
        return
    _extract_jsts_heritage(cls_node, cls_id, ctx)

    body = cls_node.child_by_field_name("body")
    if body is None:
        return
    skip = frozenset({"class_declaration", "function_declaration"})
    for member in body.named_children:
        if member.type != "method_definition":
            continue
        mname = _node_text(member.child_by_field_name("name"))
        if not mname:
            continue
        mid = ctx.add_symbol(
            f"{name}.{mname}",
            kind=NodeKind.FUNCTION,
            line_span=_line_span(member),
            construct="method",
            parent_id=cls_id,
        )
        mbody = member.child_by_field_name("body")
        if mid is not None and mbody is not None:
            _walk_calls_iterative(mbody, mid, ctx, skip_types=skip)


def _extract_jsts_function(
    fn_node: Node,
    name: str,
    ctx: _ExtractionContext,
) -> None:
    if not name:
        return
    fn_id = ctx.add_symbol(
        name,
        kind=NodeKind.FUNCTION,
        line_span=_line_span(fn_node),
        construct="function",
    )
    body = fn_node.child_by_field_name("body")
    if fn_id is not None and body is not None:
        _walk_calls_iterative(
            body,
            fn_id,
            ctx,
            skip_types=frozenset({"class_declaration", "function_declaration"}),
        )


def _extract_jsts_var_decl(stmt: Node, ctx: _ExtractionContext) -> None:
    _extract_jsts_require_from_decl(stmt, ctx)
    skip = frozenset({"class_declaration", "function_declaration"})
    for child in stmt.named_children:
        if child.type != "variable_declarator":
            continue
        val = child.child_by_field_name("value")
        var_name = _node_text(child.child_by_field_name("name"))
        if val is None or not var_name:
            continue
        if val.type in {"arrow_function", "function_expression", "function"}:
            _extract_jsts_function(val, var_name, ctx)
        else:
            _walk_calls_iterative(child, ctx.rel_path, ctx, skip_types=skip)


def _extract_jsts_stmt(stmt: Node, ctx: _ExtractionContext) -> None:
    if stmt.is_error:
        return
    stype = stmt.type
    if stype == "import_statement":
        _extract_jsts_import(stmt, ctx)
    elif stype == "export_statement":
        if stmt.child_by_field_name("source") is not None:
            _extract_jsts_import(stmt, ctx)
        decl = stmt.child_by_field_name("declaration")
        if decl is not None:
            _extract_jsts_stmt(decl, ctx)
    elif stype in {
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "enum_declaration",
    }:
        _extract_jsts_class(stmt, ctx)
    elif stype in {"function_declaration", "generator_function_declaration"}:
        _extract_jsts_function(stmt, _node_text(stmt.child_by_field_name("name")), ctx)
    elif stype in {"lexical_declaration", "variable_declaration"}:
        _extract_jsts_var_decl(stmt, ctx)
    else:
        _walk_calls_iterative(
            stmt,
            ctx.rel_path,
            ctx,
            skip_types=frozenset({"class_declaration", "function_declaration"}),
        )


def _extract_jsts_file(root: Node, ctx: _ExtractionContext) -> None:
    for stmt in root.named_children:
        _extract_jsts_stmt(stmt, ctx)


# ---------------------------------------------------------------------------
# Vue SFC (<script> / <script setup>) extraction
# ---------------------------------------------------------------------------


def _extract_vue_attr(pattern: re.Pattern[str], attrs: str) -> str | None:
    match = pattern.search(attrs)
    if match is None:
        return None
    raw = match.group(1) or match.group(2) or match.group(3)
    return raw.strip() if raw is not None else None


def _resolve_vue_script_lang(attrs: str) -> str | None:
    raw_lang = _extract_vue_attr(_VUE_LANG_ATTR_RE, attrs)
    if raw_lang is None:
        return "javascript"
    return _VUE_SCRIPT_LANGS.get(raw_lang.lower())


def _extract_vue_file(raw_bytes: bytes, ctx: _ExtractionContext) -> None:
    """Extract JS/TS symbols, imports, heritage, and calls from Vue SFC <script> blocks."""
    text = raw_bytes.decode("utf-8", errors="replace")
    cleaned = (
        _VUE_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
        if "<!--" in text
        else text
    )
    for match in _VUE_SCRIPT_RE.finditer(cleaned):
        attrs = match.group(1)
        src_spec = _extract_vue_attr(_VUE_SRC_ATTR_RE, attrs)
        if src_spec:
            tag_line = cleaned.count("\n", 0, match.start()) + 1
            ctx.imports.append(
                CachedImportRecord(src_spec, (), (), (tag_line, tag_line), src_spec.startswith("."))
            )
        script_lang = _resolve_vue_script_lang(attrs)
        body = match.group(2)
        if script_lang is None or not body.strip():
            continue
        # Preserve original 1-based line numbers by padding prior lines with newlines.
        padded = ("\n" * cleaned.count("\n", 0, match.start(2))) + body
        tree = _get_parser(script_lang).parse(padded.encode("utf-8"))
        _extract_jsts_file(tree.root_node, ctx)


# ---------------------------------------------------------------------------
# Go extraction
# ---------------------------------------------------------------------------


def _extract_go_import(decl: Node, ctx: _ExtractionContext) -> None:
    specs: list[Node] = []
    for child in decl.named_children:
        if child.type == "import_spec":
            specs.append(child)
        elif child.type == "import_spec_list":
            specs.extend(c for c in child.named_children if c.type == "import_spec")
    for spec in specs:
        raw_path = _strip_quotes(_node_text(spec.child_by_field_name("path")))
        if not raw_path:
            continue
        alias_node = spec.child_by_field_name("name")
        alias = _node_text(alias_node)
        default_pkg = raw_path.rsplit("/", 1)[-1]
        local_alias = alias if alias and alias not in {".", "_"} else default_pkg
        aliases = ((local_alias, "*"),) if local_alias else ()
        ctx.imports.append(
            CachedImportRecord(raw_path, (), aliases, _line_span(spec), raw_path.startswith("."))
        )


def _extract_go_type_decl(decl: Node, ctx: _ExtractionContext) -> None:
    for spec in decl.named_children:
        if spec.type != "type_spec":
            continue
        name = _node_text(spec.child_by_field_name("name"))
        type_node = spec.child_by_field_name("type")
        if not name or type_node is None:
            continue
        if type_node.type == "interface_type":
            kind, construct = NodeKind.INTERFACE, "interface"
        elif type_node.type == "struct_type":
            kind, construct = NodeKind.CLASS, "struct"
        else:
            continue
        ctx.add_symbol(
            name,
            kind=kind,
            line_span=_line_span(spec),
            construct=construct,
        )


def _extract_go_receiver_type(method_node: Node) -> str:
    recv = method_node.child_by_field_name("receiver")
    if recv is None:
        return ""
    for param in recv.named_children:
        if param.type == "parameter_declaration":
            return _unwrap_type_name(param.child_by_field_name("type"))
    return ""


def _extract_go_func_or_method(node: Node, ctx: _ExtractionContext) -> None:
    fn_name = _node_text(node.child_by_field_name("name"))
    if not fn_name:
        return
    recv_type = _extract_go_receiver_type(node) if node.type == "method_declaration" else ""
    if recv_type:
        local_name = f"{recv_type}.{fn_name}"
        owner_sym = f"{ctx.rel_path}::{recv_type}"
        parent_id = owner_sym if owner_sym in ctx.seen_ids else ctx.rel_path
        construct = "method"
    else:
        local_name = fn_name
        parent_id = ctx.rel_path
        construct = "function"
    fn_id = ctx.add_symbol(
        local_name,
        kind=NodeKind.FUNCTION,
        line_span=_line_span(node),
        construct=construct,
        parent_id=parent_id,
    )
    body = node.child_by_field_name("body")
    if fn_id is not None and body is not None:
        _walk_calls_iterative(body, fn_id, ctx, skip_types=frozenset({"func_literal"}))


def _extract_go_file(root: Node, ctx: _ExtractionContext) -> None:
    for stmt in root.named_children:
        if stmt.is_error:
            continue
        if stmt.type == "package_clause":
            pkg = next((c for c in stmt.named_children if c.type == "package_identifier"), None)
            ctx.package_name = _node_text(pkg) or None
        elif stmt.type == "import_declaration":
            _extract_go_import(stmt, ctx)
        elif stmt.type == "type_declaration":
            _extract_go_type_decl(stmt, ctx)
        elif stmt.type in {"function_declaration", "method_declaration"}:
            _extract_go_func_or_method(stmt, ctx)


# ---------------------------------------------------------------------------
# Rust extraction
# ---------------------------------------------------------------------------


def _extract_rust_use_items(arg: Node) -> tuple[str, list[str], list[tuple[str, str]]]:
    if arg.type == "scoped_use_list":
        base_path = _node_text(arg.child_by_field_name("path"))
        list_node = arg.child_by_field_name("list")
        names: list[str] = []
        aliases: list[tuple[str, str]] = []
        if list_node is not None:
            for item in list_node.named_children:
                if item.type == "use_as_clause":
                    orig = _node_text(item.child_by_field_name("path"))
                    alias = _node_text(item.child_by_field_name("alias"))
                    if orig:
                        names.append(orig)
                        if alias:
                            aliases.append((alias, orig))
                else:
                    orig = _node_text(item)
                    if orig:
                        names.append(orig)
        return base_path, names, aliases
    if arg.type == "use_as_clause":
        full = _node_text(arg.child_by_field_name("path"))
        alias = _node_text(arg.child_by_field_name("alias"))
        leaf = full.rsplit("::", 1)[-1]
        aliases = [(alias, leaf)] if alias and leaf else []
        return full, [leaf] if leaf else [], aliases
    full = _node_text(arg)
    leaf = full.rsplit("::", 1)[-1] if "::" in full else ""
    return full, ([leaf] if leaf else []), []


def _extract_rust_use(decl: Node, ctx: _ExtractionContext) -> None:
    arg = decl.child_by_field_name("argument")
    if arg is None:
        return
    raw_spec, names, aliases = _extract_rust_use_items(arg)
    if not raw_spec:
        return
    is_rel = raw_spec.startswith(("crate::", "self::", "super::"))
    ctx.imports.append(
        CachedImportRecord(raw_spec, tuple(names), tuple(aliases), _line_span(decl), is_rel)
    )


def _extract_rust_impl(impl_node: Node, ctx: _ExtractionContext) -> None:
    type_name = _unwrap_type_name(impl_node.child_by_field_name("type"))
    trait_name = _unwrap_type_name(impl_node.child_by_field_name("trait"))
    if type_name and trait_name:
        target_type_id = f"{ctx.rel_path}::{type_name}"
        source_id = target_type_id if target_type_id in ctx.seen_ids else ctx.rel_path
        ctx.heritage.append(
            CachedHeritageRecord(
                source_symbol_id=source_id,
                target_name=trait_name,
                relation=EdgeRelation.IMPLEMENTS,
                line_span=_line_span(impl_node),
            )
        )
    body = impl_node.child_by_field_name("body")
    if body is None:
        return
    for item in body.named_children:
        if item.type == "function_item":
            _extract_rust_function(item, ctx, owner_name=type_name or None)


def _extract_rust_function(
    fn_node: Node,
    ctx: _ExtractionContext,
    *,
    owner_name: str | None = None,
) -> None:
    fn_name = _node_text(fn_node.child_by_field_name("name"))
    if not fn_name:
        return
    if owner_name:
        local_name = f"{owner_name}.{fn_name}"
        owner_id = f"{ctx.rel_path}::{owner_name}"
        parent_id = owner_id if owner_id in ctx.seen_ids else ctx.rel_path
        construct = "method"
    else:
        local_name = fn_name
        parent_id = ctx.rel_path
        construct = "function"
    fn_id = ctx.add_symbol(
        local_name,
        kind=NodeKind.FUNCTION,
        line_span=_line_span(fn_node),
        construct=construct,
        parent_id=parent_id,
    )
    body = fn_node.child_by_field_name("body")
    if fn_id is not None and body is not None:
        _walk_calls_iterative(
            body,
            fn_id,
            ctx,
            skip_types=frozenset({"function_item", "closure_expression"}),
        )


def _extract_rust_file(root: Node, ctx: _ExtractionContext) -> None:
    type_kind_map = {
        "struct_item": (NodeKind.CLASS, "struct"),
        "trait_item": (NodeKind.INTERFACE, "trait"),
        "enum_item": (NodeKind.ENUM, "enum"),
    }
    for stmt in root.named_children:
        if stmt.is_error:
            continue
        if stmt.type == "use_declaration":
            _extract_rust_use(stmt, ctx)
        elif stmt.type in type_kind_map:
            kind, construct = type_kind_map[stmt.type]
            name = _node_text(stmt.child_by_field_name("name"))
            if name:
                ctx.add_symbol(
                    name,
                    kind=kind,
                    line_span=_line_span(stmt),
                    construct=construct,
                )
        elif stmt.type == "impl_item":
            _extract_rust_impl(stmt, ctx)
        elif stmt.type == "function_item":
            _extract_rust_function(stmt, ctx)


# ---------------------------------------------------------------------------
# Parsing, File Discovery & IR Assembly
# ---------------------------------------------------------------------------


def _parse_raw_bytes(
    rel_posix_path: str,
    language: str,
    raw_bytes: bytes,
    *,
    mtime_ns: int = 0,
    size: int = 0,
    blob_sha: str | None = None,
) -> ParsedFileSummary:
    """Parse raw source bytes via Tree-Sitter into a deterministic ParsedFileSummary."""
    line_count = max(1, raw_bytes.count(b"\n") + (0 if raw_bytes.endswith(b"\n") else 1))
    ctx = _ExtractionContext(rel_path=rel_posix_path, language=language)
    ctx.add_module(line_count)
    if language == "vue":
        _extract_vue_file(raw_bytes, ctx)
    else:
        parser = _get_parser(language)
        tree = parser.parse(raw_bytes)
        root = tree.root_node
        if language == "python":
            _extract_python_file(root, ctx)
        elif language in {"javascript", "typescript", "tsx"}:
            _extract_jsts_file(root, ctx)
        elif language == "go":
            _extract_go_file(root, ctx)
        elif language == "rust":
            _extract_rust_file(root, ctx)

    return ParsedFileSummary(
        rel_posix_path=rel_posix_path,
        blob_sha=blob_sha if blob_sha is not None else compute_git_blob_sha(raw_bytes),
        content_sha256=compute_content_sha256(raw_bytes),
        language=language,
        package_name=ctx.package_name,
        symbols=tuple(ctx.symbols),
        imports=tuple(ctx.imports),
        calls=tuple(ctx.calls),
        heritage=tuple(ctx.heritage),
        local_var_types=tuple(sorted(ctx.local_var_types.items())),
        mtime_ns=mtime_ns,
        size=size,
    )


def _build_nodes_for_summary(summary: ParsedFileSummary) -> tuple[IRNode, ...]:
    """Build immutable Canonical IRNode objects from a ParsedFileSummary."""
    return tuple(
        IRNode(
            symbol_id=sym.symbol_id,
            label=sym.label,
            kind=sym.kind,
            parent_id=sym.parent_id,
            attributes={"language": sym.language, "construct": sym.construct},
            provenance=ProvenanceStamp(
                grade=ProvenanceGrade.OBSERVED,
                extractor=_EXTRACTOR_NAME,
                input_sha256=summary.content_sha256,
                file_path=summary.rel_posix_path,
                line_span=sym.line_span,
            ),
        )
        for sym in summary.symbols
    )


def _discover_files(root_dir: Path) -> list[tuple[str, str, str, int, int]]:
    """Deterministically discover supported source files under root_dir without symlink escapes."""
    root_str = str(root_dir)
    root_len = len(root_str.rstrip(os.sep)) + 1
    results: list[tuple[str, str, str, int, int]] = []
    append_res = results.append
    ext_get = _EXT_TO_LANG.get
    is_posix_sep = os.sep == "/"
    stack: list[str] = [root_str]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or name in _SKIP_DIRS:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        dot_idx = name.rfind(".")
                        if dot_idx == -1:
                            continue
                        lang = ext_get(name[dot_idx:].lower())
                        if lang is not None:
                            st = entry.stat(follow_symlinks=False)
                            raw_rel = entry.path[root_len:]
                            rel = raw_rel if is_posix_sep else raw_rel.replace(os.sep, "/")
                            append_res((rel, entry.path, lang, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    results.sort(key=itemgetter(0))
    return results


@dataclass(slots=True)
class _GlobalIndex:
    """Cross-file symbol and module lookup index assembled from ParsedFileSummary objects."""

    summaries: dict[str, ParsedFileSummary]
    py_modules: dict[str, str]
    go_dir_files: dict[str, tuple[str, ...]]
    symbols_by_file: dict[str, dict[str, CachedSymbolRecord]]
    symbols_by_id: dict[str, CachedSymbolRecord]


def _build_global_index(summaries: dict[str, ParsedFileSummary]) -> _GlobalIndex:
    py_modules: dict[str, str] = {}
    go_dirs: dict[str, list[str]] = {}
    symbols_by_file: dict[str, dict[str, CachedSymbolRecord]] = {}
    symbols_by_id: dict[str, CachedSymbolRecord] = {}

    for rel_path, summary in summaries.items():
        if summary.language == "python" and summary.package_name:
            py_modules.setdefault(summary.package_name, rel_path)
        elif summary.language == "go":
            dir_key = posixpath.dirname(rel_path) or "."
            go_dirs.setdefault(dir_key, []).append(rel_path)
        file_syms: dict[str, CachedSymbolRecord] = {}
        for sym in summary.symbols:
            symbols_by_id[sym.symbol_id] = sym
            if sym.kind is not NodeKind.MODULE:
                file_syms.setdefault(sym.local_name, sym)
        symbols_by_file[rel_path] = file_syms

    go_dir_files = {k: tuple(sorted(v)) for k, v in go_dirs.items()}
    return _GlobalIndex(
        summaries=summaries,
        py_modules=py_modules,
        go_dir_files=go_dir_files,
        symbols_by_file=symbols_by_file,
        symbols_by_id=symbols_by_id,
    )


def _resolve_jsts_import(
    source_rel: str,
    raw_spec: str,
    summaries: dict[str, ParsedFileSummary],
) -> str | None:
    if raw_spec.startswith("."):
        base_dir = posixpath.dirname(source_rel)
        joined = posixpath.normpath(posixpath.join(base_dir, raw_spec))
    else:
        joined = posixpath.normpath(raw_spec)
    if joined in summaries:
        return joined
    stem, ext = posixpath.splitext(joined)
    if ext in _JS_EXT_TO_TS:
        for alt_ext in _JS_EXT_TO_TS[ext]:
            cand = f"{stem}{alt_ext}"
            if cand in summaries:
                return cand
    for cand_ext in _JS_TS_RESOLVE_EXTS:
        if f"{joined}{cand_ext}" in summaries:
            return f"{joined}{cand_ext}"
    for cand_ext in _JS_TS_RESOLVE_EXTS:
        idx_cand = f"{joined}/index{cand_ext}"
        if idx_cand in summaries:
            return idx_cand
    return None


def _resolve_py_import(
    source_summary: ParsedFileSummary,
    imp: CachedImportRecord,
    index: _GlobalIndex,
) -> list[str]:
    spec = imp.raw_specifier
    if spec.startswith("."):
        dots = len(spec) - len(spec.lstrip("."))
        remainder = spec[dots:]
        pkg_parts = (source_summary.package_name or "").split(".")
        is_init = source_summary.rel_posix_path.endswith("/__init__.py") or (
            source_summary.rel_posix_path == "__init__.py"
        )
        anchor = pkg_parts if is_init else pkg_parts[:-1]
        up = dots - 1
        base_parts = anchor[:-up] if up > 0 and up <= len(anchor) else ([] if up > 0 else anchor)
        target_mod = ".".join([*base_parts, remainder] if remainder else base_parts)
    else:
        target_mod = spec

    targets: list[str] = []
    if target_mod in index.py_modules:
        targets.append(index.py_modules[target_mod])
    for name in imp.imported_names:
        sub_mod = f"{target_mod}.{name}" if target_mod else name
        if sub_mod in index.py_modules:
            targets.append(index.py_modules[sub_mod])
    return targets


def _resolve_rust_import(
    source_rel: str,
    imp: CachedImportRecord,
    summaries: dict[str, ParsedFileSummary],
) -> list[str]:
    spec = imp.raw_specifier
    parts = [p for p in spec.split("::") if p]
    if not parts:
        return []
    candidates_base: list[str] = []
    if parts[0] == "crate":
        sub = "/".join(parts[1:])
        candidates_base.extend([f"src/{sub}", sub])
    elif parts[0] == "self":
        cur_dir = posixpath.dirname(source_rel)
        sub = "/".join(parts[1:])
        candidates_base.append(posixpath.join(cur_dir, sub) if cur_dir else sub)
    elif parts[0] == "super":
        parent_dir = posixpath.dirname(posixpath.dirname(source_rel))
        sub = "/".join(parts[1:])
        candidates_base.append(posixpath.join(parent_dir, sub) if parent_dir else sub)
    else:
        return []

    targets: list[str] = []
    for base in candidates_base:
        norm = posixpath.normpath(base)
        for cand in (f"{norm}.rs", f"{norm}/mod.rs", f"{posixpath.dirname(norm)}.rs"):
            if cand in summaries and cand not in targets:
                targets.append(cand)
    return targets


def _resolve_go_import(raw_spec: str, index: _GlobalIndex) -> list[str]:
    norm = raw_spec.strip("/")
    for dir_key, files in index.go_dir_files.items():
        if dir_key != "." and (norm == dir_key or norm.endswith(f"/{dir_key}")):
            return list(files)
    return []


def _resolve_import_targets(
    summary: ParsedFileSummary,
    imp: CachedImportRecord,
    index: _GlobalIndex,
) -> list[str]:
    lang = summary.language
    if lang in {"javascript", "typescript", "tsx", "vue"}:
        hit = _resolve_jsts_import(summary.rel_posix_path, imp.raw_specifier, index.summaries)
        return [hit] if hit is not None else []
    if lang == "python":
        return _resolve_py_import(summary, imp, index)
    if lang == "rust":
        return _resolve_rust_import(summary.rel_posix_path, imp, index.summaries)
    if lang == "go":
        return _resolve_go_import(imp.raw_specifier, index)
    return []


def _build_binding_tables(
    summary: ParsedFileSummary,
    index: _GlobalIndex,
) -> tuple[dict[str, str], dict[str, list[str]], list[tuple[str, tuple[int, int]]], bool]:
    """Build local symbol bindings, module-alias targets, resolved imports, and unresolved flag."""
    bindings: dict[str, str] = {
        local: sym.symbol_id for local, sym in index.symbols_by_file[summary.rel_posix_path].items()
    }
    module_aliases: dict[str, list[str]] = {}
    import_edges: list[tuple[str, tuple[int, int]]] = []
    has_unresolved = False

    if summary.language == "go":
        dir_key = posixpath.dirname(summary.rel_posix_path) or "."
        for sibling in index.go_dir_files.get(dir_key, ()):
            if sibling == summary.rel_posix_path:
                continue
            for local, sym in index.symbols_by_file.get(sibling, {}).items():
                bindings.setdefault(local, sym.symbol_id)

    for imp in summary.imports:
        targets = _resolve_import_targets(summary, imp, index)
        if not targets:
            has_unresolved = True
        for tgt_file in targets:
            import_edges.append((tgt_file, imp.line_span))
        _bind_imported_symbols(imp, targets, index, bindings, module_aliases)

    return bindings, module_aliases, import_edges, has_unresolved


def _bind_imported_symbols(
    imp: CachedImportRecord,
    targets: list[str],
    index: _GlobalIndex,
    bindings: dict[str, str],
    module_aliases: dict[str, list[str]],
) -> None:
    alias_map = {orig: local for local, orig in imp.aliases}
    for local, orig in imp.aliases:
        if orig == "*" and targets:
            module_aliases[local] = list(targets)
    if not imp.imported_names and not imp.aliases and targets:
        mod_stem = imp.raw_specifier.rsplit(".", 1)[-1].rsplit("/", 1)[-1].rsplit("::", 1)[-1]
        if mod_stem:
            module_aliases[mod_stem] = list(targets)
    for orig_name in imp.imported_names:
        local_name = alias_map.get(orig_name, orig_name)
        for tgt_file in targets:
            sym = index.symbols_by_file.get(tgt_file, {}).get(orig_name)
            if sym is not None:
                bindings[local_name] = sym.symbol_id
                break


def _resolve_member_method(
    type_sym: str | None,
    method_name: str,
    index: _GlobalIndex,
) -> str | None:
    if type_sym is None or "::" not in type_sym:
        return None
    file_part, cls_local = type_sym.split("::", 1)
    method_id = f"{file_part}::{cls_local}.{method_name}"
    return method_id if method_id in index.symbols_by_id else None


def _resolve_module_alias_call(
    recv: str,
    callee_name: str,
    module_aliases: dict[str, list[str]],
    index: _GlobalIndex,
) -> str | None:
    for tgt_file in module_aliases.get(recv, ()):
        sym = index.symbols_by_file.get(tgt_file, {}).get(callee_name)
        if sym is not None and sym.kind in _CALL_TARGET_KINDS:
            return sym.symbol_id
    return None


def _resolve_call_edge(
    call: CachedCallRecord,
    summary: ParsedFileSummary,
    bindings: dict[str, str],
    module_aliases: dict[str, list[str]],
    index: _GlobalIndex,
) -> str | None:
    if call.receiver_name is None:
        tgt = bindings.get(call.callee_name)
        return (
            tgt if tgt is not None and index.symbols_by_id[tgt].kind in _CALL_TARGET_KINDS else None
        )

    recv = call.receiver_name
    resolved: str | None = None
    if recv in {"self", "this"} and "." in call.source_symbol_id:
        owner_cls = call.source_symbol_id.rsplit("::", 1)[1].split(".", 1)[0]
        cand = f"{summary.rel_posix_path}::{owner_cls}.{call.callee_name}"
        if cand in index.symbols_by_id:
            resolved = cand

    if resolved is None:
        var_types = dict(summary.local_var_types)
        if recv in var_types:
            resolved = _resolve_member_method(
                bindings.get(var_types[recv]), call.callee_name, index
            )

    if resolved is None:
        resolved = _resolve_module_alias_call(recv, call.callee_name, module_aliases, index)

    if resolved is None:
        resolved = _resolve_member_method(bindings.get(recv), call.callee_name, index)
    return resolved


def _record_cache_deps(
    summary: ParsedFileSummary,
    import_targets: list[tuple[str, tuple[int, int]]],
    index: _GlobalIndex,
    cache: TreeSitterBlobCache | None,
    *,
    has_unresolved: bool,
) -> None:
    if cache is None:
        return
    dep_files: list[str] = [tgt for tgt, _ in import_targets]
    if summary.language == "go":
        dir_key = posixpath.dirname(summary.rel_posix_path) or "."
        dep_files.extend(
            sib for sib in index.go_dir_files.get(dir_key, ()) if sib != summary.rel_posix_path
        )
    cache.record_file_deps(summary.rel_posix_path, dep_files, has_unresolved=has_unresolved)


def _resolve_file_edges(
    summary: ParsedFileSummary,
    index: _GlobalIndex,
    cache: TreeSitterBlobCache | None = None,
) -> tuple[IREdge, ...]:
    """Resolve and deduplicate all outgoing IMPORTS, INHERITS, IMPLEMENTS, and CALLS edges."""
    bindings, module_aliases, import_targets, has_unresolved = _build_binding_tables(summary, index)
    _record_cache_deps(summary, import_targets, index, cache, has_unresolved=has_unresolved)
    best: dict[tuple[str, str, EdgeRelation], tuple[int, int]] = {}

    def _record(src: str, tgt: str, rel: EdgeRelation, span: tuple[int, int]) -> None:
        if src == tgt or src not in index.symbols_by_id or tgt not in index.symbols_by_id:
            return
        key = (src, tgt, rel)
        prev = best.get(key)
        if prev is None or span < prev:
            best[key] = span

    for tgt_file, span in import_targets:
        _record(summary.rel_posix_path, tgt_file, EdgeRelation.IMPORTS, span)

    for her in summary.heritage:
        tgt = bindings.get(her.target_name)
        if tgt is not None and index.symbols_by_id[tgt].kind in _CLASS_TARGET_KINDS:
            rel = (
                EdgeRelation.IMPLEMENTS
                if index.symbols_by_id[tgt].kind is NodeKind.INTERFACE
                else her.relation
            )
            _record(her.source_symbol_id, tgt, rel, her.line_span)

    for call in summary.calls:
        tgt = _resolve_call_edge(call, summary, bindings, module_aliases, index)
        if tgt is not None:
            _record(call.source_symbol_id, tgt, EdgeRelation.CALLS, call.line_span)

    ordered = sorted(best, key=lambda item: (item[0], item[1], item[2].value))
    return tuple(
        IREdge(
            edge_id=f"e:{src}->{tgt}:{rel.value}",
            source=src,
            target=tgt,
            relation=rel,
            sync_kind=SyncKind.SYNC,
            provenance=ProvenanceStamp(
                grade=ProvenanceGrade.OBSERVED,
                extractor=_EXTRACTOR_NAME,
                input_sha256=summary.content_sha256,
                file_path=summary.rel_posix_path,
                line_span=best[(src, tgt, rel)],
            ),
        )
        for src, tgt, rel in ordered
    )


def _try_existing_path(source: str) -> Path | None:
    if not source or "\n" in source or "\x00" in source or len(source) > 1024:
        return None
    candidate = Path(source)
    try:
        return candidate if candidate.exists() else None
    except OSError:
        return None


def _sniff_inline_language(code: str) -> str:
    stripped = code.lstrip()
    if stripped.startswith("package ") and ("func " in code or "import " in code):
        return "go"
    if "fn " in code and ("struct " in code or "impl " in code or "use " in code):
        return "rust"
    if "interface " in code or ": string" in code or ": number" in code:
        return "typescript"
    if "function " in code or "const " in code or ("import " in code and "from '" in code):
        return "javascript"
    return "python"


def _read_and_parse_worker(
    task: tuple[str, str, str, int, int, str | None],
) -> tuple[str, ParsedFileSummary | None, tuple[IRNode, ...] | None, int, int]:
    """Read, blob-hash, and Tree-Sitter-parse one file (safe for ThreadPoolExecutor)."""
    rel_path, abs_path, language, mtime_ns, size, prev_blob_sha = task
    with open(abs_path, "rb") as fh:
        raw_bytes = fh.read()
    blob_sha = compute_git_blob_sha(raw_bytes)
    if prev_blob_sha is not None and prev_blob_sha == blob_sha:
        return (rel_path, None, None, mtime_ns, size)
    summary = _parse_raw_bytes(
        rel_path, language, raw_bytes, mtime_ns=mtime_ns, size=size, blob_sha=blob_sha
    )
    return (rel_path, summary, _build_nodes_for_summary(summary), mtime_ns, size)


class TreeSitterStructuralIngestor(StructuralIngestorPort):
    """Multi-language local Tree-Sitter structural ingestor with Git-blob-SHA cache."""

    def __init__(
        self,
        *,
        cache: TreeSitterBlobCache | None = None,
        trust_stat: bool = True,
        exclude_globs: Iterable[str] = (),
    ) -> None:
        self._cache = cache
        self._trust_stat = trust_stat
        self._exclude_globs = normalize_corpus_excludes(exclude_globs)
        self._last_stats = CacheStats()

    @property
    def extractor_name(self) -> str:
        return _EXTRACTOR_NAME

    @property
    def cache(self) -> TreeSitterBlobCache | None:
        return self._cache

    @property
    def last_stats(self) -> CacheStats:
        return self._last_stats

    def ingest(self, source: Path | str) -> StructuralGraphIR:
        """Ingest a multi-language directory, single file, or inline source string."""
        return self.ingest_incremental(source, cache=self._cache)

    def ingest_text(
        self,
        code: str,
        *,
        language: str = "python",
        file_path: str | None = None,
    ) -> StructuralGraphIR:
        """Ingest an explicit inline source string for a given supported language."""
        ext_map = {
            "python": ".py",
            "javascript": ".js",
            "typescript": ".ts",
            "tsx": ".tsx",
            "vue": ".vue",
            "go": ".go",
            "rust": ".rs",
        }
        if language not in ext_map:
            msg = f"Unsupported language: {language}"
            raise ValueError(msg)
        rel_path = file_path or f"<inline>{ext_map[language]}"
        summary = _parse_raw_bytes(rel_path, language, code.encode("utf-8"))
        self._last_stats = CacheStats(total_files=1, cache_misses=1)
        return self._assemble_ir("inline", {rel_path: summary}, cache=None)

    def ingest_incremental(
        self,
        source: Path | str,
        cache: TreeSitterBlobCache | None = None,
        *,
        changed_paths: Iterable[Path | str] | None = None,
    ) -> StructuralGraphIR:
        """Incrementally ingest a source tree, re-parsing only files with changed Git blob SHAs."""
        active_cache = cache if cache is not None else self._cache
        target_path = source if isinstance(source, Path) else _try_existing_path(source)
        if target_path is None:
            if isinstance(source, Path):
                msg = f"Source path does not exist: {source}"
                raise FileNotFoundError(msg)
            lang = _sniff_inline_language(source)
            return self.ingest_text(source, language=lang)
        if not target_path.exists():
            msg = f"Source path does not exist: {target_path}"
            raise FileNotFoundError(msg)

        resolved = target_path.resolve()
        if resolved.is_file():
            return self._ingest_single_file(resolved, active_cache)
        return self._ingest_directory(resolved, active_cache, changed_paths=changed_paths)

    def _ingest_single_file(
        self,
        file_path: Path,
        cache: TreeSitterBlobCache | None,
    ) -> StructuralGraphIR:
        ext = file_path.suffix.lower()
        language = _EXT_TO_LANG.get(ext)
        if language is None:
            self._last_stats = CacheStats()
            return self._assemble_ir(file_path.stem or "empty", {}, cache=cache)

        rel_path = file_path.name
        st = file_path.stat()
        summary, hit, blob_reused = self._load_or_parse_file(
            rel_path, str(file_path), language, st.st_mtime_ns, st.st_size, cache
        )
        stats = CacheStats(
            total_files=1,
            cache_hits=1 if hit else 0,
            cache_misses=0 if hit else 1,
            reused_by_blob_sha=1 if blob_reused else 0,
        )
        self._last_stats = stats
        if cache is not None:
            cache.record_stats(stats)
        return self._assemble_ir(file_path.stem or "module", {rel_path: summary}, cache=cache)

    def _load_or_parse_file(
        self,
        rel_path: str,
        abs_path: str,
        language: str,
        mtime_ns: int,
        size: int,
        cache: TreeSitterBlobCache | None,
    ) -> tuple[ParsedFileSummary, bool, bool]:
        if cache is not None and self._trust_stat:
            stat_hit = cache.get_if_stat_matches(rel_path, mtime_ns, size)
            if stat_hit is not None and stat_hit.language == language:
                return stat_hit, True, False

        with open(abs_path, "rb") as fh:
            raw_bytes = fh.read()
        blob_sha = compute_git_blob_sha(raw_bytes)
        if cache is not None:
            blob_hit = cache.get_if_blob_matches(rel_path, blob_sha)
            if blob_hit is not None and blob_hit.language == language:
                updated = cache.update_stat(rel_path, mtime_ns, size) or blob_hit
                return updated, True, True

        summary = _parse_raw_bytes(
            rel_path, language, raw_bytes, mtime_ns=mtime_ns, size=size, blob_sha=blob_sha
        )
        if cache is not None:
            cache.put(summary, _build_nodes_for_summary(summary))
        return summary, False, False

    def _ingest_directory(
        self,
        root_dir: Path,
        cache: TreeSitterBlobCache | None,
        *,
        changed_paths: Iterable[Path | str] | None,
    ) -> StructuralGraphIR:
        root_key = str(root_dir)
        if (
            changed_paths is not None
            and not self._exclude_globs
            and cache is not None
            and cache.last_root_key == root_key
            and len(cache) > 0
        ):
            return self._ingest_directory_changed_only(root_dir, cache, changed_paths)

        discovered = _discover_files(root_dir)
        if self._exclude_globs:
            discovered = [
                item for item in discovered if not matches_corpus_path(item[0], self._exclude_globs)
            ]
        summaries, counts, changed_files, added_count = self._resolve_directory_entries(
            discovered, cache
        )
        evicted = self._prune_deleted_from_cache(cache, summaries, changed_files, added_count)
        stats = CacheStats(
            total_files=len(discovered),
            cache_hits=counts[0],
            cache_misses=counts[1],
            reused_by_blob_sha=counts[2],
            evicted=evicted,
        )
        self._last_stats = stats
        if cache is not None:
            cache.set_last_root_key(root_key)
            if changed_files or evicted > 0:
                cache.invalidate_affected_edges(
                    changed_files, has_additions_or_deletions=(added_count > 0 or evicted > 0)
                )
            cache.record_stats(stats)
        return self._assemble_ir(root_dir.name or "project", summaries, cache=cache, presorted=True)

    def _resolve_directory_entries(
        self,
        discovered: list[tuple[str, str, str, int, int]],
        cache: TreeSitterBlobCache | None,
    ) -> tuple[dict[str, ParsedFileSummary], tuple[int, int, int], set[str], int]:
        summaries: dict[str, ParsedFileSummary] = {}
        to_read: list[tuple[str, str, str, int, int, str | None]] = []
        hits = 0
        added_count = 0

        for rel_path, abs_path, language, mtime_ns, size in discovered:
            prev = cache.get(rel_path) if cache is not None else None
            if prev is None:
                added_count += 1
            if (
                cache is not None
                and self._trust_stat
                and prev is not None
                and prev.language == language
                and prev.mtime_ns == mtime_ns
                and prev.size == size
                and prev.mtime_ns != 0
            ):
                summaries[rel_path] = prev
                hits += 1
            else:
                prev_sha = prev.blob_sha if prev is not None and prev.language == language else None
                to_read.append((rel_path, abs_path, language, mtime_ns, size, prev_sha))

        misses, blob_reused, changed_files = self._process_missed_entries(to_read, cache, summaries)
        ordered = {rel: summaries[rel] for rel, *_ in discovered}
        return ordered, (hits + blob_reused, misses, blob_reused), changed_files, added_count

    @staticmethod
    def _process_missed_entries(
        to_read: list[tuple[str, str, str, int, int, str | None]],
        cache: TreeSitterBlobCache | None,
        summaries: dict[str, ParsedFileSummary],
    ) -> tuple[int, int, set[str]]:
        if not to_read:
            return 0, 0, set()
        if len(to_read) >= 64:
            workers = min(8, os.cpu_count() or 4)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_read_and_parse_worker, to_read, chunksize=64))
        else:
            results = [_read_and_parse_worker(item) for item in to_read]

        misses = 0
        blob_reused = 0
        changed_files: set[str] = set()
        for rel_path, summary, nodes, mtime_ns, size in results:
            if summary is None:
                if cache is not None:
                    updated = cache.update_stat(rel_path, mtime_ns, size)
                    if updated is not None:
                        summaries[rel_path] = updated
                blob_reused += 1
            else:
                summaries[rel_path] = summary
                misses += 1
                changed_files.add(rel_path)
                if cache is not None:
                    cache.put(summary, nodes)
        return misses, blob_reused, changed_files

    def _ingest_directory_changed_only(
        self,
        root_dir: Path,
        cache: TreeSitterBlobCache,
        changed_paths: Iterable[Path | str],
    ) -> StructuralGraphIR:
        summaries: dict[str, ParsedFileSummary] = {
            rel: entry for rel in cache.tracked_paths() if (entry := cache.get(rel)) is not None
        }
        counters = [len(summaries), 0, 0, 0]  # hits, misses, blob_reused, evicted
        changed_files: set[str] = set()
        added_or_deleted = False
        for raw_p in changed_paths:
            was_present = len(summaries)
            if self._apply_changed_path(root_dir, raw_p, cache, summaries, counters):
                rel_path, _ = _normalize_changed_path(root_dir, raw_p)
                if rel_path is not None:
                    changed_files.add(rel_path)
                if len(summaries) != was_present:
                    added_or_deleted = True

        if changed_files:
            cache.invalidate_affected_edges(
                changed_files, has_additions_or_deletions=added_or_deleted
            )
        stats = CacheStats(
            total_files=len(summaries),
            cache_hits=counters[0],
            cache_misses=counters[1],
            reused_by_blob_sha=counters[2],
            evicted=counters[3],
        )
        cache.record_stats(stats)
        self._last_stats = stats
        ordered_summaries = {k: summaries[k] for k in sorted(summaries)}
        return self._assemble_ir(
            root_dir.name or "project", ordered_summaries, cache=cache, presorted=True
        )

    def _apply_changed_path(
        self,
        root_dir: Path,
        raw_path: Path | str,
        cache: TreeSitterBlobCache,
        summaries: dict[str, ParsedFileSummary],
        counters: list[int],
    ) -> bool:
        rel_path, abs_path = _normalize_changed_path(root_dir, raw_path)
        if rel_path is None:
            return False
        if not abs_path.is_file():
            removed = summaries.pop(rel_path, None) is not None
            if removed:
                cache.remove(rel_path)
                counters[3] += 1
                counters[0] = max(0, counters[0] - 1)
            return removed
        language = _EXT_TO_LANG.get(abs_path.suffix.lower())
        if language is None:
            return False
        was_tracked = rel_path in summaries
        st = abs_path.stat()
        raw_bytes = abs_path.read_bytes()
        blob_sha = compute_git_blob_sha(raw_bytes)
        blob_hit = cache.get_if_blob_matches(rel_path, blob_sha)
        if blob_hit is not None and blob_hit.language == language:
            updated = cache.update_stat(rel_path, st.st_mtime_ns, st.st_size) or blob_hit
            summaries[rel_path] = updated
            counters[2] += 1
            if not was_tracked:
                counters[0] += 1
            return False
        summary = _parse_raw_bytes(
            rel_path, language, raw_bytes, mtime_ns=st.st_mtime_ns, size=st.st_size
        )
        cache.put(summary, _build_nodes_for_summary(summary))
        summaries[rel_path] = summary
        counters[1] += 1
        if was_tracked:
            counters[0] = max(0, counters[0] - 1)
        return True

    @staticmethod
    def _prune_deleted_from_cache(
        cache: TreeSitterBlobCache | None,
        active: dict[str, ParsedFileSummary],
        changed_files: set[str],
        added_count: int,
    ) -> int:
        if cache is None or (len(cache) == len(active) and added_count == 0):
            return 0
        evicted = 0
        for tracked in cache.tracked_paths():
            if tracked not in active:
                cache.remove(tracked)
                changed_files.add(tracked)
                evicted += 1
        return evicted

    @staticmethod
    def _assemble_ir(
        graph_id: str,
        summaries: dict[str, ParsedFileSummary],
        *,
        cache: TreeSitterBlobCache | None,
        presorted: bool = False,
    ) -> StructuralGraphIR:
        sorted_paths = list(summaries) if presorted else sorted(summaries)
        raw_nodes: dict[str, IRNode] = {}
        languages: set[str] = set()
        corpus_entries: list[tuple[str, str]] = []

        for rel_path in sorted_paths:
            summary = summaries[rel_path]
            languages.add(summary.language)
            corpus_entries.append((rel_path, summary.content_sha256))
            file_nodes = (
                cache.get_cached_nodes(rel_path, summary.blob_sha) if cache is not None else None
            )
            if file_nodes is None:
                file_nodes = _build_nodes_for_summary(summary)
                if cache is not None:
                    cache.put_cached_nodes(rel_path, summary.blob_sha, file_nodes)
            for node in file_nodes:
                raw_nodes.setdefault(node.symbol_id, node)

        sorted_nodes = {k: raw_nodes[k] for k in sorted(raw_nodes)}
        index: _GlobalIndex | None = None

        all_edges: list[IREdge] = []
        for rel_path in sorted_paths:
            cached_edges = cache.get_cached_edges(rel_path) if cache is not None else None
            if cached_edges is None:
                if index is None:
                    index = _build_global_index(summaries)
                cached_edges = _resolve_file_edges(summaries[rel_path], index, cache)
                if cache is not None:
                    cache.put_cached_edges(rel_path, cached_edges)
            all_edges.extend(cached_edges)

        if len(all_edges) > 1:
            all_edges.sort(key=lambda e: (e.source, e.target, e.relation.value))
        input_sha256 = compute_corpus_sha256_presorted(corpus_entries)
        return StructuralGraphIR(
            graph_id=graph_id,
            nodes=sorted_nodes,
            edges=tuple(all_edges),
            metadata={
                "extractor": _EXTRACTOR_NAME,
                "input_sha256": input_sha256,
                "file_count": str(len(sorted_paths)),
                "languages": ",".join(sorted(languages)),
            },
        )


def _normalize_changed_path(root_dir: Path, raw_path: Path | str) -> tuple[str | None, Path]:
    candidate = Path(raw_path)
    abs_path = candidate.resolve() if candidate.is_absolute() else (root_dir / candidate).resolve()
    try:
        rel = abs_path.relative_to(root_dir).as_posix()
    except ValueError:
        return None, abs_path
    return rel, abs_path
