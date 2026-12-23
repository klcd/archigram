"""Pure compiler from inline CLI curation flags (--prune/--bypass/--group) into CurationSpecV1.

Inline flags are ergonomic sugar only: they compile deterministically into the same closed-world
operators (`prune_leaves`, `bypass_vertices`, `collapse_partition`) an authored
diagram-views.yaml would contain, and are appended to `global_abstractions` so every view runs
through all 5 Gates against the unmodified Canonical IR.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from archigram.domain.spec import (
    BypassVerticesRule,
    CollapsePartitionRule,
    CurationSpecV1,
    GlobalAbstractionRule,
    PruneLeavesRule,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "INLINE_BYPASS_RULE_ID",
    "INLINE_GROUP_RULE_PREFIX",
    "INLINE_PRUNE_RULE_ID",
    "InlineCurationFlags",
    "InlineGroup",
    "compile_inline_rules",
    "merge_inline_rules",
    "parse_group_flag",
]

INLINE_PRUNE_RULE_ID = "inline-prune"
INLINE_BYPASS_RULE_ID = "inline-bypass"
INLINE_GROUP_RULE_PREFIX = "inline-group-"

_GROUP_NAME_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._:/-]*\Z")


@dataclass(frozen=True, slots=True)
class InlineGroup:
    """One parsed `--group name=glob` flag (`name=!id` excludes an explicit symbol ID)."""

    name: str
    glob: str
    is_exclusion: bool = False


@dataclass(frozen=True, slots=True)
class InlineCurationFlags:
    """Raw inline curation flags as typed on the command line."""

    prune: tuple[str, ...] = ()
    bypass: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    prune_direction: Literal["sink", "root", "both"] = "sink"

    @property
    def is_empty(self) -> bool:
        """Return True when no inline curation flag was provided."""
        return not (self.prune or self.bypass or self.groups)


def _clean_glob(raw: str, flag: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        msg = f"Invalid {flag} value {raw!r}: glob must not be blank"
        raise ValueError(msg)
    return cleaned


def parse_group_flag(raw: str) -> InlineGroup:
    """Parse a `--group name=glob` flag; a `!` prefixed glob excludes an explicit symbol ID."""
    name, sep, glob = raw.partition("=")
    name = name.strip()
    if not sep or not name:
        msg = f"Invalid --group value {raw!r}: expected 'name=glob'"
        raise ValueError(msg)
    if not _GROUP_NAME_RE.fullmatch(name):
        msg = (
            f"Invalid --group name {name!r}: must match [A-Za-z0-9_][A-Za-z0-9._:/-]* "
            "(it becomes the collapsed supernode ID)"
        )
        raise ValueError(msg)
    cleaned = _clean_glob(glob, "--group")
    if cleaned.startswith("!"):
        excluded = cleaned[1:].strip()
        if not excluded:
            msg = f"Invalid --group value {raw!r}: '!' must be followed by a symbol ID"
            raise ValueError(msg)
        return InlineGroup(name=name, glob=excluded, is_exclusion=True)
    return InlineGroup(name=name, glob=cleaned)


def _sorted_unique(values: Iterable[str], flag: str) -> tuple[str, ...]:
    return tuple(sorted({_clean_glob(value, flag) for value in values}))


def _compile_groups(raw_groups: Iterable[str]) -> tuple[CollapsePartitionRule, ...]:
    members: dict[str, set[str]] = {}
    excludes: dict[str, set[str]] = {}
    for raw in raw_groups:
        group = parse_group_flag(raw)
        bucket = excludes if group.is_exclusion else members
        bucket.setdefault(group.name, set()).add(group.glob)
        members.setdefault(group.name, set())
    rules: list[CollapsePartitionRule] = []
    for name in sorted(members):
        if not members[name]:
            msg = f"Invalid --group '{name}': at least one non-'!' member glob is required"
            raise ValueError(msg)
        rules.append(
            CollapsePartitionRule(
                id=f"{INLINE_GROUP_RULE_PREFIX}{name}",
                target_node_id=name,
                label=name,
                summary="Compiled from inline --group flag",
                member_globs=tuple(sorted(members[name])),
                exclude_ids=tuple(sorted(excludes.get(name, set()))),
            )
        )
    return tuple(rules)


def compile_inline_rules(flags: InlineCurationFlags) -> tuple[GlobalAbstractionRule, ...]:
    """Deterministically compile inline flags into ordered CurationSpecV1 rules.

    Output is independent of flag repetition and ordering: globs are de-duplicated and sorted,
    groups are keyed and ordered by name, and the operator order is fixed
    (prune_leaves -> bypass_vertices -> collapse_partition).
    """
    rules: list[GlobalAbstractionRule] = []
    if flags.prune:
        rules.append(
            PruneLeavesRule(
                id=INLINE_PRUNE_RULE_ID,
                node_id_globs=_sorted_unique(flags.prune, "--prune"),
                direction=flags.prune_direction,
            )
        )
    if flags.bypass:
        rules.append(
            BypassVerticesRule(
                id=INLINE_BYPASS_RULE_ID,
                node_id_globs=_sorted_unique(flags.bypass, "--bypass"),
            )
        )
    rules.extend(_compile_groups(flags.groups))
    return tuple(rules)


def merge_inline_rules(
    spec: CurationSpecV1,
    rules: tuple[GlobalAbstractionRule, ...],
) -> CurationSpecV1:
    """Upsert compiled inline rules into `global_abstractions`, re-validating the whole spec.

    Existing global rules with the same (reserved `inline-*`) id are replaced in place, so merging
    is idempotent and an `--emit-spec` output can be re-used with the same flags. Raises
    `pydantic.ValidationError` (a `ValueError`) when an inline id collides with a view rule id.
    """
    if not rules:
        return spec
    by_id = {rule.id: rule for rule in rules}
    kept = tuple(by_id.pop(rule.id, rule) for rule in spec.global_abstractions)
    remaining = tuple(rule for rule in rules if rule.id in by_id)
    payload = spec.model_dump(mode="python")
    payload["global_abstractions"] = (*kept, *remaining)
    return CurationSpecV1.model_validate(payload)
