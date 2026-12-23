"""dependency-cruiser JSON (`depcruise --output-type json`) structural ingestor.

dependency-cruiser resolves TS/JS imports the way the compiler and bundler do
(tsconfig ``paths``/``baseUrl`` aliases, barrel re-exports, monorepo workspaces),
so this slice trusts its ``resolved`` paths verbatim and only canonicalizes them:

* local modules become ``MODULE`` nodes keyed by their normalized repo-relative
  path (the same key the tree-sitter ingestor uses), carrying ``file_path``;
* ``node_modules`` targets collapse into one ``EXTERNAL`` node per npm package
  (``npm:<package>``), Node.js built-ins into ``core:<name>`` and unresolvable
  specifiers into ``unresolved:<specifier>``;
* every dependency becomes one ``IMPORTS`` edge per (source, target) pair whose
  ``import_kind`` attribute is ``runtime``, ``dynamic`` or ``type_only`` and whose
  ``circular`` attribute mirrors dependency-cruiser's cycle flag.

All nodes and edges carry ``OBSERVED`` provenance anchored to the payload SHA-256.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any

from archigram.domain import ProvenanceGrade, ProvenanceStamp
from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind, StructuralGraphIR
from archigram.ports.contracts import StructuralIngestorPort

_EXTRACTOR = "dependency-cruiser-json"
_NODE_MODULES = "node_modules/"
_MAX_PATH_CANDIDATE_LEN = 1024

_TYPE_ONLY_MARKERS = frozenset(
    {"type-only", "type-import", "pre-compilation-only", "triple-slash-directive"}
)
_DYNAMIC_MARKERS = frozenset({"dynamic-import"})
_CORE_MARKERS = frozenset({"core"})
_IMPORT_KIND_RANK = {"runtime": 0, "dynamic": 1, "type_only": 2}


class DepcruiseFormatError(ValueError):
    """Raised when a payload is not a well-formed dependency-cruiser JSON result."""


class _Origin(IntEnum):
    """Module origin; lower value wins when two origins map to the same symbol id."""

    LOCAL = 0
    NPM = 1
    CORE = 2
    UNRESOLVED = 3


@dataclass(frozen=True, slots=True)
class _ModuleRef:
    symbol_id: str
    label: str
    origin: _Origin
    file_path: str | None
    package: str | None


@dataclass(slots=True)
class _EdgeAccumulator:
    import_kind: str
    circular: bool
    dependency_types: set[str] = field(default_factory=lambda: set[str]())
    specifiers: set[str] = field(default_factory=lambda: set[str]())


@dataclass(frozen=True, slots=True)
class _DependencyFacts:
    target: _ModuleRef
    import_kind: str
    circular: bool
    dependency_types: tuple[str, ...]
    specifier: str


def looks_like_depcruise_payload(payload: object) -> bool:
    """Heuristically recognize a parsed dependency-cruiser JSON result object."""
    if not isinstance(payload, dict):
        return False
    data: dict[str, Any] = payload  # pyright: ignore[reportUnknownVariableType]
    modules = data.get("modules")
    if not isinstance(modules, list):
        return False
    if "summary" in data:
        return True
    items: list[Any] = modules  # pyright: ignore[reportUnknownVariableType]
    return bool(items) and all(isinstance(m, dict) and "source" in m for m in items)


def _fail(context: str, detail: str) -> DepcruiseFormatError:
    return DepcruiseFormatError(f"Invalid dependency-cruiser JSON at {context}: {detail}")


def _opt_bool(item: dict[str, Any], key: str, context: str) -> bool:
    value = item.get(key, False)
    if not isinstance(value, bool):
        raise _fail(f"{context}.{key}", "expected a boolean")
    return value


def _opt_str_list(item: dict[str, Any], key: str, context: str) -> tuple[str, ...]:
    value = item.get(key, [])
    if not isinstance(value, list):
        raise _fail(f"{context}.{key}", "expected a list of strings")
    entries: list[Any] = value  # pyright: ignore[reportUnknownVariableType]
    if not all(isinstance(v, str) for v in entries):
        raise _fail(f"{context}.{key}", "expected a list of strings")
    return tuple(str(v) for v in entries)


def _opt_str(item: dict[str, Any], key: str, context: str) -> str:
    value = item.get(key, "")
    if not isinstance(value, str):
        raise _fail(f"{context}.{key}", "expected a string")
    return value.strip()


def _as_object(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(context, "expected a JSON object")
    return value  # pyright: ignore[reportUnknownVariableType]


def _normalize_path(raw: str) -> str:
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    while "//" in path:
        path = path.replace("//", "/")
    return path


def _package_from_specifier(specifier: str) -> str:
    parts = [p for p in specifier.split("/") if p]
    if not parts:
        return specifier
    if parts[0].startswith("@") and len(parts) > 1:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _npm_package(path: str) -> str | None:
    index = path.rfind(_NODE_MODULES)
    if index == -1 or (index > 0 and path[index - 1] != "/"):
        return None
    package = _package_from_specifier(path[index + len(_NODE_MODULES) :])
    return package or None


def _external_ref(prefix: str, name: str, origin: _Origin) -> _ModuleRef:
    package = name if origin is _Origin.NPM else None
    return _ModuleRef(f"{prefix}:{name}", name, origin, None, package)


def _classify(path: str, *, core: bool, unresolved: bool, npm_hint: bool) -> _ModuleRef:
    """Map a resolved path (or bare specifier) to its canonical module reference."""
    if core:
        name = path.removeprefix("node:") or path
        return _external_ref("core", name, _Origin.CORE)
    if unresolved:
        return _external_ref("unresolved", path, _Origin.UNRESOLVED)
    package = _npm_package(path)
    if package is None and npm_hint and not path.startswith((".", "/")):
        package = _package_from_specifier(path)
    if package is not None:
        return _external_ref("npm", package, _Origin.NPM)
    return _ModuleRef(path, path, _Origin.LOCAL, path, None)


def _resolve_import_kind(dep: dict[str, Any], dep_types: tuple[str, ...], context: str) -> str:
    type_set = set(dep_types)
    if _opt_bool(dep, "preCompilationOnly", context) or type_set & _TYPE_ONLY_MARKERS:
        return "type_only"
    if _opt_bool(dep, "dynamic", context) or type_set & _DYNAMIC_MARKERS:
        return "dynamic"
    return "runtime"


def _parse_dependency(raw: Any, context: str) -> _DependencyFacts:
    dep = _as_object(raw, context)
    dep_types = _opt_str_list(dep, "dependencyTypes", context)
    specifier = _opt_str(dep, "module", context)
    resolved = _normalize_path(_opt_str(dep, "resolved", context)) or specifier
    if not resolved:
        raise _fail(context, "dependency needs a non-blank 'resolved' or 'module'")
    core = _opt_bool(dep, "coreModule", context) or bool(set(dep_types) & _CORE_MARKERS)
    unresolved = _opt_bool(dep, "couldNotResolve", context)
    npm_hint = any(t.startswith("npm") for t in dep_types)
    target = _classify(resolved, core=core, unresolved=unresolved, npm_hint=npm_hint)
    return _DependencyFacts(
        target=target,
        import_kind=_resolve_import_kind(dep, dep_types, context),
        circular=_opt_bool(dep, "circular", context),
        dependency_types=dep_types,
        specifier=specifier or resolved,
    )


def _parse_module_ref(module: dict[str, Any], context: str) -> _ModuleRef:
    source = _normalize_path(_opt_str(module, "source", context))
    if not source:
        raise _fail(f"{context}.source", "expected a non-blank module path")
    return _classify(
        source,
        core=_opt_bool(module, "coreModule", context),
        unresolved=_opt_bool(module, "couldNotResolve", context),
        npm_hint=False,
    )


class _GraphBuilder:
    """Accumulates canonical module references and merged (source, target) edges."""

    def __init__(self) -> None:
        self.refs: dict[str, _ModuleRef] = {}
        self.edges: dict[tuple[str, str], _EdgeAccumulator] = {}

    def add_ref(self, ref: _ModuleRef) -> None:
        existing = self.refs.get(ref.symbol_id)
        if existing is None or ref.origin < existing.origin:
            self.refs[ref.symbol_id] = ref

    def add_edge(self, source_id: str, facts: _DependencyFacts) -> None:
        self.add_ref(facts.target)
        target_id = facts.target.symbol_id
        if target_id == source_id:
            return
        acc = self.edges.get((source_id, target_id))
        if acc is None:
            acc = _EdgeAccumulator(import_kind=facts.import_kind, circular=facts.circular)
            self.edges[(source_id, target_id)] = acc
        elif _IMPORT_KIND_RANK[facts.import_kind] < _IMPORT_KIND_RANK[acc.import_kind]:
            acc.import_kind = facts.import_kind
        acc.circular = acc.circular or facts.circular
        acc.dependency_types.update(facts.dependency_types)
        acc.specifiers.add(facts.specifier)

    def ingest_module(self, raw: Any, index: int) -> None:
        context = f"modules[{index}]"
        module = _as_object(raw, context)
        ref = _parse_module_ref(module, context)
        self.add_ref(ref)
        deps = module.get("dependencies", [])
        if not isinstance(deps, list):
            raise _fail(f"{context}.dependencies", "expected a list")
        dep_items: list[Any] = deps  # pyright: ignore[reportUnknownVariableType]
        for dep_index, dep in enumerate(dep_items):
            facts = _parse_dependency(dep, f"{context}.dependencies[{dep_index}]")
            self.add_edge(ref.symbol_id, facts)


def _node_attributes(ref: _ModuleRef) -> dict[str, str]:
    attrs = {"origin": ref.origin.name.lower()}
    if ref.file_path is not None:
        attrs["file_path"] = ref.file_path
        suffix = Path(ref.file_path).suffix.lower()
        if suffix:
            attrs["extension"] = suffix
    if ref.package is not None:
        attrs["package"] = ref.package
    return attrs


def _build_nodes(refs: dict[str, _ModuleRef], input_sha256: str) -> dict[str, IRNode]:
    nodes: dict[str, IRNode] = {}
    for symbol_id in sorted(refs):
        ref = refs[symbol_id]
        nodes[symbol_id] = IRNode(
            symbol_id=symbol_id,
            label=ref.label,
            kind=NodeKind.MODULE if ref.origin is _Origin.LOCAL else NodeKind.EXTERNAL,
            attributes=_node_attributes(ref),
            provenance=ProvenanceStamp(
                grade=ProvenanceGrade.OBSERVED,
                extractor=_EXTRACTOR,
                input_sha256=input_sha256,
                file_path=ref.file_path,
            ),
        )
    return nodes


def _edge_id(source: str, target: str) -> str:
    digest = hashlib.sha256(f"{source}\x00{target}".encode()).hexdigest()[:16]
    return f"depcruise_edge_{digest}"


def _build_edges(builder: _GraphBuilder, input_sha256: str) -> tuple[IREdge, ...]:
    edges: list[IREdge] = []
    for source, target in sorted(builder.edges):
        acc = builder.edges[(source, target)]
        attributes = {
            "circular": "true" if acc.circular else "false",
            "dependency_types": ",".join(sorted(acc.dependency_types)),
            "import_kind": acc.import_kind,
            "module_specifiers": ",".join(sorted(acc.specifiers)),
        }
        edges.append(
            IREdge(
                edge_id=_edge_id(source, target),
                source=source,
                target=target,
                relation=EdgeRelation.IMPORTS,
                attributes=attributes,
                provenance=ProvenanceStamp(
                    grade=ProvenanceGrade.OBSERVED,
                    extractor=_EXTRACTOR,
                    input_sha256=input_sha256,
                    file_path=builder.refs[source].file_path,
                ),
            )
        )
    return tuple(edges)


def _read_payload_bytes(source: Path | str | bytes) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, Path):
        return source.read_bytes()
    stripped = source.lstrip()
    if (
        stripped
        and not stripped.startswith(("{", "["))
        and "\n" not in source
        and len(source) <= _MAX_PATH_CANDIDATE_LEN
    ):
        candidate = Path(source)
        try:
            if candidate.is_file():
                return candidate.read_bytes()
        except (OSError, ValueError):
            pass
    return source.encode("utf-8")


def _decode_root(raw: bytes) -> dict[str, Any]:
    try:
        payload: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        msg = f"Invalid dependency-cruiser JSON payload: {exc}"
        raise DepcruiseFormatError(msg) from exc
    root = _as_object(payload, "$")
    modules = root.get("modules")
    if not isinstance(modules, list):
        raise _fail("$.modules", "expected a list of module objects")
    return root


class DepcruiseStructuralIngestor(StructuralIngestorPort):
    """Ingest `depcruise --output-type json` results into a StructuralGraphIR."""

    source_format: str = "depcruise"

    @property
    def extractor_name(self) -> str:
        """Canonical extractor identifier recorded in OBSERVED provenance stamps."""
        return _EXTRACTOR

    def ingest(self, source: Path | str | bytes) -> StructuralGraphIR:
        """Parse a dependency-cruiser JSON payload (path, text or bytes) into Canonical IR."""
        raw = _read_payload_bytes(source)
        root = _decode_root(raw)
        input_sha256 = hashlib.sha256(raw).hexdigest()

        builder = _GraphBuilder()
        modules: list[Any] = root["modules"]
        for index, module in enumerate(modules):
            builder.ingest_module(module, index)

        return StructuralGraphIR(
            graph_id="depcruise_graph",
            nodes=_build_nodes(builder.refs, input_sha256),
            edges=_build_edges(builder, input_sha256),
            metadata={
                "source_format": self.source_format,
                "module_count": str(len(builder.refs)),
                "edge_count": str(len(builder.edges)),
            },
        )
