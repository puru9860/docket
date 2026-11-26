#!/usr/bin/env bash
# Unified Stop-hook wake wrapper for Docket V2.
# Only CLI exit code 3 triggers exit 2 (harness wake); exit 0 stays quiet.
set -u

START="${CLAUDE_PROJECT_DIR:-$PWD}"
START="$(cd "$START" 2>/dev/null && pwd -P)" || exit 0
ROOT="$START"
while [ ! -d "$ROOT/.docket/v2" ] && [ "$ROOT" != / ]; do
  ROOT="${ROOT%/*}"
  [ -n "$ROOT" ] || ROOT=/
done
[ -d "$ROOT/.docket/v2" ] || exit 0

DOCKET="$(cd "$(dirname "${BASH_SOURCE[0]}")/../bin" && pwd)/docket"
ERR="$(mktemp "${TMPDIR:-/tmp}/docket-wake.XXXXXX" 2>/dev/null)" || ERR="$ROOT/.docket/v2/.wake.$$"
trap 'rm -f "$ERR"' EXIT

args=(watch --project "$ROOT" --timeout "${DOCKET_WATCH_TIMEOUT:-1}")
[ -n "${DOCKET_WORKFLOW_KIND:-}" ] && args+=(--workflow-kind "$DOCKET_WORKFLOW_KIND")
[ -n "${DOCKET_WORKFLOW_ID:-}" ] && args+=(--workflow-id "$DOCKET_WORKFLOW_ID")
[ -n "${DOCKET_ROLE:-}" ] && args+=(--target-role "$DOCKET_ROLE")
[ -n "${DOCKET_AFTER_EVENT:-}" ] && args+=(--after "$DOCKET_AFTER_EVENT")

out="$(python3 "$DOCKET" "${args[@]}" 2>"$ERR")"
code=$?
case "$code" in
  3)
    if [ -n "$out" ]; then
      printf '%s\n' "$out" >&2
    fi
    exit 2
    ;;
  0)
    exit 0
    ;;
  *)
    cat "$ERR" >&2 || true
    exit 1
    ;;
esac
