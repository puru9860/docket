#!/usr/bin/env bash
# Stop-hook watcher arm for the docket pipeline.
#
# Wire this into .claude/settings.json as a Stop hook with "asyncRewake": true and
# a long timeout (see settings.json.example). Claude Code runs it in the background
# on every Stop; on exit 2 it wakes the session even while idle and shows stderr as
# a system reminder. Only a real wake exits 2; a launcher or argument failure exits
# 1 and is recorded in .docket/hook-failure-<role>, which `docket doctor` reports.
#
# Codex runs the same script as a synchronous Stop hook from ~/.codex/hooks.json
# (see codex-hooks.json.example; trust it once in /hooks). Exit 2 blocks the stop
# and hands stderr, the wake banner, to the session as its next prompt.
#
# It runs `docket watch` in the FOREGROUND of this hook's own process tree, never
# with shell '&'. Claude owns the process group, so the hook's timeout and session
# teardown kill the watcher along with it. Backgrounding it here would orphan the
# watcher and break that guarantee.
#
# This arm-a-foreground-watcher-from-Stop pattern, including the never-background rule
# above and the per-role announcement ledger in `docket watch`, is taken from firstmate's
# event-driven supervision: https://github.com/kunchenguid/firstmate (Kun Chen, MIT).
# No code copied; see that project for the full-featured version.
# Delivery is at-least-once with a bounded announcement lease: a crash after the
# ledger write but before the harness accepts the wake re-announces the same
# actionable event after lease expiry, and duplicates are harmless.
#
# Coding wakes require watch.conf and DOCKET_ROLE. Discussions select only a
# participant joined by this harness process, or an explicit discussion binding.
# Arm:    docket arm R01 --role orchestrator     (repeat per waiting role,
# including the quick implementor while a milestone is under review)
# Disarm: docket disarm R01
set -u

START="${CLAUDE_PROJECT_DIR:-$PWD}"
START="$(cd "$START" 2>/dev/null && pwd -P)" || exit 0
# Match paths.root(): choose the nearest .docket ancestor, including non-Git
# workspace parents that explicitly hold several declared checkouts. This is
# only the fallback and the place a resolve failure is recorded.
ROOT="$START"
while [ ! -d "$ROOT/.docket" ] && [ "$ROOT" != / ]; do
  ROOT="${ROOT%/*}"
  [ -n "$ROOT" ] || ROOT=/
done
HOOK_ROOTS="${XDG_STATE_HOME:-$HOME/.local/state}/docket/hook-roots"
[ -d "$ROOT/.docket" ] || [ -d "$HOOK_ROOTS" ] || exit 0
DOCKET="$(cd "$(dirname "${BASH_SOURCE[0]}")/../bin" && pwd)/docket"

# The CLI is stdlib-only; avoid uv cache and network state in the wake path.
launch=(python3 "$DOCKET")

# A sandbox may refuse the temp directory; .docket is known to be writable here.
ERR="$(mktemp "${TMPDIR:-/tmp}/docket-wake.XXXXXX" 2>/dev/null)" \
  || ERR="$ROOT/.docket/.wake-${DOCKET_ROLE:-hook}.$$"
trap 'rm -f "$ERR"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

record_failure() {
  {
    printf 'at: %s\nexit: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1"
    tail -n 5 "$ERR"
  } >"$FAILURE" 2>/dev/null
  printf 'docket wake hook failed (exit %s); see %s\n' "$1" "$FAILURE" >&2
  exit 1
}

# The harness launch directory need not lie under the .docket root this session
# armed in (a planner started in a parent project and armed in a nested one), so
# the session's recorded root wins over the walk. It reads the Stop payload, which
# names the session for harnesses that do not export it, and prints ROOT<TAB>ROLE;
# an empty role means watch joined discussions, and no output means stay inert.
FAILURE="$ROOT/.docket/hook-failure-${DOCKET_ROLE:-hook}"
resolved="$(cd "$START" && "${launch[@]}" hook-resolve 2>"$ERR")" || record_failure "$?"
[ -n "$resolved" ] || exit 0
ROOT="${resolved%%$'\t'*}"
role="${resolved#*$'\t'}"
if [ -n "$role" ]; then
  watch_args=(watch --armed --role "$role")
  HOOK_RECIPIENT="$role"
else
  watch_args=(discuss --watch-joined)
  HOOK_RECIPIENT=discussion
fi
cd "$ROOT" || exit 0
FAILURE="$ROOT/.docket/hook-failure-$HOOK_RECIPIENT"

# Watch this recipient's registered runs and role. DOCKET_RUN can narrow that
# binding, or explicitly select runs for a terminal hook; DOCKET_SESSION selects
# an explicitly registered transport recipient. Pickup, not output, is receipt.
# Exit 2 is the harness's wake code, and a launcher or argparse can also exit 2
# on its own errors, so a broken launcher used to wake the session on every Stop with the
# error as its prompt. In a hook the watcher reports a wake as 3; only 3 becomes
# 2 here, and any other failure is recorded for `docket doctor` and never wakes.
# The watch timeout stays below the harness's 28800s hook timeout, so the watcher
# ends on its own instead of racing the harness's kill.
DOCKET_WATCH_HOOK=1 "${launch[@]}" "${watch_args[@]}" \
  --timeout "${DOCKET_WATCH_TIMEOUT:-28740}" 2>"$ERR"
code=$?
case "$code" in
  3) if cat "$ERR" >&2; then rm -f "$FAILURE"; exit 2; fi
     printf '\nwake banner forwarding failed\n' >>"$ERR"
     code=1 ;;
  0) rm -f "$FAILURE"; exit 0 ;;
esac
record_failure "$code"
