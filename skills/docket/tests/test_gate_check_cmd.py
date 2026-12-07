"""A1/A4: fix criteria need an explicit check_cmd and intended failure; prose is never executed."""

from __future__ import annotations

import json
import unittest

from _gate_support import GitProjectCase, rows
from docket_cli.errors import DocketError, ValidationError

FIX = {
    "criterion_id": "A1",
    "kind": "fix",
    "description": "flag exists",
    "boundary_check": "touch PROSE_RAN",
    "check_cmd": "test -f fixed.flag || { echo NOT_FIXED; exit 1; }",
    "fail_signature": "NOT_FIXED",
}


class CheckCmdTests(GitProjectCase):
    def _draft(self, rid: str, crit: dict) -> dict:
        return self.engine.draft_contract("planner", rid, "M1", summary="s", criteria=[crit], boundary_rows=rows())

    def _new_run(self) -> str:
        rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        return rid

    def _submitted(self, **overrides: object) -> str:
        rid = self.frozen_run(criteria=[{**FIX, **overrides}])
        self.write("fixed.flag", "1\n")
        self.engine.submit_round("planner", rid, "M1", summary="fix", capture_git=True, run_verify=True)
        return rid

    def _sql(self, sql: str, *params: object) -> None:
        with self.store.write_tx() as conn:
            conn.execute(sql, params)

    def _approve(self, rid: str) -> dict:
        ms = self.milestone(rid)
        return self.engine.decide_round(
            "reviewer", rid, "M1", verdict="approve", summary="ok", probe_note="checked",
            expected_revision=ms["revision"],
        )

    def test_draft_validation(self) -> None:
        rid = self._new_run()
        cases = [
            ({k: v for k, v in FIX.items() if k != "check_cmd"}, "CHECK_CMD_REQUIRED"),
            ({k: v for k, v in FIX.items() if k != "fail_signature"}, "INTENDED_FAILURE_REQUIRED"),
            ({**FIX, "fail_signature": "("}, "INVALID_CHECK_SPEC"),
            ({**FIX, "targets": ["t.py::x"]}, "INVALID_CHECK_SPEC"),
            ({"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b", "timeout_s": 5},
             "INVALID_CHECK_SPEC"),
        ]
        for crit, code in cases:
            with self.subTest(code=code), self.assertRaises(ValidationError) as ctx:
                self._draft(rid, crit)
            self.assertEqual(ctx.exception.code, code)
        self._draft(rid, {"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"})
        crit = self._draft(rid, dict(FIX))
        self.assertTrue(crit["contract_id"])

    def test_invalid_amend_preserves_frozen_contract(self) -> None:
        rid = self.frozen_run(criteria=[dict(FIX)])
        before = self.milestone(rid)
        with self.assertRaises(ValidationError) as ctx:
            self.engine.amend_contract(
                "planner", rid, "M1", summary="s", reason="r", user_instruction="ok",
                criteria=[{k: v for k, v in FIX.items() if k != "check_cmd"}], boundary_rows=rows(),
            )
        self.assertEqual(ctx.exception.code, "CHECK_CMD_REQUIRED")
        after = self.milestone(rid)
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["frozen_contract_id"], before["frozen_contract_id"])

    def test_legacy_rows_fail_closed_at_submit(self) -> None:
        rid = self.frozen_run(criteria=[dict(FIX)])
        self.write("fixed.flag", "1\n")
        self._sql("UPDATE criteria SET check_cmd = NULL")
        with self.assertRaises(ValidationError) as ctx:
            self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        self.assertEqual(ctx.exception.code, "CHECK_CMD_REQUIRED")
        self.assertFalse((self.repo / "PROSE_RAN").exists())

        self._sql("UPDATE criteria SET check_cmd = ?, check_spec_json = NULL", FIX["check_cmd"])
        with self.assertRaises(ValidationError) as ctx:
            self.engine.submit_round("planner", rid, "M1", summary="s", capture_git=True, run_verify=True)
        self.assertEqual(ctx.exception.code, "INTENDED_FAILURE_REQUIRED")
        self.assertEqual(self.milestone(rid)["current_round"], 0)

    def test_approval_requires_frozen_spec_match(self) -> None:
        rid = self._submitted(timeout_s=1)
        with self.store.read_tx() as conn:
            good = conn.execute("SELECT fix_gate_json FROM rounds").fetchone()[0]
        gate = json.loads(good)
        self.assertEqual(gate["checks"][0]["spec"], {"timeout_s": 1, "fail_signature": "NOT_FIXED"})

        no_cmd = json.loads(good)
        no_cmd["checks"][0].pop("command")
        changed = json.loads(good)
        changed["checks"][0]["spec"]["timeout_s"] = 61
        no_spec = json.loads(good)
        no_spec["checks"][0].pop("spec")
        moved = json.loads(good)
        moved["checks"][0]["spec"]["cmd"] = moved["checks"][0].pop("command")
        bool_timeout = json.loads(good)
        bool_timeout["checks"][0]["spec"]["timeout_s"] = True
        for label, tampered in (
            ("no command", no_cmd), ("changed spec", changed), ("legacy record", no_spec), ("command moved into spec", moved),
            ("boolean timeout", bool_timeout),
        ):
            self._sql("UPDATE rounds SET fix_gate_json = ?", json.dumps(tampered))
            with self.subTest(label), self.assertRaises(DocketError) as ctx:
                self._approve(rid)
            self.assertEqual(ctx.exception.code, "FIX_EVIDENCE_MISSING")

        self._sql("UPDATE rounds SET fix_gate_json = ?", good)
        self._sql("UPDATE criteria SET check_cmd = ''")
        with self.assertRaises(ValidationError) as ctx:
            self._approve(rid)
        self.assertEqual(ctx.exception.code, "CHECK_CMD_REQUIRED")

        self._sql("UPDATE criteria SET check_cmd = ?", FIX["check_cmd"])
        self.assertEqual(self._approve(rid)["milestone_status"], "approved")

    def test_question_answer_approval_uses_same_gate_and_rolls_back(self) -> None:
        rid = self._submitted()
        ms = self.milestone(rid)
        dec = self.engine.decide_round(
            "reviewer", rid, "M1", verdict="holding_for_user", summary="ask", expected_revision=ms["revision"],
            findings=[{"bucket": "holding_question", "title": "Q", "observation": "which?", "options": ["approve", "rework"]}],
        )
        code = dec["question_codes"][0]
        self._sql("UPDATE criteria SET check_cmd = NULL")
        with self.assertRaises(ValidationError) as ctx:
            self.engine.answer_question("human", rid, code, choice="approve", user_instruction="approve it")
        self.assertEqual(ctx.exception.code, "CHECK_CMD_REQUIRED")
        with self.store.read_tx() as conn:
            q = conn.execute("SELECT status FROM questions WHERE code = ?", (code,)).fetchone()
            f = conn.execute("SELECT status FROM findings WHERE bucket = 'holding_question'").fetchone()
        self.assertEqual(q["status"], "open")
        self.assertEqual(f["status"], "open")

        self._sql("UPDATE criteria SET check_cmd = ?", FIX["check_cmd"])
        ans = self.engine.answer_question("human", rid, code, choice="approve", user_instruction="approve it")
        self.assertEqual(ans["milestone_status"], "approved")


class CorrectionPromptTests(GitProjectCase):
    def test_correction_delta_and_reviewer_show_frozen_check_settings(self) -> None:
        from docket_cli.prompts import render_builder_prompt, render_reviewer_prompt

        rid = self.frozen_run(criteria=[{**FIX, "timeout_s": 9, "max_timeout_s": 25}])
        self.write("fixed.flag", "1\n")
        self.engine.submit_round("planner", rid, "M1", summary="fix", capture_git=True, run_verify=True)
        reviewer = render_reviewer_prompt(self.engine, rid, "M1")
        self.assertIn("timeout 9s", reviewer)
        self.assertIn("max_timeout 25s", reviewer)
        ms = self.milestone(rid)
        self.engine.decide_round(
            "reviewer", rid, "M1", verdict="changes_requested", summary="again", probe_note="p",
            expected_revision=ms["revision"],
            findings=[{"bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "t", "observation": "o"}],
        )
        delta = render_builder_prompt(self.engine, rid, "M1", delta=True)
        self.assertIn("Frozen Checks:", delta)
        self.assertIn("signature /NOT_FIXED/", delta)
        self.assertIn("max_timeout 25s", delta)


if __name__ == "__main__":
    unittest.main()
