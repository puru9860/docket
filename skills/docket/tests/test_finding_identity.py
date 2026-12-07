"""C1/C2/C4: stable finding keys with explicit carry or resolution, and blockers with scenario and impact."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from _gate_support import SKILL_DIR, GitProjectCase, add_frozen
from docket_cli.common import canonical_json, sha256_json, utc_now
from docket_cli.errors import ValidationError
from docket_cli.prompts import render_builder_prompt, render_reviewer_prompt


def defect(title: str, **extra: object) -> dict:
    return {"bucket": "in_scope_defect", "criterion_id": "A1", "title": title, "observation": "o",
            "scenario": "call X twice", "impact": "data loss", **extra}


class FindingIdentityTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        add_frozen(self.engine, self.rid, "M1", max_correction_rounds=5)

    def _submit(self) -> dict:
        return self.engine.submit_round("builder", self.rid, "M1", summary="s")

    def _decide(self, verdict: str = "changes_requested", findings: list | None = None, **kw: object) -> dict:
        ms = self.milestone(self.rid)
        return self.engine.decide_round("reviewer", self.rid, "M1", verdict=verdict, summary="s", probe_note="p",
                                        findings=findings or [], expected_revision=ms["revision"], **kw)

    def _findings(self) -> list[dict]:
        return [f for r in self.milestone(self.rid)["rounds"] for f in r["findings"]]

    def test_keys_carry_resolve_across_a_blocked_round(self) -> None:
        self._submit()
        self._decide(findings=[defect("first")])
        self._submit()
        self._decide(findings=[defect("first again", carries="K1"), defect("second")])
        blocked = self.engine.submit_round("builder", self.rid, "M1", summary="stuck", blocked=True)
        self.engine.answer_question("human", self.rid, blocked["question_code"], choice="resume")
        self._submit()
        dec = self._decide(findings=[defect("second still", carries="K2")], resolved_keys=["K1"])
        self.assertEqual([f["key"] for f in dec["findings"]], ["K2"])
        rows = [(f["key"], f["status"], f["resolution_note"]) for f in self._findings()]
        self.assertEqual(rows[0], ("K1", "resolved", "Resolved in round 4"))
        self.assertEqual(rows[1], ("K1", "resolved", "Resolved in round 4"))
        self.assertEqual(rows[2][:2], ("K2", "open"))
        self.assertEqual(rows[3][:2], ("K2", "carried_regression"))
        ev = self.engine.get_round_evidence(self.rid, "M1")
        self.assertEqual(ev["findings"][0]["key"], "K2")
        self.assertEqual((ev["findings"][0]["scenario"], ev["findings"][0]["impact"]), ("call X twice", "data loss"))
        self._submit()
        self.assertEqual(self._decide("approve", resolved_keys=["K2"])["milestone_status"], "approved")
        self.assertEqual(self._findings()[-1]["resolution_note"], "Resolved in round 5")

    def test_invalid_dispositions_change_nothing(self) -> None:
        self._submit()
        self._decide(findings=[defect("first")])
        self._submit()
        before = self.milestone(self.rid)["revision"]
        cases = {
            "undisposed": ([defect("other")], None, "DISPOSITION_REQUIRED"),
            "unknown key": ([defect("x", carries="K9")], ["K1"], "DISPOSITION_REQUIRED"),
            "carried twice": ([defect("x", carries="K1"), defect("y", carries="K1")], None, "DISPOSITION_REQUIRED"),
            "carried and resolved": ([defect("x", carries="K1")], ["K1"], "DISPOSITION_REQUIRED"),
        }
        for label, (findings, resolved, code) in cases.items():
            with self.subTest(label), self.assertRaises(ValidationError) as ctx:
                self._decide(findings=findings, resolved_keys=resolved)
            self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(ValidationError) as ctx:
            self._decide("approve", findings=[defect("x", carries="K1")])
        self.assertEqual(ctx.exception.code, "VERDICT_CONFLICT")
        for label, kw in (("approve leaves K1 open", {}), ("queued note carries K1", {
                "findings": [{"bucket": "queued_note", "title": "n", "observation": "o", "carries": "K1"}]})):
            with self.subTest(label), self.assertRaises(ValidationError) as ctx:
                self._decide("approve", **kw)
            self.assertEqual(ctx.exception.code, "DISPOSITION_REQUIRED")
        self.assertEqual(self.milestone(self.rid)["revision"], before)
        self.assertEqual(len(self._findings()), 1)

    def test_blocker_evidence_types_and_verdicts(self) -> None:
        self._submit()
        for verdict in ("changes_requested", "holding_for_user"):
            for bad in ({"scenario": "   "}, {"impact": 7}, {"scenario": None}):
                with self.subTest(verdict=verdict, bad=bad), self.assertRaises(ValidationError) as ctx:
                    self._decide(verdict, findings=[{**defect("x"), **bad}])
                self.assertEqual(ctx.exception.code, "BLOCKER_EVIDENCE_REQUIRED")
        with self.assertRaises(ValidationError) as ctx:
            self._decide(findings=[{**defect("x"), "bucket": " in_scope_defect ", "scenario": ""}])
        self.assertEqual(ctx.exception.code, "BLOCKER_EVIDENCE_REQUIRED")
        demoted = self._decide("approve", findings=[{"bucket": "in_scope_defect", "criterion_id": "A1", "title": "old bug",
                                                      "observation": "o", "baseline_reproduced": True}])
        self.assertEqual(demoted["milestone_status"], "approved")

    def test_dispute_drop_and_amendment_reopen(self) -> None:
        from _gate_support import rows

        self.engine.add_limitation("human", statement="known", paths=["app.py"], rationale="r")
        self._submit()
        self._decide(findings=[defect("first"), defect("second")])
        q = self.engine.dispute_finding("builder", self.rid, "M1", "F1", limitation_id="L1")["question_code"]
        self.engine.answer_question("human", self.rid, q, choice="covered")
        self.assertEqual(self._findings()[0]["status"], "dropped_covered")
        self._submit()
        self.assertEqual(self._decide(findings=[defect("second", carries="K2")])["findings"][0]["key"], "K2")

        q2 = self.engine.dispute_finding("builder", self.rid, "M1", "F1", limitation_id="L1")["question_code"]
        self.assertEqual(self._findings()[-1]["status"], "disputed")
        crit = [{"criterion_id": "A1", "kind": "feature", "description": "d2", "boundary_check": "b"}]
        self.engine.amend_contract("human", self.rid, "M1", summary="s2", reason="r", criteria=crit, boundary_rows=rows(),
                                   user_instruction="amend")
        self.assertEqual(self._findings()[-1]["status"], "open")
        with self.store.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT status FROM questions WHERE code = ?", (q2,)).fetchone()[0], "cancelled")

    def test_demoted_carry_disposes_key_and_legacy_keys_need_nothing(self) -> None:
        self._submit()
        self._decide(findings=[defect("first")])
        self._submit()
        dec = self._decide(findings=[defect("pre-existing", carries="K1", baseline_reproduced=True), defect("other")])
        self.assertEqual(dec["demoted_findings"], ["F1"])
        self._submit()
        self.assertEqual(self._decide(findings=[defect("other", carries="K2")])["findings"][0]["key"], "K2")

        with self.store.write_tx() as conn:
            conn.execute("UPDATE findings SET finding_key = NULL")
        self._submit()
        self.assertEqual(self._decide(findings=[defect("after legacy")])["milestone_status"], "changes_requested")

    def test_pre_c_decide_replays_and_cli_resolved(self) -> None:
        self._submit()
        payload = {"run_id": self.rid, "milestone_ref": "M1", "verdict": "changes_requested", "summary": "s",
                   "probe_note": "p", "findings": [], "evidence_sha256": None, "expected_revision": None}
        with self.store.write_tx() as conn:
            conn.execute(
                "INSERT INTO operations (request_id, command, caller, payload_sha256, response_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("r_dec", "round.decide", "reviewer", sha256_json(payload), canonical_json({"legacy": True}), utc_now()),
            )
        res = self.engine.decide_round("reviewer", self.rid, "M1", verdict="changes_requested", summary="s", probe_note="p",
                                       findings=[], request_id="r_dec")
        self.assertTrue(res["legacy"])

        self._decide(findings=[defect("a"), defect("b")])
        self._submit()
        cli = [sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--json", "--caller", "reviewer",
               "decide", "--run-id", self.rid, "--milestone", "M1", "--verdict", "changes_requested", "--summary", "s",
               "--probe-note", "p", "--findings-json", json.dumps([defect("c")]), "--resolved", "K1", "--resolved", "K2"]
        out = subprocess.run(cli, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual([f["status"] for f in self._findings()[:2]], ["resolved", "resolved"])

    def test_prompts_show_keys_evidence_and_open_list(self) -> None:
        self._submit()
        self._decide(findings=[defect("first")])
        delta = render_builder_prompt(self.engine, self.rid, "M1", delta=True)
        self.assertIn("- K1/F1 [open] (A1): first - o | scenario: call X twice | impact: data loss", delta)
        blocked = self.engine.submit_round("builder", self.rid, "M1", summary="stuck", blocked=True)
        self.engine.answer_question("human", self.rid, blocked["question_code"], choice="resume")
        self.assertIn("- K1/F1 [open]", render_builder_prompt(self.engine, self.rid, "M1", delta=True))
        self._submit()
        reviewer = render_reviewer_prompt(self.engine, self.rid, "M1")
        self.assertIn("Open defects from the last reviewed round", reviewer)
        self.assertIn("- K1/F1 [open] (A1): first - o | scenario: call X twice | impact: data loss", reviewer)
        self.assertIn('"scenario"', reviewer)


if __name__ == "__main__":
    unittest.main()
