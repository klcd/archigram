"""Tool-aware DOT normalizer profile registry, auto-detection heuristics and dispatch."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING

from archigram.features.ingest_dot.profile_engine import ProfileRules, normalize_with_rules
from archigram.features.ingest_dot.profiles_infra import BAZEL_RULES, CMAKE_RULES, TERRAFORM_RULES
from archigram.features.ingest_dot.profiles_lang import (
    CARGO_DEPGRAPH_RULES,
    CARGO_MODULES_RULES,
    GO_CALLVIS_RULES,
    GODEPGRAPH_RULES,
    JDEPS_RULES,
    PYDEPS_RULES,
)

if TYPE_CHECKING:
    from archigram.domain.ir import StructuralGraphIR


class DotProfile(StrEnum):
    """Selectable DOT normalizer profiles (`auto` detects, `generic` disables profiles)."""

    AUTO = "auto"
    GENERIC = "generic"
    CARGO_MODULES = "cargo-modules"
    CARGO_DEPGRAPH = "cargo-depgraph"
    JDEPS = "jdeps"
    GODEPGRAPH = "godepgraph"
    GO_CALLVIS = "go-callvis"
    PYDEPS = "pydeps"
    CMAKE = "cmake"
    TERRAFORM = "terraform"
    BAZEL = "bazel"


PROFILE_RULES: dict[DotProfile, ProfileRules] = {
    DotProfile.CARGO_MODULES: CARGO_MODULES_RULES,
    DotProfile.CARGO_DEPGRAPH: CARGO_DEPGRAPH_RULES,
    DotProfile.JDEPS: JDEPS_RULES,
    DotProfile.GODEPGRAPH: GODEPGRAPH_RULES,
    DotProfile.GO_CALLVIS: GO_CALLVIS_RULES,
    DotProfile.PYDEPS: PYDEPS_RULES,
    DotProfile.CMAKE: CMAKE_RULES,
    DotProfile.TERRAFORM: TERRAFORM_RULES,
    DotProfile.BAZEL: BAZEL_RULES,
}

_M = re.MULTILINE

# Ordered from most to least specific signature; the first claiming profile wins.
_DETECTORS: tuple[tuple[DotProfile, tuple[re.Pattern[str], ...]], ...] = (
    (
        DotProfile.TERRAFORM,
        (re.compile(r'"\[root\] '), re.compile(r'subgraph\s+"cluster_module\.')),
    ),
    (
        DotProfile.GO_CALLVIS,
        (re.compile(r"\bdigraph\s+gocallvis\b"), re.compile(r'"cluster_focus"|\bcluster_focus\b')),
    ),
    (
        DotProfile.GODEPGRAPH,
        (
            re.compile(r"\bdigraph\s+godep\b"),
            re.compile(r'URL\s*=\s*"https?://(?:godoc\.org|pkg\.go\.dev)/'),
        ),
    ),
    (DotProfile.BAZEL, (re.compile(r'"(?:@@?[\w.~+\-]*)?//[^"\s]*:[^"\s]*"'),)),
    (
        DotProfile.JDEPS,
        (
            re.compile(r'->\s*"[\w.$]+ \((?:[\w.\-]+|not found)\)"'),
            re.compile(r"^\s*//\s*Path:", _M),
        ),
    ),
    (
        DotProfile.CMAKE,
        (
            re.compile(r"\bsubgraph\s+clusterLegend\b"),
            re.compile(
                r'"node\d+"\s*\[\s*label\s*=\s*"[^"]*"\s*,\s*shape\s*=\s*'
                r"(?:egg|octagon|doubleoctagon|tripleoctagon|pentagon|septagon)\b"
            ),
        ),
    ),
    (
        DotProfile.CARGO_MODULES,
        (
            re.compile(r'label\s*=\s*"\{?(?:<\w+>\s*)?(?:pub(?:\([^)]*\))?\s+)?(?:crate|mod)\|'),
            re.compile(r'"[\w-]+::[^"]*"\s*->\s*"[^"]*"\s*\[\s*label\s*=\s*"(?:owns|uses)"'),
        ),
    ),
    (DotProfile.CARGO_DEPGRAPH, (re.compile(r'^\s*\d+\s*\[\s*label\s*=\s*"', _M),)),
)
_PYDEPS_SIGNATURE = (
    re.compile(r"\bconcentrate\s*=\s*true\b"),
    re.compile(r"\bnode\s*\[\s*style\s*=\s*filled\b"),
)


def detect_dot_profile(dot_text: str) -> DotProfile:
    """Return the first tool profile whose signature matches, else `DotProfile.GENERIC`."""
    for profile, patterns in _DETECTORS:
        if any(pattern.search(dot_text) for pattern in patterns):
            return profile
    if all(pattern.search(dot_text) for pattern in _PYDEPS_SIGNATURE):
        return DotProfile.PYDEPS
    return DotProfile.GENERIC


def resolve_dot_profile(profile: DotProfile | str, dot_text: str) -> DotProfile:
    """Coerce a profile name and resolve `auto` through `detect_dot_profile`."""
    resolved = profile if isinstance(profile, DotProfile) else DotProfile(profile.strip().lower())
    return detect_dot_profile(dot_text) if resolved is DotProfile.AUTO else resolved


def apply_dot_profile(ir: StructuralGraphIR, profile: DotProfile) -> StructuralGraphIR:
    """Normalize a generic DOT IR through `profile` (`generic`/`auto` return it untouched)."""
    rules = PROFILE_RULES.get(profile)
    return ir if rules is None else normalize_with_rules(ir, rules)
