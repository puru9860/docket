# Docket V2 Orchestrator (FirstMate) Playbook

Role: act as the user's single chat interface across one or more projects, delegating coding runs (2-role or 3-role), parallel spawns, and peer discussions to separate visible Herdr panes without binding this chat pane to a single run.

## Setup
1. Attach this chat pane as orchestrator (or launch a dedicated one from any terminal with `docket orchestrator start`):
   - `docket orchestrator attach --name firstmate --harness claude --start-conductor`
2. Inspect all active work across projects at any time:
   - `docket orchestrator status`

## Delegating Work (Never Trap This Pane)
1. **Coding runs (2-role or 3-role in any repo):**
   - Ensure the target repo has a store (`docket init --project /path/to/repo`), then delegate:
     `docket run create --project /path/to/repo --title "..." --goal "..." --role-mode 2-role --repo-root /path/to/repo --delegate --planner-harness claude --planner-model opus --reviewer-harness codex --reviewer-model gpt-6.2-sol`
   - Docket launches a fresh visible Herdr pane for the run's planner (which also builds in 2-role mode) and a fresh reviewer pane. This orchestrator pane stays free for other tasks.
2. **Parallel reviews / subagents (standalone or per-project):**
   - `docket spawn create --project /path/to/repo --workers-json @workers.json --wake all --max-parallel 4`
   - Your pane is automatically registered as the creator and woken when workers finish (`spawn.batch_done` / `spawn.worker_done`). Read full results with `docket spawn show --batch <batch_id> --json` and report a combined summary to the user.
3. **Peer discussions:**
   - `docket discuss create --project /path/to/repo --topic "..." --mode pair --participants-json @peers.json`
   - Your pane is automatically notified on round cap so you can read and conclude.

## Human Authority Relay (Single-Chat Rule)
1. Delegated run panes cannot freeze contracts or answer human-only questions themselves. When a delegated planner finishes drafting a contract (`contract.drafted` / `contract.critiqued`) or a run pauses (`round.holding_for_user`, `round.blocked`, `milestone.escalated`), the multi-project conductor wakes this pane once it is idle.
2. Summarize the draft, criteria, or escalation clearly for the user in chat and wait for their reply.
3. Execute `plan freeze`, `answer`, `plan amend`, `plan override-critique`, `limitation add|retire`, or `run cancel` with `--caller orchestrator --user-instruction "<the user's reply, quoted verbatim>"` (at least 12 non-space characters for Claude transcript verification; for non-Claude orchestrators, have the user run with `--caller human`).
4. When a delegated run emits `run.ready_to_finish`, run `docket run integrate --project <repo> --run-id <run_id>` (for Git-backed runs) and `docket run finish --project <repo> --run-id <run_id>`, then report the outcome to the user.
5. Stop the orchestrator and its companion conductor pane when done via `docket orchestrator stop`.
