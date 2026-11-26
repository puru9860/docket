#!/usr/bin/env bash
# Antigravity Stop-hook adapter wrapping wake.sh.
set -u

payload="$(cat)"
workspace="$(printf '%s' "$payload" | python3 -c '
import json, sys
try:
    paths = json.load(sys.stdin).get("workspacePaths")
except (ValueError, AttributeError):
    paths = None
print(paths[0] if isinstance(paths, list) and paths and isinstance(paths[0], str) else "")
')"
if [ -z "$workspace" ] || ! cd "$workspace" 2>/dev/null; then
  echo '{}'
  exit 0
fi

banner="$(env -u CLAUDE_PROJECT_DIR bash "$(dirname "${BASH_SOURCE[0]}")/wake.sh" 2>&1 >/dev/null </dev/null)"
code=$?
if [ "$code" = 2 ]; then
  printf '%s' "$banner" | python3 -c '
import json, sys
print(json.dumps({"decision": "continue", "reason": sys.stdin.read()}))
'
  exit 0
fi
echo '{}'
