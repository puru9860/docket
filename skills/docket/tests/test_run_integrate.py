"""B5/B8: docket run integrate re-checks the final tree, and run finish requires a passing record."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from _gate_support import GitProjectCase, add_frozen, approve, report
from docket_cli.errors import AuthError, ConflictError, ValidationError

F = "tests/test_a.py"


class IntegrateTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.marker = Path(self._tmp.name) / "checks.log"

    def _crit(self, cid: str, cmd: str, kind: str = "feature", **extra: object) -> dict:
        return {"criterion_id": cid, "kind": kind, "description": "d", "boundary_check": "b", "check_cmd": cmd, **extra}

    def _two_milestones(self) -> str:
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        add_frozen(self.engine, rid, "M1", criteria=[self._crit("A1", f"echo A1 >> {self.marker} && test -f m1.txt")],
                   verify=["true"])
        self.write("m1.txt", "1\n")
        approve(self.engine, rid, "M1")
        fix = self._crit("B1", "test -f m2.txt || { echo NOT_FIXED; exit 1; }", kind="fix", fail_signature="NOT_FIXED")
        add_frozen(self.engine, rid, "M2", criteria=[fix], verify=["true"])
        self.write("m2.txt", "2\n")
        approve(self.engine, rid, "M2")
        return rid

    def _run_row(self, rid: str) -> dict:
        return self.engine.get_snapshot(run_id=rid)["runs"][0]

    def test_integrate_passes_dedupes_and_gates_finish(self) -> None:
        rid = self._two_milestones()
        res = self.engine.integrate_run("planner", rid, request_id="req_int_1")
        self.assertEqual(res["status"], "passed")
        by_cmd = {r["command"]: r["sources"] for r in res["results"]}
        self.assertEqual(by_cmd["true"], ["M1:verify#1", "M2:verify#1"])
        self.assertEqual(len(res["results"]), 3)
        self.assertEqual(self.engine.integrate_run("planner", rid, request_id="req_int_1"), res)
        self.assertEqual(self.marker.read_text().count("A1"), 1)
        self.assertEqual(self._run_row(rid)["integration"]["status"], "passed")
        fin = self.engine.finish_run("planner", rid)
        self.assertEqual(fin["status"], "completed")
        self.assertEqual(fin["integration"]["tree"], res["tree"])

    def test_failing_missing_and_stale_records_block_finish(self) -> None:
        rid = self._two_milestones()
        with self.assertRaises(ConflictError) as ctx:
            self.engine.finish_run("planner", rid)
        self.assertEqual(ctx.exception.code, "INTEGRATION_REQUIRED")

        (self.repo / "m1.txt").unlink()
        self.assertEqual(self.engine.integrate_run("planner", rid)["status"], "failed")
        self.assertEqual(self._run_row(rid)["integration"]["status"], "failed")
        with self.assertRaises(ConflictError):
            self.engine.finish_run("planner", rid)

        self.write("m1.txt", "1\n")
        self.assertEqual(self.engine.integrate_run("planner", rid)["status"], "passed")
        self.write("later.txt", "edit after integrate\n")
        with self.assertRaises(ConflictError) as ctx:
            self.engine.finish_run("planner", rid)
        self.assertEqual(ctx.exception.code, "INTEGRATION_REQUIRED")
        (self.repo / "later.txt").unlink()

        with self.store.write_tx() as conn:
            conn.execute("UPDATE milestones SET status = 'cancelled' WHERE run_id = ? AND code = 'M2'", (rid,))
        with self.assertRaises(ConflictError) as ctx:
            self.engine.finish_run("planner", rid)
        self.assertEqual(ctx.exception.code, "INTEGRATION_REQUIRED")
        self.assertEqual(self.engine.integrate_run("planner", rid)["status"], "passed")
        self.assertEqual(self.engine.finish_run("planner", rid)["status"], "completed")

    def test_cancelled_milestone_checks_are_excluded(self) -> None:
        rid = self._two_milestones()
        (self.repo / "m2.txt").unlink()
        self.assertEqual(self.engine.integrate_run("planner", rid)["status"], "failed")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE milestones SET status = 'cancelled' WHERE run_id = ? AND code = 'M2'", (rid,))
        res = self.engine.integrate_run("planner", rid)
        self.assertEqual(res["status"], "passed")
        self.assertNotIn("M2:B1", json.dumps(res["results"]))

    def test_override_needs_human_instruction(self) -> None:
        rid = self._two_milestones()
        with self.assertRaises(AuthError):
            self.engine.finish_run("planner", rid, integration_override=True)
        with self.assertRaises(ValidationError) as ctx:
            self.engine.finish_run("human", rid, integration_override=True, user_instruction="  ")
        self.assertEqual(ctx.exception.code, "USER_INSTRUCTION_REQUIRED")
        with self.assertRaises(AuthError):
            self.engine.finish_run("builder", rid, integration_override=True, user_instruction="ship")
        fin = self.engine.finish_run("planner", rid, integration_override=True, user_instruction="User: ship without integration")
        self.assertEqual(fin["integration"]["override"]["instruction"], "User: ship without integration")

    def test_pytest_checks_compare_against_initial_baseline(self) -> None:
        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed")))
        self.write("exit_code.txt", "1")
        self.git("add", "results.jsonl", "exit_code.txt")
        self.git("commit", "-qm", "pre-existing failure")
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        add_frozen(self.engine, rid, "M1", verify=[{"cmd": self.pytest_cmd(), "compare": "pytest", "targets": [f"{F}::t_ok"]}])
        self.write("app.py", "VALUE = 22\n")
        approve(self.engine, rid, "M1")
        self.assertEqual(self.engine.integrate_run("planner", rid)["status"], "passed")
        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed"), (f"{F}::t_new", "failed")))
        res = self.engine.integrate_run("planner", rid)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["results"][0]["new_failures"], [f"{F}::t_new"])

    def test_feature_check_must_exit_zero_even_in_pytest_mode(self) -> None:
        self.write("results.jsonl", report((f"{F}::t_old", "failed"), (f"{F}::t_ok", "passed")))
        self.write("exit_code.txt", "1")
        self.git("add", "results.jsonl", "exit_code.txt")
        self.git("commit", "-qm", "pre-existing failure")
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        add_frozen(self.engine, rid, "M1", criteria=[self._crit("A1", self.pytest_cmd(), compare="pytest")])
        self.write("app.py", "VALUE = 22\n")
        approve(self.engine, rid, "M1")
        res = self.engine.integrate_run("planner", rid)
        self.assertEqual(res["status"], "failed")
        self.assertNotIn("compare", res["results"][0])

    def test_ready_to_finish_wake_text_depends_on_git(self) -> None:
        from docket_cli.conductor import Conductor
        from docket_cli.herdr import HerdrClient

        cond = Conductor(self.store, HerdrClient(self.repo, runner=lambda argv, cwd: None))
        git_run = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        nogit = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        for rid, expect_integrate in ((git_run, True), (nogit, False)):
            ev = {"workflow_kind": "run", "workflow_id": rid, "event_type": "run.ready_to_finish", "event_id": 1,
                  "payload": {}, "milestone_id": None}
            text = cond._build_event_prompt(ev, {"role": "planner", "session_id": "s", "model": None, "generation": 1})
            self.assertEqual("run integrate" in text, expect_integrate)
            self.assertIn("run finish", text)

    def test_planner_help_conditions_integrate_on_git(self) -> None:
        from docket_cli.prompts import get_help_text

        text = get_help_text("planner")
        self.assertIn("Git-backed runs run `docket run integrate`", text)
        self.assertIn("non-Git runs call `docket run finish` directly", text)

    def test_missing_initial_baseline_and_non_git_runs(self) -> None:
        rid = self._two_milestones()
        with self.store.write_tx() as conn:
            conn.execute("UPDATE milestones SET baseline_tree = ? WHERE run_id = ?", ("0" * 40, rid))
        with self.assertRaises(ConflictError) as ctx:
            self.engine.integrate_run("planner", rid)
        self.assertEqual(ctx.exception.code, "INITIAL_BASELINE_MISSING")

        nogit = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        add_frozen(self.engine, nogit, "M1")
        sub = self.engine.submit_round("builder", nogit, "M1", summary="s")
        self.engine.decide_round("reviewer", nogit, "M1", verdict="approve", summary="ok", probe_note="p",
                                 expected_revision=sub["revision"])
        with self.assertRaises(ValidationError) as ctx:
            self.engine.integrate_run("planner", nogit)
        self.assertEqual(ctx.exception.code, "INTEGRATION_NOT_APPLICABLE")
        for caller in ("planner", "human"):
            with self.subTest(caller=caller), self.assertRaises(ValidationError) as ctx:
                self.engine.finish_run(caller, nogit, integration_override=True, user_instruction="ship")
            self.assertEqual(ctx.exception.code, "INTEGRATION_NOT_APPLICABLE")
        self.assertEqual(self.engine.finish_run("planner", nogit)["status"], "completed")

    def test_pre_b_store_migrates_on_open(self) -> None:
        import sqlite3

        from docket_cli.storage import ADDITIVE_COLUMNS, DocketStore

        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        db = sqlite3.connect(self.store.db_path)
        for table, column in (("runs", "integration_json"), ("contracts", "expects_edits"), ("rounds", "empty_delta_note"),
                              ("criteria", "check_spec_json"), ("milestones", "baseline_verify_json"),
                              ("rounds", "verify_results_sha256")):
            db.execute(f'ALTER TABLE "{table}" DROP COLUMN {column}')
        db.commit()
        db.close()
        reopened = DocketStore(self.repo)
        from docket_cli.engine import DocketEngine

        snap = DocketEngine(reopened).get_snapshot(run_id=rid)
        self.assertIsNone(snap["runs"][0]["integration"])
        with reopened.read_tx() as conn:
            for table, column, _ in ADDITIVE_COLUMNS:
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
                self.assertIn(column, cols)


if __name__ == "__main__":
    unittest.main()
