"""Regression tests for all 6 findings in Sol's V2 code review."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from _gate_support import open_keys
from docket_cli.cli import build_parser
from docket_cli.common import normalize_herdr_name
from docket_cli.conductor import Conductor
from docket_cli.engine import DocketEngine
from docket_cli.errors import ConflictError, ValidationError
from docket_cli.herdr import HerdrClient
from docket_cli.storage import DocketStore


def _clear_rows(path_hint: str = "app.py") -> list[dict]:
    return [
        {
            "entry_point": "app.divide",
            "state_read": "inputs",
            "write_side_effect": "none",
            "overlapping_actor": "none",
            "distinguishing_check": "isolated checkout test",
            "paths": [path_hint],
            "trigger_facts": {
                "shared_durable_state": {"answer": "no", "citation": "pure function"},
                "retry_across_commit_and_io": {"answer": "no", "citation": "pure function"},
                "unproven_native_integration": {"answer": "no", "citation": "unit test"},
                "unclear_boundaries": {"answer": "no", "citation": "single fn"},
            },
        }
    ]


class SolReviewRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Docket Test")
        (self.repo / "app.py").write_text("def divide(a, b):\n    return a / b\n", encoding="utf-8")
        (self.repo / "test_general.py").write_text("import app\nassert app.divide(6, 2) == 3\n", encoding="utf-8")
        self._git("add", "app.py", "test_general.py")
        self._git("commit", "-m", "init")

        self.store = DocketStore(self.repo)
        self.store.init_db()
        self.engine = DocketEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        res = subprocess.run(["git", *args], cwd=str(self.repo), capture_output=True, text=True, check=True)
        return res.stdout

    def test_p1_fix_criteria_require_fail_before_without_explicit_fix_cmds_flag(self) -> None:
        run = self.engine.create_run("planner", title="Fix gate", goal="Enforce fix gate", repo_root=str(self.repo))
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Fix divide zero")
        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Return None when b == 0",
            criteria=[
                {
                    "criterion_id": "A1",
                    "kind": "fix",
                    "description": "divide(1, 0) returns None cleanly",
                    "boundary_check": "python3 -c 'import app; assert app.divide(1, 0) is None'",
                    "check_cmd": "python3 -c 'import app; assert app.divide(1, 0) is None'",
                    "fail_signature": "ZeroDivisionError|AssertionError",
                }
            ],
            boundary_rows=_clear_rows(),
            verify_cmds=["python3 test_general.py"],
        )
        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze")

        # 1. Unchanged tree + --capture-git + --run-verify (no --fix-cmds-json) MUST fail!
        with self.assertRaises(ValidationError) as ctx_fail:
            self.engine.submit_round(
                "planner",
                rid,
                "M01",
                summary="No fix applied",
                capture_git=True, empty_delta_note="unchanged legacy fixture",
                run_verify=True,
            )
        self.assertEqual(ctx_fail.exception.code, "FIX_GATE_FAILED")

        # 2. Manual submit without --capture-git also fails for Git-backed fix criterion
        with self.assertRaises(ValidationError) as ctx_need:
            self.engine.submit_round("planner", rid, "M01", summary="Skipped capture")
        self.assertEqual(ctx_need.exception.code, "FIX_EVIDENCE_REQUIRED")

        # 3. Legacy/corrupt round missing fix_gate_json cannot be approved
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO rounds (
                    round_id, milestone_id, contract_id, round_number, kind, status,
                    submitted_by, summary, verify_status, evidence_sha256, created_at
                )
                SELECT 'rnd_partial', milestone_id, frozen_contract_id, 1, 'initial', 'submitted',
                       'planner', 'Manual', 'passed', 'abc', '2026-01-01T00:00:00Z'
                FROM milestones WHERE run_id = ? AND code = 'M01'
                """,
                (rid,),
            )
            conn.execute(
                "UPDATE milestones SET current_round = 1, status = 'submitted' WHERE run_id = ? AND code = 'M01'",
                (rid,),
            )
        with self.assertRaises(ConflictError) as ctx_app:
            self.engine.decide_round(
                "reviewer", rid, "M01", verdict="approve", summary="Try approve without fix_gate", probe_note="Check"
            )
        self.assertEqual(ctx_app.exception.code, "FIX_EVIDENCE_MISSING")

        # Reset round for clean pass check
        self.engine.decide_round(
            "reviewer",
            rid,
            "M01",
            verdict="changes_requested",
            summary="Need genuine fix evidence",
            probe_note="Missing fix_gate",
            findings=[{"code": "F1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "A1", "title": "Fix missing", "observation": "No fix gate"}],
        )

        # 4. Genuine fix applied -> submit with capture_git=True, run_verify=True runs boundary_check automatically & approves cleanly
        (self.repo / "app.py").write_text("def divide(a, b):\n    return None if b == 0 else a / b\n", encoding="utf-8")
        sub = self.engine.submit_round("planner", rid, "M01", summary="Fixed cleanly", capture_git=True, empty_delta_note="unchanged legacy fixture", run_verify=True)
        self.assertEqual(sub["milestone_status"], "submitted")
        dec = self.engine.decide_round(
            "reviewer", rid, "M01", verdict="approve", summary="All green", probe_note="Verified", evidence_sha256=sub["evidence_sha256"],
            resolved_keys=open_keys(self.engine, rid, "M01"),
        )
        self.assertEqual(dec["milestone_status"], "approved")

    def test_p1_concurrent_amendment_conflicts_post_verify_without_expected_revision(self) -> None:
        started_marker = self.root / "verify.started"
        release_marker = self.root / "verify.release"
        helper = self.root / "pause_verify.py"
        helper.write_text(
            "import pathlib, sys, time\n"
            "pathlib.Path(sys.argv[1]).write_text('go')\n"
            "while not pathlib.Path(sys.argv[2]).exists():\n"
            "    time.sleep(0.02)\n",
            encoding="utf-8",
        )
        verify_cmd = f"python3 {shlex.quote(str(helper))} {shlex.quote(str(started_marker))} {shlex.quote(str(release_marker))}"

        run = self.engine.create_run("planner", title="Race", goal="Amendment race", repo_root=str(self.repo))
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Amend race")
        crit = [{"criterion_id": "A1", "kind": "feature", "description": "Works", "boundary_check": "ok"}]
        self.engine.draft_contract("planner", rid, "M01", summary="v1", criteria=crit, boundary_rows=_clear_rows(), verify_cmds=[verify_cmd])
        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze v1")

        errors: list[BaseException] = []

        def run_submit() -> None:
            try:
                self.engine.submit_round(
                    "planner",
                    rid,
                    "M01",
                    summary="Submit under v1 verify",
                    capture_git=True, empty_delta_note="unchanged legacy fixture",
                    run_verify=True,
                    # Deliberately omit expected_revision
                )
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=run_submit)
        t.start()
        deadline = time.monotonic() + 5.0
        while not started_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(started_marker.exists())

        # Amend contract while verify is paused!
        self.engine.amend_contract(
            "planner",
            rid,
            "M01",
            summary="v2 tightened verify",
            criteria=crit,
            boundary_rows=_clear_rows(),
            verify_cmds=["false"],
            reason="Require stricter verify",
            user_instruction="User approved v2",
        )
        release_marker.write_text("done", encoding="utf-8")
        t.join(timeout=10)

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ConflictError)
        self.assertEqual(errors[0].code, "CONCURRENT_CONTRACT_CHANGE")
        snap = self.engine.get_snapshot(run_id=rid)
        self.assertEqual(snap["runs"][0]["milestones"][0]["current_round"], 0)
        self.assertEqual(snap["runs"][0]["milestones"][0]["rounds"], [])

    def test_p1_finishing_or_cancelling_run_a_preserves_run_b_verify_checkout(self) -> None:
        helper_b = self.root / "pause_verify_b.py"
        helper_b.write_text(
            "import pathlib, sys, time\n"
            "pathlib.Path(sys.argv[1]).write_text('1')\n"
            "while not pathlib.Path(sys.argv[2]).exists():\n"
            "    time.sleep(0.02)\n"
            "assert pathlib.Path('payload.txt').read_text().strip() == 'ok-data'\n",
            encoding="utf-8",
        )
        for cleanup_mode in ("finish", "cancel"):
            started = self.root / f"{cleanup_mode}.started"
            release = self.root / f"{cleanup_mode}.release"
            (self.repo / "payload.txt").write_text("ok-data\n", encoding="utf-8")

            run_a = self.engine.create_run("planner", title=f"RunA-{cleanup_mode}", goal="A", repo_root=str(self.repo))
            rid_a = run_a["run_id"]
            run_b = self.engine.create_run("planner", title=f"RunB-{cleanup_mode}", goal="B", repo_root=str(self.repo))
            rid_b = run_b["run_id"]

            crit = [{"criterion_id": "A1", "kind": "feature", "description": "ok", "boundary_check": "ok"}]
            verify_b = f"python3 {shlex.quote(str(helper_b))} {shlex.quote(str(started))} {shlex.quote(str(release))}"
            self.engine.add_milestone("planner", rid_b, code="M01", title="B1")
            self.engine.draft_contract("planner", rid_b, "M01", summary="B", criteria=crit, boundary_rows=_clear_rows(), verify_cmds=[verify_b])
            self.engine.freeze_contract("planner", rid_b, "M01", user_instruction="Freeze B")

            # Seed stale work entry for A to verify A cleans only its own work
            (self.store.data_root / "work" / rid_a).mkdir(parents=True, exist_ok=True)
            (self.store.data_root / "work" / rid_a / "stale.tmp").write_text("x", encoding="utf-8")

            res_b: list[dict] = []
            errs_b: list[BaseException] = []

            def submit_b() -> None:
                try:
                    res_b.append(
                        self.engine.submit_round("planner", rid_b, "M01", summary="B done", capture_git=True, empty_delta_note="unchanged legacy fixture", run_verify=True)
                    )
                except BaseException as exc:
                    errs_b.append(exc)

            t = threading.Thread(target=submit_b)
            t.start()
            deadline = time.monotonic() + 5.0
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started.exists())

            if cleanup_mode == "finish":
                self.engine.finish_run(
                    "planner", rid_a, integration_override=True, user_instruction="Legacy test: integration is not under test"
                )
            else:
                self.engine.cancel_run("planner", rid_a, user_instruction="Cancel A")
            self.assertFalse((self.store.data_root / "work" / rid_a).exists())

            release.write_text("go", encoding="utf-8")
            t.join(timeout=10)
            self.assertEqual(errs_b, [])
            self.assertEqual(res_b[0]["milestone_status"], "submitted")

    def test_p2_exact_submit_retry_replays_without_rerunning_verify_or_capture(self) -> None:
        counter_file = self.root / "verify.count"
        verify_cmd = (
            "python3 -c \"import pathlib; "
            f"p = pathlib.Path({str(counter_file)!r}); "
            "n = int(p.read_text()) if p.exists() else 0; "
            "p.write_text(str(n + 1))\""
        )
        run = self.engine.create_run("planner", title="Retry", goal="Exact retry", repo_root=str(self.repo))
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Retry")
        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Retry",
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "ok", "boundary_check": "ok"}],
            boundary_rows=_clear_rows(),
            verify_cmds=[verify_cmd],
        )
        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze")

        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.root / ".pycache_cli")
        env["DOCKET_STATE_DIR"] = str(self.root / ".st")
        env["DOCKET_CONFIG_DIR"] = str(self.root / ".cfg")

        cmd = [
            str(BIN_DOCKET),
            "--project",
            str(self.repo),
            "--json",
            "submit",
            "--run-id",
            rid,
            "--milestone",
            "M01",
            "--capture-git",
            "--run-verify",
            "--summary",
            "Done cleanly",
            "--empty-delta-note",
            "unchanged legacy fixture",
            "--request-id",
            "req_submit_retry_1",
        ]
        p1 = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True)
        out1 = json.loads(p1.stdout)
        self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")

        # Mutate checkout after first submit, then run identical retry -> must replay!
        (self.repo / "app.py").write_text("SYNTAX ERROR :::\n", encoding="utf-8")
        p2 = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=True)
        out2 = json.loads(p2.stdout)
        self.assertEqual(out1, out2)
        self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")
        snap = self.engine.get_snapshot(run_id=rid)
        self.assertEqual(len(snap["runs"][0]["milestones"][0]["rounds"]), 1)

        # Same request_id with changed summary still fails closed
        bad_cmd = [*cmd[:-3], "Different summary", "--request-id", "req_submit_retry_1"]
        p3 = subprocess.run(bad_cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=False)
        self.assertEqual(p3.returncode, 1)
        self.assertEqual(json.loads(p3.stderr)["error"]["code"], "IDEMPOTENCY_CONFLICT")

    def test_p2_skill_and_builder_cli_examples_parse_cleanly(self) -> None:
        parser = build_parser()
        # Check documented CLI examples in SKILL.md and references/builder.md
        samples = [
            "init --project . --json",
            "doctor --test-wake --json",
            "run create --project . --title Fix --goal Goal --role-mode 2-role --repo-root . --json",
            "milestone add --run-id R1 --code M01 --title Title --json",
            "plan draft --run-id R1 --milestone M01 --spec-json @contract.json --json",
            'plan freeze --run-id R1 --milestone M01 --user-instruction "Approved" --json',
            'submit --run-id R1 --milestone M01 --blocked --summary "Blocked on spec"',
            'submit --run-id R1 --milestone M01 --capture-git --run-verify --summary "Ready" --json',
            'decide --run-id R1 --milestone M01 --verdict approve --probe-note "Probed" --summary "OK" --caller reviewer --json',
            'dispute --run-id R1 --milestone M01 --finding F1 --limitation L1 --note "Matches L1"',
            "run finish --run-id R1 --json",
            'discuss create --project . --topic "Design" --mode pair --participants-json @peers.json --json',
            "spawn create --project . --workers-json @workers.json --wake all --max-parallel 4 --json",
            "usage --run-id R1 --record --json",
        ]
        for s in samples:
            args = parser.parse_args(shlex.split(s))
            self.assertTrue(args.cmd)

    def test_herdr_agent_names_are_normalized_across_engine_and_conductor(self) -> None:
        self.assertEqual(normalize_herdr_name("M1-reviewer"), "m1-reviewer")
        self.assertEqual(normalize_herdr_name("1A/Worker Name!"), "a-1a-worker-name")
        long_norm = normalize_herdr_name("Very_Long_Milestone_Code_M1234567890_Reviewer")
        self.assertLessEqual(len(long_norm), 32)
        self.assertRegex(long_norm, r"^[a-z][a-z0-9_-]{0,31}$")

        run = self.engine.create_run(
            "planner",
            title="Lowercase agents",
            goal="Verify Herdr name compatibility",
            role_mode="2-role",
            repo_root=str(self.repo),
            reviewer_harness="codex",
            reviewer_model="gpt-6.2-sol",
        )
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M1", title="Upper milestone code")
        self.engine.draft_contract(
            "planner",
            rid,
            "M1",
            summary="Verify lowercased Herdr session names",
            criteria=[
                {
                    "criterion_id": "C1",
                    "kind": "feature",
                    "description": "Sessions start cleanly in Herdr",
                    "boundary_check": "assert True",
                }
            ],
            boundary_rows=_clear_rows(),
        )
        self.engine.freeze_contract("planner", rid, "M1", user_instruction="Freeze")
        snap = self.engine.get_snapshot(run_id=rid)
        ses_names = {s["role"]: s["agent_name"] for s in snap["runs"][0]["milestones"][0]["sessions"]}
        self.assertEqual(ses_names["builder"], "m1-builder")
        self.assertEqual(ses_names["reviewer"], "m1-reviewer")

        rep = self.engine.handoff_milestone(
            "planner",
            rid,
            "M1",
            role="reviewer",
            harness="codex",
            model="gpt-6.2-sol",
            reason="Refresh session",
        )
        snap2 = self.engine.get_snapshot(run_id=rid)
        g2_ses = [s for s in snap2["runs"][0]["milestones"][0]["sessions"] if s["generation"] == 2][0]
        self.assertEqual(g2_ses["agent_name"], "m1-reviewer-g2")

        # Also ensure Conductor normalizes legacy/uppercase DB names at Herdr boundary
        seen_cmds: list[list[str]] = []

        def fake_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(argv)
            if argv[:3] == ["herdr", "tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if argv[:3] == ["herdr", "tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"root_pane": {"pane_id": "w9:p1"}}}), "")
            if argv[:3] == ["herdr", "pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w9:p2"}}}), "")
            if argv[:3] == ["herdr", "agent", "get"]:
                if len([c for c in seen_cmds if c[:3] == ["herdr", "agent", "get"]]) == 1:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "not_found", "message": "not found"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent_status": "working", "pane_id": "w9:p2"}}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")

        with self.store.write_tx() as conn:
            conn.execute(
                "UPDATE sessions SET agent_name = 'M1-REVIEWER', herdr_name = NULL WHERE session_id = ?",
                (rep["session_id"],),
            )
            conn.execute(
                "UPDATE milestones SET status = 'submitted' WHERE milestone_id = ?",
                (f"{rid}:M1",),
            )
            ev_id = self.store.emit_event(conn, "run", rid, "round.submitted", milestone_id=f"{rid}:M1", target_role="reviewer")

        conductor = Conductor(self.store, HerdrClient(self.repo, runner=fake_runner))
        res = conductor.step(after_event_id=ev_id - 1)
        self.assertEqual(res["launched"][0]["ready"], True)
        start_cmds = [c for c in seen_cmds if c[:3] == ["herdr", "agent", "start"]]
        prompt_cmds = [c for c in seen_cmds if c[:3] == ["herdr", "agent", "prompt"]]
        self.assertEqual(start_cmds[0][3], "m1-reviewer")
        self.assertEqual(prompt_cmds[0][3], "m1-reviewer")


if __name__ == "__main__":
    unittest.main()
