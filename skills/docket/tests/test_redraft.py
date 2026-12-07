"""D3/D4/D6: keyed plan questions survive redrafts, and critiques carry forward while what they judged is unchanged."""

from __future__ import annotations

import unittest

from _gate_support import GitProjectCase, rows
from docket_cli.errors import ValidationError
from docket_cli.prompts import render_critique_prompt

CRIT = [{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}]


def risky_rows(path: str = "app.py") -> list[dict]:
    out = rows(path)
    out[0]["trigger_facts"]["shared_durable_state"] = {"answer": "yes", "citation": "writes state"}
    return out


class RedraftTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        self.engine.add_milestone("planner", self.rid, code="M1", title="m")

    def _draft(self, *, questions: list | None = None, rows_: list | None = None, criteria: list | None = None,
               verify: list | None = None) -> dict:
        return self.engine.draft_contract("planner", self.rid, "M1", summary="s", criteria=criteria or CRIT,
                                          boundary_rows=rows_ or rows(), verify_cmds=verify or [], questions=questions)

    def _questions(self) -> dict[str, tuple[str, str | None]]:
        with self.store.read_tx() as conn:
            return {r["code"]: (r["status"], r["answer_choice"]) for r in conn.execute(
                "SELECT code, status, answer_choice FROM questions WHERE run_id = ? ORDER BY code", (self.rid,))}

    def _events(self, event_type: str) -> int:
        with self.store.read_tx() as conn:
            return conn.execute("SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)).fetchone()[0]

    def test_question_keys_reuse_supersede_and_reopen(self) -> None:
        q = {"prompt": "Use a 5s  timeout?", "options": ["yes", "no"]}
        self.assertEqual(self._draft(questions=[q])["question_codes"], ["Q1"])
        self.assertEqual(self._draft(questions=[{**q, "prompt": "use a 5s timeout?"}])["question_codes"], ["Q1"])
        self.engine.answer_question("human", self.rid, "Q1", choice="yes")
        self.assertEqual(self._draft(questions=[q])["question_codes"], ["Q1"])
        self.assertEqual(self._questions()["Q1"], ("answered", "yes"))

        keyed = {"key": " Retries ", "prompt": "How many retries?", "options": ["1", "3"]}
        self.assertEqual(self._draft(questions=[q, keyed])["question_codes"], ["Q1", "Q2"])
        reworded = {"key": "retries", "prompt": "Retry count for uploads?", "options": ["1", "3"]}
        self.assertEqual(self._draft(questions=[q, reworded])["question_codes"], ["Q1", "Q2"])

        self.assertEqual(self._draft(questions=[q])["question_codes"], ["Q1"])
        self.assertEqual(self._questions()["Q2"][0], "cancelled")
        self.assertEqual(self._draft(questions=[q, keyed])["question_codes"], ["Q1", "Q3"])

        self._draft(questions=[{**q, "options": ["no", "maybe"]}, keyed])
        self.assertEqual(self._questions()["Q1"], ("open", None))
        self.engine.answer_question("human", self.rid, "Q3", choice="3")
        self._draft(questions=[{**q, "options": ["no", "maybe"]}, {**keyed, "options": []}])
        self.assertEqual(self._questions()["Q3"], ("open", None))
        with self.assertRaises(ValidationError) as ctx:
            self._draft(questions=[keyed, {**keyed, "prompt": "other"}])
        self.assertEqual(ctx.exception.code, "DUPLICATE_QUESTION_KEY")

    def test_answered_key_freezes_without_resubmitting(self) -> None:
        q = {"prompt": "Use a 5s timeout?", "options": ["yes", "no"]}
        self._draft(questions=[q])
        self.engine.answer_question("human", self.rid, "Q1", choice="yes")
        self._draft(questions=[q])
        self.assertEqual(self.engine.freeze_contract("human", self.rid, "M1")["milestone_status"], "building")

    def test_reviewer_questions_survive_redrafts(self) -> None:
        self._draft(rows_=risky_rows())
        self.engine.record_critique("reviewer", self.rid, "M1", notes="check races",
                                    questions=[{"prompt": "Lock or retry?", "options": ["lock", "retry"]}])
        self._draft(rows_=risky_rows())
        self.assertEqual(self._questions()["Q1"][0], "open")

    def test_unchanged_basis_carries_critique(self) -> None:
        self._draft(rows_=risky_rows())
        self.engine.record_critique("reviewer", self.rid, "M1", notes="looks fine")
        before = self._events("contract.critique_required")
        res = self._draft(rows_=risky_rows())
        self.assertTrue(res["critique_carried"])
        self.assertFalse(res["critique_required"])
        self.assertEqual(res["milestone_status"], "planning")
        self.assertEqual(self._events("contract.critique_required"), before)
        ctr = self.milestone(self.rid)["contracts"][-1]
        self.assertEqual((ctr["status"], ctr["critique_notes"]), ("critiqued", "looks fine"))
        self.assertEqual(self.engine.freeze_contract("human", self.rid, "M1")["milestone_status"], "building")

    def test_changed_basis_scopes_the_recritique(self) -> None:
        self._draft(rows_=risky_rows() + rows("b.py"))
        self.engine.record_critique("reviewer", self.rid, "M1", notes="row 2 races")
        changed = risky_rows() + rows("c.py")
        cases = (
            ({"rows_": changed}, [2], False, False),
            ({"rows_": risky_rows() + rows("b.py"), "criteria": [{**CRIT[0], "description": "d2"}]}, [], True, False),
            ({"rows_": risky_rows() + rows("b.py"), "verify": ["make test"]}, [], False, True),
        )
        for kwargs, changed_rows, crit_changed, verify_changed in cases:
            with self.subTest(kwargs=list(kwargs)):
                res = self._draft(**kwargs)
                self.assertTrue(res["critique_required"])
                scope = res["critique_scope"]
                self.assertEqual((scope["changed_rows"], scope["criteria_changed"], scope["verify_changed"]),
                                 (changed_rows, crit_changed, verify_changed))
        prompt = render_critique_prompt(self.engine, self.rid, "M1")
        self.assertIn("## Re-critique Scope", prompt)
        self.assertIn("Prior critique (v1): row 2 races", prompt)

    def test_forced_critique_on_trigger_free_basis_carries(self) -> None:
        self._draft()
        self.engine.override_critique("human", self.rid, "M1", mode="force")
        self.engine.record_critique("reviewer", self.rid, "M1", notes="manual review")
        res = self._draft()
        self.assertTrue(res["critique_carried"])
        self.assertEqual(self.milestone(self.rid)["contracts"][-1]["critique_notes"], "manual review")
        changed = self._draft(criteria=[{**CRIT[0], "description": "other"}])
        self.assertFalse(changed["critique_required"])
        self.assertFalse(changed["critique_carried"])

    def test_skip_carries_nothing_and_force_recritiques(self) -> None:
        self._draft(rows_=risky_rows())
        self.engine.override_critique("human", self.rid, "M1", mode="skip")
        self.assertTrue(self._draft(rows_=risky_rows())["critique_required"])

        self.engine.record_critique("reviewer", self.rid, "M1", notes="fine")
        self.assertTrue(self._draft(rows_=risky_rows())["critique_carried"])
        before = self._events("contract.critique_required")
        self.engine.override_critique("human", self.rid, "M1", mode="force")
        self.assertEqual(self.milestone(self.rid)["contracts"][-1]["status"], "critique_pending")
        self.assertGreater(self._events("contract.critique_required") + self._events("contract.critique_overridden"), before)


if __name__ == "__main__":
    unittest.main()
