# Working on Docket V2

Instructions for engineers and agents modifying this repository on branch `v2`.

## Blueprint & Architecture

Read [docs/docket-v2-architecture.html](docs/docket-v2-architecture.html) before changing behavior.
Docket V2 is a clean-slate rewrite built on five strict one-way layers:

1. Storage (`errors.py`, `common.py`, `storage.py`): SQLite WAL (`.docket/v2/state.db`), content-addressed blobs (`.docket/v2/blobs/`), caller `request_id` idempotency (`operations`), and transactional wake outbox (`events`).
2. Evidence (Phase 2): private-index Git capture and gates, strictly outside SQLite write transactions.
3. Core Engine (`auth.py`, `engine.py`, `collab.py`): typed commands for `run`, `discuss`, and `spawn` behind `authorize()`.
4. Transport (Phase 4): visible-pane Herdr launcher, wake hooks, foreground conductor, usage readers.
5. Surfaces (`cli.py`, future `api --stdio`): thin CLI and JSON-lines seam. Never executes raw SQL directly.

## Hard Rules

- **Stdlib only:** `skills/docket/bin/docket` and `skills/docket/docket_cli/` must stay Python 3.11+ standard library only with zero external dependencies. Keep modules flat as `skills/docket/docket_cli/*.py` so `bin/docket` bytecode caching keeps working untouched.
- **No `__pycache__` in repo skill dirs:** Always run tests through `tests/test.sh` or CLI via `skills/docket/bin/docket`, which redirect bytecode to `~/.cache/docket/pycache` or `$TMPDIR/docket-pycache`.
- **SQLite WAL invariants:**
  - Every mutating command goes through `DocketStore.run_idempotent()` inside `write_tx()` (`BEGIN IMMEDIATE`, `foreign_keys = ON`, `busy_timeout = 5000`, `synchronous = FULL`).
  - Never run slow I/O (blob writes, Git capture, verify subprocesses, Herdr commands) inside `write_tx()`. Write and fsync blobs first, then commit references.
- **Authority seam:** Protected decisions (`contract.freeze`, `contract.amend`, `question.answer`, `limitation.add`, `limitation.retire`, `milestone.override_critique`, `run.cancel`) pass through `auth.authorize()`. Helpers (`participant`, `spawn_worker`, `conductor`) cannot mutate coding-run state.
- **Prose rule:** No em dashes (`\u2014`) in documentation or comments; use a plain dash `-`.
- **Skill layout & sync:** Keep `skills/docket/SKILL.md` in place for `npx skills` compatibility. Do not sync `~/.agents/skills/docket/` until V2 is completed and explicitly approved.

## Verification

```bash
tests/test.sh
```

Every behavioral change must add tests under `skills/docket/tests/` and pass `tests/test.sh` with zero failures and zero `__pycache__` directories in `skills/docket/` or `tests/`.

When ready to sync to an installed copy (only on explicit approval):

```bash
rsync -a --exclude='__pycache__/' --exclude='*.pyc' ~/Documents/Projects/docket/skills/docket/ ~/.agents/skills/docket/
```
