"""Language-ecosystem DOT profiles: cargo-modules, cargo-depgraph, jdeps, Go tools, pydeps."""

from __future__ import annotations

import re

from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind
from archigram.features.ingest_dot.profile_engine import (
    EdgeClass,
    NodeClass,
    ProfileContext,
    ProfileRules,
)

_IMPORTS = EdgeClass(EdgeRelation.IMPORTS)


def _same_id(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    return (node.symbol_id,)


def _imports_edge(_edge: IREdge) -> EdgeClass:
    return _IMPORTS


def _dotted_parent(symbol_id: str) -> str | None:
    head, sep, _ = symbol_id.rpartition(".")
    return head if sep and head else None


def _slash_parent(symbol_id: str) -> str | None:
    head, sep, _ = symbol_id.rpartition("/")
    return head if sep and head else None


def _last_segment(symbol_id: str, separator: str = ".") -> str:
    return symbol_id.rsplit(separator, 1)[-1] or symbol_id


# --------------------------------------------------------------------------- cargo-modules

_CARGO_LABEL_RE = re.compile(
    r"^\{?\s*(?:<\w+>\s*)?(?P<head>[^|{}]*?)\s*\|\s*(?:<\w+>\s*)?(?P<path>[^|{}]*?)\s*\}?$"
)
_CARGO_KINDS: dict[str, NodeKind] = {
    "crate": NodeKind.PACKAGE,
    "mod": NodeKind.MODULE,
    "struct": NodeKind.CLASS,
    "union": NodeKind.CLASS,
    "enum": NodeKind.ENUM,
    "trait": NodeKind.INTERFACE,
    "fn": NodeKind.FUNCTION,
    "type": NodeKind.COMPONENT,
    "const": NodeKind.COMPONENT,
    "static": NodeKind.COMPONENT,
    "macro": NodeKind.COMPONENT,
}


def _cargo_modules_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    return (node.symbol_id.replace("::", "."),)


def _cargo_modules_node(cid: str, node: IRNode) -> NodeClass:
    match = _CARGO_LABEL_RE.match(node.label)
    tokens = match.group("head").split() if match else []
    rust_kind = next((tok for tok in reversed(tokens) if tok in _CARGO_KINDS), "mod")
    visibility = tokens[0] if tokens and tokens[0].startswith("pub") else "private"
    return NodeClass(
        label=_last_segment(cid),
        kind=_CARGO_KINDS[rust_kind],
        attrs={"_rust_kind": rust_kind, "_visibility": visibility},
    )


def _cargo_modules_edge(edge: IREdge) -> EdgeClass | None:
    label = edge.attributes.get("label", "").strip().lower()
    if label == "owns":
        return None  # containment is carried by the hierarchical `a.b.c` canonical IDs
    if label == "uses":
        return EdgeClass(EdgeRelation.IMPORTS, attrs={"_rust_edge": "uses"})
    return EdgeClass(edge.relation, edge.sync_kind)


CARGO_MODULES_RULES = ProfileRules(
    name="cargo-modules",
    canonical_ids=_cargo_modules_ids,
    classify_node=_cargo_modules_node,
    classify_edge=_cargo_modules_edge,
    logical_parent=_dotted_parent,
)


# --------------------------------------------------------------------------- cargo-depgraph


def _cargo_depgraph_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    parts = node.label.split()
    if not parts:
        return (node.symbol_id,)
    return (f"{parts[0]}@{parts[1]}" if len(parts) > 1 else parts[0],)


def _cargo_depgraph_node(cid: str, node: IRNode) -> NodeClass:
    name = cid.split("@", 1)[0]
    if node.attributes.get("shape", "").lower() in {"box", "rect", "rectangle"}:
        return NodeClass(name, NodeKind.PACKAGE, {"_workspace_member": "true"})
    return NodeClass(name, NodeKind.EXTERNAL, {"_workspace_member": "false"})


def _cargo_depgraph_edge(edge: IREdge) -> EdgeClass:
    color = edge.attributes.get("color", "").lower()
    style = edge.attributes.get("style", "").lower()
    if color.startswith("blue"):
        dep_kind = "dev"
    elif color.startswith("green"):
        dep_kind = "build"
    else:
        dep_kind = "normal"
    optional = "true" if style in {"dashed", "dotted"} else "false"
    return EdgeClass(EdgeRelation.IMPORTS, attrs={"_dep_kind": dep_kind, "_optional": optional})


CARGO_DEPGRAPH_RULES = ProfileRules(
    name="cargo-depgraph",
    canonical_ids=_cargo_depgraph_ids,
    classify_node=_cargo_depgraph_node,
    classify_edge=_cargo_depgraph_edge,
)


# --------------------------------------------------------------------------- jdeps

_JDEPS_TARGET_RE = re.compile(r"^(?P<name>\S+)\s+\((?P<container>[^()]*)\)$")
_JDEPS_ROOT_GRAPHS = frozenset({"summary", "default", ""})
_JDK_PREFIXES = ("java.", "jdk.", "javafx.")


def _jdeps_ids(node: IRNode, ctx: ProfileContext) -> tuple[str, ...]:
    match = _JDEPS_TARGET_RE.match(node.symbol_id)
    if match:
        container = match.group("container").strip()
        container = "unresolved" if container in {"not found", ""} else container
        return (f"{container}/{match.group('name')}",)
    if ctx.graph_id in _JDEPS_ROOT_GRAPHS or "/" in node.symbol_id:
        return (node.symbol_id,)
    return (f"{ctx.graph_id}/{node.symbol_id}",)


def _jdeps_container(cid: str) -> NodeClass:
    external = cid == "unresolved" or cid.startswith(_JDK_PREFIXES)
    return NodeClass(cid, NodeKind.EXTERNAL if external else NodeKind.CONTAINER)


def _is_java_class(dotted: str) -> bool:
    return _last_segment(dotted)[:1].isupper()


def _jdeps_class(cid: str) -> NodeClass:
    container, sep, rest = cid.partition("/")
    if not sep:
        return _jdeps_container(container)
    if _is_java_class(rest):
        return NodeClass(_last_segment(rest), NodeKind.CLASS, {"_jvm_container": container})
    return NodeClass(rest, NodeKind.PACKAGE, {"_jvm_container": container})


def _jdeps_parent(cid: str) -> str | None:
    container, sep, rest = cid.partition("/")
    if not sep:
        return None
    if "." in rest and _is_java_class(rest):
        return f"{container}/{rest.rsplit('.', 1)[0]}"
    return container


def _jdeps_node(cid: str, _node: IRNode) -> NodeClass:
    return _jdeps_class(cid)


def _jdeps_synthesize(cid: str) -> NodeClass | None:
    return _jdeps_class(cid) if cid else None


JDEPS_RULES = ProfileRules(
    name="jdeps",
    canonical_ids=_jdeps_ids,
    classify_node=_jdeps_node,
    classify_edge=_imports_edge,
    logical_parent=_jdeps_parent,
    synthesize=_jdeps_synthesize,
)


# --------------------------------------------------------------------------- godepgraph

_GO_STD_COLORS = frozenset({"palegreen"})


def _godepgraph_node(cid: str, node: IRNode) -> NodeClass:
    label = node.label if node.label != node.symbol_id else cid
    if node.attributes.get("color", "").lower() in _GO_STD_COLORS:
        return NodeClass(label, NodeKind.EXTERNAL, {"_go_std": "true"})
    return NodeClass(label, NodeKind.PACKAGE, {"_go_std": "false"})


GODEPGRAPH_RULES = ProfileRules(
    name="godepgraph",
    canonical_ids=_same_id,
    classify_node=_godepgraph_node,
    classify_edge=_imports_edge,
    logical_parent=_slash_parent,
)


# --------------------------------------------------------------------------- go-callvis

_GO_METHOD_RE = re.compile(r"^\(\*?(?P<recv>[^()]+)\)\.(?P<name>.+)$")
_FOCUS_URL_RE = re.compile(r"[?&]f=(?P<pkg>[^&]+)")


def _go_callvis_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    raw = node.symbol_id
    if raw.startswith("cluster_"):
        body = raw.removeprefix("cluster_")
        if body == "focus":
            url_match = _FOCUS_URL_RE.search(node.attributes.get("URL", ""))
            body = url_match.group("pkg") if url_match else node.label
        return (body.lstrip("*"),)
    method = _GO_METHOD_RE.match(raw)
    return (f"{method.group('recv')}.{method.group('name')}",) if method else (raw,)


def _go_callvis_node(_cid: str, node: IRNode) -> NodeClass:
    raw = node.symbol_id
    if raw.startswith("cluster_"):
        is_type = node.label.startswith("(") or raw.startswith("cluster_*")
        return NodeClass(node.label, NodeKind.CLASS if is_type else NodeKind.PACKAGE)
    attrs = {"_go_method": "true" if _GO_METHOD_RE.match(raw) else "false"}
    return NodeClass(node.label, NodeKind.FUNCTION, attrs)


def _go_callvis_edge(edge: IREdge) -> EdgeClass:
    arrowhead = edge.attributes.get("arrowhead", "").lower()
    style = edge.attributes.get("style", "").lower()
    if arrowhead == "normalnoneodot":
        return EdgeClass(EdgeRelation.ASYNC_SPAWN, attrs={"_go_call": "go"})
    if arrowhead == "normalnoneodiamond":
        return EdgeClass(EdgeRelation.CALLS, attrs={"_go_call": "defer"})
    if "dashed" in style:
        return EdgeClass(EdgeRelation.CALLS, attrs={"_go_call": "dynamic"})
    return EdgeClass(EdgeRelation.CALLS, attrs={"_go_call": "static"})


GO_CALLVIS_RULES = ProfileRules(
    name="go-callvis",
    canonical_ids=_go_callvis_ids,
    classify_node=_go_callvis_node,
    classify_edge=_go_callvis_edge,
)


# --------------------------------------------------------------------------- pydeps


def _pydeps_clean(label: str) -> str:
    return label.replace("\\n", "").replace("\n", "").replace("\\.", ".").replace(" ", "")


def _pydeps_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    raw = node.symbol_id
    if node.label != raw:
        return (_pydeps_clean(node.label),)
    return (raw.removeprefix("cluster_"),)


def _pydeps_node(cid: str, node: IRNode) -> NodeClass:
    is_cluster = node.symbol_id.startswith("cluster_")
    return NodeClass(cid, NodeKind.PACKAGE if is_cluster else NodeKind.MODULE)


PYDEPS_RULES = ProfileRules(
    name="pydeps",
    canonical_ids=_pydeps_ids,
    classify_node=_pydeps_node,
    classify_edge=_imports_edge,
    logical_parent=_dotted_parent,
)
