---
name: docket
description: Coordinate multi-agent coding runs (2-role or 3-role), visible peer discussions (discuss), and fresh parallel subagents (spawn) across Claude Code, Codex, OpenCode, and Antigravity using a single SQLite WAL core and visible Herdr panes.
---

# Docket V2

Docket unifies three peer workflows on one `.docket/v2/state.db` SQLite WAL store, plus an optional multi-project FirstMate-style Orchestrator (`orchestrator`):

- **Orchestrator (`orchestrator`):** Single user-facing chat pane coordinating delegated 2-role/3-role coding runs (`run create --delegate`), parallel spawns, and discussions across multiple projects without binding the chat pane to one run.
- **Coding runs (`run`, `milestone`, `plan`, `submit`, `decide`, `dispute`, `answer`):** Supports 2-role and 3-role with 1 contract and 1 review per milestone, Boundary Failure-Trace Tables, Accepted Limitations (`limitation`), and human-only out-of-scope decisions.
- **Discussions (`discuss`):** 2-party (`pair`) or 2-4 peer (`group`) visible debates with floor control and named dissent, standalone or embedded inside a run phase.
- **Spawns (`spawn`):** 1-8 fresh context-isolated workers (`--max-parallel`, `--wake each|all`), standalone or read-only/isolated inside a run phase; standalone batches automatically record the calling pane and wake it when done.

## Invocation Path

Inside the Docket repo, invoke `skills/docket/bin/docket`. Outside the repo when installed as a skill, invoke `~/.agents/skills/docket/bin/docket` (or add that `bin/` directory to `PATH` so `docket ...` resolves directly). Never run `pytest` or bare `import docket_cli` without `PYTHONPYCACHEPREFIX`.

## Start-up Sequence

The one ordered sequence for a coding run, run by the planner from its own Herdr pane.
Plain output is concise and carries every ID the next step needs; add `--json` only when a script parses the output.

```bash
docket init --project .                                   # 1. store and runtime
docket doctor --test-wake                                 # 2. hooks and harnesses
docket run create --project . --title "Fix auth race" --goal "..." --role-mode 2-role --repo-root .  # 3. registers this pane as planner
docket limitation list                                    # 4. accepted limitations and models
docket catalog show --summary
docket milestone add --run-id <run_id> --code M01 --title "..."  # 5. one small milestone at a time
docket plan draft --run-id <run_id> --milestone M01 --spec-json @contract.json  # 6. explicit check_cmd per criterion
docket conduct --project . --timeout 1800 --json          # 7. background; returns on planner_turn or blocked (critique, verdicts, escalations)
docket plan freeze --run-id <run_id> --milestone M01 --user-instruction "<the user's reply, quoted>"  # 8. only after the user approves
docket status --run-id <run_id>                           # 9. repeat 7 until every milestone is approved
docket run integrate --run-id <run_id>                    # 10. Git-backed runs only: finish requires it to pass
docket run finish --run-id <run_id>
```

Builders submit with `docket submit --run-id <run_id> --milestone M01 --capture-git --run-verify --summary "..."`; reviewers decide with `docket decide --run-id <run_id> --milestone M01 --verdict approve --probe-note "..." --summary "..." --evidence-sha256 <sha256> --expected-revision <rev> --caller reviewer`.

## Orchestrator (Multi-Project & Delegated Runs)

```bash
# Attach current chat pane as FirstMate orchestrator (or launch a dedicated pane)
docket orchestrator attach --name firstmate --harness claude --start-conductor
docket orchestrator start --name firstmate --harness claude --model opus

# Delegate a 2-role or 3-role coding run to its own visible pane (keeps chat pane free)
docket run create --project . --title "Fix auth race" --goal "..." --role-mode 2-role --repo-root . --delegate --planner-harness claude

# Cross-project status, multi-project conductor, and clean shutdown
docket orchestrator status
docket orchestrator conduct --timeout 0
docket orchestrator stop
docket help orchestrator
```

## Discussions and Spawns

```bash
# Peer discussion (standalone or add --run-id / --milestone / --phase)
docket discuss create --project . --topic "Design fork" --mode pair --participants-json @peers.json
docket discuss post --conversation <conversation_id> --sender opus --kind proposal --body "..." --caller participant
docket discuss conclude --conversation <conversation_id> --summary "..."

# Parallel subagents (standalone or add --run-id / --milestone / --phase)
# Automatically records calling pane and notifies it on completion via conductor / Stop hook
docket spawn create --project . --workers-json @workers.json --wake all --max-parallel 4
docket conduct --project . --timeout 1800
docket spawn complete --spawn <spawn_id> --summary "..." --caller spawn_worker
docket spawn show --batch <batch_id>
```

## Inspection, Catalog, & Usage

```bash
docket status --project .                 # concise; --json for the full snapshot
docket prompt --run-id <run_id> --milestone M01 --role builder
docket diff --run-id <run_id> --milestone M01
docket evidence --run-id <run_id> --milestone M01   # concise; --json for logs and full records
docket checkout --run-id <run_id> --milestone M01 --which candidate
docket catalog show --summary
docket usage --run-id <run_id> --record
docket help planner
```

Keep launcher quirks out of prompts: the conductor/launcher manages harness CLI flags (`opencode --auto`, avoiding duplicate alias flags on `codex`/`agy`) automatically. Update `~/.config/docket/catalog.json` via `docket catalog set-harness|set-model` only when explicitly instructed by the user.
