#!/usr/bin/env python3
"""Select the fuzz/perf test files affected by a set of changed paths.

Prints one of:
  ALL           -> run the whole suite (environment, config or test-infra changed)
  NONE          -> no test can observe the change (docs/site assets, issue tracker)
  <test files>  -> one repo-relative test file per line

Selection rules (conservative: anything unrecognised selects ALL):
  * src/archigram/**/*.py  -> test files whose static import closure (grimp graph plus
    the known importlib edges) reaches the changed module, plus tests that read the
    src tree itself as data (self-dogfooding).
  * tests/{fuzz,perf}/{fuzz,perf}_*.py -> that file itself (same suite only).
  * other repo data files -> test files whose source mentions the file name or its
    top-level directory as a string literal.
Usage: select-tests.py --suite fuzz|perf [--base <rev>] [paths...]
With no paths, the staged changes (`git diff --cached --name-only`) are used.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import pathlib
import subprocess
import sys

import grimp

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_PREFIX = "src/archigram/"

# Changes that make every test potentially stale.
RUN_ALL_GLOBS = (
    "pyproject.toml",
    "uv.lock",
    "flake.nix",
    "flake.lock",
    ".envrc",
    "scripts/*",
    ".beads/hooks/*",
    "tests/*.py",
    "tests/fuzz/*.py",
    "tests/perf/*.py",
    "src/*",
)
# Changes no fuzz/perf test can observe (gate 8 still checks docs drift).
NO_TEST_GLOBS = (
    ".beads/*",
    ".impeccable/*",
    ".github/ISSUE_TEMPLATE/*",
    "docs/assets/*",
    "docs/*.svg",
    "docs/*.png",
    "LICENSE",
    "*.md",
)
# Edges invisible to static analysis (importlib.import_module calls in src).
DYNAMIC_EDGES = {
    "archigram.entrypoints.cli.app": ("archigram.entrypoints.mcp",),
    "archigram.entrypoints.mcp.server": ("archigram.entrypoints.cli.pipeline",),
}
SRC_TREE_MARKERS = ('"src"', "'src'", '"src/archigram"', "src/archigram")


def _matches(path: str, globs: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in globs)


def _staged_paths() -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--no-renames"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def _parent_packages(module: str) -> set[str]:
    parts = module.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


def _imported_modules(test: pathlib.Path, known: set[str]) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(test.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            if name.startswith("archigram"):
                found |= _parent_packages(name)
    return found & known


def _closure(graph: grimp.ImportGraph, roots: set[str]) -> set[str]:
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        upstream = set(graph.find_modules_directly_imported_by(module))
        upstream.update(DYNAMIC_EDGES.get(module, ()))
        for dep in upstream:
            pending.extend(_parent_packages(dep) - seen)
    return seen


def _module_for(path: str, known: set[str]) -> str | None:
    dotted = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    dotted = dotted.removesuffix(".__init__")
    return dotted if dotted in known else None


def _select(paths: list[str], suite: str) -> str | list[str]:
    tests = sorted((REPO_ROOT / "tests" / suite).glob(f"{suite}_*.py"))
    sources = {t: t.read_text(encoding="utf-8") for t in tests}
    graph = grimp.build_graph("archigram")
    known = set(graph.modules)
    reach = {t: _closure(graph, _imported_modules(t, known)) for t in tests}
    chosen: set[pathlib.Path] = set()
    for path in paths:
        if path.startswith(f"tests/{suite}/{suite}_") and path.endswith(".py"):
            chosen.add(REPO_ROOT / path)
            continue
        if path.startswith("tests/fuzz/fuzz_") or path.startswith("tests/perf/perf_"):
            continue
        if path.startswith(SRC_PREFIX) and path.endswith(".py"):
            module = _module_for(path, known)
            if module is None:
                return "ALL"
            chosen |= {t for t in tests if module in reach[t]}
            chosen |= {t for t, src in sources.items() if any(m in src for m in SRC_TREE_MARKERS)}
            continue
        if _matches(path, NO_TEST_GLOBS) and not path.startswith(("examples/", "src/")):
            continue
        if _matches(path, RUN_ALL_GLOBS):
            return "ALL"
        name, top = pathlib.PurePosixPath(path).name, path.split("/", 1)[0]
        needles = (name, f'"{top}"', f"'{top}'")
        chosen |= {t for t, src in sources.items() if any(n in src for n in needles)}
    existing = sorted(t.relative_to(REPO_ROOT).as_posix() for t in chosen if t.exists())
    return existing or "NONE"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Select the fuzz/perf test files affected by changes."
    )
    parser.add_argument("--suite", choices=("fuzz", "perf"), required=True)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    paths = args.paths or _staged_paths()
    result = _select(paths, args.suite)
    print(result if isinstance(result, str) else "\n".join(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
