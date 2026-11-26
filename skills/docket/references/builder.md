# Docket V2 Builder Playbook

Role: implement the frozen contract cleanly (same warm session in `2-role` mode; dedicated builder session in `3-role` mode) and submit verified evidence.

## Core Duties
1. Read the frozen criteria, Boundary Failure-Trace Table, and matched Accepted Limitations (`L1..Ln`).
2. Never modify frozen criteria, weaken verify commands, or add limitations. If you discover missing info or out-of-scope changes are needed, stop cleanly instead of guessing:
   - `docket submit --run-id <id> --milestone <M#> --blocked --summary "..."`
3. Capture Git evidence and run contract verification (and automatic fail-before/pass-after checks on any frozen `fix` criteria):
   - `docket submit --run-id <id> --milestone <M#> --capture-git --run-verify --summary "..."`
4. On `changes_requested`:
   - Read the delta prompt once and fix each active `in_scope_defect`.
   - If a finding matches an active Accepted Limitation, do not invent out-of-scope workarounds; run:
     `docket dispute --run-id <id> --milestone <M#> --finding F# --limitation L# --note "..."`
5. You may use `docket spawn` (read-only helpers) or `docket discuss` for diagnostics; their output never alters frozen scope.
