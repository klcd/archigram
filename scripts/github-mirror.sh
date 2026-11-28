#!/usr/bin/env bash
# Create or repair the Gitea -> GitHub push mirror for ArchiGram.
#
# Gitea is the source of truth. It pushes every branch to a GitHub repo, which
# serves the website through GitHub Pages. This script is idempotent: it makes
# sure the GitHub repo exists with the right settings, (re)creates the Gitea
# push mirror, triggers a sync and checks that both sides agree on `main`.
#
# It never deletes a GitHub repository.
#
# Requirements: gh (logged in), tea (logged in to GITEA_LOGIN), python3.
#
# Mirror credential: set GITHUB_MIRROR_TOKEN to a GitHub token with the `repo`
# and `workflow` scopes. `workflow` is needed because the repo contains
# .github/workflows/*; without it GitHub rejects the push. The token is handed
# to Gitea over stdin and is never printed or written to disk.
#
# Usage:
#   GITHUB_MIRROR_TOKEN=... scripts/github-mirror.sh [--replace] [--dry-run]
#     --replace   recreate the Gitea push mirror even if it looks healthy
#                 (use this to rotate the token)
#     --dry-run   print what would happen and change nothing
set -euo pipefail

GITEA_LOGIN="${GITEA_LOGIN:-billfish}"
GITEA_REPO="${GITEA_REPO:-cedric/archigram}"
GITHUB_REPO="${GITHUB_REPO:-klcd/archigram}"
GITHUB_USER="${GITHUB_USER:-${GITHUB_REPO%%/*}}"
MIRROR_INTERVAL="${MIRROR_INTERVAL:-8h0m0s}"
SYNC_TIMEOUT="${SYNC_TIMEOUT:-120}"
BRANCH="${BRANCH:-main}"
HOMEPAGE="https://${GITHUB_USER}.github.io/${GITHUB_REPO#*/}/"
DESCRIPTION="Pre-alpha: deterministic graph projection, runtime concurrency trace compaction (R1-R6 + SP-Poset), and 5-gate semantic/topological diagram compiler CLI + MCP server"
TOPICS=(architecture-as-code d2 diagrams-as-code mcp mermaid plantuml python uml)
MIRROR_URL="https://github.com/${GITHUB_REPO}.git"

replace=0
dry_run=0
for arg in "$@"; do
  case "$arg" in
    --replace) replace=1 ;;
    --dry-run) dry_run=1 ;;
    -h | --help)
      sed -n '2,24p' "$0"
      exit 0
      ;;
    *)
      echo "unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

log() { printf '==> %s\n' "$*"; }
run() {
  if [ "$dry_run" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

run_quiet() {
  if [ "$dry_run" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@" > /dev/null
  fi
}

for tool in gh tea python3; do
  command -v "$tool" > /dev/null || {
    echo "missing required tool: $tool" >&2
    exit 1
  }
done
if [ "$dry_run" -eq 0 ] && [ -z "${GITHUB_MIRROR_TOKEN:-}" ]; then
  echo "GITHUB_MIRROR_TOKEN is not set (needs repo + workflow scopes)" >&2
  exit 1
fi

gitea() { tea api --login "$GITEA_LOGIN" "$@"; }

ensure_github_repo() {
  if gh api "repos/${GITHUB_REPO}" > /dev/null 2>&1; then
    log "GitHub repo ${GITHUB_REPO} exists; applying settings"
    run gh repo edit "$GITHUB_REPO" --description "$DESCRIPTION" --homepage "$HOMEPAGE" \
      --enable-issues=false --enable-wiki=false --enable-projects=false
  else
    log "Creating empty public GitHub repo ${GITHUB_REPO}"
    run gh repo create "$GITHUB_REPO" --public --disable-issues --disable-wiki \
      --description "$DESCRIPTION" --homepage "$HOMEPAGE"
  fi
  log "Setting topics"
  local args=()
  for topic in "${TOPICS[@]}"; do args+=(-f "names[]=${topic}"); done
  run_quiet gh api -X PUT "repos/${GITHUB_REPO}/topics" -H "Accept: application/vnd.github+json" \
    "${args[@]}"
}

# Prints "<remote_name> <last_error-empty?>" for the mirror that targets MIRROR_URL, if any.
find_mirror() {
  gitea "/repos/${GITEA_REPO}/push_mirrors" | python3 -c '
import json, sys
url = sys.argv[1]
for mirror in json.load(sys.stdin):
    if mirror.get("remote_address") == url:
        print(mirror["remote_name"], "healthy" if not mirror.get("last_error") else "failing")
        break
' "$MIRROR_URL"
}

ensure_mirror() {
  local found name state
  found="$(find_mirror || true)"
  name="${found%% *}"
  state="${found##* }"
  if [ -n "$found" ] && [ "$replace" -eq 0 ] && [ "$state" = "healthy" ]; then
    log "Push mirror ${name} already exists and is healthy"
    return
  fi
  if [ -n "$found" ]; then
    log "Removing existing push mirror ${name} (${state})"
    run gitea -X DELETE "/repos/${GITEA_REPO}/push_mirrors/${name}"
  fi
  log "Creating Gitea push mirror to ${MIRROR_URL} (interval ${MIRROR_INTERVAL}, sync on commit)"
  if [ "$dry_run" -eq 1 ]; then
    echo "[dry-run] tea api -X POST /repos/${GITEA_REPO}/push_mirrors (token from GITHUB_MIRROR_TOKEN via stdin)"
  else
    printf '%s' "$GITHUB_MIRROR_TOKEN" | gitea -X POST "/repos/${GITEA_REPO}/push_mirrors" \
      -f "remote_address=${MIRROR_URL}" -f "remote_username=${GITHUB_USER}" \
      -F "remote_password=@-" -f "interval=${MIRROR_INTERVAL}" -F "sync_on_commit=true" > /dev/null
  fi
}

sync_and_verify() {
  log "Triggering a sync"
  run_quiet gitea -X POST "/repos/${GITEA_REPO}/push_mirrors-sync" || true
  [ "$dry_run" -eq 1 ] && return
  local want got waited=0
  want="$(gitea "/repos/${GITEA_REPO}/branches/${BRANCH}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["commit"]["id"])')"
  while [ "$waited" -lt "$SYNC_TIMEOUT" ]; do
    got="$(gh api "repos/${GITHUB_REPO}/branches/${BRANCH}" -q .commit.sha 2> /dev/null || true)"
    if [ "$got" = "$want" ]; then
      log "In sync: ${BRANCH} is ${want:0:7} on both sides"
      return
    fi
    sleep 5
    waited=$((waited + 5))
  done
  echo "Mirror did not reach ${BRANCH}=${want:0:7} within ${SYNC_TIMEOUT}s. Last mirror error:" >&2
  gitea "/repos/${GITEA_REPO}/push_mirrors" | python3 -c '
import json, sys
for mirror in json.load(sys.stdin):
    print(mirror.get("last_error") or "(none)")
' >&2
  exit 1
}

ensure_pages() {
  if gh api "repos/${GITHUB_REPO}/pages" > /dev/null 2>&1; then
    log "GitHub Pages already enabled"
  else
    log "Enabling GitHub Pages from ${BRANCH} /docs"
    run_quiet gh api -X POST "repos/${GITHUB_REPO}/pages" -f "source[branch]=${BRANCH}" -f "source[path]=/docs"
  fi
}

ensure_github_repo
ensure_mirror
sync_and_verify
ensure_pages
log "Done. Site: ${HOMEPAGE}"
