---
name: docket
description: Coordinate multi-agent coding runs (2-role or 3-role), visible peer discussions (discuss), and fresh parallel subagents (spawn) across Claude Code, Codex, OpenCode, and Antigravity using a single SQLite WAL core and visible Herdr panes.
---

# Docket V2

Docket unifies three peer workflows on one `.docket/v2/state.db` SQLite WAL store:

- **Coding runs (`run`, `milestone`, `plan`, `submit`, `decide`, `dispute`, `answer`):** Supports 2-role and 3-role with 1 contract and 1 review per milestone, Boundary Failure-Trace Tables, Accepted Limitations (`limitation`), and human-only out-of-scope decisions.
- **Discussions (`discuss`):** 2-party (`pair`) or 2-4 peer (`group`) visible debates with floor control and named dissent, standalone or embedded inside a run phase.
- **Spawns (`spawn`):** 1-8 fresh context-isolated workers (`--max-parallel`, `--wake each|all`), standalone or read-only/isolated inside a run phase.

## Invocation Path

Inside the Docket repo, invoke `skills/docket/bin/docket`. Outside the repo when installed as a skill, invoke `~/.agents/skills/docket/bin/docket` (or add that `bin/` directory to `PATH` so `docket ...` resolves directly). Never run `pytest` or bare `import docket_cli` without `PYTHONPYCACHEPREFIX`.

## Starting Workflows

```bash
# 0. Initialize store and verify runtime/hooks
docket init --project . --json
docket doctor --test-wake --json

# 1. Start a coding run (2-role or 3-role)
docket run create --project . --title "Fix auth race" --goal "..." --role-mode 2-role --repo-root . --json
docket milestone add --run-id <run_id> --code M01 --title "..." --json
docket plan draft --run-id <run_id> --milestone M01 --spec-json @contract.json --json
docket plan freeze --run-id <run_id> --milestone M01 --user-instruction "User approved contract" --json
docket submit --run-id <run_id> --milestone M01 --capture-git --run-verify --summary "..." --json
docket decide --run-id <run_id> --milestone M01 --verdict approve --probe-note "..." --summary "..." --evidence-sha256 <sha256> --expected-revision <rev> --caller reviewer --json
docket run finish --run-id <run_id> --json

# 2. Run a peer discussion (standalone or add --run-id / --milestone / --phase)
docket discuss create --project . --topic "Design fork" --mode pair --participants-json @peers.json --json
docket discuss post --conversation <conversation_id> --sender opus --kind proposal --body "..." --caller participant --json
docket discuss conclude --conversation <conversation_id> --summary "..." --json

# 3. Launch parallel subagents (standalone or add --run-id / --milestone / --phase)
docket spawn create --project . --workers-json @workers.json --wake all --max-parallel 4 --json
docket spawn complete --spawn <spawn_id> --summary "..." --caller spawn_worker --json
docket spawn show --batch <batch_id> --json
```

## Inspection, Catalog, & Usage

```bash
docket status --project . --json
docket prompt --run-id <run_id> --milestone M01 --role builder
docket diff --run-id <run_id> --milestone M01
docket evidence --run-id <run_id> --milestone M01
docket checkout --run-id <run_id> --milestone M01 --which candidate
docket conduct --project . --timeout 300 --json  # returns early on stop_reason: "planner_turn" or "blocked"
docket catalog show --summary --json
docket usage --run-id <run_id> --record --json
docket help planner
```

Keep launcher quirks out of prompts: the conductor/launcher manages harness CLI flags (`opencode --auto`, avoiding duplicate alias flags on `codex`/`agy`) automatically. Update `~/.config/docket/catalog.json` via `docket catalog set-harness|set-model` only when explicitly instructed by the user.
