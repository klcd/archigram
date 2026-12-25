#!/usr/bin/env bash
# ArchiGram Mandatory Verification Gate (invoked by Git pre-commit/pre-push & CI).
# Enforces:
#   1. Guardrail immutability in worker worktrees
#   2. Ruff formatting + cyclomatic/structural complexity + Bandit static security analysis
#   3. Strict Pyright static type checking
#   4. Hexagonal + Feature-Sliced Architecture import-linter contracts
#   5. Zero-Unit-Tests AST check (Hypothesis fuzz + pytest-benchmark perf ONLY)
#   6. Property-Based Fuzzing suite (tests/fuzz, parallel via pytest-xdist)
#   7. Performance Benchmark suite (tests/perf, always serial for stable timings)
#   8. Self-hosted ArchiGram 5-Gate & zero-drift documentation check
#
# Modes:
#   verify.sh               Full run of all 8 gates (CI, `just verify`, workers). On success with
#                           a clean tree, records HEAD's tree as fully verified.
#   verify.sh --pre-commit  Gates 1-5 and 8 in full; gates 6-7 only for test files affected by the
#                           staged changes (scripts/select-tests.py). Set ARCHIGRAM_VERIFY_FULL=1
#                           to force the full suites.
#   verify.sh --pre-push    Full run against each pushed commit's tree. Skips trees already fully
#                           verified; refuses when the working tree differs from the pushed commit.
#                           Reads `<local ref> <local sha> <remote ref> <remote sha>` lines from
#                           $ARCHIGRAM_PUSH_REFS_FILE (set by the pre-push hook) or stdin.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$REPO_ROOT"

MODE="full"
case "${1:-}" in
  --pre-commit) MODE="pre-commit" ;;
  --pre-push) MODE="pre-push" ;;
  "") ;;
  *)
    echo "usage: $0 [--pre-commit|--pre-push]" >&2
    exit 2
    ;;
esac

UV_RUN=(uv run --frozen)
if [[ ! -f "$REPO_ROOT/uv.lock" ]]; then
  UV_RUN=(uv run)
fi

ZERO_SHA="0000000000000000000000000000000000000000"
# Paths whose untracked files would make the working tree differ from the committed tree.
TREE_PATHS=(src tests scripts docs examples pyproject.toml uv.lock flake.nix flake.lock justfile)
STAMP_FILE="$(git rev-parse --path-format=absolute --git-common-dir)/archigram-verified-trees"

tree_is_verified() {
  [[ -f "$STAMP_FILE" ]] && grep -qx "$1" "$STAMP_FILE"
}

worktree_matches() {
  # True when tracked files equal commit $1 and no relevant untracked files exist.
  git diff --quiet "$1" -- && [[ -z "$(git ls-files --others --exclude-standard -- "${TREE_PATHS[@]}")" ]]
}

record_verified_tree() {
  local tree="$1"
  tree_is_verified "$tree" && return 0
  echo "$tree" >>"$STAMP_FILE"
  # Keep the stamp file small: remember the most recent 200 verified trees.
  tail -n 200 "$STAMP_FILE" >"$STAMP_FILE.tmp" && mv "$STAMP_FILE.tmp" "$STAMP_FILE"
}

# --pre-push: decide up front whether anything needs verifying at all.
if [[ "$MODE" == "pre-push" ]]; then
  refs_input="$(cat "${ARCHIGRAM_PUSH_REFS_FILE:-/dev/stdin}" 2>/dev/null || true)"
  pending_tree=""
  while read -r _local_ref local_sha _remote_ref _remote_sha; do
    [[ -z "${local_sha:-}" || "$local_sha" == "$ZERO_SHA" ]] && continue
    tree="$(git rev-parse "$local_sha^{tree}")"
    if tree_is_verified "$tree"; then
      echo "==> Tree ${tree:0:12} of ${local_sha:0:12} already passed all 8 gates; skipping."
      continue
    fi
    if ! worktree_matches "$local_sha"; then
      echo "ERROR: pushing ${local_sha:0:12}, but the working tree differs from it." >&2
      echo "  The gates verify the checked-out files, so they cannot vouch for this push." >&2
      echo "  Commit or stash your changes (or check out ${local_sha:0:12}) and push again." >&2
      exit 1
    fi
    if [[ -n "$pending_tree" && "$pending_tree" != "$tree" ]]; then
      echo "ERROR: pushing several unverified trees at once; push them one at a time." >&2
      exit 1
    fi
    pending_tree="$tree"
  done <<<"$refs_input"
  if [[ -z "$pending_tree" ]]; then
    echo "All pushed trees already verified."
    exit 0
  fi
fi

FUZZ_TARGETS=(tests/fuzz)
PERF_TARGETS=(tests/perf)
select_targets() {
  # Prints the selected targets for suite $1, one per line ("tests/<suite>" when ALL).
  local selection
  selection="$("${UV_RUN[@]}" python scripts/select-tests.py --suite "$1")"
  if [[ "$selection" == "ALL" ]]; then
    echo "tests/$1"
  else
    echo "$selection"
  fi
}

if [[ "$MODE" == "pre-commit" && "${ARCHIGRAM_VERIFY_FULL:-0}" != "1" ]]; then
  FUZZ_TARGETS=()
  while IFS= read -r line; do FUZZ_TARGETS+=("$line"); done < <(select_targets fuzz)
  PERF_TARGETS=()
  while IFS= read -r line; do PERF_TARGETS+=("$line"); done < <(select_targets perf)
fi

echo "==> [1/8] Guardrail integrity check..."
"${UV_RUN[@]}" python scripts/check-guardrails.py

echo "==> [2/8] Ruff formatting, complexity (C901<=10, PLR) & static security (Bandit S)..."
"${UV_RUN[@]}" ruff format --check src tests scripts
"${UV_RUN[@]}" ruff check src tests scripts

echo "==> [3/8] Pyright strict static type checking..."
"${UV_RUN[@]}" pyright

echo "==> [4/8] Hexagonal & Feature-Sliced import-linter contracts..."
"${UV_RUN[@]}" lint-imports

echo "==> [5/8] Anti-unit-test discipline (Fuzz & Perf only)..."
"${UV_RUN[@]}" python scripts/check-test-discipline.py

echo "==> [6/8] Hypothesis property-based fuzzing suite..."
if [[ "${FUZZ_TARGETS[0]:-NONE}" == "NONE" ]]; then
  echo "    No fuzz test is affected by the staged changes; skipped."
else
  [[ "${FUZZ_TARGETS[0]}" != "tests/fuzz" ]] && echo "    Affected fuzz files: ${#FUZZ_TARGETS[@]}"
  "${UV_RUN[@]}" pytest "${FUZZ_TARGETS[@]}" --hypothesis-seed=0 -n auto
fi

echo "==> [7/8] Performance benchmark suite..."
if [[ "${PERF_TARGETS[0]:-NONE}" == "NONE" ]]; then
  echo "    No perf benchmark is affected by the staged changes; skipped."
else
  [[ "${PERF_TARGETS[0]}" != "tests/perf" ]] && echo "    Affected perf files: ${#PERF_TARGETS[@]}"
  "${UV_RUN[@]}" pytest "${PERF_TARGETS[@]}" --benchmark-only --benchmark-min-rounds=3 \
    --benchmark-warmup=off -p no:xdist
fi

echo "==> [8/8] Self-hosted ArchiGram 5-Gate & zero-drift documentation check..."
"${UV_RUN[@]}" archigram apply src/archigram \
  --spec docs/architecture/diagram-views.yaml \
  --out-dir docs/architecture/diagrams \
  --sync-md docs/architecture \
  --check
"${UV_RUN[@]}" archigram apply docs/architecture/traces/pipeline-and-repair.ir.json \
  --spec docs/architecture/trace-views.yaml \
  --out-dir docs/architecture/diagrams \
  --sync-md docs/architecture \
  --check
"${UV_RUN[@]}" archigram guardrails check-svg-hashes docs/architecture/diagrams
"${UV_RUN[@]}" archigram guardrails check-paths --staged --allow-compiled --allow-contract-edit
"${UV_RUN[@]}" archigram schema-xref

if [[ "$MODE" == "pre-commit" ]]; then
  echo "All 8 ArchiGram quality gates PASSED (fuzz/perf limited to affected tests)."
  exit 0
fi

if [[ "$MODE" == "pre-push" ]]; then
  record_verified_tree "$pending_tree"
elif worktree_matches HEAD; then
  record_verified_tree "$(git rev-parse 'HEAD^{tree}')"
fi
echo "All 8 ArchiGram quality gates PASSED."
