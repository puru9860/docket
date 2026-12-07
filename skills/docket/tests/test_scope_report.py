"""E2/E4/E6: advisory scope report per round and contract non-goals."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest

from _gate_support import SKILL_DIR, GitProjectCase, rows
from docket_cli.engine import DocketEngine, scope_report
from docket_cli.errors import AuthError, IdempotencyError, ValidationError
from docket_cli.prompts import render_builder_prompt, render_reviewer_prompt
from docket_cli.storage import DocketStore

CRIT = [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}]
DEFECT = {"bucket": "in_scope_defect", "criterion_id": "A1", "title": "t", "observation": "o", "scenario": "s", "impact": "i"}


def path_rows(*paths: str) -> list[dict]:
    out = rows()
    out[0]["paths"] = list(paths)
    return out


class ScopeMatchingTests(unittest.TestCase):
    def test_matching_rules(self) -> None:
        cases = [
            (["src/a"], ["src/a", "src/a/x.py", "src/ab", "Src/a"], ["src/ab", "Src/a"]),
            (["./src/a/"], ["src/a/x.py"], []),
            (["src/*.py"], ["src/x.py", "src/d/x.py"], ["src/d/x.py"]),
            (["src/**"], ["src/d/e/x.py", "srcx/y.py"], ["srcx/y.py"]),
            (["src/**/x.py"], ["src/x.py", "src/a/b/x.py", "src/a/y.py"], ["src/a/y.py"]),
            (["a?.py"], ["ab.py", "a/.py"], ["a/.py"]),
            (["src/**"], ["src/a\nb.py", "src/d\ne/x.py"], []),
            (["src/**/x.py", "s*.py"], ["src/a\nb/x.py", "s\nt.py"], []),
        ]
        for declared, changed, outside in cases:
            with self.subTest(declared=declared):
                self.assertEqual(scope_report(declared, changed)["outside_boundary_paths"], outside)
        self.assertEqual(scope_report(["", " "], ["x"]), {"status": "no_boundary_paths", "boundary_paths": [],
                                                          "outside_boundary_paths": None})
        self.assertEqual(scope_report(["x"], ["x"])["status"], "within")


class ScopeReportTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.rid = self.engine.create_run("planner", title="t", goal="g", repo_root=str(self.repo))["run_id"]
        self.engine.add_milestone("planner", self.rid, code="M1", title="m", max_correction_rounds=4)

    def _freeze(self, rows_: list[dict], **kw: object) -> None:
        self.engine.draft_contract("planner", self.rid, "M1", summary="s", criteria=CRIT, boundary_rows=rows_, **kw)
        self.engine.freeze_contract("planner", self.rid, "M1", user_instruction="freeze")

    def _submit(self) -> dict:
        return self.engine.submit_round("builder", self.rid, "M1", summary="s", capture_git=True)

    def _decide(self, verdict: str, sub: dict, **kw: object) -> dict:
        return self.engine.decide_round("reviewer", self.rid, "M1", verdict=verdict, summary="s", probe_note="p",
                                        expected_revision=sub["revision"], **kw)

    def test_report_is_pinned_to_the_round_contract_and_never_blocks(self) -> None:
        self._freeze(path_rows("app.py"))
        self.write("app.py", "VALUE = 2\n")
        self.write("other.py", "X = 1\n")
        sub = self._submit()
        ev1 = self.engine.get_round_evidence(self.rid, "M1")
        self.assertEqual(ev1["scope_report"]["outside_boundary_paths"], ["other.py"])
        self._decide("changes_requested", sub, findings=[DEFECT])

        self.engine.amend_contract("planner", self.rid, "M1", summary="s", reason="r", criteria=CRIT,
                                   boundary_rows=path_rows("app.py", "other.py"), user_instruction="User: widen")
        again = self.engine.get_round_evidence(self.rid, "M1", round_number=1)
        self.assertEqual((again["scope_report"], again["evidence_sha256"]), (ev1["scope_report"], ev1["evidence_sha256"]))

        self.write("app.py", "VALUE = 3\n")
        sub2 = self._submit()
        rounds = self.milestone(self.rid)["rounds"]
        self.assertEqual([r["scope_report"]["status"] for r in rounds], ["outside", "within"])
        self.assertEqual(self.engine.get_round_evidence(self.rid, "M1")["scope_report"]["status"], "within")
        self.assertIn("Scope (advisory): every changed path is within the boundary paths.",
                      render_reviewer_prompt(self.engine, self.rid, "M1"))
        self.assertEqual(self._decide("approve", sub2, resolved_keys=["K1"])["milestone_status"], "approved")

    def test_reviewer_prompt_shows_advisory_scope_and_legacy_rounds_get_reports(self) -> None:
        self._freeze(path_rows("app.py"), non_goals=["no new CLI flags"])
        self.write("other.py", "X = 1\n")
        sub = self._submit()
        prompt = render_reviewer_prompt(self.engine, self.rid, "M1")
        self.assertIn("Scope (advisory, never blocks by itself): changed outside the boundary paths: other.py", prompt)
        self.assertIn("- no new CLI flags", prompt)
        self.assertEqual(self._decide("approve", sub)["milestone_status"], "approved")

        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        self.engine.draft_contract("planner", rid, "M1", summary="s", criteria=CRIT, boundary_rows=path_rows())
        self.engine.freeze_contract("planner", rid, "M1", user_instruction="freeze")
        self.engine.submit_round("builder", rid, "M1", summary="legacy", changed_paths=["x.py"])
        self.assertEqual(self.engine.get_round_evidence(rid, "M1")["scope_report"]["status"], "no_boundary_paths")
        self.assertIn("declares no boundary paths", render_reviewer_prompt(self.engine, rid, "M1"))


class NonGoalsTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        self.engine.add_milestone("planner", self.rid, code="M1", title="m")

    def _draft(self, **kw: object) -> dict:
        return self.engine.draft_contract("planner", self.rid, "M1", summary="s", criteria=CRIT, boundary_rows=rows(), **kw)

    def _contracts(self) -> list[dict]:
        return self.milestone(self.rid)["contracts"]

    def test_validation_storage_and_prompts(self) -> None:
        self._draft(non_goals=[" no retries "])
        self.assertEqual(self._contracts()[-1]["non_goals"], ["no retries"])
        for bad in ("no retries", [""], ["ok", 3], [None]):
            with self.subTest(bad=bad), self.assertRaises(ValidationError) as ctx:
                self._draft(non_goals=bad)
            self.assertEqual(ctx.exception.code, "INVALID_NON_GOALS")
        self.assertEqual(len(self._contracts()), 1)

        self.engine.freeze_contract("planner", self.rid, "M1", user_instruction="freeze")
        self.assertIn("Non-goals (out of scope for this milestone):\n- no retries", render_builder_prompt(self.engine, self.rid, "M1"))
        self.engine.amend_contract("planner", self.rid, "M1", summary="s", reason="r", criteria=CRIT, boundary_rows=rows(),
                                   non_goals=["no retries", "no new flags"], user_instruction="User: add a non-goal")
        delta = render_builder_prompt(self.engine, self.rid, "M1", delta=True)
        self.assertIn("Amended Non-goals: no retries; no new flags", delta)
        self.engine.amend_contract("planner", self.rid, "M1", summary="s", reason="r", criteria=CRIT, boundary_rows=rows(),
                                   user_instruction="User: drop them")
        self.assertEqual(self._contracts()[-1]["non_goals"], [])
        self.assertIn("Amended Non-goals: (none)", render_builder_prompt(self.engine, self.rid, "M1", delta=True))
        self.assertNotIn("Non-goals", render_builder_prompt(self.engine, self.rid, "M1"))

    def test_non_goals_change_is_never_a_mechanical_amend(self) -> None:
        verify = [{"cmd": "make t", "timeout_s": 60, "max_timeout_s": 120}]
        self._draft(verify_cmds=verify)
        self.engine.freeze_contract("planner", self.rid, "M1", user_instruction="freeze")
        amend = dict(summary="s", reason="slow CI", criteria=CRIT, boundary_rows=rows(), verify_cmds=[{**verify[0], "timeout_s": 90}])
        with self.assertRaises(AuthError) as ctx:
            self.engine.amend_contract("planner", self.rid, "M1", non_goals=["x"], **amend)
        self.assertEqual(ctx.exception.code, "USER_INSTRUCTION_REQUIRED")
        self.engine.amend_contract("planner", self.rid, "M1", **amend)
        self.assertTrue(self._contracts()[-1]["amendment_reason"].startswith("[mechanical timeout]"))

    def test_non_goals_stay_out_of_the_critique_basis(self) -> None:
        risky = rows()
        risky[0]["trigger_facts"]["shared_durable_state"] = {"answer": "yes", "citation": "writes state"}
        self.engine.draft_contract("planner", self.rid, "M1", summary="s", criteria=CRIT, boundary_rows=risky)
        self.engine.record_critique("reviewer", self.rid, "M1", notes="fine")
        res = self.engine.draft_contract("planner", self.rid, "M1", summary="s", criteria=CRIT, boundary_rows=risky,
                                         non_goals=["no retries"])
        self.assertTrue(res["critique_carried"])

    def test_falsey_invalid_values_never_replay(self) -> None:
        self._draft(request_id="r_d")
        for bad in ("", 0, {}, False):
            with self.subTest(bad=bad), self.assertRaises(ValidationError) as ctx:
                self._draft(request_id="r_d", non_goals=bad)
            self.assertEqual(ctx.exception.code, "INVALID_NON_GOALS")
        self.engine.freeze_contract("planner", self.rid, "M1", user_instruction="freeze")
        amend = dict(summary="s", reason="r", criteria=CRIT, boundary_rows=rows(), user_instruction="User: amend")
        self.engine.amend_contract("planner", self.rid, "M1", request_id="r_a", **amend)
        with self.assertRaises(ValidationError):
            self.engine.amend_contract("planner", self.rid, "M1", request_id="r_a", non_goals="", **amend)

        for sub in (["plan", "draft"], ["plan", "amend", "--reason", "r", "--user-instruction", "User: amend"]):
            spec = {"summary": "s", "criteria": CRIT, "boundary_rows": rows(), "non_goals": None}
            out = subprocess.run([sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--caller", "planner",
                                  *sub, "--run-id", self.rid, "--milestone", "M1", "--spec-json", json.dumps(spec)],
                                 capture_output=True, text=True)
            with self.subTest(sub=sub[1]):
                self.assertEqual(out.returncode, 1)
                self.assertIn("INVALID_NON_GOALS", out.stderr)

    def test_invalid_amend_rolls_back(self) -> None:
        self._draft()
        self.engine.freeze_contract("planner", self.rid, "M1", user_instruction="freeze")
        before = self.milestone(self.rid)
        with self.assertRaises(ValidationError) as ctx:
            self.engine.amend_contract("planner", self.rid, "M1", summary="s", reason="r", criteria=CRIT, boundary_rows=rows(),
                                       non_goals=[" "], user_instruction="User: amend")
        self.assertEqual(ctx.exception.code, "INVALID_NON_GOALS")
        after = self.milestone(self.rid)
        self.assertEqual((after["revision"], len(after["contracts"])), (before["revision"], len(before["contracts"])))

    def test_pre_e_store_migrates_and_replays_through_the_cli(self) -> None:
        spec = {"summary": "s", "criteria": CRIT, "boundary_rows": rows()}
        first = self.engine.draft_contract("planner", self.rid, "M1", request_id="r_draft", **spec)
        db = sqlite3.connect(self.store.db_path)
        db.execute("ALTER TABLE contracts DROP COLUMN non_goals_json")
        db.commit()
        db.close()

        def cli(spec_doc: dict) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--json", "--caller", "planner",
                 "plan", "draft", "--run-id", self.rid, "--milestone", "M1", "--spec-json", json.dumps(spec_doc),
                 "--request-id", "r_draft"], capture_output=True, text=True)

        replay = cli(spec)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), first)
        changed = cli({**spec, "non_goals": ["x"]})
        self.assertEqual(changed.returncode, 1)
        self.assertIn("conflict", (changed.stderr or "").lower())

        engine = DocketEngine(DocketStore(self.repo))
        self.assertEqual(engine.get_snapshot(run_id=self.rid)["runs"][0]["milestones"][0]["contracts"][-1]["non_goals"], [])
        with self.assertRaises(IdempotencyError):
            engine.draft_contract("planner", self.rid, "M1", request_id="r_draft", non_goals=["x"], **spec)

    def test_pre_e_amend_replays_through_the_cli(self) -> None:
        spec = {"summary": "s", "criteria": CRIT, "boundary_rows": rows()}
        self._draft()
        self.engine.freeze_contract("planner", self.rid, "M1", user_instruction="freeze")
        first = self.engine.amend_contract("planner", self.rid, "M1", reason="r", user_instruction="User: amend",
                                           request_id="r_amend", **spec)
        db = sqlite3.connect(self.store.db_path)
        db.execute("ALTER TABLE contracts DROP COLUMN non_goals_json")
        db.commit()
        db.close()

        def cli(spec_doc: dict) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(SKILL_DIR / "bin" / "docket"), "--project", str(self.repo), "--json", "--caller", "planner",
                 "plan", "amend", "--run-id", self.rid, "--milestone", "M1", "--spec-json", json.dumps(spec_doc),
                 "--reason", "r", "--user-instruction", "User: amend", "--request-id", "r_amend"],
                capture_output=True, text=True)

        replay = cli(spec)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), first)
        self.assertEqual(cli({**spec, "non_goals": ["x"]}).returncode, 1)
        self.assertEqual(len(self._contracts()), 2)


if __name__ == "__main__":
    unittest.main()
