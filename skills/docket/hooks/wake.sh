#!/usr/bin/env bash
# Unified Stop-hook wake wrapper for Docket V2.
# Reads harness JSON on stdin, resolves project + session via hook-resolve,
# and watches for eligible unpicked events (CLI exit 3 -> hook exit 2).
set -u

START="${CLAUDE_PROJECT_DIR:-$PWD}"
START="$(cd "$START" 2>/dev/null && pwd -P)" || exit 0
DOCKET="$(cd "$(dirname "${BASH_SOURCE[0]}")/../bin" && pwd)/docket"

PAYLOAD=""
if [ ! -t 0 ]; then
  PAYLOAD="$(cat)"
fi

ERR="$(mktemp "${TMPDIR:-/tmp}/docket-wake.XXXXXX" 2>/dev/null)" || ERR="/tmp/docket-wake.$$"
trap 'rm -f "$ERR"' EXIT

resolved="$(printf '%s' "$PAYLOAD" | python3 "$DOCKET" hook-resolve --cwd "$START" 2>"$ERR")"
res_code=$?
if [ "$res_code" -ne 0 ]; then
  cat "$ERR" >&2 || true
  exit 1
fi
[ -n "$resolved" ] || exit 0

ROOT="${resolved%%$'\t'*}"
rest="${resolved#*$'\t'}"
SESSION_ID="${rest%%$'\t'*}"
SKIP_SENT=""
if [ "$rest" != "$SESSION_ID" ]; then
  SKIP_SENT="${rest#*$'\t'}"
fi
[ -n "$ROOT" ] && [ -n "$SESSION_ID" ] || exit 0

EXTRA_ARGS=()
if [ "$SKIP_SENT" = "1" ]; then
  EXTRA_ARGS+=(--skip-sent)
fi

if [ "$ROOT" = "__orchestrator__" ]; then
  out="$(python3 "$DOCKET" watch --orchestrator "$SESSION_ID" --timeout "${DOCKET_WATCH_TIMEOUT:-1}" "${EXTRA_ARGS[@]}" 2>"$ERR")"
  code=$?
else
  out="$(python3 "$DOCKET" watch --project "$ROOT" --session-id "$SESSION_ID" --timeout "${DOCKET_WATCH_TIMEOUT:-1}" "${EXTRA_ARGS[@]}" 2>"$ERR")"
  code=$?
fi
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
