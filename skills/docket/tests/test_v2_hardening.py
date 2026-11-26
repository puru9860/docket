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
        self.assertEqual(fin1["status"], "completed")
        self.assertEqual(fin2["status"], "completed")
        self.assertEqual(fin1["amendments"], fin2["amendments"])
        self.assertTrue(fin1["cleanup"]["removed_work"])
        self.assertFalse(fin2["cleanup"]["removed_work"])
        self.assertEqual(fin2["cleanup"]["errors"], [])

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

        self.assertIsNone(
            resolve_hook_target(json.dumps({"session_id": "ref2", "stop_hook_active": True}), cwd=proj, state_dir=st_dir)
        )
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


if __name__ == "__main__":
    unittest.main()
