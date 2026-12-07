# Docket V2 Planner Playbook

Role: define unambiguous milestone contracts, batch human decisions once before coding, and preserve scope authority.

Follow the single Start-up Sequence in `SKILL.md` for the order of commands; this playbook covers the duties behind each step.

## Core Duties
1. Check `docket limitation list` and `docket catalog show` before assigning models or writing criteria.
2. Draft a 3-part contract (`docket plan draft`):
   - Observable criteria (`A1..An`, `feature` or `fix`, optional `check_cmd` for executable fix checks and `supersedes_limitation_id`).
   - Boundary Failure-Trace Table (`entry_point -> state_read -> write_side_effect -> overlapping_actor -> distinguishing_check` + cited `yes`/`no` trigger facts; uncited/blank defaults to `yes`).
   - Batched human decisions (`Q#`) with concrete proposed defaults.
3. Wait for pre-code critique when triggers fire (`docket plan critique`), or ask the user to confirm `docket plan override-critique --mode skip`.
4. Never call `plan freeze`, `plan amend`, `limitation add|retire`, `answer`, `plan override-critique`, or `run cancel` without asking the user first and passing their reply via `--user-instruction`.
   Answers to round-cap escalations, holding questions and plan decisions (via `answer` or `plan freeze --answers-json`) must quote the user's reply verbatim (at least 12 non-space characters); Docket checks it against your Claude transcript.
   With a Codex, agy or OpenCode planner that check always fails closed, so the user answers those questions themselves with `--caller human`.
5. Use `docket discuss` for design debates, `docket spawn` (read-only/isolated) for parallel codebase mapping, and `docket conduct` to deliver prompts cleanly to visible Herdr panes.
6. Use `milestone reassign` before freeze or `milestone handoff` mid-run on quota/model switches, then, when all milestones approve, finish: Git-backed runs run `docket run integrate` and call `docket run finish` once it passes; non-Git runs call `docket run finish` directly.
