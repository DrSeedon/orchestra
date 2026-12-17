#!/usr/bin/env bash
# Fail-closed public publish gateway (Stage 1B).
#
# Verifies working tree hygiene, remote target, public boundary allowlist,
# full-tree Layer 1 + Layer 2 secret scan, and per-commit outgoing ref-range
# pre-push scan before pushing to the public remote (never --no-verify).

set -euo pipefail

DRY_RUN=0
REMOTE="origin"
BRANCH="main"
BOUNDARY_ARGS=()

usage() {
  cat <<'EOF' >&2
Usage: scripts/publish_public.sh [--dry-run] [--remote <name>] [--branch <name>] [--strict | --allow-legacy-migration]
EOF
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --remote)
      [[ $# -ge 2 ]] || usage
      REMOTE="$2"
      shift 2
      ;;
    --branch)
      [[ $# -ge 2 ]] || usage
      BRANCH="$2"
      shift 2
      ;;
    --strict)
      BOUNDARY_ARGS+=(--strict)
      shift
      ;;
    --allow-legacy-migration)
      BOUNDARY_ARGS+=(--allow-legacy-migration)
      shift
      ;;
    -h|--help)
      usage
      ;;
    *)
      echo "publish_public: unknown option: $1" >&2
      usage
      ;;
  esac
done

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

COMMON_ROOT="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PYTHON="$REPO_ROOT/.venv/bin/python"
elif [[ -x "$COMMON_ROOT/.venv/bin/python" ]]; then
  PYTHON="$COMMON_ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="$(command -v python3)"
else
  echo "publish_public: fail-closed: python3 interpreter not found" >&2
  exit 2
fi

# 1. Verify branch, clean working tree (including untracked files), and remote.
CURRENT_BRANCH="$(git symbolic-ref --short -q HEAD || true)"
if [[ "$CURRENT_BRANCH" != "$BRANCH" ]]; then
  echo "publish_public: refuse: current branch is '${CURRENT_BRANCH:-DETACHED}', expected '$BRANCH'" >&2
  exit 1
fi

DIRTY="$(git status --porcelain --untracked-files=all)"
if [[ -n "$DIRTY" ]]; then
  echo "publish_public: refuse: working tree has uncommitted or untracked state:" >&2
  printf '%s\n' "$DIRTY" >&2
  exit 1
fi

if [[ "$REMOTE" == "backup" ]]; then
  echo "publish_public: refuse: remote '$REMOTE' is a backup target, not the public remote" >&2
  exit 1
fi

REMOTE_URL="$(git remote get-url "$REMOTE" 2>/dev/null || true)"
if [[ -z "$REMOTE_URL" ]]; then
  echo "publish_public: refuse: git remote '$REMOTE' is not configured" >&2
  exit 1
fi

if [[ -n "${ORCHESTRA_PUBLIC_REMOTE_URL:-}" && "$REMOTE_URL" != "$ORCHESTRA_PUBLIC_REMOTE_URL" ]]; then
  echo "publish_public: refuse: remote '$REMOTE' URL '$REMOTE_URL' != expected '$ORCHESTRA_PUBLIC_REMOTE_URL'" >&2
  exit 1
fi

BOUNDARY_SCRIPT="$REPO_ROOT/scripts/check_public_boundary.py"
SCANNER_SCRIPT="$REPO_ROOT/scripts/secret_scan.py"
if [[ ! -f "$BOUNDARY_SCRIPT" || ! -f "$SCANNER_SCRIPT" ]]; then
  echo "publish_public: fail-closed: required guard scripts missing" >&2
  exit 2
fi

# 2. Public boundary gate (fail-closed; -B avoids writing __pycache__ into the repo).
"$PYTHON" -B "$BOUNDARY_SCRIPT" --repo "$REPO_ROOT" "${BOUNDARY_ARGS[@]}"

# 3. Full tracked tree secret + Layer 2 scan (fail-closed).
"$PYTHON" -B "$SCANNER_SCRIPT" --all-files --public

# 4. Outgoing ref-range per-commit scan (fail-closed across every commit, path, and message).
LOCAL_SHA="$(git rev-parse "refs/heads/$BRANCH")"
REMOTE_LINE="$(git ls-remote --heads "$REMOTE" "refs/heads/$BRANCH")"
if [[ -n "$REMOTE_LINE" ]]; then
  REMOTE_SHA="$(printf '%s\n' "$REMOTE_LINE" | awk 'NR==1 {print $1}')"
else
  REMOTE_SHA="0000000000000000000000000000000000000000"
fi

printf 'refs/heads/%s %s refs/heads/%s %s\n' "$BRANCH" "$LOCAL_SHA" "$BRANCH" "$REMOTE_SHA" \
  | "$PYTHON" -B "$SCANNER_SCRIPT" --pre-push --public

# 5. Dry-run or push (never --no-verify).
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "publish_public: DRY-RUN PASSED (remote=$REMOTE branch=$BRANCH local=$LOCAL_SHA remote_sha=$REMOTE_SHA)"
  exit 0
fi

git push "$REMOTE" "$BRANCH"
