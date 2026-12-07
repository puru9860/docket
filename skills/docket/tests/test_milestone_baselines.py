"""B2/B3/B4/B7: default dependencies, pinned baselines with drift, and empty-delta notes."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from _gate_support import SKILL_DIR, GitProjectCase, add_frozen, approve, rows
from docket_cli.errors import ValidationError
from docket_cli.prompts import render_builder_prompt, render_reviewer_prompt


class BaselineTests(GitProjectCase):
    def _run(self) -> str:
        return self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]

    def _ms(self, rid: str, code: str) -> dict:
        return next(m for m in self.engine.get_snapshot(run_id=rid)["runs"][0]["milestones"] if m["code"] == code)

    def _cancel(self, rid: str, code: str) -> None:
        with self.store.write_tx() as conn:
            conn.execute("UPDATE milestones SET status = 'cancelled' WHERE run_id = ? AND code = ?", (rid, code))

    def _approved_tree(self, rid: str, code: str) -> str:
        return self._ms(rid, code)["rounds"][-1]["candidate_tree"]

    def test_default_dependency_rules(self) -> None:
        rid = self._run()
        self.engine.add_milestone("planner", rid, code="M1", title="m1")
        self.assertEqual(self.engine.add_milestone("planner", rid, code="M2", title="m2")["depends_on"], ["M1"])
        self._cancel(rid, "M2")
        self.assertEqual(self.engine.add_milestone("planner", rid, code="M3", title="m3")["depends_on"], ["M1"])
        self.assertEqual(self.engine.add_milestone("planner", rid, code="M4", title="m4", depends_on=[])["depends_on"], [])

        cli = [sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--json", "milestone", "add",
               "--run-id", rid, "--title", "t"]
        out = subprocess.run(cli + ["--code", "M5", "--independent"], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout)["depends_on"], [])
        bad = subprocess.run(cli + ["--code", "M6", "--independent", "--depends-on", "M1"], capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("INVALID_DEPENDENCY", bad.stdout + bad.stderr)

        nogit = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        self.engine.add_milestone("planner", nogit, code="M1", title="m1")
        self.assertEqual(self.engine.add_milestone("planner", nogit, code="M2", title="m2")["depends_on"], [])

    def test_pin_at_freeze_with_drift_in_status_and_prompts(self) -> None:
        rid = self._run()
        add_frozen(self.engine, rid, "M1")
        self.write("app.py", "VALUE = 22\n")
        approve(self.engine, rid, "M1")
        self.write("app.py", "VALUE = 333\n")
        frz = add_frozen(self.engine, rid, "M2")
        self.assertEqual(frz["baseline_tree"], self._approved_tree(rid, "M1"))
        prov = self._ms(rid, "M2")["baseline_provenance"]
        self.assertEqual((prov["pinned_from"], prov["drift_from"], prov["drift_paths"]), ("M1", "M1", ["app.py"]))
        self.assertNotEqual(prov["live_tree"], frz["baseline_tree"])
        self.assertIn("pinned to M1's approved tree", render_builder_prompt(self.engine, rid, "M2"))
        self.assertIn("1 paths differ from M1's approved tree: app.py", render_builder_prompt(self.engine, rid, "M2"))
        self.engine.submit_round("builder", rid, "M2", summary="s", capture_git=True, run_verify=True)
        self.assertIn("pinned to M1's approved tree", render_reviewer_prompt(self.engine, rid, "M2"))

    def test_pin_at_dependent_refresh_and_after_accept_as_is(self) -> None:
        rid = self._run()
        add_frozen(self.engine, rid, "M1", max_correction_rounds=0)
        frz = add_frozen(self.engine, rid, "M2")
        self.assertIsNone(frz["baseline_tree"])
        self.write("app.py", "VALUE = 22\n")
        sub = self.engine.submit_round("builder", rid, "M1", summary="s", capture_git=True, run_verify=True)
        dec = self.engine.decide_round(
            "reviewer", rid, "M1", verdict="changes_requested", summary="no", probe_note="p", expected_revision=sub["revision"],
            findings=[{"bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
        )
        self.assertEqual(dec["milestone_status"], "escalated")
        self.write("app.py", "VALUE = 999999999\n")
        self.engine.answer_question("human", rid, dec["question_codes"][0], choice="accept_as_is", user_instruction="ship")
        self.assertEqual(self._ms(rid, "M2")["baseline_tree"], self._approved_tree(rid, "M1"))
        self.assertEqual(self._ms(rid, "M2")["baseline_provenance"]["drift_paths"], ["app.py"])

    def test_several_dependencies_and_cancelled_dependency(self) -> None:
        rid = self._run()
        add_frozen(self.engine, rid, "M1")
        self.write("app.py", "VALUE = 22\n")
        approve(self.engine, rid, "M1")
        add_frozen(self.engine, rid, "M2", depends_on=[])
        self.write("app.py", "VALUE = 333\n")
        approve(self.engine, rid, "M2")
        self.write("app.py", "VALUE = 4444\n")
        frz = add_frozen(self.engine, rid, "M3", depends_on=["M2", "M1"])
        prov = self._ms(rid, "M3")["baseline_provenance"]
        self.assertEqual(frz["baseline_tree"], prov["live_tree"])
        self.assertNotIn("pinned_from", prov)
        self.assertEqual((prov["drift_from"], prov["drift_paths"]), ("M2", ["app.py"]))

        self.engine.add_milestone("planner", rid, code="M4", title="m4", depends_on=[])
        self._cancel(rid, "M4")
        frz = add_frozen(self.engine, rid, "M5", depends_on=["M4"])
        self.assertTrue(frz["ready_to_build"])
        prov = self._ms(rid, "M5")["baseline_provenance"]
        self.assertEqual((prov["drift_from"], prov["drift_from_status"], prov["drift_paths"]), ("M4", "cancelled", None))
        self.assertEqual(prov["live_tree"], frz["baseline_tree"])
        self.assertIn("M4 was cancelled without a recorded tree", render_builder_prompt(self.engine, rid, "M5"))

    def test_cancellation_through_answer_releases_frozen_dependent(self) -> None:
        rid = self._run()
        add_frozen(self.engine, rid, "M1")
        self.assertIsNone(add_frozen(self.engine, rid, "M2")["baseline_tree"])
        self.write("app.py", "VALUE = 22\n")
        sub = self.engine.submit_round("builder", rid, "M1", summary="m1 work", capture_git=True, run_verify=True)
        dec = self.engine.decide_round(
            "reviewer", rid, "M1", verdict="holding_for_user", summary="ask", expected_revision=sub["revision"],
            findings=[{"bucket": "holding_question", "title": "Q", "observation": "?", "options": ["go"]}],
        )
        self.engine.answer_question("human", rid, dec["question_codes"][0], choice="go", user_instruction="go")
        res = self.engine.submit_round("builder", rid, "M1", summary="stuck", blocked=True)
        self.write("app.py", "VALUE = 4444\n")
        self.engine.answer_question("planner", rid, res["question_code"], choice="cancel", user_instruction="cancel M1")
        m2 = self._ms(rid, "M2")
        self.assertIsNotNone(m2["baseline_tree"])
        prov = m2["baseline_provenance"]
        self.assertEqual((prov["drift_from"], prov["drift_from_status"], prov["drift_paths"]), ("M1", "cancelled", ["app.py"]))
        self.assertNotIn("pinned_from", prov)
        self.write("app.py", "VALUE = 55555\n")
        self.engine.submit_round("builder", rid, "M2", summary="s", capture_git=True, run_verify=True)
        self.assertIn("M1's last submitted tree", render_builder_prompt(self.engine, rid, "M2"))
        self.assertIn("Baseline: live worktree capture", render_reviewer_prompt(self.engine, rid, "M2"))

    def test_cancelled_before_submitting_measures_drift_from_its_baseline(self) -> None:
        rid = self._run()
        add_frozen(self.engine, rid, "M1")
        self.assertIsNone(add_frozen(self.engine, rid, "M2")["baseline_tree"])
        res = self.engine.submit_round("builder", rid, "M1", summary="stuck", blocked=True)
        self.write("app.py", "VALUE = 22\n")
        self.engine.answer_question("planner", rid, res["question_code"], choice="cancel", user_instruction="cancel M1")
        frz3 = add_frozen(self.engine, rid, "M3", depends_on=["M1"])
        for code in ("M2", "M3"):
            prov = self._ms(rid, code)["baseline_provenance"]
            self.assertEqual((prov["drift_ref"], prov["drift_paths"]), ("baseline", ["app.py"]), code)
            self.assertIn("cancelled M1's frozen baseline: app.py", render_builder_prompt(self.engine, rid, code))
        self.assertEqual(frz3["baseline_tree"], self._ms(rid, "M3")["baseline_provenance"]["live_tree"])

    def test_approved_prerequisite_without_tree_fails(self) -> None:
        rid = self._run()
        add_frozen(self.engine, rid, "M1")
        self.write("app.py", "VALUE = 22\n")
        approve(self.engine, rid, "M1")
        with self.store.write_tx() as conn:
            conn.execute("UPDATE rounds SET candidate_tree = NULL")
        self.engine.add_milestone("planner", rid, code="M2", title="m2")
        self.engine.draft_contract("planner", rid, "M2", summary="s", boundary_rows=rows(),
                                   criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}])
        with self.assertRaises(Exception) as ctx:
            self.engine.freeze_contract("planner", rid, "M2", user_instruction="freeze")
        self.assertEqual(getattr(ctx.exception, "code", None), "APPROVED_TREE_MISSING")


class LegacyReplayTests(GitProjectCase):
    """Requests committed before A/B added payload fields must still replay byte-for-byte."""

    def _seed(self, request_id: str, command: str, caller: str, payload: dict) -> None:
        from docket_cli.common import canonical_json, sha256_json, utc_now

        with self.store.write_tx() as conn:
            conn.execute(
                "INSERT INTO operations (request_id, command, caller, payload_sha256, response_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (request_id, command, caller, sha256_json(payload), canonical_json({"legacy": True, "request_id": request_id}), utc_now()),
            )

    def test_pre_b_requests_replay_and_changed_requests_conflict(self) -> None:
        from docket_cli.errors import IdempotencyError

        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        crit = [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}]
        self._seed("r_add", "milestone.add", "planner", {
            "run_id": rid, "code": "M1", "title": "m", "depends_on": [], "builder_harness": None, "builder_model": None,
            "reviewer_harness": None, "reviewer_model": None, "max_correction_rounds": 2})
        self.assertTrue(self.engine.add_milestone("planner", rid, code="M1", title="m", request_id="r_add")["legacy"])
        with self.assertRaises(IdempotencyError):
            self.engine.add_milestone("planner", rid, code="M1", title="m", depends_on=[], request_id="r_add")

        self._seed("r_draft", "contract.draft", "planner", {
            "run_id": rid, "milestone_ref": "M1", "summary": "s", "criteria": crit, "boundary_rows": rows(), "checklist": [],
            "verify_cmds": [], "questions": [], "expected_revision": None})
        res = self.engine.draft_contract("planner", rid, "M1", summary="s", criteria=crit, boundary_rows=rows(), request_id="r_draft")
        self.assertTrue(res["legacy"])
        with self.assertRaises(IdempotencyError):
            self.engine.draft_contract("planner", rid, "M1", summary="s", criteria=crit, boundary_rows=rows(),
                                       expects_edits=False, request_id="r_draft")

        self._seed("r_sub", "round.submit", "builder", {
            "run_id": rid, "milestone_ref": "M1", "summary": "s", "blocked": False, "candidate_tree": None, "diff_sha256": None,
            "changed_paths": [], "verify_status": "not_run", "verify_log_sha256": None, "fix_gate": None, "capture_git": True,
            "run_verify": True, "fix_check_cmds": {}, "expected_revision": None})
        res = self.engine.submit_round("builder", rid, "M1", summary="s", capture_git=True, run_verify=True, request_id="r_sub")
        self.assertTrue(res["legacy"])
        with self.assertRaises(IdempotencyError):
            self.engine.submit_round("builder", rid, "M1", summary="s", capture_git=True, run_verify=True,
                                     empty_delta_note="why", request_id="r_sub")

        self._seed("r_fin", "run.finish", "planner", {"run_id": rid})
        self.assertTrue(self.engine.finish_run("planner", rid, request_id="r_fin")["legacy"])
        with self.assertRaises(IdempotencyError):
            self.engine.finish_run("planner", rid, integration_override=True, user_instruction="x", request_id="r_fin")


class EmptyDeltaTests(GitProjectCase):
    def _submit(self, rid: str, **kwargs: object) -> dict:
        return self.engine.submit_round("builder", rid, "M1", summary="s", capture_git=True, run_verify=True, **kwargs)

    def _reject(self, rid: str) -> None:
        ms = self.milestone(rid)
        self.engine.decide_round(
            "reviewer", rid, "M1", verdict="changes_requested", summary="again", probe_note="p", expected_revision=ms["revision"],
            findings=[{"bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
        )

    def test_note_required_stored_hashed_and_shown(self) -> None:
        rid = self.frozen_run(expects_edits=True)
        for note in (None, "   "):
            with self.subTest(note=note), self.assertRaises(ValidationError) as ctx:
                self._submit(rid, empty_delta_note=note)
            self.assertEqual(ctx.exception.code, "EMPTY_DELTA_NOTE_REQUIRED")
        first = self._submit(rid, empty_delta_note="  already fixed upstream  ")
        ev = self.engine.get_round_evidence(rid, "M1")
        self.assertEqual(ev["empty_delta_note"], "already fixed upstream")
        self.assertEqual(self.milestone(rid)["rounds"][-1]["empty_delta_note"], "already fixed upstream")
        self.assertIn("builder's explanation: already fixed upstream", render_reviewer_prompt(self.engine, rid, "M1"))
        self._reject(rid)
        second = self._submit(rid, empty_delta_note="different reason")
        self.assertNotEqual(first["evidence_sha256"], second["evidence_sha256"])

    def test_expects_edits_false_non_git_and_blocked(self) -> None:
        rid = self.frozen_run(expects_edits=False)
        self.assertEqual(self._submit(rid)["round_number"], 1)
        self.assertFalse(self.engine.get_snapshot(run_id=rid)["runs"][0]["milestones"][0]["contracts"][-1]["expects_edits"])

        hashes = set()
        for flag in (True, False):
            r = self.engine.create_run("planner", title="t", goal="g")["run_id"]
            self.engine.add_milestone("planner", r, code="M1", title="m")
            hashes.add(self.engine.draft_contract(
                "planner", r, "M1", summary="s", boundary_rows=rows(), expects_edits=flag,
                criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
            )["contract_sha256"])
        self.assertEqual(len(hashes), 2)
        with self.assertRaises(ValidationError):
            self.engine.draft_contract("planner", r, "M1", summary="s", boundary_rows=rows(), expects_edits="yes",
                                       criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}])

        nogit = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        add_frozen(self.engine, nogit, "M1")
        self.assertEqual(self.engine.submit_round("builder", nogit, "M1", summary="s")["round_number"], 1)

        blocked = self.frozen_run(expects_edits=True)
        res = self.engine.submit_round("builder", blocked, "M1", summary="stuck", blocked=True)
        self.assertEqual(res["milestone_status"], "holding_for_user")


if __name__ == "__main__":
    unittest.main()
