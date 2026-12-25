"""Build/infrastructure DOT profiles: CMake `--graphviz`, `terraform graph`, Bazel query graphs."""

from __future__ import annotations

import re

from archigram.domain.ir import EdgeRelation, IREdge, IRNode, NodeKind
from archigram.features.ingest_dot.profile_engine import (
    EdgeClass,
    NodeClass,
    ProfileContext,
    ProfileRules,
)

# --------------------------------------------------------------------------- cmake --graphviz

_CMAKE_SHAPES: dict[str, tuple[NodeKind, str]] = {
    "egg": (NodeKind.COMPONENT, "executable"),
    "octagon": (NodeKind.PACKAGE, "static_library"),
    "doubleoctagon": (NodeKind.PACKAGE, "shared_library"),
    "tripleoctagon": (NodeKind.PACKAGE, "module_library"),
    "pentagon": (NodeKind.INTERFACE, "interface_library"),
    "hexagon": (NodeKind.PACKAGE, "object_library"),
    "box": (NodeKind.PACKAGE, "object_library"),
    "septagon": (NodeKind.EXTERNAL, "unknown_library"),
    "ellipse": (NodeKind.COMPONENT, "custom_target"),
}
_CMAKE_SCOPES: dict[str, str] = {"dashed": "INTERFACE", "dotted": "PRIVATE"}


def _cmake_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    raw = node.symbol_id
    if raw.startswith(("clusterLegend", "legendNode")):
        return ()
    name = node.label if node.label != raw else raw
    return (name.replace("::", "."),)


def _cmake_node(cid: str, node: IRNode) -> NodeClass:
    shape = node.attributes.get("shape", "").lower()
    kind, target_type = _CMAKE_SHAPES.get(shape, (NodeKind.COMPONENT, "target"))
    label = node.label if node.label != node.symbol_id else cid
    return NodeClass(label, kind, {"_cmake_target_type": target_type})


def _cmake_edge(edge: IREdge) -> EdgeClass:
    style = edge.attributes.get("style", "").lower()
    scope = next((v for k, v in _CMAKE_SCOPES.items() if k in style), "PUBLIC")
    return EdgeClass(EdgeRelation.IMPORTS, attrs={"_link_scope": scope})


CMAKE_RULES = ProfileRules(
    name="cmake",
    canonical_ids=_cmake_ids,
    classify_node=_cmake_node,
    classify_edge=_cmake_edge,
)


# --------------------------------------------------------------------------- terraform graph

_TF_SUFFIX_RE = re.compile(
    r"\s+\((?:expand|close|EachMode fixup|prepare state|orphan|destroy|destroy deposed \w+)\)$"
)
_TF_PROVIDER_RE = re.compile(
    r'^provider\["(?:[^"]*/)?(?P<ns>[^"/]+)/(?P<name>[^"/]+)"\](?P<alias>\.[\w-]+)?$'
)
_TF_DROPPED = frozenset({"", "root"})
_TF_KINDS: dict[str, tuple[NodeKind, str]] = {
    "provider": (NodeKind.EXTERNAL, "provider"),
    "data": (NodeKind.EXTERNAL, "data"),
    "var": (NodeKind.INTERFACE, "variable"),
    "output": (NodeKind.INTERFACE, "output"),
    "local": (NodeKind.COMPONENT, "local"),
}


def _tf_split(address: str) -> tuple[str, str]:
    """Split a Terraform address into `(module_path, remainder)`."""
    parts = address.split(".")
    idx = 0
    while idx + 1 < len(parts) and parts[idx] == "module":
        idx += 2
    return ".".join(parts[:idx]), ".".join(parts[idx:])


def _tf_address(raw: str) -> str:
    address = _TF_SUFFIX_RE.sub("", raw.removeprefix("cluster_").removeprefix("[root] ")).strip()
    provider = _TF_PROVIDER_RE.match(address)
    if provider:
        alias = provider.group("alias") or ""
        return f"provider.{provider.group('ns')}/{provider.group('name')}{alias}"
    return address


def _terraform_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    # `(close)` nodes are teardown bookkeeping; their edges point backwards (provider ->
    # resource) and would fold into a fake cycle with the provider they close.
    if node.symbol_id.endswith(" (close)"):
        return ()
    address = _tf_address(node.symbol_id)
    if address in _TF_DROPPED or address.startswith("meta."):
        return ()
    return (address,)


def _terraform_class(cid: str) -> NodeClass:
    _, remainder = _tf_split(cid)
    if not remainder:
        return NodeClass(cid, NodeKind.MODULE, {"_tf_kind": "module"})
    head = remainder.split(".", 1)[0]
    kind, tf_kind = _TF_KINDS.get(head, (NodeKind.COMPONENT, "resource"))
    return NodeClass(remainder, kind, {"_tf_kind": tf_kind})


def _terraform_node(cid: str, _node: IRNode) -> NodeClass:
    return _terraform_class(cid)


def _terraform_parent(cid: str) -> str | None:
    module_path, remainder = _tf_split(cid)
    if remainder:
        return module_path or None
    return ".".join(module_path.split(".")[:-2]) or None


def _terraform_synthesize(cid: str) -> NodeClass | None:
    _, remainder = _tf_split(cid)
    return None if remainder else _terraform_class(cid)


def _terraform_edge(_edge: IREdge) -> EdgeClass:
    return EdgeClass(EdgeRelation.IMPORTS, attrs={"_tf_edge": "depends_on"})


TERRAFORM_RULES = ProfileRules(
    name="terraform",
    canonical_ids=_terraform_ids,
    classify_node=_terraform_node,
    classify_edge=_terraform_edge,
    logical_parent=_terraform_parent,
    synthesize=_terraform_synthesize,
)


# --------------------------------------------------------------------------- bazel query

_BAZEL_FACTOR_RE = re.compile(r"\\n|\n")


def _bazel_canonical(label: str) -> str:
    """`//a/b:c` -> `a/b:c`, `//a/b` -> `a/b:b`, `@repo//a:c` -> `@repo/a:c`."""
    text = label.strip()
    repo, sep, rest = text.partition("//")
    if not sep:
        return text
    package, colon, target = rest.partition(":")
    if not colon:
        target = package.rsplit("/", 1)[-1]
    repo_name = repo.lstrip("@")
    prefix = f"@{repo_name}" if repo_name else ""
    if prefix and package:
        prefix = f"{prefix}/"
    return f"{prefix}{package}:{target}" if target else text


def _bazel_ids(node: IRNode, _ctx: ProfileContext) -> tuple[str, ...]:
    return tuple(_bazel_canonical(part) for part in _BAZEL_FACTOR_RE.split(node.symbol_id))


def _bazel_node(cid: str, _node: IRNode) -> NodeClass:
    package, _, target = cid.rpartition(":")
    external = cid.startswith("@")
    return NodeClass(
        target or cid,
        NodeKind.EXTERNAL if external else NodeKind.COMPONENT,
        {"_bazel_package": package},
    )


def _bazel_parent(cid: str) -> str | None:
    package, colon, _ = cid.rpartition(":")
    return package if colon and package else None


def _bazel_synthesize(cid: str) -> NodeClass | None:
    return None if ":" in cid else NodeClass(cid, NodeKind.PACKAGE, {"_bazel_package": cid})


def _bazel_edge(_edge: IREdge) -> EdgeClass:
    return EdgeClass(EdgeRelation.IMPORTS, attrs={"_bazel_edge": "deps"})


BAZEL_RULES = ProfileRules(
    name="bazel",
    canonical_ids=_bazel_ids,
    classify_node=_bazel_node,
    classify_edge=_bazel_edge,
    logical_parent=_bazel_parent,
    synthesize=_bazel_synthesize,
)
