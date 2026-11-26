---
name: docket
description: Coordinate multi-agent coding runs (2-role or 3-role), visible peer discussions (discuss), and fresh parallel subagents (spawn) across Claude Code, Codex, OpenCode, and Antigravity using a single SQLite WAL core and visible Herdr panes.
---

# Docket V2

Docket unifies three peer workflows on one local `.docket/v2/state.db` SQLite WAL store:

- **Coding runs (`run`, `milestone`, `plan`, `submit`, `decide`, `dispute`, `answer`):** Supports both 2-role (planner builds, cross-family reviewer verifies) and 3-role (planner, separate builder, reviewer) with 1 contract and 1 review per milestone, Accepted Limitations (`limitation`), and human-only out-of-scope decisions.
- **Discussions (`discuss`):** 2-party (`pair`) or 2-4 peer (`group`) visible debates with explicit floor control and named dissent, standalone or linked to a run phase.
- **Spawns (`spawn`):** 1-8 fresh context-isolated workers with bounded parallelism (`--max-parallel`), `--wake each|all`, standalone or read-only/isolated inside a run phase.

## Quickstart

```bash
# Initialize store in a project directory
docket init --project . --json
docket db-info --project . --json
```

Keep runs clean: never run `pytest` or bare `import docket_cli` without `PYTHONPYCACHEPREFIX`; use `skills/docket/bin/docket` and `tests/test.sh`.
