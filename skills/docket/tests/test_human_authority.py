"""C3/C5/C6: planner-proxy answers need the human's own words in the bound transcript; timeout-only amends are mechanical."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import unittest
from unittest import mock

from _gate_support import GitProjectCase, add_frozen, rows
from docket_cli.errors import AuthError
from docket_cli.wakes import register_session_hook

SID = "11111111-2222-3333-4444-555555555555"
REPLY = "Yes, grant one more round for the race fix"


def at(created: str, seconds: int) -> str:
    base = datetime.fromisoformat(created.replace("Z", "+00:00"))
    return (base + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def claude_user(text: str, ts: str, **extra: object) -> dict:
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}, **extra}


class HumanAuthorityTests(GitProjectCase):
    def setUp(self) -> None:
        super().setUp()
        home = Path(self._tmp.name)
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home / "claude"), "CODEX_HOME": str(home / "codex")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.transcript = home / "claude" / "projects" / "-proj" / f"{SID}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text("", encoding="utf-8")

    def _run(self, harness: str = "claude", bind: bool = True) -> str:
        rid = self.engine.create_run("planner", title="t", goal="g", planner_harness=harness)["run_id"]
        register_session_hook(self.store, role="planner", run_id=rid, pane_id="w1:p1",
                              harness_session_ref=SID if bind else None, state_dir=Path(self._tmp.name) / "hooks")
        return rid

    def _write(self, *records: dict | str) -> None:
        with self.transcript.open("a", encoding="utf-8") as fh:
            for rec in records:
                fh.write((rec if isinstance(rec, str) else json.dumps(rec)) + "\n")

    def _holding(self, rid: str, verdict: str = "holding_for_user") -> tuple[str, str]:
        add_frozen(self.engine, rid, "M1", max_correction_rounds=0 if verdict == "changes_requested" else 2)
        sub = self.engine.submit_round("builder", rid, "M1", summary="s")
        if verdict == "holding_for_user":
            findings = [{"bucket": "holding_question", "title": "Which?", "observation": "pick", "options": ["a", "b"]}]
        else:
            findings = [{"bucket": "in_scope_defect", "criterion_id": "A1", "title": "t", "observation": "o",
                         "scenario": "s", "impact": "i"}]
        dec = self.engine.decide_round("reviewer", rid, "M1", verdict=verdict, summary="s", probe_note="p",
                                       findings=findings, expected_revision=sub["revision"])
        code = dec["question_codes"][0]
        with self.store.read_tx() as conn:
            created = conn.execute("SELECT created_at FROM questions WHERE code = ? AND run_id = ?", (code, rid)).fetchone()[0]
        return code, created

    def _answer(self, rid: str, code: str, choice: str = "a", instruction: str = REPLY) -> dict:
        return self.engine.answer_question("planner", rid, code, choice=choice, user_instruction=instruction)

    def _rejected(self, rid: str, code: str, **kw: object) -> AuthError:
        with self.assertRaises(AuthError) as ctx:
            self._answer(rid, code, **kw)
        self.assertEqual(ctx.exception.code, "HUMAN_INPUT_UNVERIFIED")
        self.assertIn("--caller human", ctx.exception.message)
        return ctx.exception

    def test_registration_binds_main_transcript(self) -> None:
        rid = self._run()
        with self.store.read_tx() as conn:
            path = conn.execute("SELECT transcript_path FROM sessions WHERE workflow_id = ? AND role = 'planner'", (rid,)).fetchone()[0]
        self.assertEqual(Path(path), self.transcript.resolve())

    def test_only_human_messages_after_the_question_count(self) -> None:
        rid = self._run()
        code, created = self._holding(rid)
        self._write(
            claude_user(REPLY, at(created, -5)),
            claude_user(REPLY, at(created, 0)),
            claude_user(REPLY, at(created, 5), isSidechain=True),
            claude_user(REPLY, at(created, 5), isMeta=True),
            claude_user(f"# Docket Event: run x\n{REPLY}", at(created, 5)),
            claude_user(f'<pasted_content id="1"> # Correction Delta: A\n{REPLY}', at(created, 5)),
            {"type": "assistant", "timestamp": at(created, 5),
             "message": {"content": [{"type": "tool_use", "id": "bash1", "name": "Bash", "input": {}}]}},
            {"type": "user", "timestamp": at(created, 6),
             "message": {"content": [{"type": "tool_result", "tool_use_id": "bash1", "content": REPLY}]}},
            '{"type": "user", "timestamp": "partial',
        )
        self._rejected(rid, code)
        self._write(claude_user(f"ok.  {REPLY}  thanks", at(created, 9)))
        self.assertEqual(self._answer(rid, code)["milestone_status"], "changes_requested")

    def test_ask_user_question_uses_selected_answers_only(self) -> None:
        rid = self._run()
        code, created = self._holding(rid)
        question = "Should the planner grant the race fix one more round now?"

        def ask(tool_id: str, answer: str, seconds: int, is_error: bool = False) -> list[dict]:
            return [
                {"type": "assistant", "timestamp": at(created, seconds),
                 "message": {"content": [{"type": "tool_use", "id": tool_id, "name": "AskUserQuestion", "input": {}}]}},
                {"type": "user", "timestamp": at(created, seconds + 1),
                 "toolUseResult": {"questions": [{"question": question}], "answers": {question: answer}, "annotations": {}},
                 "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "is_error": is_error,
                                          "content": f'User has answered your questions: "{question}"="{answer}"'}]}},
            ]

        odd = ask("ask0", REPLY, 1)
        odd[1]["toolUseResult"] = {"answers": [REPLY], "annotations": [REPLY]}
        odd_notes = ask("ask00", "No", 1)
        odd_notes[1]["toolUseResult"]["annotations"] = [{"notes": REPLY}]
        self._write(*odd, *odd_notes, *ask("ask1", "No, stop here", 2), *ask("ask2", REPLY, 4, is_error=True),
                    claude_user("yes", at(created, 6)))
        self.assertIn("Re-ask the user", self._rejected(rid, code, instruction="grant the race fix one more round").message)
        self._rejected(rid, code)
        self._rejected(rid, code, instruction="yes")
        self._write(*ask("ask3", REPLY, 8))
        self.assertEqual(self._answer(rid, code)["milestone_status"], "changes_requested")

    def test_docket_prompt_blocks_and_codex_context_never_count(self) -> None:
        rid = self._run()
        code, created = self._holding(rid)
        self._write({"type": "user", "timestamp": at(created, 2), "message": {"content": [
            {"type": "text", "text": "# Docket Event: run x"}, {"type": "text", "text": REPLY}]}},
            {"type": "user", "timestamp": at(created, 3), "message": "not a dict"},
            {"type": "user", "timestamp": at(created, 3), "message": {"content": [1, None, {"type": "text"}]}})
        self._rejected(rid, code)

    def test_round_cap_choices_unbound_unknown_and_missing_files(self) -> None:
        rid = self._run(bind=False)
        code, created = self._holding(rid, verdict="changes_requested")
        self._write(claude_user(REPLY, at(created, 3)))
        for choice in ("grant_round", "accept_as_is", "cancel"):
            with self.subTest(choice=choice):
                self._rejected(rid, code, choice=choice)
        register_session_hook(self.store, role="planner", run_id=rid, harness_session_ref=SID,
                              state_dir=Path(self._tmp.name) / "hooks")
        self.transcript.write_text("not json at all\n", encoding="utf-8")
        self._rejected(rid, code, choice="grant_round")
        self.transcript.unlink()
        self._rejected(rid, code, choice="grant_round")
        self.assertEqual(self.engine.answer_question("human", rid, code, choice="grant_round")["milestone_status"],
                         "changes_requested")

    def test_codex_and_other_planners_fail_closed(self) -> None:
        from docket_cli.usage import human_inputs

        rollout = Path(self._tmp.name) / "codex" / "sessions" / "2026" / "11" / "28" / f"rollout-2026-11-28T00-00-00-{SID}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {}}) + "\n", encoding="utf-8")
        rid = self._run(harness="codex")
        code, created = self._holding(rid)
        with rollout.open("a", encoding="utf-8") as fh:
            # The planner echoes the quote through its own shell; Codex logs that output as a user envelope.
            fh.write(json.dumps({"type": "response_item", "timestamp": at(created, 2), "payload": {
                "type": "function_call_output", "call_id": "c1", "output": REPLY}}) + "\n")
            fh.write(json.dumps({"type": "response_item", "timestamp": at(created, 2), "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text",
                "text": f"<user_shell_command>\n<command>echo</command>\n<result>{REPLY}</result>\n</user_shell_command>"}]}}) + "\n")
            fh.write(json.dumps({"type": "response_item", "timestamp": at(created, 3), "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": REPLY}]}}) + "\n")
        self.assertIsNone(human_inputs("codex", rollout))
        with self.store.read_tx() as conn:
            bound = conn.execute("SELECT transcript_path FROM sessions WHERE workflow_id = ? AND role = 'planner'", (rid,)).fetchone()[0]
        self.assertIsNone(bound)
        err = self._rejected(rid, code)
        self.assertIn("codex planner the user must answer human-only questions with --caller human", err.message)
        self.assertEqual(self.engine.answer_question("human", rid, code, choice="a")["milestone_status"], "changes_requested")

        agy = self._run(harness="agy")
        code2, created2 = self._holding(agy)
        self._write(claude_user(REPLY, at(created2, 3)))
        self._rejected(agy, code2)

    def test_retired_planner_and_other_commands_keep_their_rules(self) -> None:
        rid = self._run()
        code, created = self._holding(rid)
        self._write(claude_user(REPLY, at(created, 3)))
        with self.store.write_tx() as conn:
            conn.execute("UPDATE sessions SET status = 'retired' WHERE workflow_id = ? AND role = 'planner'", (rid,))
        self._rejected(rid, code)
        self.engine.add_limitation("planner", statement="s", paths=["x"], rationale="r", user_instruction="short ok")

    def test_freeze_answers_are_all_or_nothing(self) -> None:
        rid = self._run()
        self.engine.add_milestone("planner", rid, code="M1", title="m")
        self.engine.draft_contract(
            "planner", rid, "M1", summary="s", boundary_rows=rows(),
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "d", "boundary_check": "b"}],
            questions=[{"prompt": "Timeout?", "options": ["5s", "10s"]}, {"prompt": "Retries?", "options": ["1", "3"]}],
        )
        with self.store.read_tx() as conn:
            created = max(r[0] for r in conn.execute("SELECT created_at FROM questions WHERE run_id = ?", (rid,)))
        answers = {"Q1": "5s", "Q2": "3"}
        with self.assertRaises(AuthError):
            self.engine.freeze_contract("planner", rid, "M1", answers=answers, user_instruction=REPLY)
        self._write(claude_user(REPLY, at(created, 2)))
        with self.assertRaises(Exception):
            self.engine.freeze_contract("planner", rid, "M1", answers={"Q1": "5s", "Q2": "99"}, user_instruction=REPLY)
        with self.store.read_tx() as conn:
            self.assertEqual({r[0] for r in conn.execute("SELECT status FROM questions WHERE run_id = ?", (rid,))}, {"open"})
        self.assertEqual(self.engine.freeze_contract("planner", rid, "M1", answers=answers, user_instruction=REPLY)["milestone_status"],
                         "building")


class MechanicalAmendTests(GitProjectCase):
    def _frozen(self, **verify_extra: object) -> str:
        rid = self.engine.create_run("planner", title="t", goal="g")["run_id"]
        crit = [{"criterion_id": "A1", "kind": "fix", "description": "d", "boundary_check": "b", "check_cmd": "true",
                 "fail_signature": "S", "timeout_s": 30, "max_timeout_s": 90}]
        add_frozen(self.engine, rid, "M1", criteria=crit, verify=[{"cmd": "make t", "timeout_s": 60, "max_timeout_s": 120}])
        self.crit, self.verify = crit, [{"cmd": "make t", "timeout_s": 60, "max_timeout_s": 120}]
        return rid

    def _amend(self, rid: str, *, crit: list | None = None, verify: list | None = None, summary: str = "s", **kw: object) -> dict:
        return self.engine.amend_contract("planner", rid, "M1", summary=summary, reason="slow CI", boundary_rows=rows(),
                                          criteria=crit or self.crit, verify_cmds=verify or self.verify, **kw)

    def _reason(self, rid: str) -> str:
        return self.milestone(rid)["contracts"][-1]["amendment_reason"]

    def test_timeout_within_caps_is_mechanical(self) -> None:
        rid = self._frozen()
        self._amend(rid, verify=[{**self.verify[0], "timeout_s": 120}], crit=[{**self.crit[0], "timeout_s": 90}])
        self.assertTrue(self._reason(rid).startswith("[mechanical timeout]"))

    def test_other_changes_need_the_user_instruction(self) -> None:
        rid = self._frozen()
        cases = {
            "raised cap": {"verify": [{**self.verify[0], "timeout_s": 150, "max_timeout_s": 200}]},
            "summary": {"summary": "changed"},
            "criterion text": {"crit": [{**self.crit[0], "description": "other", "timeout_s": 60}]},
        }
        for label, kw in cases.items():
            with self.subTest(label), self.assertRaises(AuthError) as ctx:
                self._amend(rid, **kw)
            self.assertEqual(ctx.exception.code, "USER_INSTRUCTION_REQUIRED")
        self._amend(rid, summary="changed", user_instruction="User: change it")
        self.assertFalse(self._reason(rid).startswith("[mechanical timeout]"))

    def test_unchanged_contract_is_not_mechanical(self) -> None:
        rid = self._frozen()
        with self.assertRaises(AuthError):
            self._amend(rid)

    def test_held_milestone_keeps_its_decision(self) -> None:
        rid = self._frozen()
        sub = self.engine.submit_round("builder", rid, "M1", summary="s")
        dec = self.engine.decide_round("reviewer", rid, "M1", verdict="holding_for_user", summary="s", expected_revision=sub["revision"],
                                       findings=[{"bucket": "holding_question", "title": "q", "observation": "o"}])
        with self.assertRaises(AuthError):
            self._amend(rid, verify=[{**self.verify[0], "timeout_s": 100}])
        res = self._amend(rid, verify=[{**self.verify[0], "timeout_s": 100}], user_instruction="User: raise that timeout")
        self.assertEqual(res["milestone_status"], "holding_for_user")
        with self.store.read_tx() as conn:
            status = conn.execute("SELECT status FROM questions WHERE code = ?", (dec["question_codes"][0],)).fetchone()[0]
        self.assertEqual(status, "open")


if __name__ == "__main__":
    unittest.main()
