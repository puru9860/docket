"""Hardening regression tests for Docket V2 storage, evidence, engine, transport, wakes, and usage."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from docket_cli import cli, wakes
from docket_cli.catalog import load_catalog, render_catalog_summary, save_catalog, set_harness, set_model
from docket_cli.collab import CollabEngine
from docket_cli.common import utc_now
from docket_cli.conductor import Conductor
from docket_cli.engine import DocketEngine
from docket_cli.errors import AuthError, ConflictError, DocketError, StorageError, ValidationError
from docket_cli.evidence import capture_tree, diff_trees, export_checkout, inspect_repo
from docket_cli.feedback import model_scorecards, record_decision_feedback
from docket_cli.gates import probe_baseline, run_fix_fail_before_gate
from docket_cli.herdr import HerdrClient, build_launch_args
from docket_cli.prompts import render_builder_prompt, render_critique_prompt, render_reviewer_prompt
from docket_cli.storage import DocketStore
from docket_cli.usage import collect_run_usage, parse_transcript_usage, sync_skill
from docket_cli.wakes import ack_pickup, register_session_hook, resolve_hook_target, watch_for_wake


def _base_boundaries(*, trigger_yes: bool = False) -> list[dict[str, object]]:
    return [
        {
            "entry_point": "app.ok",
            "state_read": "config",
            "write_side_effect": "update state",
            "overlapping_actor": "worker",
            "distinguishing_check": "single transaction",
            "paths": ["app.py"],
            "trigger_facts": {
                "shared_durable_state": {
                    "answer": "yes" if trigger_yes else "no",
                    "citation": "app.py:1",
                },
                "retry_across_commit_and_io": {"answer": "no", "citation": "app.py:1"},
                "unproven_native_integration": {"answer": "no", "citation": "app.py:1"},
                "unclear_boundaries": {"answer": "no", "citation": "app.py:1"},
            },
        }
    ]


def _crit(
    cid: str = "C1",
    description: str = "Works",
    *,
    kind: str = "feature",
    check_cmd: str | None = None,
) -> dict[str, str]:
    obj: dict[str, str] = {
        "criterion_id": cid,
        "kind": kind,
        "description": description,
        "boundary_check": "verified by test",
    }
    if check_cmd is not None:
        obj["check_cmd"] = check_cmd
    return obj


def _init_git_repo(repo_path: Path) -> None:
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo_path), check=True)
    subprocess.run(["git", "config", "user.email", "t@docket.local"], cwd=str(repo_path), check=True)
    subprocess.run(["git", "config", "user.name", "Docket Test"], cwd=str(repo_path), check=True)
    (repo_path / "app.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo_path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_path), check=True)


class FakeMiniHerdr:
    def __init__(self, *, idle_agents: set[str] | None = None, busy_on_prompt: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.prompts: list[tuple[str, str]] = []
        self.agent_states: dict[str, str] = {}
        self.idle_agents = set(idle_agents or set())
        self.busy_on_prompt = busy_on_prompt
        self.pane_counter = 1

    def __call__(self, argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        args = argv[1:]
        if args[:2] == ["tab", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
        if args[:2] == ["tab", "create"]:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w1:p0"}}}), ""
            )
        if args[:2] == ["pane", "split"]:
            self.pane_counter += 1
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"result": {"pane": {"pane_id": f"w1:p{self.pane_counter}"}}}), ""
            )
        if args[:2] == ["agent", "start"]:
            self.agent_states[args[2]] = "idle"
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["agent", "prompt"]:
            self.prompts.append((args[2], args[3]))
            if self.busy_on_prompt:
                self.agent_states[args[2]] = "working"
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["agent", "get"]:
            name = args[2]
            if name not in self.agent_states and name not in self.idle_agents:
                return subprocess.CompletedProcess(
                    argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}})
                )
            st = self.agent_states.get(name, "idle" if name in self.idle_agents else "working")
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"result": {"agent": {"agent": name, "agent_status": st, "agent_session": f"ref-{name}"}}}),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")


class V2HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_storage_bytecode_and_future_schema_version(self) -> None:
        pkg = self.root / "pkg_guard"
        pkg.mkdir()
        shutil.copy2(SKILL_DIR / "docket_cli" / "__init__.py", pkg / "__init__.py")
        (pkg / "cli.py").write_text("def main(argv=None):\n    return 0\n", encoding="utf-8")
        (pkg / "common.py").write_text("VERSION = '2.0.0-dev'\n", encoding="utf-8")
        (pkg / "sub.py").write_text("VAL = 42\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPYCACHEPREFIX"}
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                f"import sys; sys.path.insert(0, {str(self.root)!r}); import pkg_guard, pkg_guard.sub; print(sys.dont_write_bytecode)",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "True")
        sub_pycs = list((pkg / "__pycache__").glob("sub*.pyc")) if (pkg / "__pycache__").exists() else []
        self.assertEqual(sub_pycs, [])

        proj = self.root / "proj_schema"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db(authority_mode="direct-ui")
        self.assertEqual(store.project_authority_mode(), "direct-ui")
        store.set_meta("schema_version", "99")
        with self.assertRaises(StorageError) as ctx:
            store.init_db()
        self.assertEqual(ctx.exception.code, "SCHEMA_VERSION_MISMATCH")

    def test_export_checkout_and_sync_skill_hardening(self) -> None:
        proj = self.root / "proj_exp"
        _init_git_repo(proj)
        store = DocketStore(proj)
        store.init_db()
        cap = capture_tree(store, proj, scope="t1")
        repo_info = inspect_repo(proj)

        symlink_dest = self.root / "sym_dest"
        os.symlink(self.root, symlink_dest)
        with self.assertRaises(ValidationError):
            export_checkout(store, repo_info, cap["tree_sha"], symlink_dest)

        for bad_dest in [self.root, proj, proj / "nested", proj.parent]:
            with self.assertRaises(ValidationError):
                export_checkout(store, repo_info, cap["tree_sha"], bad_dest)

        existing = self.root / "user_data"
        existing.mkdir()
        (existing / "important.txt").write_text("keep me", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx:
            export_checkout(store, repo_info, cap["tree_sha"], existing)
        self.assertEqual(ctx.exception.code, "DEST_ALREADY_EXISTS")
        self.assertTrue((existing / "important.txt").exists())

        parent = self.root / "export_parent"
        parent.mkdir(mode=0o755)
        out = export_checkout(store, repo_info, cap["tree_sha"], parent / "checkout")
        self.assertTrue((out / "app.py").is_file())
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

        bad_target_sym = self.root / "bad_sync_sym"
        os.symlink(self.root, bad_target_sym)
        with self.assertRaises(ValidationError):
            sync_skill(SKILL_DIR, bad_target_sym, apply=True)

        non_skill = self.root / "plain_dir"
        non_skill.mkdir()
        (non_skill / "note.txt").write_text("user", encoding="utf-8")
        with self.assertRaises(ValidationError):
            sync_skill(SKILL_DIR, non_skill, apply=True)

        valid_target = self.root / "installed_skill"
        (valid_target / "bin").mkdir(parents=True)
        (valid_target / "SKILL.md").write_text("old", encoding="utf-8")
        (valid_target / "bin" / "docket").write_text("old", encoding="utf-8")
        res = sync_skill(SKILL_DIR, valid_target, apply=True)
        self.assertTrue(res["applied"])
        self.assertTrue((valid_target / "bin" / "docket").is_file())

        broken_src = self.root / "broken_skill"
        shutil.copytree(SKILL_DIR, broken_src, symlinks=True)
        (broken_src / "bin" / "docket").write_text("#!/usr/bin/env python3\nimport sys; sys.exit(2)\n", encoding="utf-8")
        with self.assertRaises(DocketError):
            sync_skill(broken_src, valid_target, apply=True)
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.root / "py_sync")
        smoke = subprocess.run(
            [str(valid_target / "bin" / "docket"), "version", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(smoke.returncode, 0)

    def test_git_evidence_split_index_binary_chmod_and_closure(self) -> None:
        proj = self.root / "proj_git"
        _init_git_repo(proj)
        subprocess.run(["git", "config", "core.splitIndex", "true"], cwd=str(proj), check=True)
        (proj / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (proj / "tracked.log").write_text("initial log\n", encoding="utf-8")
        (proj / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        (proj / "data.bin").write_bytes(b"\x00\x01\xff\xfeinitial\n")
        (proj / ".docket").mkdir(exist_ok=True)
        (proj / ".docket" / "keep.txt").write_text("tracked docket\n", encoding="utf-8")
        subprocess.run(["git", "add", "-f", "tracked.log", ".docket/keep.txt"], cwd=str(proj), check=True)
        subprocess.run(["git", "add", ".gitignore", "run.sh", "data.bin"], cwd=str(proj), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=str(proj), check=True)

        store = DocketStore(proj)
        store.init_db()
        base = capture_tree(store, proj, scope="base")

        subprocess.run(["git", "update-index", "--chmod=+x", "run.sh"], cwd=str(proj), check=True)
        (proj / "data.bin").write_bytes(b"\xff\xfe\xfdchanged-bytes\x00\n")
        (proj / "tracked.log").write_text("modified log\n", encoding="utf-8")
        (proj / ".docket" / "noise.txt").write_text("must be excluded\n", encoding="utf-8")

        cand = capture_tree(store, proj, scope="cand")
        diff = diff_trees(store, inspect_repo(proj), base["tree_sha"], cand["tree_sha"], scope="d1")
        self.assertIn("data.bin", diff["changed_paths"])
        self.assertIn("run.sh", diff["changed_paths"])
        self.assertNotIn(".docket/noise.txt", diff["changed_paths"])

        for obj_sub in (proj / ".git" / "objects").iterdir():
            if len(obj_sub.name) == 2:
                shutil.rmtree(obj_sub, ignore_errors=True)
        exported = export_checkout(store, inspect_repo(proj), cand["tree_sha"], self.root / "closure_out")
        self.assertTrue(os.access(exported / "run.sh", os.X_OK))
        self.assertEqual((exported / "data.bin").read_bytes(), b"\xff\xfe\xfdchanged-bytes\x00\n")
        self.assertFalse((exported / ".docket" / "noise.txt").exists())

    def test_gates_timeout_process_group_and_exit_127(self) -> None:
        proj = self.root / "proj_gates"
        _init_git_repo(proj)
        store = DocketStore(proj)
        store.init_db()
        base = capture_tree(store, proj, scope="b")
        info = inspect_repo(proj)

        pr_127 = probe_baseline(store, info, base["tree_sha"], "definitely_missing_bin_docket_xyz", timeout=5)
        self.assertTrue(pr_127["infra_error"])
        self.assertFalse(pr_127["baseline_reproduced"])

        pr_to = probe_baseline(
            store,
            info,
            base["tree_sha"],
            "python3 -c 'import subprocess,time; subprocess.Popen([\"sleep\",\"20\"]); time.sleep(20)'",
            timeout=1,
        )
        self.assertTrue(pr_to["timed_out"])
        self.assertTrue(pr_to["infra_error"])
        self.assertFalse(pr_to["baseline_reproduced"])

        fg = run_fix_fail_before_gate(
            store, info, base["tree_sha"], base["tree_sha"], {"C1": "definitely_missing_bin_docket_xyz"}, timeout=5
        )
        self.assertEqual(fg["overall"], "failed")
        self.assertEqual(fg["checks"][0]["status"], "infra_error")

    def test_engine_preflight_verify_override_decide_and_stale_questions(self) -> None:
        proj = self.root / "proj_eng"
        _init_git_repo(proj)
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store, feedback_state_dir=self.root / "st_eng")
        r = eng.create_run("planner", title="Hard", goal="Test", repo_root=str(proj))
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="First", max_correction_rounds=3)

        eng.draft_contract(
            "planner",
            rid,
            "M1",
            summary="Spec",
            criteria=[_crit("C1", "Works", kind="fix", check_cmd=f"{sys.executable} -c 'import os,sys; sys.exit(0 if os.path.exists(\"fixed.flag\") else 1)'")],
            boundary_rows=_base_boundaries(),
            verify_cmds=[f"{sys.executable} -c 'import sys; sys.exit(0)'"],
        )
        with self.assertRaises(AuthError):
            eng.freeze_contract("builder", rid, "M1", user_instruction="Go")

        eng.freeze_contract("planner", rid, "M1", user_instruction="Freeze", expected_revision=2)
        with self.assertRaises(ConflictError):
            eng.draft_contract(
                "planner",
                rid,
                "M1",
                summary="Race",
                criteria=[_crit("C2", "x")],
                boundary_rows=_base_boundaries(),
                expected_revision=2,
            )

        with self.assertRaises(ValidationError):
            eng.submit_round("builder", rid, "M1", summary="Cheat", verify_status="passed")

        (proj / "fixed.flag").write_text("fixed\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx_fix:
            eng.submit_round("builder", rid, "M1", summary="Override", fix_check_cmds={"C1": "false"}, run_verify=True, capture_git=True)
        self.assertEqual(ctx_fix.exception.code, "FIX_CMD_OVERRIDE_FORBIDDEN")

        eng.submit_round("builder", rid, "M1", summary="R1", run_verify=True, capture_git=True)
        sha1 = eng.get_round_evidence(rid, "M1", round_number=1)["evidence_sha256"]

        with self.assertRaises(ValidationError):
            eng.decide_round(
                "reviewer",
                rid,
                "M1",
                verdict="changes_requested",
                summary="Mixed",
                probe_note="Checked",
                evidence_sha256=sha1,
                findings=[{"code": "F1", "bucket": "holding_question", "title": "Need answer", "observation": "Unclear"}],
            )

        eng.decide_round(
            "reviewer",
            rid,
            "M1",
            verdict="holding_for_user",
            summary="Hold",
            evidence_sha256=sha1,
            findings=[{"code": "F1", "bucket": "holding_question", "title": "Hold q", "observation": "Proceed?"}],
        )
        eng.amend_contract(
            "planner",
            rid,
            "M1",
            summary="Spec v2",
            criteria=[_crit("C1", "Bug fix", kind="fix", check_cmd=f"{sys.executable} -c 'import os,sys; sys.exit(0 if os.path.exists(\"fixed.flag\") else 1)'")],
            boundary_rows=_base_boundaries(),
            reason="Amend",
            verify_cmds=[f"{sys.executable} -c 'import sys; sys.exit(0)'"],
            user_instruction="Amend",
        )
        with self.assertRaises((ValidationError, ConflictError)):
            eng.answer_question("planner", rid, "Q1", choice="yes", user_instruction="Late")

        eng.submit_round("builder", rid, "M1", summary="R2", run_verify=True, capture_git=True)
        sha2 = eng.get_round_evidence(rid, "M1", round_number=2)["evidence_sha256"]
        with self.assertRaises(ValidationError):
            eng.decide_round(
                "reviewer",
                rid,
                "M1",
                verdict="changes_requested",
                summary="Need fix",
                probe_note="Checked",
                evidence_sha256=sha2,
                findings=[{
                    "code": "F2",
                    "bucket": "in_scope_defect",
                    "criterion_id": "C1",
                    "baseline_reproduced": "false",
                    "title": "Bug",
                    "observation": "Fails",
                }],
            )
        eng.decide_round(
            "reviewer",
            rid,
            "M1",
            verdict="changes_requested",
            summary="Need fix",
            probe_note="Checked",
            evidence_sha256=sha2,
            findings=[{
                "code": "F2",
                "bucket": "in_scope_defect",
                "criterion_id": "C1",
                "baseline_reproduced": True,
                "title": "Bug",
                "observation": "Fails on candidate",
            }],
        )
        eng.submit_round("builder", rid, "M1", summary="R3", run_verify=True, capture_git=True)
        sha3 = eng.get_round_evidence(rid, "M1", round_number=3)["evidence_sha256"]
        d_req = "req_decide_idemp_1"
        d1 = eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="Good", probe_note="Checked", evidence_sha256=sha3, request_id=d_req)
        d2 = eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="Good", probe_note="Checked", evidence_sha256=sha3, request_id=d_req)
        self.assertEqual(d1["verdict"], "approve")
        self.assertEqual(d1, d2)

        fin_req = "req_finish_idemp_1"
        fin1 = eng.finish_run("planner", rid, request_id=fin_req)
        fin2 = eng.finish_run("planner", rid, request_id=fin_req)
        self.assertEqual(fin1, fin2)
        self.assertEqual(fin1["status"], "completed")
        self.assertTrue(fin1["cleanup"]["removed_work"])
        self.assertEqual(fin1["cleanup"]["errors"], [])

    def test_cli_session_binding_and_doctor_exit_code(self) -> None:
        proj = self.root / "proj_cli"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        r = eng.create_run("planner", title="Bind", goal="Bind")
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.draft_contract("planner", rid, "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go")
        with store.read_tx() as conn:
            b_ses = conn.execute("SELECT session_id FROM sessions WHERE workflow_id = ? AND role = 'builder'", (rid,)).fetchone()
        sid = str(b_ses["session_id"])

        env = dict(os.environ)
        env["DOCKET_SESSION_ID"] = sid
        env["PYTHONPYCACHEPREFIX"] = str(self.root / "py")
        p_esc = subprocess.run(
            [str(BIN_DOCKET), "--project", str(proj), "--caller", "planner", "run", "cancel", "--run", rid, "--reason", "spoof", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(p_esc.returncode, 0)
        self.assertIn("CALLER_MISMATCH", p_esc.stderr)

        with store.write_tx() as conn:
            conn.execute("UPDATE sessions SET status = 'retired' WHERE session_id = ?", (sid,))
        p_ret = subprocess.run(
            [str(BIN_DOCKET), "--project", str(proj), "--caller", "builder", "status", "--run", rid, "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(p_ret.returncode, 0)
        self.assertIn("SESSION_RETIRED", p_ret.stderr)

        with mock.patch.object(wakes, "HOOKS_DIR", self.root / "no_hooks"):
            code = cli.main(["--project", str(proj), "doctor", "--json"])
        self.assertEqual(code, 1)

    def test_conductor_isolation_max_parallel_herdr_name_and_backoff(self) -> None:
        proj = self.root / "proj_cond"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        collab = CollabEngine(store)

        r1 = eng.create_run("planner", title="R1", goal="G1")
        r2 = eng.create_run("planner", title="R2", goal="G2")
        for rid in (r1["run_id"], r2["run_id"]):
            eng.add_milestone("planner", rid, code="M1", title="M1", builder_harness="codex")
            eng.add_milestone("planner", rid, code="M2", title="M2", builder_harness="codex")
            for mc in ("M1", "M2"):
                eng.draft_contract("planner", rid, mc, summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r1["run_id"], "M1", user_instruction="Go M1")
        eng.freeze_contract("planner", r2["run_id"], "M1", user_instruction="Go R2 M1")

        with store.read_tx() as conn:
            hnames = [
                r["herdr_name"]
                for r in conn.execute("SELECT herdr_name FROM sessions WHERE role = 'builder' AND milestone_id LIKE '%:M1'").fetchall()
            ]
        self.assertEqual(len(set(hnames)), 2)

        sb = collab.create_spawn_batch(
            "planner",
            max_parallel=1,
            workers=[
                {"worker_name": "w1", "harness": "codex", "brief": "First"},
                {"worker_name": "w2", "harness": "codex", "brief": "Second"},
            ],
        )
        fake = FakeMiniHerdr()
        cond = Conductor(store, HerdrClient(proj, runner=fake), config_dir=self.root / "cfg_c", state_dir=self.root / "st_c")
        res = cond.run_loop(after_event_id=0, max_steps=1)
        self.assertEqual(len(res["launched"]), 3)
        self.assertEqual(int(store.get_meta("conductor_cursor", "0") or "0"), res["cursor"])

        w1_id = sb["spawns"][0]["spawn_id"]
        collab.complete_spawn("spawn_worker", w1_id, summary="Done", result_text="OK")
        with store.read_tx() as conn:
            w1_dlv = conn.execute(
                "SELECT d.status FROM deliveries d JOIN spawns sp ON sp.session_id = d.session_id WHERE sp.spawn_id = ?",
                (w1_id,),
            ).fetchone()
        self.assertEqual(w1_dlv["status"], "picked_up")
        res2 = cond.step(after_event_id=res["cursor"])
        self.assertTrue(any(l["agent_name"] == "w2" for l in res2["launched"]))

    def test_launch_args_quirks_and_opencode(self) -> None:
        cfg = self.root / "cfg_launch"
        set_harness("opencode", launch_args=[], config_dir=cfg)
        self.assertEqual(build_launch_args("opencode", "muse-spark", config_dir=cfg, rc_files=[]), ["--auto"])

        set_harness(
            "claude",
            launch_args=["--model=old", "-m=other", "--verbose"],
            effort_flag="--effort",
            config_dir=cfg,
        )
        cat = load_catalog(cfg)
        cat["harnesses"]["claude"]["default_effort"] = "high"
        save_catalog(cat, config_dir=cfg)
        args = build_launch_args("claude", "claude-opus-5-5", config_dir=cfg, rc_files=[])
        self.assertEqual(args, ["--verbose", "--effort", "high", "--model", "claude-opus-5-5"])

    def test_wakes_isolation_stop_hook_active_and_cleanup(self) -> None:
        proj = self.root / "proj_wakes"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        st_dir = self.root / "st_wakes"

        r = eng.create_run("planner", title="W", goal="W")
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.add_milestone("planner", rid, code="M2", title="M2")
        for mc in ("M1", "M2"):
            eng.draft_contract("planner", rid, mc, summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go")

        with store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, milestone_id, role, agent_name,
                    generation, status, created_at, updated_at
                ) VALUES ('ses_m2_b', 'run', ?, ?, 'builder', 'm2-builder', 1, 'active', ?, ?)
                """,
                (rid, f"{rid}:M2", utc_now(), utc_now()),
            )
            s_m1 = conn.execute("SELECT session_id FROM sessions WHERE milestone_id = ?", (f"{rid}:M1",)).fetchone()["session_id"]
            s_m2 = "ses_m2_b"

        register_session_hook(store, session_id=s_m1, harness_session_ref="ref1", state_dir=st_dir)
        register_session_hook(store, session_id=s_m1, harness_session_ref="ref2", state_dir=st_dir)
        self.assertIsNone(resolve_hook_target(json.dumps({"session_id": "ref1"}), cwd=proj, state_dir=st_dir))
        self.assertIsNotNone(resolve_hook_target(json.dumps({"session_id": "ref2"}), cwd=proj, state_dir=st_dir))

        # stop_hook_active=True wakes when unannounced event exists, then suppresses once sent.
        hit_cont = resolve_hook_target(
            json.dumps({"session_id": "ref2", "stop_hook_active": True}), cwd=proj, state_dir=st_dir
        )
        self.assertIsNotNone(hit_cont)
        self.assertTrue(hit_cont.get("stop_hook_active"))
        self.assertIsNone(
            resolve_hook_target(
                json.dumps({"session_id": "unknown-ref"}),
                cwd=proj,
                env={"CODEX_THREAD_ID": "ref2"},
                state_dir=st_dir,
            )
        )

        code_m2, _ = watch_for_wake(store, session_id=s_m2, after_event_id=0, timeout=0.05)
        self.assertEqual(code_m2, 0)
        code_m1, out_m1 = watch_for_wake(store, session_id=s_m1, after_event_id=0, timeout=0.05)
        self.assertEqual(code_m1, 3)
        # Once announced ('sent'), stop_hook_active=True returns None until a newer event arrives.
        self.assertIsNone(
            resolve_hook_target(json.dumps({"session_id": "ref2", "stop_hook_active": True}), cwd=proj, state_dir=st_dir)
        )
        with store.write_tx() as conn:
            ev_new = store.emit_event(conn, "run", rid, "contract.amended", milestone_id=f"{rid}:M1", target_role="builder")
        hit_cont2 = resolve_hook_target(
            json.dumps({"session_id": "ref2", "stop_hook_active": True}), cwd=proj, state_dir=st_dir
        )
        self.assertIsNotNone(hit_cont2)
        code_cont, out_cont = watch_for_wake(store, session_id=s_m1, skip_sent=True, after_event_id=0, timeout=0.05)
        self.assertEqual(code_cont, 3)
        self.assertEqual(out_cont["event"]["event_id"], ev_new)

        with store.write_tx() as conn:
            conn.execute("UPDATE sessions SET status = 'retired' WHERE session_id = ?", (s_m1,))
        with self.assertRaises(ConflictError) as ctx_ack:
            ack_pickup(store, delivery_id=out_m1["delivery_id"], session_id=s_m1, generation=1)
        self.assertEqual(ctx_ack.exception.code, "SESSION_INACTIVE")

    def test_usage_dedup_turn_context_fallback_and_feedback(self) -> None:
        c_dir = self.root / "claude_u"
        c_proj = c_dir / "projects" / "p"
        c_proj.mkdir(parents=True)
        (c_proj / "ref-c.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"type": "assistant", "message": {"id": "msg1", "model": "claude-opus-5-5", "usage": {"input_tokens": 100, "output_tokens": 10}}}),
                    json.dumps({"type": "assistant", "message": {"id": "msg1", "model": "claude-opus-5-5", "usage": {"input_tokens": 100, "output_tokens": 25}}}),
                ]
            ) + "\n",
            encoding="utf-8",
        )
        (c_proj / "ref-c.txt").write_text("noise", encoding="utf-8")
        cu = parse_transcript_usage("claude", c_proj / "ref-c.jsonl")
        self.assertEqual(cu["by_model"]["claude-opus-5-5"]["output"], 25)
        self.assertEqual(cu["by_model"]["claude-opus-5-5"]["total"], 125)

        x_dir = self.root / "codex_u"
        x_sess = x_dir / "sessions" / "2026" / "11" / "26"
        x_sess.mkdir(parents=True)
        proj = self.root / "proj_usage"
        proj.mkdir()
        (x_sess / "rollout-unbound.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"timestamp": utc_now(), "type": "session_meta", "payload": {"id": "thr-u", "cwd": str(proj)}}),
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 50}}}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 50}}}}),
                ]
            ) + "\n",
            encoding="utf-8",
        )
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        r = eng.create_run("planner", title="Usage", goal="Usage")
        with store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, role, agent_name,
                    harness, model, generation, status, created_at, updated_at
                ) VALUES ('ses_u1', 'run', ?, 'reviewer', 'rev1', 'codex', 'gpt-6.2-sol', 1, 'active', ?, ?)
                """,
                (r["run_id"], utc_now(), utc_now()),
            )
        st_dir = self.root / "st_usage"
        rep1 = collect_run_usage(store, r["run_id"], record=True, state_dir=st_dir, claude_dir=c_dir, codex_dir=x_dir, agy_dir=self.root / "agy_u")
        self.assertEqual(rep1["total"], 550)
        collect_run_usage(store, r["run_id"], record=True, state_dir=st_dir, claude_dir=c_dir, codex_dir=x_dir, agy_dir=self.root / "agy_u")
        record_decision_feedback(r["run_id"], "M1", "m-build", "m-rev", {"verdict": "approve", "correction_rounds": 0, "findings": []}, state_dir=st_dir)
        record_decision_feedback(r["run_id"], "M2", "m-build", "m-rev", {"verdict": "changes_requested", "correction_rounds": 1, "findings": [{"disposition": "fix"}]}, state_dir=st_dir)
        cards = model_scorecards(state_dir=st_dir)
        self.assertEqual(cards["gpt-6.2-sol"]["total_tokens"], 550)
        self.assertEqual(cards["m-build"]["clean_passes"], 1)
        self.assertEqual(cards["m-build"]["round_rejections"], 1)

    def test_prompts_catalog_and_collab_bounds(self) -> None:
        proj = self.root / "proj_pcc"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        r = eng.create_run("planner", title="P", goal="P")
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.draft_contract(
            "planner",
            rid,
            "M1",
            summary="Init",
            criteria=[_crit("C1", "Old")],
            boundary_rows=_base_boundaries(trigger_yes=True),
        )
        crit = render_critique_prompt(eng, rid, "M1", cli_prefix="docket --caller reviewer")
        self.assertTrue(crit.startswith("# Pre-Code Critique: M1"))
        eng.override_critique("planner", rid, "M1", mode="skip", user_instruction="Skip for test")
        eng.freeze_contract("planner", rid, "M1", user_instruction="Freeze")
        eng.amend_contract("planner", rid, "M1", summary="Amended", criteria=[_crit("C1", "New req")], boundary_rows=_base_boundaries(), reason="More", user_instruction="More")

        delta_p = render_builder_prompt(eng, rid, "M1", delta=True, cli_prefix="docket --caller builder")
        self.assertTrue(delta_p.startswith("# Correction Delta: M1"))
        self.assertIn("New req", delta_p)
        self.assertLessEqual(len(delta_p.encode("utf-8")), 1536)

        eng.submit_round("builder", rid, "M1", summary="Done", changed_paths=[f"f{i}.py" for i in range(40)])
        rev_p = render_reviewer_prompt(eng, rid, "M1", cli_prefix="docket --caller reviewer")
        self.assertTrue(rev_p.startswith("# Review: M1"))
        self.assertIn("evidence --run", rev_p)
        self.assertLessEqual(len(rev_p.encode("utf-8")), 2560)

        cfg = self.root / "cfg_cat"
        set_model("m-big", harness="codex", when_to_use="Line1\nLine2 " + "x" * 120, notes="LineA\nLineB", config_dir=cfg)
        summary = render_catalog_summary(cfg)
        self.assertLessEqual(len(summary.splitlines()), 12)

        collab = CollabEngine(store)
        d = collab.create_discussion("planner", topic="Cap", mode="pair", max_rounds=1, participants=[{"name": "a"}, {"name": "b"}])
        cid = d["conversation_id"]
        m1 = collab.post_message("participant", cid, sender="a", kind="proposal", body="P1")
        with self.assertRaises(ValidationError) as ctx_rep:
            collab.post_message("participant", cid, sender="b", kind="critique", body="Bad ref", reply_to_seq=999)
        self.assertEqual(ctx_rep.exception.code, "INVALID_REPLY_SEQ")
        collab.post_message("participant", cid, sender="b", kind="critique", body="Reply", reply_to_seq=m1["seq"])
        with self.assertRaises(ConflictError) as ctx_cap:
            collab.post_message("participant", cid, sender="a", kind="proposal", body="Over")
        self.assertEqual(ctx_cap.exception.code, "ROUND_CAP_REACHED")

        last_batch: dict[str, object] = {}
        for batch_idx in range(13):
            last_batch = collab.create_spawn_batch(
                "planner",
                workers=[{"worker_name": f"w{batch_idx}-{j}", "brief": "x"} for j in range(8)],
            )
        self.assertEqual(last_batch["spawns"][-1]["spawn_id"], "S104")

    def test_strict_herdr_2role_warm_planner_spawn_and_human_routing(self) -> None:
        from docket_cli.common import SCHEMA_VERSION
        from docket_cli.errors import IdempotencyError

        class StrictHerdr:
            """Strict Herdr fake rejecting unknown agent names; supports pane_id targeting."""

            def __init__(self, *, pane_agent: dict[str, tuple[str, str]], fail_prompt_code: dict[str, str] | None = None, fail_start_agents: set[str] | None = None) -> None:
                self.pane_agent = dict(pane_agent)  # pane_id -> (agent_name_or_none, status)
                self.agents: dict[str, dict[str, str]] = {}
                for pid, (aname, st) in self.pane_agent.items():
                    if aname:
                        self.agents[aname] = {"pane_id": pid, "status": st}
                self.fail_prompt_code = dict(fail_prompt_code or {})
                self.fail_start_agents = set(fail_start_agents or set())
                self.prompts: list[tuple[str, str]] = []
                self.pane_counter = 20

            def __call__(self, argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
                args = argv[1:]
                if args[:2] == ["tab", "list"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
                if args[:2] == ["tab", "create"]:
                    return subprocess.CompletedProcess(
                        argv, 0, json.dumps({"result": {"tab": {"tab_id": "t9"}, "root_pane": {"pane_id": "w9:p0"}}}), ""
                    )
                if args[:2] == ["pane", "split"]:
                    self.pane_counter += 1
                    pid = f"w9:p{self.pane_counter}"
                    self.pane_agent[pid] = ("", "idle")
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": pid}}}), "")
                if args[:2] == ["agent", "start"]:
                    name, pane_id = args[2], args[args.index("--pane") + 1]
                    if name in self.fail_start_agents:
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "binary_missing", "message": "missing bin"}}))
                    self.agents[name] = {"pane_id": pane_id, "status": "idle"}
                    self.pane_agent[pane_id] = (name, "idle")
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
                if args[:2] == ["agent", "get"]:
                    tgt = args[2]
                    if tgt in self.agents:
                        info = self.agents[tgt]
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": tgt, "pane_id": info["pane_id"], "agent_status": info["status"], "agent_session": f"ref-{tgt}"}}}), "")
                    if tgt in self.pane_agent:
                        aname, st = self.pane_agent[tgt]
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": aname or tgt, "pane_id": tgt, "agent_status": st, "agent_session": f"ref-{tgt}"}}}), "")
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                if args[:2] == ["agent", "prompt"]:
                    tgt, text = args[2], args[3]
                    if tgt not in self.agents and tgt not in self.pane_agent:
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                    self.prompts.append((tgt, text))
                    if tgt in self.fail_prompt_code:
                        code = self.fail_prompt_code[tgt]
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": code, "message": code}}))
                    if tgt in self.agents:
                        self.agents[tgt]["status"] = "working"
                    if tgt in self.pane_agent:
                        an, _ = self.pane_agent[tgt]
                        self.pane_agent[tgt] = (an, "working")
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        proj = self.root / "proj_strict"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        collab = CollabEngine(store)
        self.assertEqual(store.db_info()["schema_version"], SCHEMA_VERSION)

        r_a = eng.create_run("planner", title="RunA", goal="Warm A", role_mode="2-role")
        r_b = eng.create_run("planner", title="RunB", goal="Warm B", role_mode="2-role")
        rid_a, rid_b = r_a["run_id"], r_b["run_id"]
        reg_a = register_session_hook(store, role="planner", run_id=rid_a, pane_id="w9:pA", harness_session_ref="nat-a", state_dir=self.root / "st_str")
        reg_b = register_session_hook(store, role="planner", run_id=rid_b, pane_id="w9:pB", harness_session_ref="nat-b", state_dir=self.root / "st_str")

        with store.read_tx() as conn:
            p_a = conn.execute("SELECT herdr_name FROM sessions WHERE session_id = ?", (reg_a["session_id"],)).fetchone()["herdr_name"]
            p_b = conn.execute("SELECT herdr_name FROM sessions WHERE session_id = ?", (reg_b["session_id"],)).fetchone()["herdr_name"]
        self.assertTrue(p_a and p_b and p_a != p_b)

        # Unknown DOCKET_SESSION_ID is rejected; 2-role planner session can act as builder via CLI
        env_unk = dict(os.environ, DOCKET_SESSION_ID="ses_does_not_exist", PYTHONPYCACHEPREFIX=str(self.root / "py_s"))
        p_unk = subprocess.run(
            [str(BIN_DOCKET), "--project", str(proj), "status", "--run", rid_a, "--json"],
            env=env_unk, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(p_unk.returncode, 0)
        self.assertIn("SESSION_NOT_FOUND", p_unk.stderr)

        eng.add_milestone("planner", rid_a, code="M1", title="M1")
        eng.draft_contract("planner", rid_a, "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid_a, "M1", user_instruction="Freeze A")

        env_2role = dict(os.environ, DOCKET_SESSION_ID=reg_a["session_id"], PYTHONPYCACHEPREFIX=str(self.root / "py_s"))
        p_sub = subprocess.run(
            [str(BIN_DOCKET), "--project", str(proj), "--caller", "builder", "submit", "--run-id", rid_a, "--milestone", "M1", "--summary", "Built via warm planner", "--json"],
            env=env_2role, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_sub.returncode, 0, p_sub.stderr)

        # Even if builder shares warm pane with arbitrary unstarted Herdr name, StrictHerdr succeeds via pane_id fallback!
        # Also test spawn completion routing strictly to RunA's planner, not RunB's newer planner, and human/approval events reaching planner.
        # Step ONLY from events emitted for spawns (after r_b's run.created) -> RunA goes to w9:pA, never w9:pB!
        with store.read_tx() as conn:
            cursor_before_spawns = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])

        fake = StrictHerdr(pane_agent={"w9:pA": ("", "idle"), "w9:pB": ("", "idle")})
        sb_a = collab.create_spawn_batch("planner", run_id=rid_a, workers=[{"worker_name": "swA", "harness": "codex", "brief": "Work A"}])
        collab.complete_spawn("spawn_worker", sb_a["spawns"][0]["spawn_id"], summary="Done A", result_text="OK")
        sb_solo = collab.create_spawn_batch("planner", workers=[{"worker_name": "swS", "harness": "codex", "brief": "Solo"}])
        collab.complete_spawn("spawn_worker", sb_solo["spawns"][0]["spawn_id"], summary="Done S", result_text="OK")

        cond = Conductor(store, HerdrClient(proj, runner=fake), config_dir=self.root / "cfg_s", state_dir=self.root / "st_str")
        # Step through spawn.batch_done events: RunA goes ONLY to w9:pA (not w9:pB); solo goes nowhere.
        res = cond.step(after_event_id=cursor_before_spawns)
        targets = [t for t, _ in fake.prompts]
        self.assertNotIn("w9:pB", targets)
        with store.read_tx() as conn:
            dlv_b = conn.execute("SELECT 1 FROM deliveries WHERE session_id = ?", (reg_b["session_id"],)).fetchone()
            dlv_a = conn.execute("SELECT status FROM deliveries WHERE session_id = ?", (reg_a["session_id"],)).fetchone()
        self.assertIsNone(dlv_b)
        self.assertIsNotNone(dlv_a)

        # Holding question (target_role='human') and round.approved deliver cleanly to RunA planner via StrictHerdr
        eng.decide_round("reviewer", rid_a, "M1", verdict="holding_for_user", summary="Hold", findings=[{"code": "F1", "bucket": "holding_question", "title": "Q", "observation": "Confirm?"}])
        cond.step(after_event_id=res["cursor"])
        with store.read_tx() as conn:
            human_dlv = conn.execute(
                "SELECT d.status FROM deliveries d JOIN events e ON e.event_id = d.event_id WHERE d.session_id = ? AND e.event_type = 'round.holding_for_user'",
                (reg_a["session_id"],),
            ).fetchone()
        self.assertIsNotNone(human_dlv)
        self.assertNotEqual(human_dlv["status"], "failed")
        _ = IdempotencyError  # keep symbol sanity

    def test_accept_as_is_dependent_baselines_and_handoff(self) -> None:
        proj = self.root / "proj_flow"
        _init_git_repo(proj)
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store, feedback_state_dir=self.root / "st_flow")
        r = eng.create_run("planner", title="Flow", goal="Flow", repo_root=str(proj))
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1", max_correction_rounds=0)
        eng.add_milestone("planner", rid, code="M2", title="M2", depends_on=["M1"])

        eng.draft_contract("planner", rid, "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.draft_contract("planner", rid, "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go1")
        eng.freeze_contract("planner", rid, "M2", user_instruction="Go2")

        # M2 frozen while M1 unapproved -> M2 baseline_tree is NULL; amend emits to planner, not builder.
        am = eng.amend_contract("planner", rid, "M2", summary="S2v2", criteria=[_crit()], boundary_rows=_base_boundaries(), reason="More", user_instruction="Amend M2")
        with store.read_tx() as conn:
            ev_am = conn.execute("SELECT target_role FROM events WHERE event_id = ?", (am["event_id"],)).fetchone()
        self.assertEqual(ev_am["target_role"], "planner")

        # 1. Inject capture_tree failure during M1 approval -> M1 approves; M2 stranded; exact decide replay self-heals M2!
        eng.submit_round("builder", rid, "M1", summary="Sub1", capture_git=True)
        sha1 = eng.get_round_evidence(rid, "M1", round_number=1)["evidence_sha256"]
        dec_req = "req_heal_m1"
        from docket_cli import engine as engine_mod

        real_capture = engine_mod.capture_tree
        with mock.patch.object(engine_mod, "capture_tree", side_effect=StorageError("GIT_CAPTURE_FAILED", "transient")):
            with self.assertRaises(StorageError):
                eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="OK", probe_note="OK", evidence_sha256=sha1, request_id=dec_req)
        # Replay with same request_id heals M2 baseline!
        dec_ok = eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="OK", probe_note="OK", evidence_sha256=sha1, request_id=dec_req)
        self.assertEqual(dec_ok["verdict"], "approve")
        self.assertTrue(eng.get_snapshot(run_id=rid)["runs"][0]["milestones"][1]["baseline_tree"])

        # 2. Freeze race protection on M3 (depends on approved M1, but submit self-heals NULL baseline too)
        eng.add_milestone("planner", rid, code="M3", title="M3", depends_on=["M1"])
        eng.draft_contract("planner", rid, "M3", summary="S3", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M3", user_instruction="Go3")
        with store.write_tx() as conn:
            conn.execute("UPDATE milestones SET baseline_tree = NULL WHERE run_id = ? AND code = 'M3'", (rid,))
        (proj / "newfile.txt").write_text("hi\n", encoding="utf-8")
        sub_m3 = eng.submit_round("builder", rid, "M3", summary="Self-healed", capture_git=True)
        self.assertTrue(sub_m3["round_id"])

        # 3. Holding question + reviewer handoff preserves Q and delivers submitted to replacement reviewer
        eng.decide_round("reviewer", rid, "M3", verdict="holding_for_user", summary="Hold", findings=[{"code": "F1", "bucket": "holding_question", "title": "Need ok", "observation": "Confirm"}])
        hoff = eng.handoff_milestone("planner", rid, "M3", role="reviewer", harness="codex", model="gpt-6.2-sol", reason="Quota")
        # Open hold question still answerable!
        ans_m3 = eng.answer_question("planner", rid, "Q1", choice="request_changes", user_instruction="Fix it")
        self.assertEqual(ans_m3["milestone_status"], "building")
        (proj / "latin1.txt").write_bytes(b"caf\xe9\n")
        eng.submit_round("builder", rid, "M3", summary="R2 with latin1", capture_git=True)
        # Reassign M2 reviewer -> verify accept_as_is on round_cap_escalation works cleanly and marks defects resolved!
        eng.submit_round("builder", rid, "M2", summary="Sub2", capture_git=True)
        sha2 = eng.get_round_evidence(rid, "M2", round_number=1)["evidence_sha256"]
        with store.write_tx() as conn:
            conn.execute("UPDATE milestones SET max_correction_rounds = 0 WHERE run_id = ? AND code = 'M2'", (rid,))
        dec_esc = eng.decide_round(
            "reviewer", rid, "M2", verdict="changes_requested", summary="Defect", probe_note="Checked", evidence_sha256=sha2,
            findings=[{"code": "F1", "bucket": "in_scope_defect", "criterion_id": "C1", "title": "Bug", "observation": "Broken"}],
        )
        self.assertEqual(dec_esc["milestone_status"], "escalated")
        ans_waive = eng.answer_question("planner", rid, dec_esc["question_codes"][0], choice="accept_as_is", note="Waive for ship", user_instruction="Ship as-is")
        self.assertEqual(ans_waive["milestone_status"], "approved")
        with store.read_tx() as conn:
            f_st = conn.execute(
                "SELECT status, resolution_note FROM findings WHERE criterion_id = 'C1' AND resolution_note LIKE 'waived via accept_as_is%' AND status = 'resolved'"
            ).fetchone()
        self.assertIsNotNone(f_st)

        # 4. probe_cmd decide replay with same request_id + non-UTF-8 docket diff
        diff_res = eng.get_round_diff(rid, "M3")
        self.assertIn("latin1.txt", diff_res["changed_paths"])
        sha3 = eng.get_round_evidence(rid, "M3")["evidence_sha256"]
        p_req = "req_probe_replay_1"
        pr_f = [{"code": "FQ", "bucket": "queued_note", "title": "Note", "observation": "Check", "probe_cmd": "true"}]
        d_p1 = eng.decide_round("reviewer", rid, "M3", verdict="approve", summary="OK", probe_note="Ran probe", findings=pr_f, evidence_sha256=sha3, request_id=p_req)
        d_p2 = eng.decide_round("reviewer", rid, "M3", verdict="approve", summary="OK", probe_note="Ran probe", findings=pr_f, evidence_sha256=sha3, request_id=p_req)
        self.assertEqual(d_p1, d_p2)

        # Repo-free dependent release
        r_nogit = eng.create_run("planner", title="NoGit", goal="NoGit")
        eng.add_milestone("planner", r_nogit["run_id"], code="A", title="A")
        eng.add_milestone("planner", r_nogit["run_id"], code="B", title="B", depends_on=["A"])
        eng.draft_contract("planner", r_nogit["run_id"], "A", summary="SA", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.draft_contract("planner", r_nogit["run_id"], "B", summary="SB", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r_nogit["run_id"], "A", user_instruction="FA")
        eng.freeze_contract("planner", r_nogit["run_id"], "B", user_instruction="FB")
        eng.submit_round("builder", r_nogit["run_id"], "A", summary="SA")
        eng.decide_round("reviewer", r_nogit["run_id"], "A", verdict="approve", summary="OK", probe_note="OK")
        evs = [e["event_type"] for e in store.read_events(workflow_id=r_nogit["run_id"])]
        self.assertEqual(evs.count("contract.frozen"), 2)
        _ = (real_capture, hoff)

    def test_rereview_evidence_storage_migration_and_transport(self) -> None:
        # 1. busy_timeout == 5000 & auto-migration from schema_version = 1 with duplicate deliveries
        proj_m = self.root / "proj_mig"
        proj_m.mkdir()
        st_m = DocketStore(proj_m)
        st_m.init_db()
        with st_m.read_tx() as conn:
            self.assertEqual(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]), 5000)

        # Downgrade DB to simulate a 587bccd schema_version=1 store with missing index + duplicate deliveries
        import sqlite3
        raw_conn = sqlite3.connect(str(st_m.db_path))
        now = utc_now()
        raw_conn.execute("DROP INDEX idx_deliveries_unique_esg")
        raw_conn.execute("UPDATE schema_meta SET value = '1' WHERE key = 'schema_version'")
        bsha = st_m.put_blob("msg")
        raw_conn.execute("INSERT INTO runs (run_id, title, goal, role_mode, authority_mode, status, revision, created_at, updated_at) VALUES ('R1', 'T', 'G', '2-role', 'planner-proxy', 'active', 1, ?, ?)", (now, now))
        raw_conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, generation, status, created_at, updated_at) VALUES ('S1', 'run', 'R1', 'builder', 'b', 1, 'active', ?, ?)", (now, now))
        raw_conn.execute("INSERT INTO events (event_id, workflow_kind, workflow_id, event_type, target_role, payload_json, created_at) VALUES (1, 'run', 'R1', 'contract.frozen', 'builder', '{}', ?)", (now,))
        raw_conn.execute("INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('d_dup1', 1, 'S1', 1, ?, 'herdr_prompt', 'failed', 1, ?, ?)", (bsha, now, now))
        raw_conn.execute("INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('d_dup2', 1, 'S1', 1, ?, 'herdr_prompt', 'picked_up', 1, ?, ?)", (bsha, now, now))
        raw_conn.commit()
        raw_conn.close()

        st_reopened = DocketStore(proj_m)
        info = st_reopened.db_info()
        self.assertEqual(info["schema_version"], 2)
        with st_reopened.read_tx() as conn:
            dlvs = conn.execute("SELECT delivery_id, status FROM deliveries").fetchall()
            self.assertEqual(len(dlvs), 1)
            self.assertEqual(dlvs[0]["delivery_id"], "d_dup2")

        # 2. Bogus candidate_tree rejected, clean/smudge filter neutralized, explicit managed checkout refused if exists
        proj_g = self.root / "proj_sec"
        _init_git_repo(proj_g)
        marker = self.root / "filter_ran.txt"
        subprocess.run(["git", "config", "filter.evil.clean", f"sh -c 'echo clean >> {marker}; cat'"], cwd=str(proj_g), check=True)
        subprocess.run(["git", "config", "filter.evil.smudge", f"sh -c 'echo smudge >> {marker}; cat'"], cwd=str(proj_g), check=True)
        (proj_g / ".gitattributes").write_text("*.py filter=evil\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitattributes"], cwd=str(proj_g), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "attrs"], cwd=str(proj_g), check=True)
        marker.unlink(missing_ok=True)
        (proj_g / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")

        st_g = DocketStore(proj_g)
        st_g.init_db()
        eng_g = DocketEngine(st_g)
        rg = eng_g.create_run("planner", title="Sec", goal="Sec", repo_root=str(proj_g))
        eng_g.add_milestone("planner", rg["run_id"], code="M1", title="M1")
        eng_g.draft_contract("planner", rg["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng_g.freeze_contract("planner", rg["run_id"], "M1", user_instruction="Go")
        self.assertFalse(marker.exists())

        with self.assertRaises(ValidationError) as ctx_ct:
            eng_g.submit_round("builder", rg["run_id"], "M1", summary="Fake", candidate_tree="deadbeef" * 5)
        self.assertEqual(ctx_ct.exception.code, "INVALID_CANDIDATE_TREE")

        head_tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=str(proj_g), text=True).strip()
        sub_tree = eng_g.submit_round("builder", rg["run_id"], "M1", summary="Valid tree", candidate_tree=head_tree)
        self.assertTrue(sub_tree["round_id"])

        managed_target = st_g.data_root / "work" / "user_managed_sentinel"
        managed_target.mkdir(parents=True)
        (managed_target / "keep.txt").write_text("do not delete", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx_exp:
            eng_g.export_milestone_checkout(rg["run_id"], "M1", dest_dir=managed_target)
        self.assertEqual(ctx_exp.exception.code, "DEST_ALREADY_EXISTS")
        self.assertTrue((managed_target / "keep.txt").exists())
        self.assertFalse(marker.exists())

        # 3. Pre-freeze reassign updates critique reviewer session
        eng_g.add_milestone("planner", rg["run_id"], code="M2", title="M2", reviewer_harness="codex", reviewer_model="m-old")
        eng_g.draft_contract("planner", rg["run_id"], "M2", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries(trigger_yes=True))
        eng_g.reassign_milestone("planner", rg["run_id"], "M2", reviewer_harness="claude", reviewer_model="m-new")
        with st_g.read_tx() as conn:
            rev_s = conn.execute("SELECT harness, model FROM sessions WHERE milestone_id = ? AND role = 'reviewer' AND status != 'retired'", (f"{rg['run_id']}:M2",)).fetchone()
        self.assertEqual(rev_s["harness"], "claude")
        self.assertEqual(rev_s["model"], "m-new")

        # 4. Codex cumulative-only model switch counts delta (100 + 30 = 130, NOT 230)
        x_log = self.root / "codex_switch.jsonl"
        x_log.write_text(
            "\n".join(
                [
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-m1"}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 90, "output_tokens": 10, "total_tokens": 100}}}}),
                    json.dumps({"type": "turn_context", "payload": {"model": "gpt-m2"}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 110, "output_tokens": 20, "total_tokens": 130}}}}),
                ]
            ) + "\n",
            encoding="utf-8",
        )
        cu_sw = parse_transcript_usage("codex", x_log)
        self.assertEqual(cu_sw["total"], 130)
        self.assertEqual(cu_sw["by_model"]["gpt-m1"]["total"], 100)
        self.assertEqual(cu_sw["by_model"]["gpt-m2"]["total"], 30)

        # 5. Slow turn start timeout records 'sent' (not 'failed') and one HerdrError doesn't abort Conductor step
        def resilient_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:p1"}}}), "")
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "start"]:
                if args[2].startswith("failw"):
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "missing_bin", "message": "boom"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
            if args[:2] == ["agent", "prompt"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_prompt_stalled", "message": "stalled >2.5s"}}))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        with st_g.read_tx() as conn:
            cursor_sp = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])
        collab_r = CollabEngine(st_g)
        collab_r.create_spawn_batch(
            "planner",
            workers=[
                {"worker_name": "failw", "harness": "codex", "brief": "Fails start"},
                {"worker_name": "sloww", "harness": "codex", "brief": "Slow turn start"},
            ],
        )
        cond_r = Conductor(st_g, HerdrClient(proj_g, runner=resilient_runner), config_dir=self.root / "cfg_r", state_dir=self.root / "st_r")
        r_res = cond_r.step(after_event_id=cursor_sp)
        self.assertEqual(len(r_res["blocked"]), 1)
        self.assertEqual(len(r_res["deliveries"]), 1)
        self.assertEqual(r_res["deliveries"][0]["status"], "sent")


if __name__ == "__main__":
    unittest.main()
