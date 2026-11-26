#!/usr/bin/env bash
# Regression suite for Docket V2. Run: tests/test.sh
set -eu

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYCACHE_DIR="${TMPDIR:-/tmp}/docket-pycache"
TEST_STATE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/docket-test-state.XXXXXX")"
TEST_CONFIG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/docket-test-config.XXXXXX")"
trap 'rm -rf "$TEST_STATE_DIR" "$TEST_CONFIG_DIR"' EXIT

env -u DOCKET_SESSION_ID -u DOCKET_CALLER -u DOCKET_ROLE -u DOCKET_PROJECT \
DOCKET_STATE_DIR="$TEST_STATE_DIR" \
DOCKET_CONFIG_DIR="$TEST_CONFIG_DIR" \
PYTHONPYCACHEPREFIX="$PYCACHE_DIR" \
  python3 -m unittest discover -s "$ROOT/skills/docket/tests" -p "test_*.py" -v

if find "$ROOT/skills/docket" "$ROOT/tests" -name "__pycache__" -o -name "*.pyc" | grep -q .; then
  echo "ERROR: unexpected __pycache__ or .pyc files found inside skills/docket or tests" >&2
  find "$ROOT/skills/docket" "$ROOT/tests" -name "__pycache__" -o -name "*.pyc" >&2
  exit 1
fi
