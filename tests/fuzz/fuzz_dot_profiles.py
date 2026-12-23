"""Hypothesis fuzz suite for tool-aware DOT normalizer profiles (cargo, jdeps, go, infra).

Realistic snippets of each tool's DOT output are used as *seeds* inside strategies: names,
sizes, edge styles and statement order are drawn by Hypothesis, while the surrounding
syntax mirrors what the real generators emit.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hypothesis import given, settings
from hypothesis import strategies as st

from archigram.domain.ir import EdgeRelation, NodeKind, StructuralGraphIR
from archigram.features.ingest_dot import (
    DotProfile,
    DotStructuralIngestor,
    apply_dot_profile,
    detect_dot_profile,
)

_IDENT = st.from_regex(r"^[a-z][a-z0-9]{1,6}$", fullmatch=True)
_TYPE = st.from_regex(r"^[A-Z][a-z]{1,6}$", fullmatch=True)
_EdgeKey = tuple[str, str, EdgeRelation]
_TOOL_PROFILES = [p for p in DotProfile if p not in {DotProfile.AUTO, DotProfile.GENERIC}]


@dataclass
class _ToolSample:
    """Rendered tool DOT output plus the canonical facts a correct profile must recover."""

    profile: DotProfile
    header: list[str]
    body: list[str]
    footer: list[str] = field(default_factory=lambda: ["}"])
    nodes: dict[str, NodeKind] = field(default_factory=dict)
    parents: dict[str, str | None] = field(default_factory=dict)
    edges: set[_EdgeKey] = field(default_factory=set)
    absent: set[str] = field(default_factory=set)

    def render(self, body: list[str] | None = None) -> str:
        return "\n".join([*self.header, *(body if body is not None else self.body), *self.footer])


def _unique(draw: st.DrawFn, elements: st.SearchStrategy[str], lo: int, hi: int) -> list[str]:
    return draw(st.lists(elements, min_size=lo, max_size=hi, unique=True))


def _pairs(draw: st.DrawFn, items: list[str], hi: int = 8) -> list[tuple[str, str]]:
    pair = st.tuples(st.sampled_from(items), st.sampled_from(items))
    return draw(st.lists(pair, min_size=1, max_size=hi))


def _cargo_modules(draw: st.DrawFn) -> _ToolSample:
    crate = draw(_IDENT)
    sample = _ToolSample(
        DotProfile.CARGO_MODULES,
        ["digraph {", f'    graph [label="{crate}", labelloc=t, pad=0.4];'],
        [f'    "{crate}" [label="crate|{crate}", fillcolor="#5397c8"]; // "crate" node'],
    )
    sample.nodes[crate] = NodeKind.PACKAGE
    items: list[str] = []
    kinds = {"struct": NodeKind.CLASS, "enum": NodeKind.ENUM, "trait": NodeKind.INTERFACE}
    for mod in _unique(draw, _IDENT, 1, 3):
        vis = draw(st.sampled_from(["pub", "pub(crate)", "pub(self)"]))
        sample.body.append(f'    "{crate}::{mod}" [label="{vis} mod|{mod}"]; // "mod" node')
        sample.body.append(
            f'    "{crate}" -> "{crate}::{mod}" [label="owns", style="solid"] [constraint=true];'
        )
        sample.nodes[f"{crate}.{mod}"] = NodeKind.MODULE
        sample.parents[f"{crate}.{mod}"] = crate
        for item in _unique(draw, _TYPE, 1, 3):
            rust_kind = draw(st.sampled_from(sorted(kinds)))
            raw = f"{crate}::{mod}::{item}"
            sample.body.append(f'    "{raw}" [label="pub {rust_kind}|{mod}::{item}"];')
            sample.body.append(f'    "{crate}::{mod}" -> "{raw}" [label="owns"] [constraint=true];')
            sample.nodes[f"{crate}.{mod}.{item}"] = kinds[rust_kind]
            sample.parents[f"{crate}.{mod}.{item}"] = f"{crate}.{mod}"
            items.append(raw)
    for src, dst in _pairs(draw, items):
        sample.body.append(
            f'    "{src}" -> "{dst}" [label="uses", style="dashed"] [constraint=false];'
        )
        sample.edges.add((src.replace("::", "."), dst.replace("::", "."), EdgeRelation.IMPORTS))
    return sample


def _cargo_depgraph(draw: st.DrawFn) -> _ToolSample:
    sample = _ToolSample(DotProfile.CARGO_DEPGRAPH, ["digraph {"], [])
    names = _unique(draw, _IDENT, 2, 6)
    canon: list[str] = []
    for idx, name in enumerate(names):
        member = idx == 0 or draw(st.booleans())
        version = draw(st.sampled_from(["", " 1.0.2", " 0.4.18"]))
        shape = " shape = box" if member else ""
        sample.body.append(f'    {idx} [ label = "{name}{version}"{shape} ]')
        cid = f"{name}@{version.strip()}" if version else name
        sample.nodes[cid] = NodeKind.PACKAGE if member else NodeKind.EXTERNAL
        canon.append(cid)
    for src, dst in _pairs(draw, [str(i) for i in range(len(names))]):
        color = draw(st.sampled_from(["", " color = blue", " color = green3"]))
        sample.body.append(f"    {src} -> {dst} [{color} ]")
        sample.edges.add((canon[int(src)], canon[int(dst)], EdgeRelation.IMPORTS))
    return sample


def _jdeps(draw: st.DrawFn) -> _ToolSample:
    archive = f"{draw(_IDENT)}.jar"
    sample = _ToolSample(
        DotProfile.JDEPS, [f'digraph "{archive}" {{', f"    // Path: {archive}"], []
    )
    sources = [f"com.{p}" for p in _unique(draw, _IDENT, 1, 3)]
    targets = [
        "java.lang (java.base)",
        "java.sql (java.sql)",
        "org.dep (lib.jar)",
        "x.y (not found)",
    ]
    containers = {"java.base": NodeKind.EXTERNAL, "java.sql": NodeKind.EXTERNAL}
    containers |= {"lib.jar": NodeKind.CONTAINER, "unresolved": NodeKind.EXTERNAL}
    canon = {
        "java.lang (java.base)": "java.base/java.lang",
        "java.sql (java.sql)": "java.sql/java.sql",
    }
    canon |= {"org.dep (lib.jar)": "lib.jar/org.dep", "x.y (not found)": "unresolved/x.y"}
    for src in sources:
        cls = draw(st.sampled_from(["", ".Main", ".Util"]))
        dst = draw(st.sampled_from(targets))
        sample.body.append(f'   "{src}{cls}"{" " * draw(st.integers(1, 30))}-> "{dst}";')
        src_id = f"{archive}/{src}{cls}"
        sample.nodes[src_id] = NodeKind.CLASS if cls else NodeKind.PACKAGE
        sample.parents[src_id] = f"{archive}/{src}" if cls else archive
        sample.nodes[canon[dst]] = NodeKind.PACKAGE
        sample.nodes[canon[dst].split("/")[0]] = containers[canon[dst].split("/")[0]]
        sample.edges.add((src_id, canon[dst], EdgeRelation.IMPORTS))
    sample.nodes[archive] = NodeKind.CONTAINER
    return sample


def _godepgraph(draw: st.DrawFn) -> _ToolSample:
    org = draw(_IDENT)
    header = ["digraph godep {", "splines=ortho", "nodesep=0.4", "ranksep=0.8"]
    header += ['node [shape="box",style="rounded,filled"]', 'edge [arrowsize="0.5"]']
    sample = _ToolSample(DotProfile.GODEPGRAPH, header, [])
    pkgs = [f"github.com/{org}/{p}" for p in _unique(draw, _IDENT, 1, 4)]
    std = draw(st.lists(st.sampled_from(["fmt", "net/http", "os", "io"]), min_size=1, unique=True))
    for pkg in [*pkgs, *std]:
        color = "palegreen" if pkg in std else "paleturquoise"
        url = f"https://godoc.org/{pkg}"
        sample.body.append(f'"{pkg}" [label="{pkg}" color="{color}" URL="{url}" target="_blank"];')
        sample.nodes[pkg] = NodeKind.EXTERNAL if pkg in std else NodeKind.PACKAGE
    for src, dst in _pairs(draw, pkgs + std):
        sample.body.append(f'"{src}" -> "{dst}";')
        sample.edges.add((src, dst, EdgeRelation.IMPORTS))
    return sample


def _go_callvis(draw: st.DrawFn) -> _ToolSample:
    root = f"github.com/{draw(_IDENT)}/app"
    header = ["digraph gocallvis {", f'    label="{root}";', "    rankdir=LR;"]
    sample = _ToolSample(DotProfile.GO_CALLVIS, header, [])
    typ = draw(_TYPE)
    funcs = [f"{root}.{f}" for f in _unique(draw, _IDENT, 1, 3)]
    methods = [f"(*{root}.{typ}).{m}" for m in _unique(draw, _TYPE, 1, 2)]
    block = [f'    subgraph "cluster_focus" {{ label="main"; URL="/?f={root}";']
    block.extend(f'        "{fn}" [ label="{fn.rsplit(".", 1)[1]}" ]' for fn in funcs)
    block.append(f'        subgraph "cluster_*{root}.{typ}" {{ label="(*{typ})";')
    block.extend(f'            "{m}" [ label="{m.rsplit(".", 1)[1]}" ]' for m in methods)
    sample.body.append("\n".join([*block, "        }", "    }"]))
    sample.nodes |= {root: NodeKind.PACKAGE, f"{root}.{typ}": NodeKind.CLASS}
    sample.nodes |= {fn: NodeKind.FUNCTION for fn in funcs}
    canon = {m: f"{root}.{typ}.{m.rsplit('.', 1)[1]}" for m in methods}
    for m in methods:
        sample.nodes[canon[m]] = NodeKind.FUNCTION
        sample.parents[canon[m]] = f"{root}.{typ}"
    styles = [
        ("", EdgeRelation.CALLS),
        (' style="dashed"', EdgeRelation.CALLS),
        (' arrowhead="normalnoneodot"', EdgeRelation.ASYNC_SPAWN),
    ]
    for src, dst in _pairs(draw, funcs + methods):
        attrs, relation = draw(st.sampled_from(styles))
        sample.body.append(f'    "{src}" -> "{dst}" [ color="saddlebrown"{attrs} ]')
        sample.edges.add((canon.get(src, src), canon.get(dst, dst), relation))
    return sample


def _pydeps(draw: st.DrawFn) -> _ToolSample:
    header = ["digraph G {", "    concentrate = true;", "", "    rankdir = TB;"]
    header.append('    node [style=filled,fillcolor="#ffffff",fontcolor="#000000",fontsize=10];')
    sample = _ToolSample(DotProfile.PYDEPS, header, [])
    top = draw(_IDENT)
    mods = [top, *(f"{top}.{m}" for m in _unique(draw, _IDENT, 1, 4))]
    for mod in mods:
        sep = draw(st.sampled_from(["\\.", "\\.\\n"]))
        label = mod.replace(".", sep)
        sample.body.append(f'    {mod.replace(".", "_")} [fillcolor="#c04040",label="{label}"];')
        sample.nodes[mod] = NodeKind.MODULE
        sample.parents[mod] = top if mod != top else None
    for src, dst in _pairs(draw, mods):
        sample.body.append(f"    {src.replace('.', '_')} -> {dst.replace('.', '_')};")
        sample.edges.add((src, dst, EdgeRelation.IMPORTS))
    return sample


def _cmake(draw: st.DrawFn) -> _ToolSample:
    header = [f'digraph "{draw(_IDENT)}" {{', 'node [ fontsize = "12" ];']
    header += [
        'subgraph clusterLegend { label = "Legend";',
        '  "legendNode0" [ label = "Executable", shape = egg ];',
        '  "legendNode1" [ label = "Static Library", shape = octagon ];',
        '  "legendNode0" -> "legendNode1" [ style = dotted ];',
        "}",
    ]
    sample = _ToolSample(DotProfile.CMAKE, header, [], absent={"Executable", "clusterLegend"})
    shapes = {
        "egg": NodeKind.COMPONENT,
        "octagon": NodeKind.PACKAGE,
        "pentagon": NodeKind.INTERFACE,
    }
    names = _unique(draw, _IDENT, 2, 5)
    for idx, name in enumerate(names):
        label = f"{name}::{name}" if draw(st.booleans()) else name
        shape = draw(st.sampled_from(sorted(shapes)))
        sample.body.append(f'    "node{idx}" [ label = "{label}", shape = {shape} ];')
        sample.nodes[label.replace("::", ".")] = shapes[shape]
        names[idx] = label.replace("::", ".")
    for src, dst in _pairs(draw, [str(i) for i in range(len(names))]):
        style = draw(st.sampled_from(["", " [ style = dotted ]", " [ style = dashed ]"]))
        sample.body.append(f'    "node{src}" -> "node{dst}"{style} // a -> b')
        sample.edges.add((names[int(src)], names[int(dst)], EdgeRelation.IMPORTS))
    return sample


def _terraform(draw: st.DrawFn) -> _ToolSample:
    header = ["digraph {", '\tcompound = "true"', '\tnewrank = "true"', '\tsubgraph "root" {']
    footer = ["\t}", "}"]
    absent = {"root", "meta.count-boundary"}
    sample = _ToolSample(DotProfile.TERRAFORM, header, [], footer, absent=absent)
    provider = r"provider[\"registry.terraform.io/hashicorp/aws\"]"
    sample.nodes["provider.hashicorp/aws"] = NodeKind.EXTERNAL
    sample.body.append(f'\t\t"[root] {provider}" [label = "{provider}", shape = "diamond"]')
    sample.body.append(f'\t\t"[root] {provider} (close)" -> "[root] {provider}"')
    module = f"module.{draw(_IDENT)}"
    addresses: list[str] = []
    for name in _unique(draw, _IDENT, 1, 4):
        addr = f"{module}.aws_vpc.{name}" if draw(st.booleans()) else f"aws_instance.{name}"
        suffix = draw(st.sampled_from(["", " (expand)"]))
        sample.body.append(f'\t\t"[root] {addr}{suffix}" [label = "{addr}", shape = "box"]')
        sample.body.append(f'\t\t"[root] {addr}{suffix}" -> "[root] {provider}"')
        sample.body.append(f'\t\t"[root] root" -> "[root] {addr}{suffix}"')
        sample.nodes[addr] = NodeKind.COMPONENT
        in_module = addr.startswith(f"{module}.")
        sample.parents[addr] = module if in_module else None
        if in_module:
            sample.nodes[module] = NodeKind.MODULE
        sample.edges.add((addr, "provider.hashicorp/aws", EdgeRelation.IMPORTS))
        addresses.append(f"{addr}{suffix}")
    sample.body.append(
        f'\t\t"[root] meta.count-boundary (EachMode fixup)" -> "[root] {addresses[0]}"'
    )
    return sample


def _bazel(draw: st.DrawFn) -> _ToolSample:
    sample = _ToolSample(DotProfile.BAZEL, ["digraph mygraph {", "  node [shape=box];"], [])
    pkg = "/".join(_unique(draw, _IDENT, 1, 3))
    targets = [f"//{pkg}:{t}" for t in _unique(draw, _IDENT, 2, 4)]
    external = f"@{draw(_IDENT)}//:{draw(_IDENT)}"
    factored = "\\n".join(targets[1:])
    sample.body += [f'  "{targets[0]}"', f'  "{targets[0]}" -> "{factored}"']
    sample.body += [f'  "{factored}" -> "{external}"', f'  "{external}"']
    ext_id = external.replace("//:", ":")
    sample.nodes |= {pkg: NodeKind.PACKAGE, ext_id: NodeKind.EXTERNAL}
    for target in targets:
        cid = target.removeprefix("//")
        sample.nodes[cid] = NodeKind.COMPONENT
        sample.parents[cid] = pkg
    for target in targets[1:]:
        cid = target.removeprefix("//")
        sample.edges.add((targets[0].removeprefix("//"), cid, EdgeRelation.IMPORTS))
        sample.edges.add((cid, ext_id, EdgeRelation.IMPORTS))
    return sample


_BUILDERS = {
    DotProfile.CARGO_MODULES: _cargo_modules,
    DotProfile.CARGO_DEPGRAPH: _cargo_depgraph,
    DotProfile.JDEPS: _jdeps,
    DotProfile.GODEPGRAPH: _godepgraph,
    DotProfile.GO_CALLVIS: _go_callvis,
    DotProfile.PYDEPS: _pydeps,
    DotProfile.CMAKE: _cmake,
    DotProfile.TERRAFORM: _terraform,
    DotProfile.BAZEL: _bazel,
}


@st.composite
def tool_sample_strategy(draw: st.DrawFn) -> _ToolSample:
    """Draw a realistic DOT document emitted by one of the supported ecosystem tools."""
    profile = draw(st.sampled_from(sorted(_BUILDERS)))
    return _BUILDERS[profile](draw)


@st.composite
def generic_dot_strategy(draw: st.DrawFn) -> str:
    """Hand-written / pyan3-style DOT that no tool profile should claim."""
    names = _unique(draw, st.from_regex(r"^n_[a-z]{1,5}$", fullmatch=True), 2, 8)
    lines = ["digraph G {", '    compound="true";', "    node [shape=box];"]
    cluster = draw(st.booleans())
    if cluster:
        lines += ["    subgraph cluster_core {", '        label="Core";']
    lines += [f'        {n} [label="Node {n}"];' for n in names]
    if cluster:
        lines.append("    }")
    for src, dst in _pairs(draw, names):
        style = draw(st.sampled_from(["", ' [style="dotted"]', ' [arrowhead="empty"]']))
        lines.append(f"    {src} -> {dst}{style};")
    lines.append("}")
    return "\n".join(lines)


def _assert_sound(ir: StructuralGraphIR) -> None:
    for node in ir.nodes.values():
        assert node.parent_id is None or node.parent_id in ir.nodes
    for edge in ir.edges:
        assert edge.source in ir.nodes
        assert edge.target in ir.nodes
    assert len({edge.edge_id for edge in ir.edges}) == len(ir.edges)


def _edge_keys(ir: StructuralGraphIR) -> set[_EdgeKey]:
    return {(edge.source, edge.target, edge.relation) for edge in ir.edges}


@settings(max_examples=120, deadline=None)
@given(sample=tool_sample_strategy())
def test_profiles_recover_canonical_ids_kinds_hierarchy_and_relations(sample: _ToolSample) -> None:
    text = sample.render()
    assert detect_dot_profile(text) is sample.profile
    ir = DotStructuralIngestor().ingest(text)
    explicit = DotStructuralIngestor(sample.profile).ingest(text)
    assert ir.model_dump_json() == explicit.model_dump_json()
    _assert_sound(ir)

    assert ir.metadata["_dot_profile"] == sample.profile.value
    for cid, kind in sample.nodes.items():
        assert cid in ir.nodes, cid
        assert ir.nodes[cid].kind is kind, cid
    for cid, parent in sample.parents.items():
        assert ir.nodes[cid].parent_id == parent, cid
    assert sample.absent.isdisjoint(ir.nodes)
    assert _edge_keys(ir) == sample.edges
    extractor = f"graphviz_dot/{sample.profile.value}"
    assert all(n.provenance.extractor == extractor for n in ir.nodes.values())
    assert all(e.provenance.extractor == extractor for e in ir.edges)


@settings(max_examples=80, deadline=None)
@given(sample=tool_sample_strategy())
def test_profiles_are_deterministic_and_idempotent(sample: _ToolSample) -> None:
    text = sample.render()
    first = DotStructuralIngestor(sample.profile).ingest(text)
    second = DotStructuralIngestor(sample.profile).ingest(text)
    assert first.model_dump_json() == second.model_dump_json()
    renormalized = apply_dot_profile(first, sample.profile)
    assert renormalized.model_dump_json() == first.model_dump_json()


@settings(max_examples=80, deadline=None)
@given(sample=tool_sample_strategy(), data=st.data())
def test_auto_detection_is_stable_under_reordering_and_padding(
    sample: _ToolSample, data: st.DataObject
) -> None:
    shuffled = data.draw(st.permutations(sample.body))
    padding = data.draw(st.sampled_from(["", "  ", "\t"]))
    noise = data.draw(st.lists(st.sampled_from(["", "    // generated", "/* x */"]), max_size=3))
    text = sample.render([*noise, *(f"{padding}{line}" for line in shuffled)])
    assert detect_dot_profile(text) is sample.profile
    assert detect_dot_profile(text) is detect_dot_profile(text)

    reordered = DotStructuralIngestor().ingest(text)
    original = DotStructuralIngestor().ingest(sample.render())
    _assert_sound(reordered)
    assert set(reordered.nodes) == set(original.nodes)
    assert _edge_keys(reordered) == _edge_keys(original)


@settings(max_examples=60, deadline=None)
@given(text=generic_dot_strategy())
def test_generic_fallback_unchanged_for_unclaimed_inputs(text: str) -> None:
    assert detect_dot_profile(text) is DotProfile.GENERIC
    auto_ir = DotStructuralIngestor().ingest(text)
    generic_ir = DotStructuralIngestor(DotProfile.GENERIC).ingest(text)
    assert auto_ir.model_dump_json() == generic_ir.model_dump_json()
    assert "_dot_profile" not in auto_ir.metadata
    assert all(n.provenance.extractor == "graphviz_dot" for n in auto_ir.nodes.values())


@settings(max_examples=60, deadline=None)
@given(
    text=st.one_of(generic_dot_strategy(), tool_sample_strategy().map(_ToolSample.render)),
    profile=st.sampled_from(_TOOL_PROFILES),
)
def test_forced_profile_on_foreign_input_stays_sound_and_idempotent(
    text: str, profile: DotProfile
) -> None:
    ir = DotStructuralIngestor(profile).ingest(text)
    _assert_sound(ir)
    assert apply_dot_profile(ir, profile).model_dump_json() == ir.model_dump_json()
