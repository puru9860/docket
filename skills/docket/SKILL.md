---
name: docket
description: Coordinate multi-agent coding runs (2-role or 3-role), visible peer discussions (discuss), and fresh parallel subagents (spawn) across Claude Code, Codex, OpenCode, and Antigravity using a single SQLite WAL core and visible Herdr panes.
---

# Docket V2

Docket unifies three peer workflows on one `.docket/v2/state.db` SQLite WAL store:

- **Coding runs (`run`, `milestone`, `plan`, `submit`, `decide`, `dispute`, `answer`):** Supports 2-role and 3-role with 1 contract and 1 review per milestone, Boundary Failure-Trace Tables, Accepted Limitations (`limitation`), and human-only out-of-scope decisions.
- **Discussions (`discuss`):** 2-party (`pair`) or 2-4 peer (`group`) visible debates with floor control and named dissent, standalone or embedded inside a run phase.
- **Spawns (`spawn`):** 1-8 fresh context-isolated workers (`--max-parallel`, `--wake each|all`), standalone or read-only/isolated inside a run phase.

## Key Commands

```bash
# Store & status
docket init --project . --json
docket status --project . --json
docket doctor --test-wake --json

# Model/harness catalog & role feedback
docket catalog show --summary --json
docket catalog detect --json
docket models --json
docket help planner

# Evidence & prompts
docket prompt --run-id <id> --milestone M01 --role builder
docket diff --run-id <id> --milestone M01
docket checkout --run-id <id> --milestone M01 --which candidate
```

Keep runs clean: always use `skills/docket/bin/docket` and `tests/test.sh` so no `__pycache__` is created in skill directories. Update `~/.config/docket/catalog.json` via `docket catalog set-harness|set-model` only when explicitly instructed by the user.
