# Docket V2

Docket V2 is a zero-dependency Python 3.11+ orchestration platform unifying multi-agent coding runs (`run`), structured peer debates (`discuss`), and parallel context-isolated helpers (`spawn`) on a single SQLite WAL core and visible Herdr panes.

See [docs/docket-v2-architecture.html](docs/docket-v2-architecture.html) for the full design and roadmap.

## Build Status

Core V2 implementation complete across Phases 0-4 on branch `v2`:
- **Phase 0:** Clean V2 foundation, SQLite WAL schema, content-addressed blob store, `request_id` idempotency, transactional outbox, and single `authorize()` authority seam.
- **Phase 1:** Typed `DocketEngine`, unified `discuss` and `spawn` workflows (`CollabEngine`), and thin CLI surface.
- **Phase 2:** Private-index Git capture, isolated `--checkout` export, verify submit gate, public-entry `fix` fail-before gate, and baseline probes.
- **Phase 3:** Compact ~2-4 KB and delta prompts, 3 concise role playbooks, agent-managed `catalog`, and continuous `version: v2` feedback + role-scoped profiles with staleness decay.
- **Phase 4:** Visible-pane Herdr adapter, Stop-hook wakes + `doctor --test-wake`, unified foreground `conduct` loop with idle fallback nudging, transcript `usage` readers, explicit `sync`, and `finish`/`cancel` cleanup.
- **Phase 5:** Live matched benchmark vs. manual Opus + Sol (ready).
- **Phase 6:** `docket api --stdio` + local web UI (deferred).

## Running Tests

```bash
tests/test.sh
```
