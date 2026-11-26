# Docket V2

Docket V2 is a zero-dependency Python 3.11+ orchestration platform unifying multi-agent coding runs (`run`), structured peer debates (`discuss`), and parallel context-isolated helpers (`spawn`) on a single SQLite WAL core and visible Herdr panes.

See [docs/docket-v2-architecture.html](docs/docket-v2-architecture.html) for the full design and roadmap.

## Build Status

Active development on branch `v2`:
- **Phase 0:** Clean V2 foundation, SQLite WAL schema, content-addressed blob store, `request_id` idempotency, transactional outbox, and single `authorize()` authority seam.
- **Phase 1:** Typed `DocketEngine`, unified `discuss` and `spawn` workflows (`CollabEngine`), and thin CLI surface.
- **Phases 2-5:** Git evidence and gates, critique/prompt redesign and catalog/feedback, Herdr/wakes/conductor, and benchmark validation (upcoming).

## Running Tests

```bash
tests/test.sh
```
