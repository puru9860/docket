"""Phase 1 tests: typed coding-run engine, limitations, disputes, handoffs, and CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from _gate_support import open_keys
from docket_cli.engine import DocketEngine, evaluate_critique_triggers
from docket_cli.errors import AuthError, ConflictError, ValidationError
from docket_cli.storage import DocketStore


def _clear_boundary_rows() -> list[dict]:
    return [
        {
            "entry_point": "DocketEngine.submit_round",
            "state_read": "milestones.status",
            "write_side_effect": "insert round",
            "overlapping_actor": "reviewer",
            "distinguishing_check": "single BEGIN IMMEDIATE write_tx",
            "paths": ["skills/docket/docket_cli/engine.py"],
            "trigger_facts": {
                "shared_durable_state": {"answer": "no", "citation": "engine.py:submit_round"},
                "retry_across_commit_and_io": {"answer": "no", "citation": "blobs before write_tx"},
                "unproven_native_integration": {"answer": "no", "citation": "pure sqlite test"},
                "unclear_boundaries": {"answer": "no", "citation": "all callers explicit"},
            },
        }
    ]


def _default_criteria(supersedes: str | None = None, kind: str = "feature") -> list[dict]:
    crit = {
        "criterion_id": "A1",
        "kind": kind,
        "description": "Typed run lifecycle transitions cleanly",
        "boundary_check": "Persisted snapshot read-back",
    }
    if kind == "fix":
        crit.update({"check_cmd": "true", "fail_signature": "SIG"})
    if supersedes:
        crit["supersedes_limitation_id"] = supersedes
    return [crit]


class Phase1EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        self.store = DocketStore(self.project)
        self.store.init_db()
        self.engine = DocketEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_2role_happy_path_and_role_mode_separation(self) -> None:
        run2 = self.engine.create_run(
            "planner",
            title="Two Role",
            goal="Verify 2-role lifecycle",
            role_mode="2-role",
            planner_harness="claude",
            planner_model="claude-opus-5-5",
            reviewer_harness="codex",
            reviewer_model="gpt-6.2-sol",
        )
        run_id = run2["run_id"]
        self.engine.add_milestone("planner", run_id, code="M01", title="Core flow")
        draft = self.engine.draft_contract(
            "planner",
            run_id,
            "M01",
            summary="Deliver core flow",
            criteria=_default_criteria(),
            boundary_rows=_clear_boundary_rows(),
            verify_cmds=["tests/test.sh"],
        )
        self.assertFalse(draft["critique_required"])
        self.assertEqual(draft["milestone_status"], "planning")

        frz = self.engine.freeze_contract(
            "planner",
            run_id,
            "M01",
            user_instruction="Freeze M01",
        )
        self.assertEqual(frz["milestone_status"], "building")

        sub = self.engine.submit_round(
            "planner",
            run_id,
            "M01",
            summary="Implemented M01",
            changed_paths=["skills/docket/docket_cli/engine.py"],
            diff_text="diff --git a/x b/x\n+ok\n",
            verify_status="passed",
            verify_log_text="all ok",
        )
        self.assertEqual(sub["milestone_status"], "submitted")

        dec = self.engine.decide_round(
            "reviewer",
            run_id,
            "M01",
            verdict="approve",
            summary="Verified cleanly",
            probe_note="Ran read-back snapshot check",
            evidence_sha256=sub["evidence_sha256"],
        )
        self.assertEqual(dec["milestone_status"], "approved")
        self.assertTrue(dec["run_ready_to_finish"])

        fin = self.engine.finish_run("planner", run_id)
        self.assertEqual(fin["status"], "completed")

        # In 3-role mode, planner cannot submit directly
        run3 = self.engine.create_run(
            "planner",
            title="Three Role",
            goal="Verify 3-role separation",
            role_mode="3-role",
        )
        self.engine.add_milestone("planner", run3["run_id"], code="M01", title="Step 1")
        self.engine.draft_contract(
            "planner",
            run3["run_id"],
            "M01",
            summary="Contract",
            criteria=_default_criteria(),
            boundary_rows=_clear_boundary_rows(),
        )
        self.engine.freeze_contract("planner", run3["run_id"], "M01", user_instruction="Freeze")
        with self.assertRaises(AuthError):
            self.engine.submit_round("planner", run3["run_id"], "M01", summary="Unauthorized")
        self.engine.submit_round("builder", run3["run_id"], "M01", summary="Builder submits")

    def test_critique_triggers_override_and_batched_questions(self) -> None:
        rows = _clear_boundary_rows()
        # Blank/uncited fact defaults to triggered ('uncited')
        rows[0]["trigger_facts"].pop("shared_durable_state")
        req, triggers = evaluate_critique_triggers(rows)
        self.assertTrue(req)
        self.assertEqual(triggers[0]["key"], "shared_durable_state")
        self.assertEqual(triggers[0]["reason"], "uncited")

        run = self.engine.create_run("planner", title="Critique", goal="Test critique")
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Risky change")
        draft = self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Risky contract",
            criteria=_default_criteria(),
            boundary_rows=rows,
            questions=[{"prompt": "Default timeout?", "proposed_default": "5s", "options": ["5s", "10s"]}],
        )
        self.assertTrue(draft["critique_required"])
        self.assertEqual(draft["milestone_status"], "critique")
        self.assertEqual(draft["question_codes"], ["Q1"])

        # Freeze blocked until critiqued (or skipped)
        with self.assertRaises(ConflictError) as ctx_crit:
            self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze now")
        self.assertEqual(ctx_crit.exception.code, "CRITIQUE_REQUIRED")

        self.engine.record_critique(
            "reviewer",
            rid,
            "M01",
            notes="Checked concurrent state writer; added follow-up Q2.",
            questions=[{"prompt": "Retry cap?", "proposed_default": "2"}],
        )

        # Still blocked while Q1 & Q2 are open
        with self.assertRaises(ConflictError) as ctx_open:
            self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze now")
        self.assertEqual(ctx_open.exception.code, "OPEN_QUESTIONS")

        self.engine.answer_question("human", rid, "Q1", choice="5s", user_instruction="Use 5s")
        frz = self.engine.freeze_contract(
            "human",
            rid,
            "M01",
            user_instruction="Approve defaults",
            answers={"Q2": {"choice": "2", "note": "inline answer"}},
        )
        self.assertEqual(frz["milestone_status"], "building")

        # Also test override_critique --mode skip path
        self.engine.add_milestone("planner", rid, code="M02", title="Skippable critique")
        self.engine.draft_contract(
            "planner",
            rid,
            "M02",
            summary="Needs critique unless skipped",
            criteria=_default_criteria(),
            boundary_rows=rows,
        )
        self.engine.override_critique("planner", rid, "M02", mode="skip", user_instruction="Simple change")
        self.assertEqual(
            self.engine.freeze_contract("planner", rid, "M02", user_instruction="Freeze")["milestone_status"],
            "building",
        )

    def test_limitations_anti_laundering_disputes_and_round_cap(self) -> None:
        lim = self.engine.add_limitation(
            "planner",
            statement="Codex Stop hook may exit early without blocking",
            paths=["skills/docket/hooks/codex.sh", "skills/docket/docket_cli/engine.py"],
            failure_signature="hook exited early",
            rationale="Handled by conductor fallback",
            user_instruction="User accepted limitation L1",
        )
        self.assertEqual(lim["limitation_id"], "L1")

        run = self.engine.create_run("planner", title="Lim", goal="Test limitations")
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Build")
        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Contract",
            criteria=_default_criteria(kind="feature"),
            boundary_rows=_clear_boundary_rows(),
        )
        snap = self.engine.get_snapshot(run_id=rid)
        matched = snap["runs"][0]["milestones"][0]["matched_limitations"]
        self.assertEqual([m["limitation_id"] for m in matched], ["L1"])

        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze")
        self.engine.submit_round(
            "planner",
            rid,
            "M01",
            summary="Round 1",
            changed_paths=["skills/docket/docket_cli/engine.py"],
        )

        # Reviewer cannot file in_scope_defect matching active limitation without supersedes
        with self.assertRaises(ValidationError) as ctx_bar:
            self.engine.decide_round(
                "reviewer",
                rid,
                "M01",
                verdict="changes_requested",
                summary="Blocked on L1",
                probe_note="Observed hook",
                findings=[
                    {
                        "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                        "criterion_id": "A1",
                        "title": "Stop hook issue",
                        "observation": "Codex hook exited early during idle",
                        "paths": ["skills/docket/docket_cli/engine.py"],
                    }
                ],
            )
        self.assertEqual(ctx_bar.exception.code, "LIMITATION_BARRED")

        # Anti-laundering: baseline_reproduced defect on kind='feature' demotes to queued_note and lets approval pass
        dec_demote = self.engine.decide_round(
            "reviewer",
            rid,
            "M01",
            verdict="approve",
            summary="Pre-existing quirk queued; criteria met",
            probe_note="Checked baseline vs candidate",
            findings=[
                {
                    "code": "F1",
                    "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                    "criterion_id": "A1",
                    "title": "Pre-existing typo",
                    "observation": "Already failed on baseline",
                    "baseline_reproduced": True,
                }
            ],
        )
        self.assertEqual(dec_demote["demoted_findings"], ["F1"])
        self.assertEqual(dec_demote["milestone_status"], "approved")

        # Test dispute workflow + all 3 resolutions & round cap escalation on M02
        self.engine.add_milestone("planner", rid, code="M02", title="Dispute & cap")
        self.engine.draft_contract(
            "planner",
            rid,
            "M02",
            summary="Fix contract",
            criteria=_default_criteria(kind="fix"),
            boundary_rows=_clear_boundary_rows(),
        )
        self.engine.freeze_contract("planner", rid, "M02", user_instruction="Freeze M02")

        # Round 1 -> changes_requested (F1 baseline_reproduced stays blocking on kind='fix')
        self.engine.submit_round("planner", rid, "M02", summary="Attempt 1")
        dec1 = self.engine.decide_round(
            "reviewer",
            rid,
            "M02",
            verdict="changes_requested",
            summary="Fix incomplete",
            probe_note="Reproduced bug at public entry",
            findings=[
                {
                    "code": "F1",
                    "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                    "criterion_id": "A1",
                    "title": "Fix failed",
                    "observation": "Public entry still raises",
                    "baseline_reproduced": True,
                }
            ],
        )
        self.assertEqual(dec1["correction_rounds"], 1)

        # Dispute F1 -> pauses without incrementing correction_rounds -> 'covered' auto-approves!
        disp = self.engine.dispute_finding(
            "planner", rid, "M02", "F1", limitation_id="L1", note="Matches L1 behavior"
        )
        self.assertEqual(disp["milestone_status"], "holding_for_user")
        ans_cov = self.engine.answer_question(
            "planner",
            rid,
            disp["question_code"],
            choice="covered",
            user_instruction="Covered by L1",
        )
        self.assertEqual(ans_cov["milestone_status"], "approved")

        # Verify 'not_covered', 'retire_limitation', and round cap = 2 on M03
        self.engine.add_milestone("planner", rid, code="M03", title="Cap escalation")
        self.engine.draft_contract(
            "planner",
            rid,
            "M03",
            summary="Contract M03",
            criteria=_default_criteria(kind="feature"),
            boundary_rows=_clear_boundary_rows(),
        )
        self.engine.freeze_contract("planner", rid, "M03", user_instruction="Freeze M03")

        defect = [
            {
                "code": "F1",
                "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                "criterion_id": "A1",
                "title": "Bug",
                "observation": "Broken output",
            }
        ]
        # Correction 1 -> dispute -> not_covered
        self.engine.submit_round("planner", rid, "M03", summary="R1")
        self.engine.decide_round(
            "reviewer", rid, "M03", verdict="changes_requested", summary="Bad 1", probe_note="Probe 1", findings=defect
        )
        q_nc = self.engine.dispute_finding("planner", rid, "M03", "F1", limitation_id="L1")["question_code"]
        self.assertEqual(
            self.engine.answer_question("planner", rid, q_nc, choice="not_covered", user_instruction="Fix it")[
                "milestone_status"
            ],
            "changes_requested",
        )

        # Correction 2 -> dispute -> retire_limitation
        self.engine.submit_round("planner", rid, "M03", summary="R2")
        self.engine.decide_round(
            "reviewer", rid, "M03", verdict="changes_requested", summary="Bad 2", probe_note="Probe 2", findings=[{**defect[0], "carries": "K1"}]
        )
        q_ret = self.engine.dispute_finding("planner", rid, "M03", "F1", limitation_id="L1")["question_code"]
        ans_ret = self.engine.answer_question(
            "planner", rid, q_ret, choice="retire_limitation", user_instruction="Retire L1"
        )
        self.assertEqual(ans_ret["retired_limitation"], "L1")
        self.assertEqual(ans_ret["milestone_status"], "changes_requested")

        # Correction 3 -> exceeds max_correction_rounds (2) -> escalates!
        self.engine.submit_round("planner", rid, "M03", summary="R3")
        dec_esc = self.engine.decide_round(
            "reviewer", rid, "M03", verdict="changes_requested", summary="Bad 3", probe_note="Probe 3", findings=[{**defect[0], "carries": "K1"}]
        )
        self.assertEqual(dec_esc["verdict"], "escalated")
        self.assertEqual(dec_esc["milestone_status"], "escalated")
        cap_q = dec_esc["question_codes"][0]

        # Grant extra round -> back to changes_requested
        ans_grant = self.engine.answer_question(
            "human", rid, cap_q, choice="grant_round", user_instruction="One more try"
        )
        self.assertEqual(ans_grant["milestone_status"], "changes_requested")

    def test_superseding_limitation_amend_deps_reassign_handoff_and_conflicts(self) -> None:
        self.engine.add_limitation(
            "planner",
            statement="Known quirk",
            paths=["skills/docket/docket_cli/engine.py"],
            failure_signature="quirk",
            rationale="Deferred",
            user_instruction="Accept L1",
        )
        run = self.engine.create_run("planner", title="Ops", goal="Ops test", role_mode="3-role")
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Base", builder_harness="claude", builder_model="sonnet")
        self.engine.add_milestone("planner", rid, code="M02", title="Dependent", depends_on=["M01"])

        # Reassign M01 before freeze works
        self.engine.reassign_milestone("planner", rid, "M01", builder_model="opus")

        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Supersedes L1",
            criteria=_default_criteria(supersedes="L1"),
            boundary_rows=_clear_boundary_rows(),
        )
        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze")

        # Reassigning builder after freeze is refused -> must use handoff
        with self.assertRaises(ConflictError) as ctx_use_h:
            self.engine.reassign_milestone("planner", rid, "M01", builder_model="gpt-6.2-sol")
        self.assertEqual(ctx_use_h.exception.code, "USE_HANDOFF")

        # Transactional handoff retires gen-1 session and creates pending gen-2
        hoff = self.engine.handoff_milestone(
            "planner",
            rid,
            "M01",
            role="builder",
            harness="codex",
            model="gpt-6.2-sol",
            reason="Quota hit",
        )
        self.assertEqual(hoff["generation"], 2)

        # Post-freeze amend: builder refused, planner with user_instruction allowed & flagged
        with self.assertRaises(AuthError):
            self.engine.amend_contract(
                "builder",
                rid,
                "M01",
                summary="Sneaky edit",
                criteria=_default_criteria(),
                boundary_rows=_clear_boundary_rows(),
                reason="No approval",
            )
        amend = self.engine.amend_contract(
            "planner",
            rid,
            "M01",
            summary="User-approved scope expansion",
            criteria=_default_criteria(supersedes="L1"),
            boundary_rows=_clear_boundary_rows(),
            reason="Need extra check",
            user_instruction="User approved amendment",
        )
        self.assertTrue(amend["is_post_freeze_amendment"])

        # Dependency barrier: M02 cannot submit until M01 is approved
        self.engine.draft_contract(
            "planner", rid, "M02", summary="M02", criteria=_default_criteria(), boundary_rows=_clear_boundary_rows()
        )
        self.engine.freeze_contract("planner", rid, "M02", user_instruction="Freeze M02")
        with self.assertRaises(ConflictError) as ctx_dep:
            self.engine.submit_round("builder", rid, "M02", summary="Early M02")
        self.assertEqual(ctx_dep.exception.code, "DEPENDENCY_NOT_APPROVED")

        # Submit M01; stale revision and stale evidence_sha256 refused
        self.engine.submit_round(
            "builder",
            rid,
            "M01",
            summary="M01 ready",
            changed_paths=["skills/docket/docket_cli/engine.py"],
        )
        with self.assertRaises(ConflictError) as ctx_ev:
            self.engine.decide_round(
                "reviewer",
                rid,
                "M01",
                verdict="approve",
                summary="Mismatch test",
                probe_note="Probe",
                evidence_sha256="f" * 64,
            )
        self.assertEqual(ctx_ev.exception.code, "EVIDENCE_MISMATCH")

        with self.assertRaises(ConflictError) as ctx_rev:
            self.engine.decide_round(
                "reviewer",
                rid,
                "M01",
                verdict="approve",
                summary="Stale rev",
                probe_note="Probe",
                expected_revision=1,
            )
        self.assertEqual(ctx_rev.exception.code, "REVISION_CONFLICT")

        # Finding citing L1 succeeds because A1 supersedes L1!
        self.engine.decide_round(
            "reviewer",
            rid,
            "M01",
            verdict="changes_requested",
            summary="Superseded limitation still failed",
            probe_note="Probed quirk",
            findings=[
                {
                    "code": "F1",
                    "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                    "criterion_id": "A1",
                    "title": "Quirk remains",
                    "observation": "Hit quirk at boundary",
                    "limitation_id": "L1",
                }
            ],
        )
        sub2 = self.engine.submit_round("builder", rid, "M01", summary="Fixed quirk")
        self.engine.decide_round(
            "reviewer",
            rid,
            "M01",
            verdict="approve",
            summary="Approved",
            probe_note="Verified",
            evidence_sha256=sub2["evidence_sha256"],
            resolved_keys=open_keys(self.engine, rid, "M01"),
        )

        # Now M02 dependency barrier clears cleanly
        sub_m2 = self.engine.submit_round("builder", rid, "M02", summary="M02 ready")
        self.assertEqual(sub_m2["milestone_status"], "submitted")

    def test_cli_end_to_end_and_idempotency(self) -> None:
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.project / ".pycache_cli")

        def run_cli(*args: str, caller: str = "planner", check_ok: bool = True) -> dict:
            res = subprocess.run(
                [str(BIN_DOCKET), "--project", str(self.project), "--caller", caller, "--json", *args],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if check_ok:
                self.assertEqual(res.returncode, 0, f"{args} -> {res.stderr}")
                return json.loads(res.stdout)
            return {"returncode": res.returncode, "stderr": json.loads(res.stderr)}

        run_data = run_cli(
            "run",
            "create",
            "--title",
            "CLI Run",
            "--goal",
            "Test CLI",
            "--request-id",
            "req_cli_run_1",
        )
        rid = run_data["run_id"]
        # Exact retry returns identical response
        run_replay = run_cli(
            "run",
            "create",
            "--title",
            "CLI Run",
            "--goal",
            "Test CLI",
            "--request-id",
            "req_cli_run_1",
        )
        self.assertEqual(run_data["run_id"], run_replay["run_id"])

        # Mismatched payload with same request_id fails
        err = run_cli(
            "run",
            "create",
            "--title",
            "Different Title",
            "--goal",
            "Test CLI",
            "--request-id",
            "req_cli_run_1",
            check_ok=False,
        )
        self.assertEqual(err["returncode"], 1)
        self.assertEqual(err["stderr"]["error"]["code"], "IDEMPOTENCY_CONFLICT")

        run_cli("milestone", "add", "--run-id", rid, "--code", "M01", "--title", "M1")
        spec_file = self.project / "spec.json"
        spec_file.write_text(
            json.dumps(
                {
                    "summary": "Spec via file",
                    "criteria": _default_criteria(),
                    "boundary_rows": _clear_boundary_rows(),
                }
            ),
            encoding="utf-8",
        )
        run_cli(
            "plan",
            "draft",
            "--run-id",
            rid,
            "--milestone",
            "M01",
            "--spec-json",
            f"@{spec_file}",
        )
        run_cli(
            "plan",
            "freeze",
            "--run-id",
            rid,
            "--milestone",
            "M01",
            "--user-instruction",
            "Approved via CLI",
        )
        sub = run_cli("submit", "--run-id", rid, "--milestone", "M01", "--summary", "Done")
        run_cli(
            "decide",
            "--run-id",
            rid,
            "--milestone",
            "M01",
            "--verdict",
            "approve",
            "--summary",
            "Looks great",
            "--probe-note",
            "Ran CLI status",
            "--evidence-sha256",
            sub["evidence_sha256"],
            caller="reviewer",
        )
        snap = run_cli("status", "--run-id", rid)
        self.assertEqual(snap["runs"][0]["milestones"][0]["status"], "approved")
        self.assertTrue(
            any(op["request_id"] == "req_cli_run_1" for op in snap["recent_operations"])
        )


if __name__ == "__main__":
    unittest.main()
