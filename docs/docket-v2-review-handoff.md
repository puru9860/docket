# Docket V2 review handoff

The remaining review findings on `v2` at `d30e3c9` concern fix evidence, concurrent verification, run cleanup, request replay, and skill usage. The implementor already has the Phase 4 work on Herdr pane and agent launch via `HerdrClient` and `catalog.json`, stdin session routing for both wake hooks, and transcript auto-discovery. `docket-v2-architecture.html` records the approved plan.

## P1 Fix submissions can skip fail-before verification

In a Git-backed run, freeze a `fix` criterion whose `boundary_check` fails on the baseline. Use a general verify command that passes independently of the fix. Leave the tree unchanged, submit with `--capture-git --run-verify` as the builder playbook shows, then approve with `decide`. Both commands succeed. The submission only runs the fail-before gate when the caller supplies `--fix-cmds-json`, and approval accepts the round without that evidence. [Builder playbook](../skills/docket/references/builder.md#L9) · [Submission gate](../skills/docket/docket_cli/engine.py#L1369) · [Approval](../skills/docket/docket_cli/engine.py#L1797)

Use the frozen contract as the source of required fix checks. Require fail-before and pass-after evidence for every `fix` criterion before approval. Add regression cases for an unchanged tree, a submission with missing or partial fix evidence, and a genuine fix. [Existing gate test](../skills/docket/tests/test_phase2_evidence.py#L150)

## P1 A contract amendment can inherit verification from an older contract

Start `submit --capture-git --run-verify` without `--expected-revision`. While the original verify command is running, use `plan amend` to replace it with `false`. Let the original check finish successfully. The round records `verify_status=passed` against the amended contract. The submit path reads the old contract before verification and fetches the current contract ID again when inserting the round. [Preflight](../skills/docket/docket_cli/engine.py#L1328) · [Round commit](../skills/docket/docket_cli/engine.py#L1434)

Check the observed milestone revision and frozen contract ID in the write transaction after external verification, including when the caller omits `--expected-revision`. In the regression test, pause verification with a marker, amend the contract, release the check, and assert that submission conflicts and creates no round. Keep the verify subprocess outside the write transaction.

## P1 Finishing a run removes another run’s verification checkout

Start Git-backed verification for run B and pause its verify command before it reads an exported file. Finish run A in the same project and release the check. Run A deletes the export and run B’s submission fails. Both `run finish` and `run cancel` call a helper that removes every entry in the shared `.docket/v2/work/` directory. [Cleanup helper](../skills/docket/docket_cli/common.py#L84) · [Finish](../skills/docket/docket_cli/engine.py#L2780) · [Cancel](../skills/docket/docket_cli/engine.py#L2838)

Give temporary evidence exports run-scoped ownership and clean up only the target run’s exports. Exercise both finish and cancel while another run verifies, and assert that the other run can finish verification successfully.

## P2 An exact submission retry fails after success

Submit a valid round with `--request-id`, `--capture-git`, and `--run-verify`. Run the identical command again. The retry returns `INVALID_MILESTONE_STATE` because preflight sees `submitted` before the idempotency lookup. [Submission preflight](../skills/docket/docket_cli/engine.py#L1328) · [Idempotent store operation](../skills/docket/docket_cli/storage.py#L584)

Look up the recorded operation using the original request inputs before running state checks, capture, or verification. Preserve the conflict for different inputs using the same request ID. Test response equality, one recorded round, and no second verification invocation, including when the checkout changes after the first submit.

## P2 Skill and playbook entry points

`SKILL.md` lists inspection commands and `docket help planner`, but gives an installed agent no starting sequence for a coding run, discussion, or spawn. Add concise, tested starting points for all three workflows and an invocation path for an agent outside the Docket source checkout. The builder playbook’s `docket submit --blocked --summary "…"` also fails argument parsing. Include `--run-id` and `--milestone` in the blocker example. Update the normal submission example to reflect the fix gate behavior once it lands. [Skill](../skills/docket/SKILL.md#L14) · [Builder playbook](../skills/docket/references/builder.md#L7) · [Submit arguments](../skills/docket/docket_cli/cli.py#L246)

## Regression check for the wake routing work

The existing Stop wrapper returned exit `2` twice with the same event, and did so again for a finished run. The wrapper only supplies a cursor when `DOCKET_AFTER_EVENT` is present, and `watch` can return old events without consulting pickup or session status. When the stdin routing change lands, verify that an eligible event wakes the intended session, a subsequent Stop after pickup exits quietly, and a finished or cancelled run stays quiet. `doctor --test-wake` currently checks the internal watcher and receipt functions, so run this check through the hook wrappers. [Stop wrapper](../skills/docket/hooks/wake.sh#L19) · [Watcher](../skills/docket/docket_cli/wakes.py#L33) · [Doctor self-test](../skills/docket/docket_cli/wakes.py#L151)

All 26 existing tests passed on the reviewed commit. The failure cases above were reproduced through the CLI and hook wrapper in temporary projects. Add regression coverage under `skills/docket/tests/` and run `tests/test.sh`.
