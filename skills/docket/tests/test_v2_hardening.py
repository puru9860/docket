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

from _gate_support import open_keys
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
    fail_signature: str | None = None,
) -> dict[str, str]:
    obj: dict[str, str] = {
        "criterion_id": cid,
        "kind": kind,
        "description": description,
        "boundary_check": "verified by test",
    }
    if check_cmd is not None:
        obj["check_cmd"] = check_cmd
    if fail_signature is not None:
        obj["fail_signature"] = fail_signature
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
            store, info, base["tree_sha"], base["tree_sha"], {"C1": {"cmd": "definitely_missing_bin_docket_xyz", "timeout_s": 5}}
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
            criteria=[_crit("C1", "Works", kind="fix", check_cmd=f"{sys.executable} -c 'import os,sys; sys.exit(0 if os.path.exists(\"fixed.flag\") else \"NOT_FIXED\")'", fail_signature="NOT_FIXED")],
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
            eng.submit_round("builder", rid, "M1", summary="Override", fix_check_cmds={"C1": "false"}, run_verify=True, capture_git=True, empty_delta_note="unchanged legacy fixture")
        self.assertEqual(ctx_fix.exception.code, "FIX_CMD_OVERRIDE_FORBIDDEN")

        eng.submit_round("builder", rid, "M1", summary="R1", run_verify=True, capture_git=True, empty_delta_note="unchanged legacy fixture")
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
            criteria=[_crit("C1", "Bug fix", kind="fix", check_cmd=f"{sys.executable} -c 'import os,sys; sys.exit(0 if os.path.exists(\"fixed.flag\") else \"NOT_FIXED\")'", fail_signature="NOT_FIXED")],
            boundary_rows=_base_boundaries(),
            reason="Amend",
            verify_cmds=[f"{sys.executable} -c 'import sys; sys.exit(0)'"],
            user_instruction="Amend",
        )
        with self.assertRaises((ValidationError, ConflictError)):
            eng.answer_question("planner", rid, "Q1", choice="yes", user_instruction="Late")

        eng.submit_round("builder", rid, "M1", summary="R2", run_verify=True, capture_git=True, empty_delta_note="unchanged legacy fixture")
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
                    "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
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
                "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact",
                "criterion_id": "C1",
                "baseline_reproduced": True,
                "title": "Bug",
                "observation": "Fails on candidate",
            }],
        )
        eng.submit_round("builder", rid, "M1", summary="R3", run_verify=True, capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha3 = eng.get_round_evidence(rid, "M1", round_number=3)["evidence_sha256"]
        d_req = "req_decide_idemp_1"
        keys_m1 = open_keys(eng, rid, "M1")
        d1 = eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="Good", probe_note="Checked", evidence_sha256=sha3, request_id=d_req, resolved_keys=keys_m1)
        d2 = eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="Good", probe_note="Checked", evidence_sha256=sha3, request_id=d_req, resolved_keys=keys_m1)
        self.assertEqual(d1["verdict"], "approve")
        self.assertEqual(d1, d2)

        fin_req = "req_finish_idemp_1"
        fin1 = eng.finish_run("planner", rid, request_id=fin_req, integration_override=True, user_instruction="Legacy test: integration is not under test")
        fin2 = eng.finish_run("planner", rid, request_id=fin_req, integration_override=True, user_instruction="Legacy test: integration is not under test")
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

        r1 = eng.create_run("planner", title="R1", goal="G1", role_mode="3-role")
        r2 = eng.create_run("planner", title="R2", goal="G2", role_mode="3-role")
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
        eng.submit_round("builder", rid, "M1", summary="Sub1", capture_git=True, empty_delta_note="unchanged legacy fixture")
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

        # 2. M3 with NULL baseline must refuse submit (BASELINE_MISSING), then heal cleanly via refresh!
        eng.add_milestone("planner", rid, code="M3", title="M3", depends_on=["M1"])
        eng.draft_contract("planner", rid, "M3", summary="S3", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M3", user_instruction="Go3")
        with store.write_tx() as conn:
            conn.execute("UPDATE milestones SET baseline_tree = NULL WHERE run_id = ? AND code = 'M3'", (rid,))
        with self.assertRaises(ConflictError) as ctx_bm:
            eng.submit_round("builder", rid, "M3", summary="Premature", capture_git=True, empty_delta_note="unchanged legacy fixture")
        self.assertEqual(ctx_bm.exception.code, "BASELINE_MISSING")
        eng.refresh_ready_dependent_baselines_for_active_runs()
        (proj / "newfile.txt").write_text("hi\n", encoding="utf-8")
        sub_m3 = eng.submit_round("builder", rid, "M3", summary="Self-healed", capture_git=True, empty_delta_note="unchanged legacy fixture")
        self.assertTrue(sub_m3["round_id"])

        # 3. Holding question + reviewer handoff preserves Q and delivers submitted to replacement reviewer
        eng.decide_round("reviewer", rid, "M3", verdict="holding_for_user", summary="Hold", findings=[{"code": "F1", "bucket": "holding_question", "title": "Need ok", "observation": "Confirm"}])
        hoff = eng.handoff_milestone("planner", rid, "M3", role="reviewer", harness="codex", model="gpt-6.2-sol", reason="Quota")
        # Open hold question still answerable, and request_changes cleanly transitions to changes_requested!
        ans_m3 = eng.answer_question("human", rid, "Q1", choice="request_changes", user_instruction="Fix it")
        self.assertEqual(ans_m3["milestone_status"], "changes_requested")
        (proj / "latin1.txt").write_bytes(b"caf\xe9\n")
        eng.submit_round("builder", rid, "M3", summary="R2 with latin1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        # Reassign M2 reviewer -> verify accept_as_is on round_cap_escalation works cleanly and marks defects waived!
        eng.submit_round("builder", rid, "M2", summary="Sub2", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha2 = eng.get_round_evidence(rid, "M2", round_number=1)["evidence_sha256"]
        with store.write_tx() as conn:
            conn.execute("UPDATE milestones SET max_correction_rounds = 0 WHERE run_id = ? AND code = 'M2'", (rid,))
        dec_esc = eng.decide_round(
            "reviewer", rid, "M2", verdict="changes_requested", summary="Defect", probe_note="Checked", evidence_sha256=sha2,
            findings=[{"code": "F1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug", "observation": "Broken"}],
        )
        self.assertEqual(dec_esc["milestone_status"], "escalated")
        ans_waive = eng.answer_question("human", rid, dec_esc["question_codes"][0], choice="accept_as_is", note="Waive for ship", user_instruction="Ship as-is")
        self.assertEqual(ans_waive["milestone_status"], "approved")
        with store.read_tx() as conn:
            f_st = conn.execute(
                "SELECT status, resolution_note FROM findings WHERE criterion_id = 'C1' AND resolution_note LIKE 'waived via accept_as_is%' AND status = 'waived'"
            ).fetchone()
        self.assertIsNotNone(f_st)

        # 4. probe_cmd decide replay with same request_id + non-UTF-8 docket diff
        diff_res = eng.get_round_diff(rid, "M3")
        self.assertIn("latin1.txt", diff_res["changed_paths"])
        sha3 = eng.get_round_evidence(rid, "M3")["evidence_sha256"]
        p_req = "req_probe_replay_1"
        m3_rev = next(m for m in eng.get_snapshot(run_id=rid)["runs"][0]["milestones"] if m["code"] == "M3")["revision"]
        pr_f = [{"code": "FQ", "bucket": "queued_note", "title": "Note", "observation": "Check", "probe_cmd": "true"}]
        d_p1 = eng.decide_round("reviewer", rid, "M3", verdict="approve", summary="OK", probe_note="Ran probe", findings=pr_f, evidence_sha256=sha3, expected_revision=m3_rev, request_id=p_req)
        d_p2 = eng.decide_round("reviewer", rid, "M3", verdict="approve", summary="OK", probe_note="Ran probe", findings=pr_f, evidence_sha256=sha3, expected_revision=m3_rev, request_id=p_req)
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
        self.assertEqual(info["schema_version"], 3)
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

    def test_round3_evidence_gates_checkout_sync(self) -> None:
        from docket_cli.evidence import capture_tree, export_checkout, inspect_repo
        from docket_cli.gates import run_verify_commands
        from docket_cli.usage import sync_skill

        # 1. Verify command using `git init` and inherited bogus DOCKET_* env vars both succeed cleanly.
        v_dir = self.root / "verify_git_ok"
        v_dir.mkdir()
        with mock.patch.dict(os.environ, {"DOCKET_SESSION_ID": "ses_bogus", "DOCKET_ROLE": "builder"}):
            vres = run_verify_commands(
                [
                    "mkdir -p inner && cd inner && git init -q && git config user.name T && git config user.email t@e && git commit -q --allow-empty -m ok",
                    "env | grep -q '^DOCKET_' && exit 1 || exit 0",
                ],
                v_dir,
            )
        self.assertEqual(vres["status"], "passed", vres)

        # 2. Global core.excludesFile hides secret.env and include.path filters are neutralized (with positive control).
        home_g = self.root / "fake_home"
        home_g.mkdir()
        global_ign = home_g / ".gitignore_global"
        global_ign.write_text("secret.env\n", encoding="utf-8")
        (home_g / ".gitconfig").write_text(f"[core]\n\texcludesFile = {global_ign}\n", encoding="utf-8")

        proj = self.root / "proj_r3_git"
        _init_git_repo(proj)
        marker = self.root / "inc_filter.txt"
        inc_cfg = self.root / "included_filters.gitconfig"
        inc_cfg.write_text(f'[filter "evilinc"]\n\tclean = sh -c "echo inc >> {marker} && cat"\n\tsmudge = cat\n', encoding="utf-8")
        subprocess.run(["git", "config", "include.path", str(inc_cfg)], cwd=str(proj), check=True)
        (proj / ".gitattributes").write_text("*.py filter=evilinc\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitattributes"], cwd=str(proj), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "attrs"], cwd=str(proj), check=True)
        marker.unlink(missing_ok=True)

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="R3", goal="R3", repo_root=str(proj))
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        with mock.patch.dict(os.environ, {"HOME": str(home_g)}):
            eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
            (proj / "app.py").write_text("x = 2\n", encoding="utf-8")
            (proj / "secret.env").write_text("API_KEY=do_not_leak\n", encoding="utf-8")
            self.assertFalse(marker.exists())
            eng.submit_round("builder", r["run_id"], "M1", summary="Sub", capture_git=True, empty_delta_note="unchanged legacy fixture")
        self.assertFalse(marker.exists())
        diff_out = eng.get_round_diff(r["run_id"], "M1")
        self.assertIn("app.py", diff_out["changed_paths"])
        self.assertNotIn("secret.env", diff_out["changed_paths"])

        # Positive control: plain `git add` in this repo triggers evilinc.
        subprocess.run(["git", "add", "app.py"], cwd=str(proj), check=True)
        self.assertTrue(marker.exists())

        # 3. SHA-256 repo explicit candidate_tree succeeds.
        proj_256 = self.root / "proj_sha256"
        proj_256.mkdir()
        subprocess.run(["git", "init", "--object-format=sha256", "-q"], cwd=str(proj_256), check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=str(proj_256), check=True)
        subprocess.run(["git", "config", "user.email", "t@e"], cwd=str(proj_256), check=True)
        (proj_256 / "mod.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "mod.py"], cwd=str(proj_256), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(proj_256), check=True)
        st256 = DocketStore(proj_256)
        st256.init_db()
        eng256 = DocketEngine(st256)
        r256 = eng256.create_run("planner", title="S256", goal="S256", repo_root=str(proj_256))
        eng256.add_milestone("planner", r256["run_id"], code="M1", title="M1")
        eng256.draft_contract("planner", r256["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng256.freeze_contract("planner", r256["run_id"], "M1", user_instruction="Go")
        (proj_256 / "mod.py").write_text("v = 2\n", encoding="utf-8")
        cap256 = capture_tree(st256, proj_256, scope=r256["run_id"])
        self.assertEqual(len(cap256["tree_sha"]), 64)
        sub256 = eng256.submit_round("builder", r256["run_id"], "M1", summary="SHA256", candidate_tree=cap256["tree_sha"])
        self.assertTrue(sub256["round_id"])
        self.assertEqual(eng256.get_round_evidence(r256["run_id"], "M1")["candidate_tree"], cap256["tree_sha"])

        # 4. Explicit checkout mid-export race never clobbers target; unowned managed checkout refused.
        exp_dest = self.root / "race_checkout"
        rinfo = inspect_repo(proj_256)
        from docket_cli import evidence as ev_mod
        real_run_git = ev_mod._run_git

        def racing_git(cwd, *args, **kwargs):
            res_g = real_run_git(cwd, *args, **kwargs)
            if args and args[0] == "checkout-index":
                (exp_dest / "precious.txt").write_text("do not lose me", encoding="utf-8")
            return res_g

        with mock.patch.object(ev_mod, "_run_git", side_effect=racing_git):
            with self.assertRaises(ValidationError) as ctx_race:
                export_checkout(st256, rinfo, cap256["tree_sha"], exp_dest)
        self.assertEqual(ctx_race.exception.code, "DEST_ALREADY_EXISTS")
        self.assertEqual((exp_dest / "precious.txt").read_text(encoding="utf-8"), "do not lose me")

        unowned_managed = st256.data_root / "checkouts" / "unowned_dir"
        unowned_managed.mkdir(parents=True)
        (unowned_managed / "user_file.txt").write_text("mine", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx_own:
            export_checkout(st256, rinfo, cap256["tree_sha"], unowned_managed, allow_managed_replace=True)
        self.assertEqual(ctx_own.exception.code, "DEST_ALREADY_EXISTS")
        self.assertTrue((unowned_managed / "user_file.txt").exists())

        # 5. sync_skill preserves target-only files on existing targets.
        src_skill = SKILL_DIR
        dst_skill = self.root / "installed_skill"
        sync_skill(src_skill, dst_skill, apply=True)
        (dst_skill / "USER_LOCAL_NOTES.md").write_text("keep me\n", encoding="utf-8")
        sync_res2 = sync_skill(src_skill, dst_skill, apply=True)
        self.assertIn("USER_LOCAL_NOTES.md", sync_res2["preserved_target_only_files"])
        self.assertEqual((dst_skill / "USER_LOCAL_NOTES.md").read_text(encoding="utf-8"), "keep me\n")

    def test_round3_engine_dependents_holding_waivers_authority(self) -> None:
        from docket_cli.feedback import model_scorecards
        from docket_cli.prompts import render_critique_prompt, render_reviewer_prompt

        # 1. Non-Git M2 frozen AFTER M1 approved emits 1 contract.frozen event and exact revision.
        proj_ng = self.root / "proj_ng_order"
        proj_ng.mkdir()
        st_ng = DocketStore(proj_ng)
        st_ng.init_db()
        eng_ng = DocketEngine(st_ng)
        rng = eng_ng.create_run("planner", title="NG", goal="NG")
        eng_ng.add_milestone("planner", rng["run_id"], code="A", title="A")
        eng_ng.add_milestone("planner", rng["run_id"], code="B", title="B", depends_on=["A"])
        eng_ng.draft_contract("planner", rng["run_id"], "A", summary="SA", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng_ng.draft_contract("planner", rng["run_id"], "B", summary="SB", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng_ng.freeze_contract("planner", rng["run_id"], "A", user_instruction="FA")
        eng_ng.submit_round("builder", rng["run_id"], "A", summary="SA")
        eng_ng.decide_round("reviewer", rng["run_id"], "A", verdict="approve", summary="OK", probe_note="OK")
        fb = eng_ng.freeze_contract("planner", rng["run_id"], "B", user_instruction="FB")
        b_evs = [e for e in st_ng.read_events(workflow_id=rng["run_id"]) if e["milestone_id"] == f"{rng['run_id']}:B" and e["event_type"] == "contract.frozen"]
        self.assertEqual(len(b_evs), 1)
        snap_b = [m for m in eng_ng.get_snapshot(run_id=rng["run_id"])["runs"][0]["milestones"] if m["code"] == "B"][0]
        self.assertEqual(fb["revision"], snap_b["revision"])

        # 2. Git freeze race + capture failure -> exact freeze replay heals baseline and diff captures post-heal edits!
        proj = self.root / "proj_r3_eng"
        _init_git_repo(proj)
        st = DocketStore(proj)
        st.init_db(authority_mode="direct-ui")
        st_fb = self.root / "st_r3_eng"
        eng = DocketEngine(st, feedback_state_dir=st_fb)
        r = eng.create_run(
            "planner", title="R3Eng", goal="R3Eng", authority_mode="planner-proxy", repo_root=str(proj),
            reviewer_harness="codex", reviewer_model="m1",
        )
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.add_milestone("planner", rid, code="M2", title="M2", depends_on=["M1"], max_correction_rounds=1)
        eng.draft_contract("planner", rid, "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.draft_contract("planner", rid, "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go1")
        eng.submit_round("builder", rid, "M1", summary="M1 done", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha1 = eng.get_round_evidence(rid, "M1")["evidence_sha256"]
        eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="OK", probe_note="OK", evidence_sha256=sha1)

        from docket_cli import engine as engine_mod

        eng_m2_race_req = "req_m2_frz_race"
        orig_deps = eng._deps_all_approved
        calls_d = {"n": 0}

        def flip_deps(conn, run_id_a, dj):
            calls_d["n"] += 1
            return False if calls_d["n"] == 1 else orig_deps(conn, run_id_a, dj)

        with mock.patch.object(engine_mod, "capture_tree", side_effect=StorageError("GIT_CAPTURE_FAILED", "transient")):
            with mock.patch.object(eng, "_deps_all_approved", side_effect=flip_deps):
                with self.assertRaises(StorageError):
                    eng.freeze_contract("planner", rid, "M2", user_instruction="Go2", request_id=eng_m2_race_req)
        frz_heal = eng.freeze_contract("planner", rid, "M2", user_instruction="Go2", request_id=eng_m2_race_req)
        self.assertTrue(frz_heal["baseline_tree"])
        (proj / "feat_m2.py").write_text("print('m2')\n", encoding="utf-8")
        eng.submit_round("builder", rid, "M2", summary="M2 r1", expected_revision=frz_heal["revision"], capture_git=True, empty_delta_note="unchanged legacy fixture")
        d_m2 = eng.get_round_diff(rid, "M2", round_number=1)
        self.assertIn("feat_m2.py", d_m2["changed_paths"])

        # Prompt pinning check
        rp_txt = render_reviewer_prompt(eng, rid, "M2")
        self.assertIn("--round 1", rp_txt)

        # 3. Batched holding questions: request_changes + approve -> changes_requested & correction_rounds == 1!
        sha_m2_1 = eng.get_round_evidence(rid, "M2", round_number=1)["evidence_sha256"]
        dec_hold = eng.decide_round(
            "reviewer", rid, "M2", verdict="holding_for_user", summary="Two holds", evidence_sha256=sha_m2_1,
            findings=[
                {"code": "H1", "bucket": "holding_question", "title": "First?", "observation": "A"},
                {"code": "H2", "bucket": "holding_question", "title": "Second?", "observation": "B"},
            ],
        )
        q1_c, q2_c = dec_hold["question_codes"]
        eng.answer_question("human", rid, q1_c, choice="request_changes", user_instruction="Fix 1")
        ans_batched = eng.answer_question("human", rid, q2_c, choice="approve", user_instruction="Approve 2")
        self.assertEqual(ans_batched["milestone_status"], "changes_requested")
        self.assertEqual(ans_batched["correction_rounds"], 1)

        # 4. Dispute retire_limitation obeys project direct-ui authority, and accept_as_is records waived + waived_passes.
        lim = eng.add_limitation("human", statement="Known quirk", paths=["feat_m2.py"], rationale="Later", user_instruction="Allow")
        eng.submit_round("builder", rid, "M2", summary="M2 r2", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha_m2_2 = eng.get_round_evidence(rid, "M2", round_number=2)["evidence_sha256"]
        dec_disp = eng.decide_round(
            "reviewer", rid, "M2", verdict="changes_requested", summary="Bug", probe_note="Checked", evidence_sha256=sha_m2_2,
            findings=[{"code": "D1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug", "observation": "Fails"}],
        )
        self.assertEqual(dec_disp["milestone_status"], "escalated")
        # Also test dispute authority enforcement on a separate question before accepting as-is
        eng.add_milestone("planner", rid, code="M3", title="M3", depends_on=["M1"])
        eng.draft_contract("planner", rid, "M3", summary="S3", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M3", user_instruction="Go3")
        eng.submit_round("builder", rid, "M3", summary="M3 r1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha_m3_1 = eng.get_round_evidence(rid, "M3", round_number=1)["evidence_sha256"]
        eng.decide_round(
            "reviewer", rid, "M3", verdict="changes_requested", summary="Bug", probe_note="Checked", evidence_sha256=sha_m3_1,
            findings=[{"code": "F1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug", "observation": "Broken", "paths": ["feat_m2.py"]}],
        )
        # Re-open dispute on M3 finding via planner dispute against lim -> planner denied retire_limitation, human allowed!
        dsp = eng.dispute_finding("planner", rid, "M3", "F1", limitation_id=lim["limitation_id"], note="Lim covers")
        with self.assertRaises(AuthError):
            eng.answer_question("planner", rid, dsp["question_code"], choice="retire_limitation", user_instruction="Planner proxy")
        ans_ret = eng.answer_question("human", rid, dsp["question_code"], choice="retire_limitation", note="Retire it", user_instruction="Direct human")
        self.assertEqual(ans_ret["retired_limitation"], lim["limitation_id"])
        self.assertEqual(ans_ret["milestone_status"], "changes_requested")
        self.assertEqual(ans_ret["correction_rounds"], 1)

        # M2 accept_as_is -> waived status + verdict_by + waived_passes scorecard!
        eng.answer_question("human", rid, dec_disp["question_codes"][0], choice="accept_as_is", note="Ship ok", user_instruction="Waive")
        with st.read_tx() as conn:
            rnd_w = conn.execute("SELECT verdict_by, status FROM rounds WHERE milestone_id = ? AND round_number = 2", (f"{rid}:M2",)).fetchone()
            self.assertEqual(rnd_w["verdict_by"], "human")
        sc = model_scorecards(state_dir=st_fb)
        # M2 has waived_passes=1 and corrected_passes=0
        self.assertEqual(sum(v["waived_passes"] for v in sc.values()), 1)
        self.assertEqual(sum(v["corrected_passes"] for v in sc.values()), 0)

        # 5. Launched critic reassignment emits new critique session & event, and critique prompt pins --expected-revision.
        eng.add_milestone("planner", rid, code="M4", title="M4", builder_harness="codex", builder_model="b1")
        eng.draft_contract("planner", rid, "M4", summary="S4", criteria=[_crit()], boundary_rows=_base_boundaries(trigger_yes=True))
        cp_txt = render_critique_prompt(eng, rid, "M4")
        self.assertIn("--expected-revision", cp_txt)
        with st.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = 'w9:p9' WHERE milestone_id = ? AND role = 'reviewer'", (f"{rid}:M4",))
        eng.reassign_milestone("planner", rid, "M4", reviewer_harness="claude", reviewer_model="r2")
        with st.read_tx() as conn:
            new_rev_ses = conn.execute(
                "SELECT status, model FROM sessions WHERE milestone_id = ? AND role = 'reviewer' AND status = 'pending'",
                (f"{rid}:M4",),
            ).fetchone()
            crit_evs = conn.execute(
                "SELECT 1 FROM events WHERE milestone_id = ? AND event_type = 'contract.critique_required'",
                (f"{rid}:M4",),
            ).fetchall()
        self.assertIsNotNone(new_rev_ses)
        self.assertEqual(new_rev_ses["model"], "r2")
        self.assertEqual(len(crit_evs), 2)

        # 6. Cancel replay recovers missing cleanup key!
        cancel_res1 = eng.cancel_run("planner", rid, reason="Done test", user_instruction="Cancel", request_id="req_cancel_cleanup")
        self.assertIn("cleanup", cancel_res1)
        with st.write_tx() as conn:
            stripped = {k: v for k, v in cancel_res1.items() if k != "cleanup"}
            conn.execute("UPDATE operations SET response_json = ? WHERE request_id = 'req_cancel_cleanup'", (json.dumps(stripped),))
        cancel_res2 = eng.cancel_run("planner", rid, reason="Done test", user_instruction="Cancel", request_id="req_cancel_cleanup")
        self.assertIn("cleanup", cancel_res2)

        # 7. Migration backfills open legacy question round_id.
        proj_qmig = self.root / "proj_qmig"
        proj_qmig.mkdir()
        st_qm = DocketStore(proj_qmig)
        st_qm.init_db()
        rqm = DocketEngine(st_qm).create_run("planner", title="Q", goal="Q")
        DocketEngine(st_qm).add_milestone("planner", rqm["run_id"], code="M1", title="M1")
        DocketEngine(st_qm).draft_contract("planner", rqm["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        DocketEngine(st_qm).freeze_contract("planner", rqm["run_id"], "M1", user_instruction="Go")
        DocketEngine(st_qm).submit_round("builder", rqm["run_id"], "M1", summary="S")
        dec_qm = DocketEngine(st_qm).decide_round("reviewer", rqm["run_id"], "M1", verdict="holding_for_user", summary="H", findings=[{"code": "F1", "bucket": "holding_question", "title": "T", "observation": "O"}])
        with st_qm.write_tx() as conn:
            conn.execute("UPDATE questions SET round_id = NULL WHERE code = ?", (dec_qm["question_codes"][0],))
            conn.execute("UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'")
        st_qm2 = DocketStore(proj_qmig)
        self.assertEqual(st_qm2.db_info()["schema_version"], 3)
        with st_qm2.read_tx() as conn:
            q_rnd = conn.execute("SELECT round_id FROM questions WHERE code = ?", (dec_qm["question_codes"][0],)).fetchone()
        self.assertIsNotNone(q_rnd["round_id"])

    def test_round3_wakes_conductor_and_cli_scope(self) -> None:
        from docket_cli.conductor import Conductor
        from docket_cli.herdr import HerdrClient
        from docket_cli.wakes import register_session_hook, resolve_hook_target, watch_for_wake

        proj = self.root / "proj_r3_wake"
        proj.mkdir()
        store = DocketStore(proj)
        store.init_db()
        eng = DocketEngine(store)
        st_dir = self.root / "st_r3_wake"

        r = eng.create_run("planner", title="W", goal="W", role_mode="3-role")
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.add_milestone("planner", rid, code="M2", title="M2", depends_on=["M1"])
        eng.draft_contract("planner", rid, "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.draft_contract("planner", rid, "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go1")
        eng.freeze_contract("planner", rid, "M2", user_instruction="Go2")

        with store.read_tx() as conn:
            m1_b = conn.execute("SELECT session_id FROM sessions WHERE milestone_id = ? AND role = 'builder'", (f"{rid}:M1",)).fetchone()["session_id"]
        register_session_hook(store, session_id=m1_b, harness_session_ref="ref_b1", state_dir=st_dir)

        # 1. Existing 'failed' receipt wakes ONCE under stop_hook_active=True, moves to 'sent', and does not loop!
        ev_m1 = [e["event_id"] for e in store.read_events(workflow_id=rid) if e["milestone_id"] == f"{rid}:M1" and e["event_type"] == "contract.frozen"][0]
        sha_msg = store.put_blob("blocked earlier")
        with store.write_tx() as conn:
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_fail1', ?, ?, 1, ?, 'herdr_prompt', 'failed', 1, ?, ?)",
                (ev_m1, m1_b, sha_msg, utc_now(), utc_now()),
            )
        hit_f1 = resolve_hook_target(json.dumps({"session_id": "ref_b1", "stop_hook_active": True}), cwd=proj, state_dir=st_dir)
        self.assertIsNotNone(hit_f1)
        code_f1, _ = watch_for_wake(store, session_id=m1_b, skip_sent=True, timeout=0.05)
        self.assertEqual(code_f1, 3)
        hit_f2 = resolve_hook_target(json.dumps({"session_id": "ref_b1", "stop_hook_active": True}), cwd=proj, state_dir=st_dir)
        self.assertIsNone(hit_f2)

        # 2. Pagination past 105 unrelated events still finds a later eligible event!
        p_reg = register_session_hook(store, role="planner", run_id=rid, pane_id="w9:p_plan", harness_session_ref="ref_plan", state_dir=st_dir)
        with store.write_tx() as conn:
            max_prior = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])
            conn.execute("UPDATE sessions SET last_seen_event_id = ? WHERE session_id = ?", (max_prior, p_reg["session_id"]))
            for i in range(105):
                store.emit_event(conn, "run", rid, "contract.frozen", milestone_id=f"{rid}:M1", target_role="builder")
            # Emit deferred amend -> planner at >105 offset!
        am_def = eng.amend_contract("planner", rid, "M2", summary="S2v2", criteria=[_crit()], boundary_rows=_base_boundaries(), reason="More", user_instruction="Am")
        hit_pag = resolve_hook_target(json.dumps({"session_id": "ref_plan", "stop_hook_active": True}), cwd=proj, state_dir=st_dir)
        self.assertIsNotNone(hit_pag)
        code_pag, out_pag = watch_for_wake(store, session_id=p_reg["session_id"], skip_sent=True, timeout=0.05)
        self.assertEqual(code_pag, 3)
        self.assertEqual(out_pag["event"]["event_id"], am_def["event_id"])

        # 3. Conductor: stop_hook 'sent' does NOT suppress full prompt, ambiguous timeout is NOT nudged, planner gets deferred amend!
        prompts_sent: list[tuple[str, str]] = []
        fail_launch = {"flag": True, "started_sp": False}

        def r3_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:p1"}, {"pane_id": "w:p2"}, {"pane_id": "w9:p_plan"}]}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:p2"}}}), "")
            if args[:2] == ["agent", "start"]:
                if args[2].startswith("spfail"):
                    if fail_launch["flag"]:
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "temp_err", "message": "boom"}}))
                    fail_launch["started_sp"] = True
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
            if args[:2] == ["agent", "get"]:
                if args[2].startswith("spfail") or args[2] == "w:p2":
                    if not fail_launch["started_sp"]:
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:p2"}}}), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": args[2] if ":" in args[2] else "w:p1"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                prompts_sent.append((args[2], args[3]))
                if args[2].endswith(m1_b[-6:]):
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_prompt_stalled", "message": "stalled"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        with store.write_tx() as conn:
            conn.execute("UPDATE deliveries SET method = 'stop_hook', status = 'sent' WHERE delivery_id = 'dlv_fail1'")
            conn.execute("UPDATE sessions SET pane_id = 'w:p1' WHERE session_id = ?", (m1_b,))
            # Delete planner stop_hook delivery so conductor delivers deferred amend too
            conn.execute("DELETE FROM deliveries WHERE session_id = ?", (p_reg["session_id"],))

        collab_r3 = CollabEngine(store)
        collab_r3.create_spawn_batch("planner", workers=[{"worker_name": "spfail", "harness": "codex", "brief": "Recover me"}])

        cond = Conductor(store, HerdrClient(proj, runner=r3_runner), nudge_backoff_s=0.0, config_dir=self.root / "cfg_w", state_dir=st_dir)
        step1 = cond.step(after_event_id=0, auto_launch=True)
        # m1_b got full # Builder Task prompt despite prior stop_hook 'sent' receipt, and am_def reached planner!
        self.assertTrue(any("# Builder Task: M1" in txt for _, txt in prompts_sent))
        self.assertTrue(any("# Contract Amended (Notification)" in txt for _, txt in prompts_sent))
        self.assertEqual(len(step1["blocked"]), 1)

        # On step 2: failed launch recovers via fallback nudge, AND m1_b's stalled timeout is NOT retried!
        prompts_before_step2 = len(prompts_sent)
        fail_launch["flag"] = False
        step2 = cond.step(after_event_id=step1["cursor"], auto_launch=True)
        step2_prompts = prompts_sent[prompts_before_step2:]
        self.assertFalse(any("# Builder Task: M1" in txt for _, txt in step2_prompts))
        self.assertTrue(any("# Docket Spawn Task:" in txt for _, txt in step2_prompts))
        _ = step2

        # 4. CLI scope ownership: run-bound builder cannot target a different run or milestone!
        r_other = eng.create_run("planner", title="Other", goal="Other")
        eng.add_milestone("planner", r_other["run_id"], code="OX", title="OX")
        eng.draft_contract("planner", r_other["run_id"], "OX", summary="SX", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r_other["run_id"], "OX", user_instruction="GoX")

        cli_bad_run = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj), "submit", "--run-id", r_other["run_id"], "--milestone", "OX", "--summary", "Cross"],
            env={**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": m1_b, "DOCKET_CALLER": "builder", "PYTHONPYCACHEPREFIX": str(self.root / "pyc")},
            capture_output=True, text=True,
        )
        self.assertNotEqual(cli_bad_run.returncode, 0)
        self.assertIn("SCOPE_MISMATCH", cli_bad_run.stdout + cli_bad_run.stderr)

        cli_bad_ms = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj), "submit", "--run-id", rid, "--milestone", "M2", "--summary", "CrossMS"],
            env={**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": m1_b, "DOCKET_CALLER": "builder", "PYTHONPYCACHEPREFIX": str(self.root / "pyc")},
            capture_output=True, text=True,
        )
        self.assertNotEqual(cli_bad_ms.returncode, 0)
        self.assertIn("SCOPE_MISMATCH", cli_bad_ms.stdout + cli_bad_ms.stderr)

        # 2-role planner cannot submit as builder for another run!
        cli_2role_cross = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj), "--caller", "builder", "submit", "--run-id", r_other["run_id"], "--milestone", "OX", "--summary", "Cross2Role"],
            env={**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": p_reg["session_id"], "PYTHONPYCACHEPREFIX": str(self.root / "pyc")},
            capture_output=True, text=True,
        )
        self.assertNotEqual(cli_2role_cross.returncode, 0)
        self.assertIn("CALLER_MISMATCH", cli_2role_cross.stdout + cli_2role_cross.stderr)

    def test_round4_reaper_never_closes_planner_pane_and_refresh_error_isolation(self) -> None:
        from docket_cli.conductor import Conductor
        from docket_cli.herdr import HerdrClient
        from docket_cli.wakes import register_session_hook

        # 1. Warm 2-role run with planner pane NEVER reaps the planner pane on finish/cancel!
        proj = self.root / "proj_r4_reap"
        proj.mkdir()
        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        st_dir = self.root / "st_r4_reap"
        r = eng.create_run("planner", title="R4", goal="R4", role_mode="2-role")
        rid = r["run_id"]
        register_session_hook(st, role="planner", run_id=rid, pane_id="w1:pUSER", harness_session_ref="ref_user", state_dir=st_dir)
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.draft_contract("planner", rid, "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go")
        eng.submit_round("builder", rid, "M1", summary="Done")
        eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="OK", probe_note="OK")
        eng.finish_run("planner", rid)

        closed_panes: list[str] = []

        def reap_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["pane", "close"]:
                closed_panes.append(args[2])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")

        cond_reap = Conductor(st, HerdrClient(proj, runner=reap_runner), state_dir=st_dir)
        cond_reap.step(after_event_id=0, auto_launch=True)
        self.assertNotIn("w1:pUSER", closed_panes)

        # 2. Failing dependent baseline capture on Run A does NOT halt Conductor for Run B / spawn + backs off!
        proj_git = self.root / "proj_r4_iso"
        _init_git_repo(proj_git)
        st_iso = DocketStore(proj_git)
        st_iso.init_db()
        eng_iso = DocketEngine(st_iso)
        rg = eng_iso.create_run("planner", title="Iso", goal="Iso", repo_root=str(proj_git))
        eng_iso.add_milestone("planner", rg["run_id"], code="M1", title="M1")
        eng_iso.add_milestone("planner", rg["run_id"], code="M2", title="M2", depends_on=["M1"])
        eng_iso.draft_contract("planner", rg["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng_iso.draft_contract("planner", rg["run_id"], "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng_iso.freeze_contract("planner", rg["run_id"], "M1", user_instruction="Go1")
        eng_iso.freeze_contract("planner", rg["run_id"], "M2", user_instruction="Go2")
        eng_iso.submit_round("builder", rg["run_id"], "M1", summary="S1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha1 = eng_iso.get_round_evidence(rg["run_id"], "M1")["evidence_sha256"]
        eng_iso.decide_round("reviewer", rg["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK", evidence_sha256=sha1)
        # Simulate missing baseline on ready M2 while unrelated spawn exists:
        with st_iso.write_tx() as conn:
            conn.execute("UPDATE milestones SET baseline_tree = NULL WHERE milestone_id = ?", (f"{rg['run_id']}:M2",))
        sb_ok = CollabEngine(st_iso).create_spawn_batch("planner", workers=[{"worker_name": "okw", "harness": "codex", "brief": "Still runs"}])

        # 3. Always-failing agent start is bounded by max_nudge_attempts (does not spin infinitely on fallback)!
        start_calls: list[str] = []
        split_panes = ["w:p1", "w:p2", "w:p3", "w:p4"]

        def bounded_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:p0"}, {"pane_id": "w:p1"}, {"pane_id": "w:p2"}]}}), "")
            if args[:2] == ["pane", "split"]:
                pid = split_panes.pop(0) if split_panes else "w:p9"
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": pid}}}), "")
            if args[:2] == ["agent", "get"]:
                if args[2].startswith("okw") or args[2] == "w:p1":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:p1"}}}), "")
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "start"]:
                start_calls.append(args[2])
                if args[2].startswith("badw"):
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "missing_bin", "message": "missing"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        from docket_cli import engine as engine_mod
        cond_iso = Conductor(st_iso, HerdrClient(proj_git, runner=bounded_runner), nudge_backoff_s=0.0, max_nudge_attempts=3, config_dir=self.root / "cfg_r4", state_dir=self.root / "st_r4")
        with mock.patch.object(engine_mod, "capture_tree", side_effect=StorageError("GIT_CAPTURE_FAILED", "perm denied")):
            res_iso = cond_iso.step(after_event_id=0, auto_launch=True)
        self.assertTrue(any(b.get("code") == "GIT_CAPTURE_FAILED" for b in res_iso["blocked"]))
        self.assertTrue(any(d["agent_name"] == "okw" for d in res_iso["deliveries"]))

        with st_iso.read_tx() as conn:
            cur_bad = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])
        CollabEngine(st_iso).create_spawn_batch("planner", workers=[{"worker_name": "badw", "harness": "codex", "brief": "Broken"}])
        start_calls.clear()
        cursor_c = cur_bad
        for _ in range(5):
            st_step = cond_iso.step(after_event_id=cursor_c, auto_launch=True)
            cursor_c = st_step["cursor"]
        # Initial launch (attempt=1) + fallback nudges (attempt=2, 3) => 3 total start attempts max!
        self.assertEqual(sum(1 for s in start_calls if s.startswith("badw")), 3)
        _ = sb_ok

    def test_round4_checkout_ownership_cleanup_excludes_and_atomic_sync(self) -> None:
        from docket_cli.evidence import capture_tree, export_checkout, inspect_repo
        from docket_cli.usage import sync_skill

        # 1. Global core.excludesFile via [include] works, AND repo-local core.excludesFile wins!
        home_inc = self.root / "home_inc"
        home_inc.mkdir()
        (home_inc / ".global_ign").write_text("only-global.txt\nsecret.env\n", encoding="utf-8")
        (home_inc / ".gitconfig_inc").write_text(f"[core]\n\texcludesFile = {home_inc / '.global_ign'}\n", encoding="utf-8")
        (home_inc / ".gitconfig").write_text(f"[include]\n\tpath = {home_inc / '.gitconfig_inc'}\n", encoding="utf-8")

        proj = self.root / "proj_r4_git"
        _init_git_repo(proj)
        repo_ign = self.root / "repo_local_ign"
        repo_ign.write_text("local-only.txt\n", encoding="utf-8")
        subprocess.run(["git", "config", "core.excludesFile", str(repo_ign)], cwd=str(proj), check=True)
        (proj / "keep.py").write_text("x = 1\n", encoding="utf-8")
        (proj / "local-only.txt").write_text("ignored locally\n", encoding="utf-8")

        st = DocketStore(proj)
        st.init_db()
        with mock.patch.dict(os.environ, {"HOME": str(home_inc)}):
            cap_local = capture_tree(st, proj)
        rinfo = inspect_repo(proj)
        exp_local = self.root / "exp_local"
        export_checkout(st, rinfo, cap_local["tree_sha"], exp_local)
        self.assertFalse((exp_local / "local-only.txt").exists())

        # Without repo-local override, [include] global excludesFile hides secret.env!
        subprocess.run(["git", "config", "--unset", "core.excludesFile"], cwd=str(proj), check=True)
        (proj / "secret.env").write_text("KEY=abc\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home_inc)}):
            cap_inc = capture_tree(st, proj)
        exp_inc = self.root / "exp_inc"
        export_checkout(st, rinfo, cap_inc["tree_sha"], exp_inc)
        self.assertFalse((exp_inc / "secret.env").exists())

        # 2. Managed checkout in-dir owner marker + explicit checkout preservation across cancel_run!
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="Chk", goal="Chk", repo_root=str(proj))
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
        eng.submit_round("builder", r["run_id"], "M1", summary="Sub", capture_git=True, empty_delta_note="unchanged legacy fixture")
        def_exp = eng.export_milestone_checkout(r["run_id"], "M1", which="baseline")
        def_path = Path(def_exp["checkout_path"])
        self.assertIsNotNone(st.get_managed_checkout(r["run_id"], def_path.name))

        # Move default dir aside and recreate plain dir at original path -> re-export MUST refuse!
        moved_aside = def_path.parent / "moved_aside"
        def_path.rename(moved_aside)
        def_path.mkdir()
        (def_path / "user_keep.txt").write_text("important\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx_unowned:
            eng.export_milestone_checkout(r["run_id"], "M1", which="baseline")
        self.assertEqual(ctx_unowned.exception.code, "DEST_ALREADY_EXISTS")
        self.assertTrue((def_path / "user_keep.txt").exists())

        # Explicit user checkout placed under checkouts/<run_id>/survives cancel_run; owned moved_aside? Put explicit inside checkouts/<run_id>/custom!
        custom_chk = st.data_root / "checkouts" / r["run_id"] / "custom-keep"
        eng.export_milestone_checkout(r["run_id"], "M1", which="candidate", dest_dir=custom_chk)
        (custom_chk / "note.txt").write_text("keep after cancel", encoding="utf-8")
        eng.cancel_run("planner", r["run_id"], reason="Done", user_instruction="Cancel")
        self.assertTrue((custom_chk / "note.txt").exists())

        # 3. sync_skill rejects symlinked subdirectory AND file-vs-dir conflict BEFORE touching target!
        dst_sym = self.root / "skill_sym"
        dst_sym.mkdir()
        (dst_sym / "SKILL.md").write_text("old", encoding="utf-8")
        outside = self.root / "outside_bin"
        outside.mkdir()
        (outside / "docket").write_text("DO_NOT_OVERWRITE", encoding="utf-8")
        (dst_sym / "bin").symlink_to(outside)
        with self.assertRaises(ValidationError) as ctx_sym:
            sync_skill(SKILL_DIR, dst_sym, apply=True)
        self.assertEqual(ctx_sym.exception.code, "INVALID_SYNC_TARGET")
        self.assertEqual((outside / "docket").read_text(encoding="utf-8"), "DO_NOT_OVERWRITE")

        dst_conf = self.root / "skill_conf"
        sync_skill(SKILL_DIR, dst_conf, apply=True)
        # Turn target hooks/wake.sh into a directory (type conflict!) and check existing SKILL.md stays intact.
        (dst_conf / "hooks" / "wake.sh").unlink()
        (dst_conf / "hooks" / "wake.sh").mkdir()
        (dst_conf / "SKILL.md").write_text("ORIGINAL_SKILL_MD", encoding="utf-8")
        (dst_conf / "USER_LOCAL.txt").write_text("extra", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx_conf:
            sync_skill(SKILL_DIR, dst_conf, apply=True)
        self.assertEqual(ctx_conf.exception.code, "INVALID_SYNC_TARGET")
        self.assertEqual((dst_conf / "SKILL.md").read_text(encoding="utf-8"), "ORIGINAL_SKILL_MD")
        self.assertEqual((dst_conf / "USER_LOCAL.txt").read_text(encoding="utf-8"), "extra")

    def test_round4_freeze_replay_same_round_cap_waiver_migration_and_scope(self) -> None:
        from docket_cli.conductor import Conductor
        from docket_cli.feedback import model_scorecards
        from docket_cli.herdr import HerdrClient
        from docket_cli.wakes import register_session_hook, watch_for_wake

        # 1. Real freeze race (M1 submitted at preflight, approved before freeze op(), capture fails -> exact freeze replay heals!)
        proj = self.root / "proj_r4_eng"
        _init_git_repo(proj)
        st = DocketStore(proj)
        st.init_db()
        st_fb = self.root / "st_r4_eng"
        eng = DocketEngine(st, feedback_state_dir=st_fb)
        r = eng.create_run("planner", title="Race", goal="Race", repo_root=str(proj))
        rid = r["run_id"]
        eng.add_milestone("planner", rid, code="M1", title="M1")
        eng.add_milestone("planner", rid, code="M2", title="M2", depends_on=["M1"], max_correction_rounds=1)
        eng.draft_contract("planner", rid, "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.draft_contract("planner", rid, "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M1", user_instruction="Go1")
        eng.submit_round("builder", rid, "M1", summary="Sub1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha1 = eng.get_round_evidence(rid, "M1")["evidence_sha256"]

        from docket_cli import engine as engine_mod
        orig_run_idempotent = st.run_idempotent_ex
        race_req = "req_r4_real_freeze_race"

        def approve_before_op(req_id, command, caller, payload, fn):
            if command == "contract.freeze" and req_id == race_req:
                eng.decide_round("reviewer", rid, "M1", verdict="approve", summary="OK", probe_note="OK", evidence_sha256=sha1)
            return orig_run_idempotent(req_id, command, caller, payload, fn)

        with mock.patch.object(st, "run_idempotent_ex", side_effect=approve_before_op):
            with mock.patch.object(engine_mod, "capture_tree", side_effect=StorageError("GIT_CAPTURE_FAILED", "transient")):
                with self.assertRaises(StorageError):
                    eng.freeze_contract("planner", rid, "M2", user_instruction="Go2", request_id=race_req)

        with st.read_tx() as conn:
            m2_pre = conn.execute("SELECT status, baseline_tree FROM milestones WHERE milestone_id = ?", (f"{rid}:M2",)).fetchone()
            self.assertEqual(m2_pre["status"], "building")
            self.assertIsNone(m2_pre["baseline_tree"])

        frz_ok = eng.freeze_contract("planner", rid, "M2", user_instruction="Go2", request_id=race_req)
        self.assertTrue(frz_ok["ready_to_build"])
        self.assertTrue(frz_ok["baseline_tree"])

        # 2. Same-round holding request_changes + dispute not_covered does NOT double-count cap!
        lim = eng.add_limitation("planner", statement="Q", paths=["src.py"], rationale="R", user_instruction="U")
        (proj / "src.py").write_text("v = 2\n", encoding="utf-8")
        eng.submit_round("builder", rid, "M2", summary="M2 R1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha_m2 = eng.get_round_evidence(rid, "M2")["evidence_sha256"]
        dec_h = eng.decide_round(
            "reviewer", rid, "M2", verdict="holding_for_user", summary="Hold + defect", evidence_sha256=sha_m2,
            findings=[
                {"code": "H1", "bucket": "holding_question", "title": "Confirm", "observation": "Confirm"},
                {"code": "D1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug", "observation": "Broken", "paths": ["src.py"]},
            ],
        )
        ans_h = eng.answer_question("human", rid, dec_h["question_codes"][0], choice="request_changes", user_instruction="Fix")
        self.assertEqual(ans_h["milestone_status"], "changes_requested")
        self.assertEqual(ans_h["correction_rounds"], 1)
        dsp_same = eng.dispute_finding("planner", rid, "M2", "D1", limitation_id=lim["limitation_id"], note="Lim?")
        ans_nc = eng.answer_question("planner", rid, dsp_same["question_code"], choice="not_covered", user_instruction="No, fix")
        self.assertEqual(ans_nc["milestone_status"], "changes_requested")
        self.assertEqual(ans_nc["correction_rounds"], 1)

        # Legacy answered NULL-round request_changes holding question does NOT block round 2 approve!
        with st.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO questions (
                    question_id, run_id, milestone_id, round_id, code, kind,
                    prompt, options_json, status, answer_choice, answered_by, answered_at, created_at
                ) VALUES ('q_legacy_null', ?, ?, NULL, 'Q99', 'holding_question', 'Old', '["approve","request_changes"]', 'answered', 'request_changes', 'planner', ?, ?)
                """,
                (rid, f"{rid}:M2", utc_now(), utc_now()),
            )
        (proj / "src.py").write_text("v = 3\n", encoding="utf-8")
        eng.submit_round("builder", rid, "M2", summary="M2 R2", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha_m2_r2 = eng.get_round_evidence(rid, "M2", round_number=2)["evidence_sha256"]
        open_r1 = [f["key"] for f in eng.get_round_evidence(rid, "M2", round_number=1)["findings"] if f["bucket"] == "in_scope_defect"]
        dec_h2 = eng.decide_round(
            "reviewer", rid, "M2", verdict="holding_for_user", summary="Re-hold", evidence_sha256=sha_m2_r2, resolved_keys=open_r1,
            findings=[{"code": "H2", "bucket": "holding_question", "title": "OK now?", "observation": "OK?"}],
        )
        ans_app = eng.answer_question("human", rid, dec_h2["question_codes"][0], choice="approve", user_instruction="Ship")
        self.assertEqual(ans_app["milestone_status"], "approved")

        # 3. Waiver accept_as_is does NOT double-count model_gap_defects in scorecard!
        eng.add_milestone("planner", rid, code="M3", title="M3", max_correction_rounds=0)
        eng.draft_contract("planner", rid, "M3", summary="S3", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rid, "M3", user_instruction="Go3")
        (proj / "m3.py").write_text("x=1\n", encoding="utf-8")
        eng.submit_round("builder", rid, "M3", summary="M3 R1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha_m3 = eng.get_round_evidence(rid, "M3")["evidence_sha256"]
        dec_m3 = eng.decide_round(
            "reviewer", rid, "M3", verdict="changes_requested", summary="Bug", probe_note="P", evidence_sha256=sha_m3,
            findings=[{"code": "F1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug", "observation": "Broken"}],
        )
        before_defects = sum(v["model_gap_defects"] for v in model_scorecards(state_dir=st_fb).values())
        eng.answer_question("human", rid, dec_m3["question_codes"][0], choice="accept_as_is", note="Waive", user_instruction="Ship")
        after_defects = sum(v["model_gap_defects"] for v in model_scorecards(state_dir=st_fb).values())
        self.assertEqual(after_defects, before_defects)

        # 4. Launch HERDR_TIMEOUT -> Stop watch -> next Conductor step still delivers FULL task prompt!
        with st.read_tx() as conn:
            m2_b = conn.execute("SELECT session_id FROM sessions WHERE milestone_id = ? AND role = 'builder'", (f"{rid}:M2",)).fetchone()["session_id"]
            ev_r1 = conn.execute("SELECT event_id FROM events WHERE milestone_id = ? AND event_type = 'round.submitted' ORDER BY event_id ASC LIMIT 1", (f"{rid}:M2",)).fetchone()["event_id"]
            m2_r = conn.execute("SELECT session_id FROM sessions WHERE milestone_id = ? AND role = 'reviewer'", (f"{rid}:M2",)).fetchone()["session_id"]
            # Also verify historical round-1 round.submitted is NOT actionable in round 2!
            from docket_cli.wakes import event_is_actionable
            ev1_row = dict(conn.execute("SELECT * FROM events WHERE event_id = ?", (ev_r1,)).fetchone())
            m2_r_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (m2_r,)).fetchone()
            self.assertFalse(event_is_actionable(conn, ev1_row, m2_r_row))
            _ = m2_b

        proj_lt = self.root / "proj_lt"
        proj_lt.mkdir()
        st_lt = DocketStore(proj_lt)
        st_lt.init_db()
        eng_lt = DocketEngine(st_lt)
        rlt = eng_lt.create_run("planner", title="LT", goal="LT", planner_harness="codex", role_mode="3-role")
        eng_lt.add_milestone("planner", rlt["run_id"], code="M1", title="M1")
        eng_lt.draft_contract("planner", rlt["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng_lt.freeze_contract("planner", rlt["run_id"], "M1", user_instruction="Go")
        with st_lt.read_tx() as conn:
            lt_b = conn.execute("SELECT session_id FROM sessions WHERE milestone_id = ? AND role = 'builder'", (f"{rlt['run_id']}:M1",)).fetchone()["session_id"]

        lt_prompts: list[str] = []
        lt_start = {"n": 0}

        def lt_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:p1"}]}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:p1"}}}), "")
            if args[:2] == ["agent", "start"]:
                lt_start["n"] += 1
                raise subprocess.TimeoutExpired(argv, 40)
            if args[:2] == ["agent", "get"]:
                if lt_start["n"] > 0:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:p1"}}}), "")
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "prompt"]:
                lt_prompts.append(args[3])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_lt = Conductor(st_lt, HerdrClient(proj_lt, runner=lt_runner), nudge_backoff_s=0.0, config_dir=self.root / "cfg_lt", state_dir=self.root / "st_lt")
        s_lt1 = cond_lt.step(after_event_id=0, auto_launch=True)
        self.assertEqual(len(s_lt1["blocked"]), 1)
        # Real Stop hook runs without touching SQL:
        w_code, _ = watch_for_wake(st_lt, session_id=lt_b, after_event_id=0, timeout=0.05)
        self.assertEqual(w_code, 3)
        # Next Conductor step delivers FULL prompt (NOT blocked by launch HERDR_TIMEOUT)!
        cond_lt.step(after_event_id=s_lt1["cursor"], auto_launch=True)
        self.assertTrue(any("# Builder Task: M1" in p for p in lt_prompts))

        # 5. CLI scope fixes: planner registered with --milestone M1 CAN freeze M2; builder CANNOT ack-pickup/register other sessions!
        p_ms1 = register_session_hook(st_lt, role="planner", run_id=rlt["run_id"], milestone_ref="M1", state_dir=self.root / "st_lt")
        eng_lt.add_milestone("planner", rlt["run_id"], code="M2", title="M2")
        eng_lt.draft_contract("planner", rlt["run_id"], "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        cli_ok_m2 = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_lt), "plan", "freeze", "--run-id", rlt["run_id"], "--milestone", "M2", "--user-instruction", "Go2"],
            env={**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": p_ms1["session_id"], "PYTHONPYCACHEPREFIX": str(self.root / "pyc")},
            capture_output=True, text=True,
        )
        self.assertEqual(cli_ok_m2.returncode, 0, cli_ok_m2.stderr)

        cli_bad_reg = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_lt), "session", "register", "--session-id", p_ms1["session_id"], "--harness-session-ref", "hijack"],
            env={**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": lt_b, "PYTHONPYCACHEPREFIX": str(self.root / "pyc")},
            capture_output=True, text=True,
        )
        self.assertNotEqual(cli_bad_reg.returncode, 0)
        self.assertIn("SCOPE_MISMATCH", cli_bad_reg.stdout + cli_bad_reg.stderr)

        # 6. init_db on schema-2 store rebuilds findings table to allow 'waived'!
        import sqlite3
        proj_init2 = self.root / "proj_init2"
        proj_init2.mkdir()
        st_i2 = DocketStore(proj_init2)
        st_i2.init_db()
        rc_i2 = sqlite3.connect(str(st_i2.db_path))
        rc_i2.execute("PRAGMA foreign_keys = OFF")
        rc_i2.execute("UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'")
        rc_i2.execute("DROP TABLE findings")
        rc_i2.execute("CREATE TABLE findings (finding_id TEXT PRIMARY KEY, round_id TEXT NOT NULL, milestone_id TEXT NOT NULL, code TEXT NOT NULL, bucket TEXT NOT NULL, criterion_id TEXT, title TEXT NOT NULL, observation TEXT NOT NULL, paths_json TEXT NOT NULL DEFAULT '[]', baseline_reproduced INTEGER NOT NULL DEFAULT 0, limitation_id TEXT, status TEXT NOT NULL CHECK (status IN ('open', 'carried_regression', 'disputed', 'dropped_covered', 'resolved', 'queued')), resolution_note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        rc_i2.commit()
        rc_i2.close()
        st_i2_new = DocketStore(proj_init2)
        info_i2 = st_i2_new.init_db()
        self.assertEqual(info_i2["schema_version"], 3)
        with st_i2_new.read_tx() as conn:
            ddl_i2 = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'findings'").fetchone()["sql"]
        self.assertIn("'waived'", ddl_i2)

    def test_round5_checkout_sync_excludes_gates_and_migration(self) -> None:
        from docket_cli.common import CHECKOUT_OWNER_FILE, new_id
        from docket_cli.evidence import capture_tree, inspect_repo
        from docket_cli.gates import probe_baseline
        from docket_cli.usage import sync_skill
        from docket_cli import usage as usage_mod
        import sqlite3

        # 1. Repo containing .docket-checkout-owner.json & trailing-space global core.excludesFile:
        home_ws = self.root / "home_ws"
        home_ws.mkdir()
        ign_ws = home_ws / "ignore file "
        ign_ws.write_text("ws-secret.env\n", encoding="utf-8")
        (home_ws / ".gitconfig").write_text(f'[core]\n\texcludesFile = "{ign_ws}"\n', encoding="utf-8")

        proj = self.root / "proj_r5_git"
        _init_git_repo(proj)
        (proj / CHECKOUT_OWNER_FILE).write_text('{"repo_owned": true}\n', encoding="utf-8")
        (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
        (proj / "ws-secret.env").write_text("TOP_SECRET\n", encoding="utf-8")
        (proj / "node_modules").mkdir()
        (proj / "node_modules" / "sentinel").write_text("orig", encoding="utf-8")

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="Chk5", goal="Chk5", repo_root=str(proj))
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        with mock.patch.dict(os.environ, {"HOME": str(home_ws)}):
            eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
            eng.submit_round("builder", r["run_id"], "M1", summary="Sub", capture_git=True, empty_delta_note="unchanged legacy fixture")

        # Default export keeps repo file untouched; explicit export containing owner filename survives cancel_run!
        def_exp = Path(eng.export_milestone_checkout(r["run_id"], "M1", which="candidate")["checkout_path"])
        self.assertEqual(json.loads((def_exp / CHECKOUT_OWNER_FILE).read_text(encoding="utf-8")), {"repo_owned": True})
        self.assertFalse((def_exp / "ws-secret.env").exists())

        exp_in_chk = st.data_root / "checkouts" / r["run_id"] / "explicit-with-owner"
        eng.export_milestone_checkout(r["run_id"], "M1", which="candidate", dest_dir=exp_in_chk)
        (exp_in_chk / "user-note.txt").write_text("preserve me", encoding="utf-8")

        # Explicit export inside work/<run_id> is rejected!
        with self.assertRaises(ValidationError) as ctx_work:
            eng.export_milestone_checkout(r["run_id"], "M1", which="candidate", dest_dir=st.data_root / "work" / r["run_id"] / "uexp")
        self.assertEqual(ctx_work.exception.code, "INVALID_CHECKOUT_DEST")

        # Orphan legacy sibling marker does not prevent checkouts/<run_id> dir cleanup when only managed + orphan remain
        chk_parent = st.data_root / "checkouts" / r["run_id"]
        (chk_parent / ".stale.docket-owner").write_text("legacy", encoding="utf-8")

        # probe_baseline does NOT symlink/write live node_modules and strips GIT_CONFIG_*!
        with st.read_tx() as conn:
            bt = conn.execute("SELECT baseline_tree FROM milestones WHERE run_id = ? AND code = 'M1'", (r["run_id"],)).fetchone()["baseline_tree"]
        rinfo = inspect_repo(proj)
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": "/dev/null"}):
            pr = probe_baseline(st, rinfo, bt, "mkdir -p node_modules && printf hacked > node_modules/sentinel && exit 1", scope=r["run_id"])
        self.assertTrue(pr["baseline_reproduced"])
        self.assertEqual((proj / "node_modules" / "sentinel").read_text(encoding="utf-8"), "orig")

        fin_res = eng.cancel_run("planner", r["run_id"], reason="Done", user_instruction="Cancel", request_id="req_r5_c")
        self.assertTrue((exp_in_chk / "user-note.txt").exists())
        self.assertFalse((chk_parent / ".stale.docket-owner").exists())
        self.assertEqual(st.get_managed_checkouts(r["run_id"]), {})
        _ = fin_res

        # 2. sync_skill preserves target-only symlinks & empty dirs AND preserves backup if fallback restore fails!
        dst_s = self.root / "installed_r5"
        sync_skill(SKILL_DIR, dst_s, apply=True)
        (dst_s / "user_note.txt").write_text("keep", encoding="utf-8")
        (dst_s / "user_link.txt").symlink_to("user_note.txt")
        (dst_s / "empty_notes").mkdir()
        link_ext = self.root / "ext_target"
        link_ext.mkdir()
        (dst_s / "ext_link").symlink_to(link_ext)

        res_s = sync_skill(SKILL_DIR, dst_s, apply=True)
        self.assertIn("user_link.txt", res_s["preserved_target_only_files"])
        self.assertIn("empty_notes", res_s["preserved_target_only_files"])
        self.assertIn("ext_link", res_s["preserved_target_only_files"])
        self.assertTrue((dst_s / "user_link.txt").is_symlink())
        self.assertEqual(os.readlink(dst_s / "user_link.txt"), "user_note.txt")
        self.assertTrue((dst_s / "empty_notes").is_dir())
        self.assertTrue((dst_s / "ext_link").is_symlink())

        real_replace = os.replace

        def fail_fallback_replace(src_p: Path | str, dst_p: Path | str) -> None:
            if ".docket-sync-bak-" in str(dst_p):
                real_replace(src_p, dst_p)
                return
            raise PermissionError(13, "EACCES injected")

        with mock.patch.object(usage_mod, "_atomic_exchange_dirs", return_value=False):
            with mock.patch("os.replace", side_effect=fail_fallback_replace):
                with self.assertRaises(PermissionError):
                    sync_skill(SKILL_DIR, dst_s, apply=True)
        backups = list(self.root.glob(".docket-sync-bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "SKILL.md").is_file())

        # 3. Schema-3 legacy backfill provenance repair & question/round mismatch repair on existing schema-3 store:
        proj_p = self.root / "proj_prov"
        proj_p.mkdir()
        stp = DocketStore(proj_p)
        stp.init_db()
        engp = DocketEngine(stp)
        rp = engp.create_run("planner", title="P", goal="P")
        engp.add_milestone("planner", rp["run_id"], code="M1", title="M1")
        engp.draft_contract("planner", rp["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        engp.freeze_contract("planner", rp["run_id"], "M1", user_instruction="Go")
        engp.submit_round("builder", rp["run_id"], "M1", summary="R1")
        engp.decide_round("reviewer", rp["run_id"], "M1", verdict="holding_for_user", summary="Hold1", findings=[{"code": "F1", "bucket": "holding_question", "title": "H", "observation": "Q?"}])
        with stp.write_tx() as conn:
            r1 = conn.execute("SELECT round_id FROM rounds WHERE milestone_id = ? AND round_number = 1", (f"{rp['run_id']}:M1",)).fetchone()["round_id"]
            r2_id = new_id("rnd")
            conn.execute(
                "INSERT INTO rounds (round_id, milestone_id, contract_id, round_number, kind, status, submitted_by, summary, verify_status, evidence_sha256, created_at) "
                "SELECT ?, milestone_id, contract_id, 2, kind, 'submitted', 'builder', 'R2', 'not_run', 'e2', created_at FROM rounds WHERE round_id = ?",
                (r2_id, r1),
            )
            conn.execute("UPDATE questions SET round_id = ? WHERE run_id = ? AND finding_id IS NOT NULL", (r2_id, rp["run_id"]))
            conn.execute("DELETE FROM schema_meta WHERE key = 'question_round_provenance_v1'")
        stp2 = DocketStore(proj_p)
        stp2.init_db()
        with stp2.read_tx() as conn:
            q_fixed = conn.execute("SELECT round_id FROM questions WHERE run_id = ? AND finding_id IS NOT NULL", (rp["run_id"],)).fetchone()
            self.assertEqual(q_fixed["round_id"], r1)
        _ = capture_tree, sqlite3

    def test_round5_conductor_races_cursor_wakes_cap_and_cli_flows(self) -> None:
        import subprocess
        from docket_cli.common import new_id
        from docket_cli import engine as engine_mod
        from docket_cli.collab import CollabEngine
        from docket_cli.wakes import register_session_hook, watch_for_wake

        # 1. TimeoutExpired/PermissionError in capture_tree isolated per run; backoff measured after capture; freeze replay does not mix revisions!
        proj = self.root / "proj_r5_cond"
        _init_git_repo(proj)
        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        rg = eng.create_run("planner", title="G5", goal="G5", repo_root=str(proj))
        eng.add_milestone("planner", rg["run_id"], code="M1", title="M1")
        eng.add_milestone("planner", rg["run_id"], code="M2", title="M2", depends_on=["M1"])
        eng.draft_contract("planner", rg["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.draft_contract("planner", rg["run_id"], "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", rg["run_id"], "M1", user_instruction="Go1")
        f_m2_req = "req_m2_frz_r5"
        f_m2 = eng.freeze_contract("planner", rg["run_id"], "M2", user_instruction="Go2", request_id=f_m2_req)
        self.assertFalse(f_m2["ready_to_build"])
        eng.submit_round("builder", rg["run_id"], "M1", summary="S1", capture_git=True, empty_delta_note="unchanged legacy fixture")
        sha1 = eng.get_round_evidence(rg["run_id"], "M1")["evidence_sha256"]
        eng.decide_round("reviewer", rg["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK", evidence_sha256=sha1)

        # Amend M2 after approval (so new contract_id is active) -> replaying old freeze req_m2_frz_r5 must NOT overwrite with old contract_id!
        eng.amend_contract("planner", rg["run_id"], "M2", summary="S2-v2", criteria=[_crit()], boundary_rows=_base_boundaries(), reason="Amend", user_instruction="Amend M2")
        replay_m2 = eng.freeze_contract("planner", rg["run_id"], "M2", user_instruction="Go2", request_id=f_m2_req)
        self.assertEqual(replay_m2["contract_id"], f_m2["contract_id"])
        self.assertEqual(replay_m2["revision"], f_m2["revision"])

        with st.write_tx() as conn:
            conn.execute("UPDATE milestones SET baseline_tree = NULL WHERE milestone_id = ?", (f"{rg['run_id']}:M2",))
        sb_ok = CollabEngine(st).create_spawn_batch("planner", workers=[{"worker_name": "okw5", "harness": "codex", "brief": "Still runs"}])

        split_calls: list[str] = []

        def r5_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:p0"}, {"pane_id": "w:p1"}]}}), "")
            if args[:2] == ["pane", "split"]:
                split_calls.append("split")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:p1"}}}), "")
            if args[:2] == ["pane", "close"]:
                return subprocess.CompletedProcess(argv, 1, "plain error no pane", "")
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:p1"}}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond = Conductor(st, HerdrClient(proj, runner=r5_runner), nudge_backoff_s=5.0, config_dir=self.root / "cfg_r5", state_dir=self.root / "st_r5")
        with mock.patch.object(engine_mod, "capture_tree", side_effect=subprocess.TimeoutExpired(["git", "add"], 180)):
            res_to = cond.step(after_event_id=0, auto_launch=True)
        self.assertTrue(any(b.get("code") == "TimeoutExpired" for b in res_to["blocked"]))
        self.assertTrue(any(d["agent_name"] == "okw5" for d in res_to["deliveries"]))

        # 2. Reaper clears dead pane when absent from pane_list even if pane close returned plain stderr!
        with st.write_tx() as conn:
            conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, pane_id, generation, status, created_at, updated_at) VALUES ('ses_dead_p', 'run', ?, 'builder', 'b_dead', 'w:pDEAD', 1, 'retired', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (rg["run_id"],))
        cond._reap_retired_worker_panes()
        with st.read_tx() as conn:
            self.assertIsNone(conn.execute("SELECT pane_id FROM sessions WHERE session_id = 'ses_dead_p'").fetchone()["pane_id"])

        # 3. Registered planner is NEVER relaunched if pane list omits its pane!
        p_reg = register_session_hook(st, role="planner", run_id=rg["run_id"], pane_id="w7:pUSER", harness_session_ref="nat-r5", state_dir=self.root / "st_r5")
        with st.write_tx() as conn:
            conn.execute("UPDATE sessions SET harness = 'claude' WHERE session_id = ?", (p_reg["session_id"],))
            ev_done = st.emit_event(conn, "spawn", sb_ok["batch_id"], "spawn.batch_done", target_role="planner")
        split_calls.clear()
        cond.step(after_event_id=ev_done - 1, auto_launch=True)
        self.assertEqual(split_calls, [])
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = ?", (p_reg["session_id"],)).fetchone()["pane_id"], "w7:pUSER")

        # 4. Warm 2-role bound planner CAN ack-pickup builder alias delivery AND conclude own standalone/builder discussions!
        proj_c = self.root / "proj_r5_cli"
        proj_c.mkdir()
        stc = DocketStore(proj_c)
        stc.init_db()
        engc = DocketEngine(stc)
        rc = engc.create_run("planner", title="C5", goal="C5", role_mode="2-role")
        engc.add_milestone("planner", rc["run_id"], code="M1", title="M1")
        engc.draft_contract("planner", rc["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        reg_p2 = register_session_hook(stc, role="planner", run_id=rc["run_id"], pane_id="w2:pU", harness_session_ref="ref-p2", state_dir=self.root / "st_c5")
        with stc.write_tx() as conn:
            conn.execute("UPDATE milestones SET max_correction_rounds = 1 WHERE run_id = ?", (rc["run_id"],))
        engc.freeze_contract("planner", rc["run_id"], "M1", user_instruction="Go")
        sha_b = stc.put_blob("prompt")
        with stc.write_tx() as conn:
            b2 = conn.execute("SELECT session_id, generation FROM sessions WHERE workflow_id = ? AND role = 'builder'", (rc["run_id"],)).fetchone()
            ev_f = conn.execute("SELECT MAX(event_id) FROM events WHERE event_type = 'contract.frozen'").fetchone()[0]
            dlv_b = new_id("dlv")
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'stop_hook', 'sent', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (dlv_b, ev_f, b2["session_id"], int(b2["generation"]), sha_b),
            )
        env_p2 = {**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": reg_p2["session_id"], "PYTHONPYCACHEPREFIX": str(self.root / "pyc")}
        p_ack = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_c), "ack-pickup", "--delivery", dlv_b, "--session", b2["session_id"], "--generation", str(b2["generation"]), "--json"],
            env=env_p2, capture_output=True, text=True,
        )
        self.assertEqual(p_ack.returncode, 0, p_ack.stdout + p_ack.stderr)

        # Bound planner creates & concludes standalone discussion, CANNOT impersonate discuss post!
        p_dc = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_c), "discuss", "create", "--topic", "Standalone", "--mode", "pair", "--participants-json", json.dumps([{"name": "a"}, {"name": "b"}]), "--json"],
            env=env_p2, capture_output=True, text=True,
        )
        self.assertEqual(p_dc.returncode, 0, p_dc.stderr)
        cid_s = json.loads(p_dc.stdout)["conversation_id"]
        p_post_deny = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_c), "discuss", "post", "--conversation", cid_s, "--sender", "a", "--kind", "position", "--body", "hi"],
            env=env_p2, capture_output=True, text=True,
        )
        self.assertNotEqual(p_post_deny.returncode, 0)
        self.assertIn("SCOPE_MISMATCH", p_post_deny.stdout + p_post_deny.stderr)
        p_concl_ok = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_c), "discuss", "conclude", "--conversation", cid_s, "--summary", "Resolved", "--json"],
            env=env_p2, capture_output=True, text=True,
        )
        self.assertEqual(p_concl_ok.returncode, 0, p_concl_ok.stderr)

        # 5. Stop hook does NOT overwrite in-flight pending/herdr_prompt, nor double-announce sent; launch lease prevents duplicate split!
        with stc.write_tx() as conn:
            ev_inflight = stc.emit_event(conn, "run", rc["run_id"], "contract.amended", milestone_id=f"{rc['run_id']}:M1", target_role="builder")
            sha_inf = stc.put_blob("in flight")
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_inf', ?, ?, 1, ?, 'herdr_prompt', 'pending', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (ev_inflight, b2["session_id"], sha_inf),
            )
        wc, _ = watch_for_wake(stc, session_id=b2["session_id"], after_event_id=ev_inflight - 1, timeout=0.05)
        self.assertEqual(wc, 0)

        # Second Stop call on already-sent stop_hook also returns 0; launch_lease blocks duplicate pane split
        with stc.write_tx() as conn:
            ev_stop1 = stc.emit_event(conn, "run", rc["run_id"], "contract.amended", milestone_id=f"{rc['run_id']}:M1", target_role="builder")
        wc_first, _ = watch_for_wake(stc, session_id=b2["session_id"], after_event_id=ev_stop1 - 1, timeout=0.05)
        wc_second, _ = watch_for_wake(stc, session_id=b2["session_id"], after_event_id=ev_stop1 - 1, timeout=0.05)
        self.assertEqual(wc_first, 3)
        self.assertEqual(wc_second, 0)

        split_lease_calls: list[str] = []
        import threading
        entered_split = threading.Event()
        release_split = threading.Event()

        def race_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:p0"}, {"pane_id": "w:pR"}]}}), "")
            if args[:2] == ["pane", "split"]:
                split_lease_calls.append("split")
                entered_split.set()
                release_split.wait(timeout=3.0)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pR"}}}), "")
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:pR"}}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        sb_race = CollabEngine(st).create_spawn_batch("planner", workers=[{"worker_name": "racew", "harness": "codex", "brief": "Race"}])
        with st.read_tx() as conn:
            race_ses = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sb_race["spawns"][0]["session_id"],)).fetchone()
        cond_r1 = Conductor(st, HerdrClient(proj, runner=race_runner), config_dir=self.root / "cfg_r5", state_dir=self.root / "st_r5")
        cond_r2 = Conductor(st, HerdrClient(proj, runner=race_runner), config_dir=self.root / "cfg_r5", state_dir=self.root / "st_r5")
        out_r1: list[dict[str, object]] = []
        t1 = threading.Thread(target=lambda: out_r1.append(cond_r1.ensure_session_pane(race_ses)))
        t1.start()
        self.assertTrue(entered_split.wait(timeout=2.0))
        res_r2 = cond_r2.ensure_session_pane(race_ses)
        release_split.set()
        t1.join(timeout=2.0)
        self.assertEqual(len(split_lease_calls), 1)
        self.assertFalse(res_r2["ready"])

        # Bound 3-role builder can conclude its own created discussion; bound reviewer decide requires round/revision/evidence pin!
        proj_3b = self.root / "proj_3b"
        proj_3b.mkdir()
        st3b = DocketStore(proj_3b)
        st3b.init_db()
        eng3b = DocketEngine(st3b)
        r3b = eng3b.create_run("planner", title="B3", goal="B3", role_mode="3-role")
        eng3b.add_milestone("planner", r3b["run_id"], code="M1", title="M1")
        eng3b.draft_contract("planner", r3b["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng3b.freeze_contract("planner", r3b["run_id"], "M1", user_instruction="Go")
        with st3b.read_tx() as conn:
            b3_sid = conn.execute("SELECT session_id FROM sessions WHERE workflow_id = ? AND role = 'builder'", (r3b["run_id"],)).fetchone()["session_id"]
            r3_sid = conn.execute("SELECT session_id FROM sessions WHERE workflow_id = ? AND role = 'reviewer'", (r3b["run_id"],)).fetchone()["session_id"]
        b3_reg = register_session_hook(st3b, session_id=b3_sid, pane_id="w3:pB", harness_session_ref="nat-3b", state_dir=self.root / "st_3b")
        r3_reg = register_session_hook(st3b, session_id=r3_sid, pane_id="w3:pR", harness_session_ref="nat-3r", state_dir=self.root / "st_3b")
        env_3b = {**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": b3_reg["session_id"], "PYTHONPYCACHEPREFIX": str(self.root / "pyc")}
        p_b_dc = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_3b), "discuss", "create", "--run-id", r3b["run_id"], "--topic", "Diag", "--mode", "pair", "--participants-json", json.dumps([{"name": "x"}, {"name": "y"}]), "--json"],
            env=env_3b, capture_output=True, text=True,
        )
        self.assertEqual(p_b_dc.returncode, 0, p_b_dc.stderr)
        cid_b = json.loads(p_b_dc.stdout)["conversation_id"]
        p_b_cc = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_3b), "discuss", "conclude", "--conversation", cid_b, "--summary", "Done", "--json"],
            env=env_3b, capture_output=True, text=True,
        )
        self.assertEqual(p_b_cc.returncode, 0, p_b_cc.stderr)
        eng3b.submit_round("builder", r3b["run_id"], "M1", summary="R1")
        env_3r = {**{k: v for k, v in os.environ.items() if not k.startswith("DOCKET_")}, "DOCKET_SESSION_ID": r3_reg["session_id"], "PYTHONPYCACHEPREFIX": str(self.root / "pyc")}
        p_dec_nopin = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_3b), "decide", "--run-id", r3b["run_id"], "--milestone", "M1", "--verdict", "approve", "--summary", "OK", "--probe-note", "OK"],
            env=env_3r, capture_output=True, text=True,
        )
        self.assertNotEqual(p_dec_nopin.returncode, 0)
        self.assertIn("DECIDE_PIN_REQUIRED", p_dec_nopin.stdout + p_dec_nopin.stderr)
        p_dec_ok = subprocess.run(
            [sys.executable, str(BIN_DOCKET), "--project", str(proj_3b), "decide", "--run-id", r3b["run_id"], "--milestone", "M1", "--verdict", "approve", "--summary", "OK", "--probe-note", "OK", "--round", "1", "--json"],
            env=env_3r, capture_output=True, text=True,
        )
        self.assertEqual(p_dec_ok.returncode, 0, p_dec_ok.stderr)

        # 6. grant_round + open dispute not_covered does NOT re-escalate on the same round!
        lim_r5 = engc.add_limitation("planner", statement="Known lim", paths=["a.py"], rationale="ok", user_instruction="L")
        engc.submit_round("builder", rc["run_id"], "M1", summary="R1")
        engc.decide_round("reviewer", rc["run_id"], "M1", verdict="changes_requested", summary="Fix", probe_note="Tested", findings=[{"code": "D1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug", "observation": "Fails"}])
        engc.submit_round("builder", rc["run_id"], "M1", summary="R2")
        esc_d = engc.decide_round("reviewer", rc["run_id"], "M1", verdict="changes_requested", summary="Still", probe_note="Tested", findings=[{"code": "D2", "carries": "K1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": "C1", "title": "Bug2", "observation": "fails", "paths": ["a.py"]}])
        self.assertEqual(esc_d["milestone_status"], "escalated")
        with stc.read_tx() as conn:
            q_esc = conn.execute("SELECT code FROM questions WHERE run_id = ? AND kind = 'round_cap_escalation' AND status = 'open'", (rc["run_id"],)).fetchone()["code"]
        engc.answer_question("human", rc["run_id"], q_esc, choice="grant_round", note="One more")
        lim_id = lim_r5["limitation_id"]
        engc.dispute_finding("builder", rc["run_id"], "M1", "D2", limitation_id=lim_id, note="Not covered?")
        with stc.read_tx() as conn:
            q_disp = conn.execute("SELECT code FROM questions WHERE run_id = ? AND kind = 'dispute_limitation' AND status = 'open'", (rc["run_id"],)).fetchone()["code"]
        ans_nc = engc.answer_question("human", rc["run_id"], q_disp, choice="not_covered", note="Fix it")
        self.assertEqual(ans_nc["milestone_status"], "changes_requested")

        # 7. Cursor holds before unowned waiting escalation until planner registers!
        proj_cur = self.root / "proj_r5_cur"
        proj_cur.mkdir()
        stcur = DocketStore(proj_cur)
        stcur.init_db()
        engcur = DocketEngine(stcur)
        rcur = engcur.create_run("planner", title="Cur", goal="Cur", role_mode="3-role")
        engcur.add_milestone("planner", rcur["run_id"], code="M1", title="M1")
        engcur.draft_contract("planner", rcur["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        engcur.freeze_contract("planner", rcur["run_id"], "M1", user_instruction="Go")
        engcur.submit_round("builder", rcur["run_id"], "M1", summary="Blocked", blocked=True)

        def cur_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["agent", "get"]:
                if args[2] == "w9:pC":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "claude", "agent_status": "idle", "pane_id": "w9:pC"}}}), "")
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w9:pC"}]}}), "")

        with stcur.read_tx() as conn:
            ev_blk = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? AND event_type = 'round.blocked'", (rcur["run_id"],)).fetchone()["event_id"]
        cond_cur = Conductor(stcur, HerdrClient(proj_cur, runner=cur_runner), config_dir=self.root / "cfg_cur", state_dir=self.root / "st_cur")
        s_hold = cond_cur.step(after_event_id=ev_blk - 1, auto_launch=True)
        self.assertLess(s_hold["cursor"], ev_blk)
        register_session_hook(stcur, role="planner", run_id=rcur["run_id"], pane_id="w9:pC", harness_session_ref="nat-cur", state_dir=self.root / "st_cur")
        s_resumed = cond_cur.step(after_event_id=s_hold["cursor"], auto_launch=True)
        self.assertGreaterEqual(s_resumed["cursor"], ev_blk)
        self.assertTrue(any(d["agent_name"] == "planner" for d in s_resumed["deliveries"]))

    def test_round6_signoff_fixes(self) -> None:
        import threading
        from docket_cli.common import CHECKOUT_NONCE_RELPATH, cleanup_run_workdirs

        # R5-1: Inode reuse on managed checkout without matching secret nonce must be rejected!
        proj_r6 = self.root / "proj_r6"
        proj_r6.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj_r6, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj_r6, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj_r6, check=True)
        (proj_r6 / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj_r6, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj_r6, check=True)

        st6 = DocketStore(proj_r6)
        st6.init_db()
        eng6 = DocketEngine(st6)
        run6 = eng6.create_run("planner", title="R6", goal="R6", role_mode="2-role")
        repo_info = inspect_repo(proj_r6)
        cap = capture_tree(st6, proj_r6, scope=run6["run_id"])
        dest_dir = st6.data_root / "checkouts" / run6["run_id"] / "baseline"
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        export_checkout(
            st6, repo_info, cap["tree_sha"], dest_dir, allow_managed_replace=True, scope=run6["run_id"]
        )
        orig_rec = st6.get_managed_checkout(run6["run_id"], "baseline")
        assert orig_rec is not None
        shutil.rmtree(dest_dir)
        dest_dir.mkdir(parents=True)
        (dest_dir / "keep.txt").write_text("do not delete", encoding="utf-8")
        real_lstat = os.lstat

        class FakeStat:
            def __init__(self, real_st: os.stat_result, dev: int, ino: int) -> None:
                self.st_mode = real_st.st_mode
                self.st_dev = dev
                self.st_ino = ino

        def fake_lstat(path: object, *args: object, **kwargs: object) -> object:
            res = real_lstat(path, *args, **kwargs)
            if Path(path) == dest_dir:
                return FakeStat(res, int(orig_rec["dev"]), int(orig_rec["ino"]))
            return res

        with mock.patch("docket_cli.common.os.lstat", side_effect=fake_lstat):
            with self.assertRaises(ValidationError) as ctx_exp:
                export_checkout(
                    st6, repo_info, cap["tree_sha"], dest_dir, allow_managed_replace=True, scope=run6["run_id"]
                )
            self.assertEqual(ctx_exp.exception.code, "DEST_ALREADY_EXISTS")
            clean_res = cleanup_run_workdirs(
                st6.data_root, run6["run_id"], managed_records=st6.get_managed_checkouts(run6["run_id"])
            )
            self.assertTrue((dest_dir / "keep.txt").exists())
            self.assertNotIn("baseline", clean_res["removed_managed_names"])

            # Even with a crafted .docket/.checkout-owner.json carrying a wrong nonce, reject deletion.
            (dest_dir / CHECKOUT_NONCE_RELPATH).parent.mkdir(parents=True, exist_ok=True)
            (dest_dir / CHECKOUT_NONCE_RELPATH).write_text(
                json.dumps({"docket_managed": True, "run_id": run6["run_id"], "name": "baseline", "nonce": "wrong"}),
                encoding="utf-8",
            )
            clean_bad = cleanup_run_workdirs(
                st6.data_root, run6["run_id"], managed_records=st6.get_managed_checkouts(run6["run_id"])
            )
            self.assertTrue((dest_dir / "keep.txt").exists())
            self.assertNotIn("baseline", clean_bad["removed_managed_names"])

        # R5-2: Held cursor does not bypass launch_pending / failed cap on later events!
        proj_h = self.root / "proj_r6_hold"
        proj_h.mkdir()
        sth = DocketStore(proj_h)
        sth.init_db()
        engh = DocketEngine(sth)
        rh = engh.create_run("planner", title="Hold", goal="Hold", role_mode="3-role")
        engh.add_milestone("planner", rh["run_id"], code="M1", title="M1")
        engh.add_milestone("planner", rh["run_id"], code="M2", title="M2")
        engh.draft_contract("planner", rh["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        engh.freeze_contract("planner", rh["run_id"], "M1", user_instruction="Go")
        engh.submit_round("builder", rh["run_id"], "M1", summary="Blocked", blocked=True)
        engh.draft_contract("planner", rh["run_id"], "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        engh.freeze_contract("planner", rh["run_id"], "M2", user_instruction="Go2")
        with sth.write_tx() as conn:
            conn.execute("UPDATE sessions SET harness = 'claude' WHERE workflow_id = ? AND role = 'reviewer'", (rh["run_id"],))
            ev_blk_h = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? AND event_type = 'round.blocked'", (rh["run_id"],)).fetchone()["event_id"]
        split_fail_calls = 0

        def fail_split_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal split_fail_calls
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": [{"tab_id": "t1", "label": "lbl"}]}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:p0"}]}}), "")
            if args[:2] == ["pane", "split"]:
                split_fail_calls += 1
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "herdr_split_fail", "message": "split boom"}}))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_h = Conductor(sth, HerdrClient(proj_h, runner=fail_split_runner), config_dir=self.root / "cfg_h", state_dir=self.root / "st_h", nudge_backoff_s=0.0, max_nudge_attempts=3)
        engh.submit_round("builder", rh["run_id"], "M2", summary="R1")
        for _ in range(5):
            r_h = cond_h.step(after_event_id=ev_blk_h - 1, auto_launch=True)
            self.assertLess(r_h["cursor"], ev_blk_h)
        self.assertEqual(split_fail_calls, 3)

        # Sol parallel-fallback + planner-milestone-cursor + R5-6 2-role pane check
        proj_p = self.root / "proj_r6_par"
        proj_p.mkdir()
        stp = DocketStore(proj_p)
        stp.init_db()
        engp = DocketEngine(stp)
        rp = engp.create_run("planner", title="Par", goal="Par", role_mode="2-role")
        engp.add_milestone("planner", rp["run_id"], code="M1", title="M1")
        engp.draft_contract("planner", rp["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        # Register planner bound to M1 + verify 2-role alias sharing planner pane is not cleared when omitted from pane list
        register_session_hook(stp, role="planner", run_id=rp["run_id"], milestone_ref="M1", pane_id="w1:pPLAN", harness_session_ref="nat-plan", state_dir=self.root / "st_par")
        with stp.write_tx() as conn:
            conn.execute("UPDATE sessions SET harness = 'claude' WHERE workflow_id = ? AND role = 'builder'", (rp["run_id"],))
        engp.freeze_contract("planner", rp["run_id"], "M1", user_instruction="Go")

        # Planner with milestone_id=M1 still receives run.ready_to_finish (milestone_id=None)
        engp.submit_round("builder", rp["run_id"], "M1", summary="Ready")
        engp.decide_round("reviewer", rp["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK")
        sha_par = stp.put_blob("wake")
        with stp.write_tx() as conn:
            ev_fin = stp.emit_event(conn, "run", rp["run_id"], "run.ready_to_finish", target_role="planner")
            plan_ses = conn.execute("SELECT * FROM sessions WHERE workflow_id = ? AND role = 'planner'", (rp["run_id"],)).fetchone()
            b_par = conn.execute("SELECT session_id FROM sessions WHERE workflow_id = ? AND role = 'builder'", (rp["run_id"],)).fetchone()
        with stp.read_tx() as conn:
            matched_fin = cond_h.__class__(stp, cond_h.herdr)._matching_sessions(
                conn,
                {"event_id": ev_fin, "workflow_kind": "run", "workflow_id": rp["run_id"], "milestone_id": None, "event_type": "run.ready_to_finish", "target_role": "planner", "payload": {}},
                include_unlaunched=False,
            )
            self.assertTrue(any(s["session_id"] == plan_ses["session_id"] for s in matched_fin))

        # Test R5-6 + parallel fallback race cleanly on a fresh active spawn delivery
        sb_par = CollabEngine(stp).create_spawn_batch("planner", workers=[{"worker_name": "wpar", "harness": "codex", "brief": "Work"}])
        w_sid = sb_par["spawns"][0]["session_id"]
        with stp.write_tx() as conn:
            # Share planner's pane on builder alias -> pane list omission must NOT clear builder's pane_id
            conn.execute("UPDATE sessions SET harness = 'claude', pane_id = 'w1:pPLAN' WHERE session_id = ?", (b_par["session_id"],))
            ev_sp = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? ORDER BY event_id DESC LIMIT 1", (sb_par["batch_id"],)).fetchone()["event_id"]
            conn.execute("UPDATE sessions SET pane_id = 'w1:pW', status = 'idle' WHERE session_id = ?", (w_sid,))
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_par1', ?, ?, 1, ?, 'stop_hook', 'sent', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (ev_sp, w_sid, sha_par),
            )

        with stp.read_tx() as conn:
            b_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (b_par["session_id"],)).fetchone()
        alias_splits: list[str] = []
        alias_starts: list[str] = []

        def alias_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": []}}), "")
            if args[:2] == ["pane", "split"]:
                alias_splits.append("split")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w1:pNEW"}}}), "")
            if args[:2] == ["agent", "start"]:
                alias_starts.append("start")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_alias = Conductor(stp, HerdrClient(proj_p, runner=alias_runner), config_dir=self.root / "cfg_p", state_dir=self.root / "st_p")
        res_alias = cond_alias.ensure_session_pane(b_row)
        self.assertEqual(alias_splits, [])
        self.assertEqual(alias_starts, [])
        self.assertFalse(res_alias["ready"])
        with stp.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = ?", (b_par["session_id"],)).fetchone()["pane_id"], "w1:pPLAN")

        # Two parallel conductors racing at nudge_backoff_s=0.0 deliver prompt strictly ONCE!
        prompt_calls = 0
        prompt_lock = threading.Lock()
        in_prompt = threading.Event()
        rel_prompt = threading.Event()

        def par_prompt_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal prompt_calls
            args = argv[1:]
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w1:pW"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                with prompt_lock:
                    prompt_calls += 1
                    first = prompt_calls == 1
                if first:
                    in_prompt.set()
                    rel_prompt.wait(timeout=3.0)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_p1 = Conductor(stp, HerdrClient(proj_p, runner=par_prompt_runner), config_dir=self.root / "cfg_p", state_dir=self.root / "st_p", nudge_backoff_s=0.0)
        cond_p2 = Conductor(stp, HerdrClient(proj_p, runner=par_prompt_runner), config_dir=self.root / "cfg_p", state_dir=self.root / "st_p", nudge_backoff_s=0.0)
        tp1 = threading.Thread(target=lambda: cond_p1.step(after_event_id=ev_sp, auto_launch=True))
        tp1.start()
        self.assertTrue(in_prompt.wait(timeout=2.0))
        cond_p2.step(after_event_id=ev_sp, auto_launch=True)
        rel_prompt.set()
        tp1.join(timeout=2.0)
        self.assertEqual(prompt_calls, 1)

        # R5-4: Reaper persists across fresh Conductor instances, surfaces REAP_FAILED, and handles empty pane list []
        with stp.write_tx() as conn:
            conn.execute("UPDATE sessions SET status = 'retired' WHERE session_id = ?", (w_sid,))
            conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, pane_id, generation, status, created_at, updated_at) VALUES ('ses_empty_p', 'run', ?, 'builder', 'b_emp', 'w1:pEMPTY', 1, 'retired', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (rp["run_id"],))

        close_calls: dict[str, int] = {}

        def reap_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["pane", "close"]:
                pid = args[2]
                close_calls[pid] = close_calls.get(pid, 0) + 1
                if pid == "w1:pEMPTY":
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "internal_err", "message": "gone"}}))
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "close_busy", "message": "still shutting down"}}))
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": []}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        with stp.write_tx() as conn:
            conn.execute("UPDATE sessions SET pane_id = NULL WHERE session_id = ?", (w_sid,))
        # Empty pane list clears w1:pEMPTY
        Conductor(stp, HerdrClient(proj_p, runner=reap_runner), nudge_backoff_s=0.0, max_nudge_attempts=2).step(after_event_id=ev_fin)
        with stp.read_tx() as conn:
            self.assertIsNone(conn.execute("SELECT pane_id FROM sessions WHERE session_id = 'ses_empty_p'").fetchone()["pane_id"])

        # Non-empty live pane fails across separate Conductor instances, caps at max_nudge_attempts, and surfaces REAP_FAILED
        with stp.write_tx() as conn:
            conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, pane_id, generation, status, created_at, updated_at) VALUES ('ses_stuck_p', 'run', ?, 'builder', 'b_stuck', 'w1:pSTUCK', 1, 'retired', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (rp["run_id"],))

        def reap_stuck_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["pane", "close"]:
                pid = args[2]
                close_calls[pid] = close_calls.get(pid, 0) + 1
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "close_busy", "message": "stuck"}}))
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w1:pSTUCK"}]}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        r_reap1 = Conductor(stp, HerdrClient(proj_p, runner=reap_stuck_runner), nudge_backoff_s=0.0, max_nudge_attempts=2).step(after_event_id=ev_fin)
        self.assertEqual(r_reap1["blocked"], [])
        # Force backoff expiry in schema_meta so instant test runs attempt #2 on a new Conductor instance
        raw_rs = json.loads(stp.get_meta("reap_state:w1:pSTUCK") or "{}")
        raw_rs["next_retry_at"] = 0.0
        stp.set_meta("reap_state:w1:pSTUCK", json.dumps(raw_rs))
        r_reap2 = Conductor(stp, HerdrClient(proj_p, runner=reap_stuck_runner), nudge_backoff_s=0.0, max_nudge_attempts=2).step(after_event_id=ev_fin)
        self.assertTrue(any(b.get("code") == "REAP_FAILED" and b.get("pane_id") == "w1:pSTUCK" for b in r_reap2["blocked"]))
        r_reap3 = Conductor(stp, HerdrClient(proj_p, runner=reap_stuck_runner), nudge_backoff_s=0.0, max_nudge_attempts=2).step(after_event_id=ev_fin)
        self.assertTrue(any(b.get("code") == "REAP_FAILED" and b.get("pane_id") == "w1:pSTUCK" for b in r_reap3["blocked"]))
        self.assertEqual(close_calls.get("w1:pSTUCK"), 2)

    def test_round7_checkout_swap_reload_and_marker_json(self) -> None:
        from docket_cli.common import CHECKOUT_NONCE_RELPATH, cleanup_run_workdirs, verify_managed_checkout_identity

        proj = self.root / "proj_r7_chk"
        proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        (proj / "app.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj, check=True)

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        run = eng.create_run("planner", title="R7", goal="R7", role_mode="2-role", repo_root=str(proj))
        # R6-4 / R6-P1-7: Milestone code with quotes/backslash writes valid JSON marker & exports cleanly
        weird_code = 'M"1\\x'
        eng.add_milestone("planner", run["run_id"], code=weird_code, title="Weird")
        eng.draft_contract("planner", run["run_id"], weird_code, summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", run["run_id"], weird_code, user_instruction="Go")
        exp1 = eng.export_milestone_checkout(run["run_id"], weird_code, which="baseline")
        exp1_path = Path(exp1["checkout_path"])
        self.assertTrue(exp1_path.is_dir())
        # Re-export default replaces genuine nonce-marked checkout even with quoted milestone code
        eng.export_milestone_checkout(run["run_id"], weird_code, which="baseline")
        self.assertTrue(exp1_path.is_dir())

        # R6-P1-7: Non-ASCII nonce does not raise TypeError in verify_managed_checkout_identity
        rec = st.get_managed_checkout(run["run_id"], exp1_path.name)
        assert rec is not None
        (exp1_path / CHECKOUT_NONCE_RELPATH).write_text(
            json.dumps({"docket_managed": True, "run_id": run["run_id"], "name": exp1_path.name, "nonce": "é"}),
            encoding="utf-8",
        )
        self.assertFalse(verify_managed_checkout_identity(exp1_path, rec, expected_run_id=run["run_id"]))

        # R6-P1-7: Tracked .docket/.checkout-owner.json in explicit tree is rejected cleanly
        (proj / CHECKOUT_NONCE_RELPATH).parent.mkdir(parents=True, exist_ok=True)
        (proj / CHECKOUT_NONCE_RELPATH).write_text('{"repo_marker":true}\n', encoding="utf-8")
        subprocess.run(["git", "add", "-f", str(CHECKOUT_NONCE_RELPATH)], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "tracked-marker"], cwd=proj, check=True)
        with self.assertRaises(ValidationError) as ctx_trk:
            export_checkout(
                st, inspect_repo(proj), "HEAD", st.data_root / "checkouts" / run["run_id"] / "tracked-test",
                allow_managed_replace=True, scope=run["run_id"],
            )
        self.assertEqual(ctx_trk.exception.code, "INVALID_CHECKOUT_DEST")

        # R6-P0-1: Deterministic swap after verify must NEVER delete replacement dir!
        run2 = eng.create_run("planner", title="R7b", goal="R7b", role_mode="2-role")
        cap2 = capture_tree(st, proj, scope=run2["run_id"])
        swap_dir = st.data_root / "checkouts" / run2["run_id"] / "baseline"
        swap_dir.parent.mkdir(parents=True, exist_ok=True)
        export_checkout(st, inspect_repo(proj), cap2["tree_sha"], swap_dir, allow_managed_replace=True, scope=run2["run_id"])
        aside_dir = st.data_root / "user-aside"
        orig_rename = os.rename

        def swap_rename(src: object, dst: object) -> None:
            # Move original away and place a replacement directory before quarantine rename executes.
            if Path(src) == swap_dir and ".docket-rm-" in Path(dst).name:
                orig_rename(swap_dir, aside_dir)
                swap_dir.mkdir(parents=True)
                (swap_dir / "precious.txt").write_text("user data", encoding="utf-8")
            orig_rename(src, dst)

        with mock.patch("docket_cli.common.os.rename", side_effect=swap_rename):
            c_res = cleanup_run_workdirs(
                st.data_root, run2["run_id"], load_managed_records=lambda: st.get_managed_checkouts(run2["run_id"])
            )
        self.assertTrue((aside_dir / CHECKOUT_NONCE_RELPATH).is_file())
        self.assertTrue((swap_dir / "precious.txt").exists())
        self.assertNotIn("baseline", c_res["removed_managed_names"])
        shutil.rmtree(aside_dir, ignore_errors=True)

        # R6-P1-5: Real export -> cancel_run removes genuine nonce-marked checkout
        run3 = eng.create_run("planner", title="R7c", goal="R7c", role_mode="2-role", repo_root=str(proj))
        eng.add_milestone("planner", run3["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", run3["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", run3["run_id"], "M1", user_instruction="Go")
        exp3 = eng.export_milestone_checkout(run3["run_id"], "M1", which="baseline")
        exp3_dir = Path(exp3["checkout_path"])
        self.assertTrue(exp3_dir.is_dir())
        c3 = eng.cancel_run("planner", run3["run_id"], reason="done", user_instruction="cancel")
        self.assertTrue(c3["cleanup"]["removed_checkout"])
        self.assertFalse(exp3_dir.exists())

    def test_round7_delivery_stop_hook_busy_relaunch_and_contention(self) -> None:
        import threading

        proj = self.root / "proj_r7_dlv"
        proj.mkdir()
        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="D7", goal="D7", role_mode="3-role")
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.add_milestone("planner", r["run_id"], code="M2", title="M2")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
        eng.submit_round("builder", r["run_id"], "M1", summary="Blocked", blocked=True)
        eng.draft_contract("planner", r["run_id"], "M2", summary="S2", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r["run_id"], "M2", user_instruction="Go2")
        eng.submit_round("builder", r["run_id"], "M2", summary="Ready")
        with st.read_tx() as conn:
            rev_id = conn.execute("SELECT session_id FROM sessions WHERE workflow_id = ? AND role = 'reviewer' AND milestone_id LIKE '%:M2'", (r["run_id"],)).fetchone()["session_id"]
            ev_blk = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? AND event_type = 'round.blocked'", (r["run_id"],)).fetchone()["event_id"]
            ev_sub = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? AND event_type = 'round.submitted' AND milestone_id LIKE '%:M2'", (r["run_id"],)).fetchone()["event_id"]
        with st.write_tx() as conn:
            conn.execute("UPDATE sessions SET harness = 'claude', pane_id = 'w1:pREV', status = 'idle' WHERE session_id = ?", (rev_id,))
        register_session_hook(st, session_id=rev_id, harness_session_ref="nat-rev", state_dir=self.root / "st_d7")
        # Genuine Stop-generated receipt with banner + updated_at=now
        wc, _ = watch_for_wake(st, session_id=rev_id, after_event_id=ev_sub - 1, timeout=0.05)
        self.assertEqual(wc, 3)

        # R6-P1-2: 3600s backoff stops prompt on fresh stop_hook/sent BOTH before and at ev_sub
        start_calls = 0

        def r7_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal start_calls
            args = argv[1:]
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "start"]:
                start_calls += 1
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "loading"}}))
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w1:pREV"}]}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_long = Conductor(st, HerdrClient(proj, runner=r7_runner), config_dir=self.root / "cfg_d7", state_dir=self.root / "st_d7", nudge_backoff_s=3600.0, max_nudge_attempts=3)
        for _ in range(5):
            cond_long.step(after_event_id=ev_blk - 1, auto_launch=True)
        self.assertEqual(start_calls, 0)

        # R6-1: With backoff=0 and held cursor, stop_hook/sent + agent_not_ready caps cleanly at max_nudge_attempts (1 initial + 2 retries? initial stop_hook is att=1 -> 2 retries = 2 calls!)
        cond_zero = Conductor(st, HerdrClient(proj, runner=r7_runner), config_dir=self.root / "cfg_d7", state_dir=self.root / "st_d7", nudge_backoff_s=0.0, max_nudge_attempts=3)
        for _ in range(6):
            cond_zero.step(after_event_id=ev_blk - 1, auto_launch=True)
        self.assertEqual(start_calls, 2)

        # R6-2 & R6-P1-1: Relaunch succeeds while agent is busy -> next idle retry sends FULL task prompt, NOT banner!
        proj_wb = self.root / "proj_r7_wb"
        proj_wb.mkdir()
        st_wb = DocketStore(proj_wb)
        st_wb.init_db()
        sb = CollabEngine(st_wb).create_spawn_batch("planner", workers=[{"worker_name": "wb", "harness": "codex", "brief": "Implement REAL task xyz"}])
        wb_id = sb["spawns"][0]["session_id"]
        with st_wb.read_tx() as conn:
            ev_wb = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? ORDER BY event_id DESC LIMIT 1", (sb["batch_id"],)).fetchone()["event_id"]
        sha_ban = st_wb.put_blob("wake-banner-only")
        with st_wb.write_tx() as conn:
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_wb', ?, ?, 1, ?, 'stop_hook', 'sent', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (ev_wb, wb_id, sha_ban),
            )
        wb_state = {"started": False, "busy": True}
        wb_prompts: list[str] = []

        def wb_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pWB"}]}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pWB"}}}), "")
            if args[:2] == ["agent", "start"]:
                wb_state["started"] = True
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            if args[:2] == ["agent", "get"]:
                if not wb_state["started"]:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                st_str = "working" if wb_state["busy"] else "idle"
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": st_str, "pane_id": "w:pWB"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                wb_prompts.append(args[3])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_wb = Conductor(st_wb, HerdrClient(proj_wb, runner=wb_runner), config_dir=self.root / "cfg_d7", state_dir=self.root / "st_d7", nudge_backoff_s=0.0, max_nudge_attempts=4)
        cond_wb.step(after_event_id=ev_wb, auto_launch=True)  # launches & sees working
        self.assertEqual(wb_prompts, [])
        wb_state["busy"] = False
        cond_wb.step(after_event_id=ev_wb, auto_launch=True)  # becomes idle -> must send full brief!
        self.assertEqual(len(wb_prompts), 1)
        self.assertIn("Implement REAL task xyz", wb_prompts[0])

        # R6-P1-3: Contention during launch does NOT burn delivery budget!
        proj_wc = self.root / "proj_r7_wc"
        proj_wc.mkdir()
        st_wc = DocketStore(proj_wc)
        st_wc.init_db()
        sb_c = CollabEngine(st_wc).create_spawn_batch("planner", workers=[{"worker_name": "wc", "harness": "codex", "brief": "Contend task"}])
        wc_id = sb_c["spawns"][0]["session_id"]
        with st_wc.read_tx() as conn:
            ev_wc = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? ORDER BY event_id DESC LIMIT 1", (sb_c["batch_id"],)).fetchone()["event_id"]
        in_split = threading.Event()
        rel_split = threading.Event()
        wc_prompts: list[str] = []

        def contend_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": [{"tab_id": "t", "label": "lbl"}]}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pWC"}]}}), "")
            if args[:2] == ["pane", "split"]:
                in_split.set()
                rel_split.wait(timeout=3.0)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pWC"}}}), "")
            if args[:2] == ["agent", "get"]:
                if not rel_split.is_set():
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:pWC"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                wc_prompts.append(args[3])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_c1 = Conductor(st_wc, HerdrClient(proj_wc, runner=contend_runner), config_dir=self.root / "cfg_d7", state_dir=self.root / "st_d7", nudge_backoff_s=0.0, max_nudge_attempts=3)
        cond_c2 = Conductor(st_wc, HerdrClient(proj_wc, runner=contend_runner), config_dir=self.root / "cfg_d7", state_dir=self.root / "st_d7", nudge_backoff_s=0.0, max_nudge_attempts=3)
        t_c1 = threading.Thread(target=lambda: cond_c1.step(after_event_id=ev_wc - 1, auto_launch=True))
        t_c1.start()
        try:
            self.assertTrue(in_split.wait(timeout=2.0))
            for _ in range(4):
                cond_c2.step(after_event_id=ev_wc - 1, auto_launch=True)
        finally:
            rel_split.set()
            t_c1.join(timeout=3.0)
        self.assertEqual(len(wc_prompts), 1)
        self.assertIn("Contend task", wc_prompts[0])
        with st_wc.read_tx() as conn:
            dlv_wc = conn.execute("SELECT status, attempt FROM deliveries WHERE session_id = ? AND event_id = ?", (wc_id, ev_wc)).fetchone()
            self.assertEqual(dlv_wc["attempt"], 1)

    def test_round7_lease_fencing_planner_pane_reaper_and_cursor(self) -> None:
        proj = self.root / "proj_r7_lease"
        proj.mkdir()
        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="L7", goal="L7", role_mode="2-role")
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.add_milestone("planner", r["run_id"], code="M2", title="M2")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
        eng.submit_round("builder", r["run_id"], "M1", summary="OK")
        eng.decide_round("reviewer", r["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK")

        # R6-P2-2: round.approved holds cursor until late planner registers!
        with st.read_tx() as conn:
            ev_app = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? AND event_type = 'round.approved'", (r["run_id"],)).fetchone()["event_id"]
        empty_runner = lambda argv, _cwd: subprocess.CompletedProcess(
            argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w1:pP"}], "agent": {"agent": "claude", "agent_status": "idle", "pane_id": "w1:pP"}}}), ""
        )
        cond_l = Conductor(st, HerdrClient(proj, runner=empty_runner), config_dir=self.root / "cfg_l", state_dir=self.root / "st_l")
        hold_res = cond_l.step(after_event_id=ev_app - 1, auto_launch=True)
        self.assertLess(hold_res["cursor"], ev_app)
        register_session_hook(st, role="planner", run_id=r["run_id"], milestone_ref="M2", pane_id="w1:pP", harness_session_ref="nat-p7", state_dir=self.root / "st_l")
        res_app = cond_l.step(after_event_id=hold_res["cursor"], auto_launch=True)
        self.assertGreaterEqual(res_app["cursor"], ev_app)

        # R6-P1-4: Expired lease holder aborts on failed refresh and does NOT overwrite new owner's pane!
        sb_l = CollabEngine(st).create_spawn_batch("planner", workers=[{"worker_name": "wl", "harness": "codex", "brief": "Fence"}])
        wl_id = sb_l["spawns"][0]["session_id"]
        with st.read_tx() as conn:
            wl_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (wl_id,)).fetchone()
        import threading
        in_split_l = threading.Event()
        rel_split_l = threading.Event()
        splits_l: list[str] = []

        def steal_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pNEW"}]}}), "")
            if args[:2] == ["pane", "split"]:
                splits_l.append("split")
                in_split_l.set()
                rel_split_l.wait(timeout=3.0)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pOLD"}}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_old = Conductor(st, HerdrClient(proj, runner=steal_runner), config_dir=self.root / "cfg_l", state_dir=self.root / "st_l")
        res_old: list[dict[str, object]] = []
        t_old = threading.Thread(target=lambda: res_old.append(cond_old.ensure_session_pane(wl_row)))
        t_old.start()
        try:
            self.assertTrue(in_split_l.wait(timeout=2.0))
            with st.write_tx() as conn:
                conn.execute("UPDATE schema_meta SET value = ? WHERE key = ?", (json.dumps({"holder": "other", "expires_at": 9999999999.0}), f"launch_lease:{wl_id}"))
                conn.execute("UPDATE sessions SET pane_id = 'w:pNEW', status = 'active' WHERE session_id = ?", (wl_id,))
        finally:
            rel_split_l.set()
            t_old.join(timeout=3.0)
        self.assertTrue(res_old and not res_old[0]["ready"])
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = ?", (wl_id,)).fetchone()["pane_id"], "w:pNEW")

        # R6-P1-6 & R6-P2-1 & R6-8: {"result": {}} without panes list does NOT clear pane ID; run_loop deduplicates REAP_FAILED
        with st.write_tx() as conn:
            conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, pane_id, generation, status, created_at, updated_at) VALUES ('ses_badlist', 'run', ?, 'builder', 'b_bl', 'w1:pBL', 1, 'retired', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (r["run_id"],))

        def badlist_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["pane", "close"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "busy", "message": "busy"}}))
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_bl = Conductor(st, HerdrClient(proj, runner=badlist_runner), nudge_backoff_s=0.0, max_nudge_attempts=1)
        loop_res = cond_bl.run_loop(after_event_id=res_app["cursor"], max_steps=4, poll_interval=0.01, auto_launch=False)
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = 'ses_badlist'").fetchone()["pane_id"], "w1:pBL")
        reap_blks = [b for b in loop_res["blocked"] if b.get("code") == "REAP_FAILED" and b.get("pane_id") == "w1:pBL"]
        self.assertEqual(len(reap_blks), 1)
        self.assertEqual(reap_blks[0].get("session_id"), "ses_badlist")

    def test_round8_paneless_planner_relaunch_backoff_and_leftover_tmp(self) -> None:
        from docket_cli.common import cleanup_run_workdirs

        # R7-1: Pane-less planner with planner_harness set splits 1 pane, starts 1 agent, and delivers run.ready_to_finish!
        proj = self.root / "proj_r8"
        proj.mkdir()
        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="R8", goal="R8", role_mode="2-role", planner_harness="claude")
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
        eng.submit_round("builder", r["run_id"], "M1", summary="OK")
        eng.decide_round("reviewer", r["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK")
        register_session_hook(st, role="planner", run_id=r["run_id"], harness_session_ref="nat-r8", state_dir=self.root / "st_r8")
        with st.write_tx() as conn:
            ev_fin = st.emit_event(conn, "run", r["run_id"], "run.ready_to_finish", target_role="planner")

        counts = {"split": 0, "start": 0}
        prompts: list[str] = []

        def r8_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pPL"}]}}), "")
            if args[:2] == ["pane", "split"]:
                counts["split"] += 1
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pPL"}}}), "")
            if args[:2] == ["agent", "start"]:
                counts["start"] += 1
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            if args[:2] == ["agent", "get"]:
                if counts["start"] == 0:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "claude", "agent_status": "idle", "pane_id": "w:pPL"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                prompts.append(args[3])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond = Conductor(st, HerdrClient(proj, runner=r8_runner), config_dir=self.root / "cfg_r8", state_dir=self.root / "st_r8", nudge_backoff_s=0.0, max_nudge_attempts=3)
        res = cond.step(after_event_id=ev_fin - 1, auto_launch=True)
        self.assertEqual(counts["split"], 1)
        self.assertEqual(counts["start"], 1)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(res["blocked"], [])
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE workflow_id = ? AND role = 'planner'", (r["run_id"],)).fetchone()["pane_id"], "w:pPL")

        # R7-3: Failed relaunch of a herdr_prompt delivery resets method to launch_pending (uses nudge_backoff_s, not 420s!)
        sb = CollabEngine(st).create_spawn_batch("planner", workers=[{"worker_name": "w_r8", "harness": "codex", "brief": "Retry me"}])
        w_sid = sb["spawns"][0]["session_id"]
        with st.read_tx() as conn:
            ev_sb = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? ORDER BY event_id DESC LIMIT 1", (sb["batch_id"],)).fetchone()["event_id"]
        sha_w = st.put_blob("full brief")
        with st.write_tx() as conn:
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_r8', ?, ?, 1, ?, 'herdr_prompt', 'failed', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (ev_sb, w_sid, sha_w),
            )

        def fail_start_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pW8"}]}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pW8"}}}), "")
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "start"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "waiting"}}))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_b = Conductor(st, HerdrClient(proj, runner=fail_start_runner), config_dir=self.root / "cfg_r8", state_dir=self.root / "st_r8", nudge_backoff_s=0.0, max_nudge_attempts=3)
        cond_b.step(after_event_id=ev_sb, auto_launch=True)
        with st.read_tx() as conn:
            dlv_r8 = conn.execute("SELECT method, status, attempt FROM deliveries WHERE delivery_id = 'dlv_r8'").fetchone()
            self.assertEqual((dlv_r8["method"], dlv_r8["status"], dlv_r8["attempt"]), ("launch_pending", "pending", 2))

        # R7-2: Leftover .docket-bak-old dir in checkouts/<run_id>/ is surfaced in errors and preserved!
        chk_dir = st.data_root / "checkouts" / r["run_id"]
        leftover = chk_dir / ".docket-bak-old"
        leftover.mkdir(parents=True)
        (leftover / "kept.txt").write_text("keep", encoding="utf-8")
        c_left = cleanup_run_workdirs(st.data_root, r["run_id"])
        self.assertTrue((leftover / "kept.txt").exists())
        self.assertTrue(any(".docket-bak-old" in err for err in c_left["errors"]))

    def test_round9_planner_retry_and_concurrent_registration(self) -> None:
        import threading

        # R8-1: Failing first start (HERDR_TIMEOUT or agent_not_ready across fresh Conductor) retries and delivers!
        for fail_mode in ("timeout", "not_ready"):
            proj = self.root / f"proj_r9_pl_{fail_mode}"
            proj.mkdir()
            st = DocketStore(proj)
            st.init_db()
            eng = DocketEngine(st)
            r = eng.create_run("planner", title="R9P", goal="R9P", role_mode="2-role", planner_harness="claude")
            eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
            eng.draft_contract("planner", r["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
            eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
            eng.submit_round("builder", r["run_id"], "M1", summary="OK")
            eng.decide_round("reviewer", r["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK")
            register_session_hook(st, role="planner", run_id=r["run_id"], harness_session_ref="nat-r9", state_dir=self.root / f"st_r9_{fail_mode}")
            with st.write_tx() as conn:
                ev_fin = st.emit_event(conn, "run", r["run_id"], "run.ready_to_finish", target_role="planner")

            counts = {"split": 0, "start": 0}
            prompts: list[str] = []

            def retry_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
                args = argv[1:]
                if args[:2] == ["tab", "list"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
                if args[:2] == ["tab", "create"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
                if args[:2] == ["pane", "list"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pP9"}]}}), "")
                if args[:2] == ["pane", "split"]:
                    counts["split"] += 1
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pP9"}}}), "")
                if args[:2] == ["agent", "start"]:
                    counts["start"] += 1
                    if counts["start"] == 1:
                        if fail_mode == "timeout":
                            return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "HERDR_TIMEOUT", "message": "timed out"}}))
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "loading"}}))
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
                if args[:2] == ["agent", "get"]:
                    if counts["start"] < 2:
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "claude", "agent_status": "idle", "pane_id": "w:pP9"}}}), "")
                if args[:2] == ["agent", "prompt"]:
                    prompts.append(args[3])
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

            cur = ev_fin - 1
            for _ in range(2):
                step_r = Conductor(
                    st, HerdrClient(proj, runner=retry_runner), config_dir=self.root / "cfg_r9",
                    state_dir=self.root / f"st_r9_{fail_mode}", nudge_backoff_s=0.0, max_nudge_attempts=4,
                ).step(after_event_id=cur, auto_launch=True)
                cur = step_r["cursor"]
            self.assertEqual(counts["split"], 1)
            self.assertEqual(counts["start"], 2)
            # The 2-role builder task now also reaches the planner pane; the finish wake is delivered once.
            self.assertEqual(len([p for p in prompts if "run.ready_to_finish" in p]), 1)
            with st.read_tx() as conn:
                dlv = conn.execute("SELECT status, method FROM deliveries WHERE event_id = ?", (ev_fin,)).fetchone()
                self.assertEqual((dlv["status"], dlv["method"]), ("sent", "herdr_fallback"))

        # Hook-registered planner pane (no split provenance) still never receives agent start!
        proj_h = self.root / "proj_r9_hookp"
        proj_h.mkdir()
        st_h = DocketStore(proj_h)
        st_h.init_db()
        eng_h = DocketEngine(st_h)
        rh = eng_h.create_run("planner", title="HookP", goal="HookP", role_mode="2-role", planner_harness="claude")
        reg_hp = register_session_hook(st_h, role="planner", run_id=rh["run_id"], pane_id="w9:pUSER", harness_session_ref="nat-hp", state_dir=self.root / "st_hp")
        hook_starts = 0

        def hp_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal hook_starts
            args = argv[1:]
            if args[:2] == ["agent", "get"]:
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "start"]:
                hook_starts += 1
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        with st_h.read_tx() as conn:
            hp_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (reg_hp["session_id"],)).fetchone()
        hp_res = Conductor(st_h, HerdrClient(proj_h, runner=hp_runner), state_dir=self.root / "st_hp").ensure_session_pane(hp_row)
        self.assertFalse(hp_res["ready"])
        self.assertEqual(hook_starts, 0)

        # R8-2: Concurrent register_session_hook during pane split closes w:auto and keeps w:manual!
        proj_c = self.root / "proj_r9_conc"
        proj_c.mkdir()
        st_c = DocketStore(proj_c)
        st_c.init_db()
        eng_c = DocketEngine(st_c)
        rc = eng_c.create_run("planner", title="Conc", goal="Conc", role_mode="2-role", planner_harness="claude")
        reg_c = register_session_hook(st_c, role="planner", run_id=rc["run_id"], harness_session_ref="nat-c", state_dir=self.root / "st_c")
        with st_c.read_tx() as conn:
            c_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (reg_c["session_id"],)).fetchone()
        in_split_c = threading.Event()
        rel_split_c = threading.Event()
        closed_panes: list[str] = []

        def conc_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "split"]:
                in_split_c.set()
                rel_split_c.wait(timeout=3.0)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:auto"}}}), "")
            if args[:2] == ["pane", "close"]:
                closed_panes.append(args[2])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_c = Conductor(st_c, HerdrClient(proj_c, runner=conc_runner), state_dir=self.root / "st_c")
        out_c: list[dict[str, object]] = []
        tc = threading.Thread(target=lambda: out_c.append(cond_c.ensure_session_pane(c_row)))
        tc.start()
        try:
            self.assertTrue(in_split_c.wait(timeout=2.0))
            register_session_hook(st_c, session_id=reg_c["session_id"], pane_id="w:manual", harness_session_ref="nat-manual", state_dir=self.root / "st_c")
        finally:
            rel_split_c.set()
            tc.join(timeout=3.0)
        self.assertTrue(out_c and out_c[0].get("deferred"))
        self.assertIn("w:auto", closed_panes)
        with st_c.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = ?", (reg_c["session_id"],)).fetchone()["pane_id"], "w:manual")

    def test_round9_slow_relaunch_refresh_presend_gate_and_payload_sha(self) -> None:
        # R8-3 & R7-3: Slow relaunch refreshes delivery lease and preserves original payload SHA;
        # pre-send ownership check aborts if attempt was superseded!
        proj = self.root / "proj_r9_slow"
        proj.mkdir()
        st = DocketStore(proj)
        st.init_db()
        sb = CollabEngine(st).create_spawn_batch("planner", workers=[{"worker_name": "wslow", "harness": "codex", "brief": "Slow brief"}])
        ws_id = sb["spawns"][0]["session_id"]
        with st.read_tx() as conn:
            ev_ws = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? ORDER BY event_id DESC LIMIT 1", (sb["batch_id"],)).fetchone()["event_id"]
        sha_saved = st.put_blob("PRESERVED FULL PAYLOAD")
        with st.write_tx() as conn:
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_slow', ?, ?, 1, ?, 'launch_pending', 'pending', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (ev_ws, ws_id, sha_saved),
            )

        slow_prompts: list[str] = []
        started_ws = {"ok": False}

        def slow_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pS"}]}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pS"}}}), "")
            if args[:2] == ["agent", "start"]:
                started_ws["ok"] = True
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            if args[:2] == ["agent", "get"]:
                if not started_ws["ok"]:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:pS"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                slow_prompts.append(args[3])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_s1 = Conductor(st, HerdrClient(proj, runner=slow_runner), state_dir=self.root / "st_s1", nudge_backoff_s=0.0, max_nudge_attempts=4)
        # First verify pre-send gate aborts cleanly if delivery attempt changed before prompt_agent!
        cond_s1.step(after_event_id=ev_ws, auto_launch=True)
        self.assertEqual(len(slow_prompts), 1)
        self.assertTrue(slow_prompts[0].startswith("PRESERVED FULL PAYLOAD"))
        self.assertIn("ack-pickup --event", slow_prompts[0])
        with st.read_tx() as conn:
            dlv_s = conn.execute("SELECT payload_blob_sha256, status, attempt FROM deliveries WHERE delivery_id = 'dlv_slow'").fetchone()
            # The stored text gains its receipt line, so the blob is the preserved payload plus the receipt.
            resent = st.get_blob_text(dlv_s["payload_blob_sha256"])
            self.assertTrue(resent.startswith("PRESERVED FULL PAYLOAD") and "ack-pickup --event" in resent)
            self.assertNotEqual(dlv_s["payload_blob_sha256"], sha_saved)
            self.assertEqual((dlv_s["status"], dlv_s["attempt"]), ("sent", 2))

        # Now test pre-send gate: simulate attempt supersede right before prompt_agent -> 0 duplicate sends!
        with st.write_tx() as conn:
            conn.execute("UPDATE deliveries SET status = 'failed' WHERE delivery_id = 'dlv_slow'")
        gated_prompts = 0

        def gate_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal gated_prompts
            args = argv[1:]
            if args[:2] == ["agent", "get"]:
                # Supersede attempt before prompt_agent!
                with st.write_tx() as conn:
                    conn.execute("UPDATE deliveries SET attempt = 99 WHERE delivery_id = 'dlv_slow'")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:pS"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                gated_prompts += 1
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        Conductor(st, HerdrClient(proj, runner=gate_runner), state_dir=self.root / "st_s1", nudge_backoff_s=0.0, max_nudge_attempts=4).step(after_event_id=ev_ws, auto_launch=True)
        self.assertEqual(gated_prompts, 0)

    def test_round9_export_rollback_post_cancel_and_reaper_fencing(self) -> None:
        from docket_cli.common import cleanup_run_workdirs

        # R8-4: Failure during register_managed_checkout rolls back target to original backup cleanly!
        proj = self.root / "proj_r9_exp"
        proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        (proj / "app.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=proj, check=True)

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        run = eng.create_run("planner", title="R9E", goal="R9E", role_mode="2-role", repo_root=str(proj))
        eng.add_milestone("planner", run["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", run["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", run["run_id"], "M1", user_instruction="Go")
        exp1 = eng.export_milestone_checkout(run["run_id"], "M1", which="baseline")
        exp_dir = Path(exp1["checkout_path"])
        orig_rec = st.get_managed_checkout(run["run_id"], exp_dir.name)
        assert orig_rec is not None

        (proj / "app.py").write_text("v = 2\n", encoding="utf-8")
        cap2 = capture_tree(st, proj, scope=run["run_id"])
        with mock.patch.object(st, "register_managed_checkout", side_effect=RuntimeError("db write failed")):
            with self.assertRaises(RuntimeError):
                export_checkout(
                    st, inspect_repo(proj), cap2["tree_sha"], exp_dir, allow_managed_replace=True, scope=run["run_id"]
                )
        # Rolled back cleanly: app.py is back to v1 and DB record still matches!
        self.assertEqual((exp_dir / "app.py").read_text(encoding="utf-8"), "v = 1\n")
        self.assertEqual(st.get_managed_checkout(run["run_id"], exp_dir.name)["tree_sha"], orig_rec["tree_sha"])

        # Re-export & cancel_run both succeed cleanly after rollback; post-cancel export creates NO empty dirs!
        export_checkout(st, inspect_repo(proj), cap2["tree_sha"], exp_dir, allow_managed_replace=True, scope=run["run_id"])
        c_res = eng.cancel_run("planner", run["run_id"], reason="done", user_instruction="cancel")
        self.assertTrue(c_res["cleanup"]["removed_checkout"])
        self.assertFalse((st.data_root / "checkouts" / run["run_id"]).exists())
        self.assertFalse((st.data_root / "work" / run["run_id"]).exists())
        with self.assertRaises(DocketError) as ctx_na:
            export_checkout(
                st, inspect_repo(proj), cap2["tree_sha"], st.data_root / "checkouts" / run["run_id"] / "after-cancel",
                allow_managed_replace=True, scope=run["run_id"],
            )
        self.assertEqual(ctx_na.exception.code, "RUN_NOT_ACTIVE")
        self.assertFalse((st.data_root / "checkouts" / run["run_id"]).exists())
        self.assertFalse((st.data_root / "work" / run["run_id"]).exists())

        # Interrupted .docket-exp-* leftover is surfaced in cleanup errors
        chk_dir = st.data_root / "checkouts" / run["run_id"]
        exp_left = chk_dir / ".docket-exp-interrupted"
        exp_left.mkdir(parents=True)
        (exp_left / "tmp.txt").write_text("x", encoding="utf-8")
        c_exp_left = cleanup_run_workdirs(st.data_root, run["run_id"])
        self.assertTrue(any(".docket-exp-interrupted" in e for e in c_exp_left["errors"]))

        # R7-4: Late reaper success after another claim took over does NOT delete new reaper state or clear pane!
        run_r = eng.create_run("planner", title="ReapFence", goal="ReapFence", role_mode="2-role")
        with st.write_tx() as conn:
            conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, pane_id, generation, status, created_at, updated_at) VALUES ('ses_rf', 'run', ?, 'builder', 'b_rf', 'w9:pRF', 1, 'retired', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (run_r["run_id"],))

        def steal_reap_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            if argv[1:3] == ["pane", "close"]:
                # Simulate another reaper taking over reap_state:w9:pRF while close_pane was slow
                st.set_meta("reap_state:w9:pRF", json.dumps({"attempts": 1, "claim_holder": "other_reaper", "claim_expires_at": 9999999999.0, "error": "taken over"}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        Conductor(st, HerdrClient(proj, runner=steal_reap_runner), max_nudge_attempts=3)._reap_retired_worker_panes()
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = 'ses_rf'").fetchone()["pane_id"], "w9:pRF")
        self.assertIn("other_reaper", st.get_meta("reap_state:w9:pRF") or "")

    def test_round10_checkout_crash_recovery_replace_and_first_export(self) -> None:
        proj = self.root / "proj_r10_crash"
        proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        (proj / "app.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=proj, check=True)

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        # 1. Replace export killed via os._exit(9) after os.replace and before register_managed_checkout
        for mode in ("reexport", "cancel"):
            r = eng.create_run("planner", title=f"C-{mode}", goal="C", role_mode="2-role", repo_root=str(proj))
            eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
            (proj / "app.py").write_text("v = 1\n", encoding="utf-8")
            eng.draft_contract("planner", r["run_id"], "M1", summary="S", criteria=[_crit()], boundary_rows=_base_boundaries())
            eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
            b1 = eng.export_milestone_checkout(run_id=r["run_id"], milestone_ref="M1", which="baseline")
            b_path = Path(b1["checkout_path"])
            (proj / "app.py").write_text("v = 2\n", encoding="utf-8")
            cap2 = capture_tree(st, proj, scope=r["run_id"])
            script = (
                "import os, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(SKILL_DIR)!r})\n"
                "from docket_cli.storage import DocketStore\n"
                "from docket_cli.evidence import export_checkout, inspect_repo\n"
                f"st = DocketStore(Path({str(proj)!r}))\n"
                "st.register_managed_checkout = lambda *a, **k: os._exit(9)\n"
                f"export_checkout(st, inspect_repo(Path({str(proj)!r})), {cap2['tree_sha']!r}, Path({str(b_path)!r}), allow_managed_replace=True, scope={r['run_id']!r})\n"
            )
            env = {**os.environ, "PYTHONPYCACHEPREFIX": str(self.root / "pyc")}
            proc = subprocess.run([sys.executable, "-B", "-c", script], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, -9 if os.name != "nt" and proc.returncode < 0 else proc.returncode, proc.stderr)
            self.assertEqual(proc.returncode, 9, proc.stderr)
            self.assertEqual((b_path / "app.py").read_text(encoding="utf-8"), "v = 2\n")
            if mode == "reexport":
                export_checkout(st, inspect_repo(proj), cap2["tree_sha"], b_path, allow_managed_replace=True, scope=r["run_id"])
                self.assertEqual((b_path / "app.py").read_text(encoding="utf-8"), "v = 2\n")
                self.assertEqual(st.get_managed_checkout(r["run_id"], b_path.name)["tree_sha"], cap2["tree_sha"])
                self.assertEqual(eng.cancel_run("planner", r["run_id"], reason="done", user_instruction="x")["cleanup"]["removed_checkout"], True)
                self.assertFalse(b_path.exists())
            else:
                cr = eng.cancel_run("planner", r["run_id"], reason="done", user_instruction="x")
                self.assertTrue(cr["cleanup"]["removed_checkout"])
                self.assertEqual(cr["cleanup"]["errors"], [])
                self.assertFalse((st.data_root / "checkouts" / r["run_id"]).exists())

        # 2. First export killed via os._exit(9) after os.replace and before register_managed_checkout
        r_first = eng.create_run("planner", title="First", goal="First", role_mode="2-role", repo_root=str(proj))
        cap_f = capture_tree(st, proj, scope=r_first["run_id"])
        f_path = st.data_root / "checkouts" / r_first["run_id"] / "M1-r0-baseline"
        f_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(SKILL_DIR)!r})\n"
            "from docket_cli.storage import DocketStore\n"
            "from docket_cli.evidence import export_checkout, inspect_repo\n"
            f"st = DocketStore(Path({str(proj)!r}))\n"
            "st.register_managed_checkout = lambda *a, **k: os._exit(9)\n"
            f"export_checkout(st, inspect_repo(Path({str(proj)!r})), {cap_f['tree_sha']!r}, Path({str(f_path)!r}), allow_managed_replace=True, scope={r_first['run_id']!r})\n"
        )
        proc_f = subprocess.run([sys.executable, "-B", "-c", f_script], env={**os.environ, "PYTHONPYCACHEPREFIX": str(self.root / "pyc")}, capture_output=True, text=True)
        self.assertEqual(proc_f.returncode, 9, proc_f.stderr)
        self.assertTrue(f_path.is_dir())
        export_checkout(st, inspect_repo(proj), cap_f["tree_sha"], f_path, allow_managed_replace=True, scope=r_first["run_id"])
        c_f = eng.cancel_run("planner", r_first["run_id"], reason="done", user_instruction="x")
        self.assertTrue(c_f["cleanup"]["removed_checkout"])
        self.assertFalse(f_path.exists())

        # 3. KeyboardInterrupt AFTER register_managed_checkout commits keeps new tree & cleans backup
        r_kb = eng.create_run("planner", title="KB", goal="KB", role_mode="2-role", repo_root=str(proj))
        (proj / "app.py").write_text("v = 1\n", encoding="utf-8")
        cap_k1 = capture_tree(st, proj, scope=r_kb["run_id"])
        kb_path = st.data_root / "checkouts" / r_kb["run_id"] / "baseline"
        export_checkout(st, inspect_repo(proj), cap_k1["tree_sha"], kb_path, allow_managed_replace=True, scope=r_kb["run_id"])
        (proj / "app.py").write_text("v = 3\n", encoding="utf-8")
        cap_k2 = capture_tree(st, proj, scope=r_kb["run_id"])
        orig_reg = st.register_managed_checkout

        def commit_then_kb(*args: object, **kwargs: object) -> None:
            orig_reg(*args, **kwargs)  # type: ignore[arg-type]
            raise KeyboardInterrupt()

        with mock.patch.object(st, "register_managed_checkout", side_effect=commit_then_kb):
            with self.assertRaises(KeyboardInterrupt):
                export_checkout(st, inspect_repo(proj), cap_k2["tree_sha"], kb_path, allow_managed_replace=True, scope=r_kb["run_id"])
        self.assertEqual((kb_path / "app.py").read_text(encoding="utf-8"), "v = 3\n")
        self.assertEqual(st.get_managed_checkout(r_kb["run_id"], kb_path.name)["tree_sha"], cap_k2["tree_sha"])
        export_checkout(st, inspect_repo(proj), cap_k2["tree_sha"], kb_path, allow_managed_replace=True, scope=r_kb["run_id"])

    def test_round10_checkout_rollback_preserves_unrelated_dir_and_cancel_mid_stage(self) -> None:
        from docket_cli.common import cleanup_run_workdirs

        proj = self.root / "proj_r10_rb"
        proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        (proj / "app.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=proj, check=True)

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="RB", goal="RB", role_mode="2-role", repo_root=str(proj))
        cap1 = capture_tree(st, proj, scope=r["run_id"])
        t_dir = st.data_root / "checkouts" / r["run_id"] / "baseline"
        export_checkout(st, inspect_repo(proj), cap1["tree_sha"], t_dir, allow_managed_replace=True, scope=r["run_id"])

        # R9-2: Swapping an unrelated dir at t_dir right before registration failure must preserve it
        moved_new = self.root / "moved_new"

        def swap_during_reg(*_args: object, **_kwargs: object) -> None:
            shutil.move(str(t_dir), str(moved_new))
            t_dir.mkdir(parents=True)
            (t_dir / "user_notes.txt").write_text("keep me", encoding="utf-8")
            raise RuntimeError("db err")

        with mock.patch.object(st, "register_managed_checkout", side_effect=swap_during_reg):
            with self.assertRaises(RuntimeError):
                export_checkout(st, inspect_repo(proj), cap1["tree_sha"], t_dir, allow_managed_replace=True, scope=r["run_id"])
        self.assertEqual((t_dir / "user_notes.txt").read_text(encoding="utf-8"), "keep me")
        # Recorded checkout failing ownership check surfaces non-empty error on cleanup
        c_err = cleanup_run_workdirs(
            st.data_root, r["run_id"],
            load_managed_records=lambda: st.get_managed_checkouts(r["run_id"]),
        )
        self.assertTrue(any("ownership verification" in e for e in c_err["errors"]))
        self.assertTrue((t_dir / "user_notes.txt").exists())

        # R9-6: Cancelling run mid-staging blocks publication
        r2 = eng.create_run("planner", title="MidStage", goal="MidStage", role_mode="2-role", repo_root=str(proj))
        cap2 = capture_tree(st, proj, scope=r2["run_id"])
        t2_dir = st.data_root / "checkouts" / r2["run_id"] / "baseline"
        from docket_cli import evidence as ev_mod
        orig_run_git = ev_mod._run_git

        def cancel_on_chk(repo_p: Path, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
            res = orig_run_git(repo_p, *args, **kwargs)  # type: ignore[arg-type]
            if args and args[0] == "checkout-index":
                with st.write_tx() as conn:
                    conn.execute("UPDATE runs SET status = 'cancelled' WHERE run_id = ?", (r2["run_id"],))
            return res

        with mock.patch("docket_cli.evidence._run_git", side_effect=cancel_on_chk):
            with self.assertRaises(DocketError) as ctx_mid:
                export_checkout(st, inspect_repo(proj), cap2["tree_sha"], t2_dir, allow_managed_replace=True, scope=r2["run_id"])
        self.assertEqual(ctx_mid.exception.code, "RUN_NOT_ACTIVE")
        self.assertFalse(t2_dir.exists())

    def test_round10_registration_races_before_start_during_start_and_post_activation(self) -> None:
        from docket_cli.wakes import hook_roots_dir
        for race_point in ("before_start", "during_start", "post_activation"):
            proj = self.root / f"proj_r10_reg_{race_point}"
            proj.mkdir()
            st = DocketStore(proj)
            st.init_db()
            st_dir = self.root / f"st_r10_{race_point}"
            eng = DocketEngine(st)
            r = eng.create_run("planner", title=f"Reg-{race_point}", goal="G", role_mode="2-role", planner_harness="claude")
            reg = register_session_hook(st, role="planner", run_id=r["run_id"], harness_session_ref="nat-init", state_dir=st_dir)
            sid = reg["session_id"]
            with st.read_tx() as conn:
                ses_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
            closed: list[str] = []
            started: list[str] = []

            def race_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
                args = argv[1:]
                if args[:2] == ["tab", "list"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
                if args[:2] == ["tab", "create"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
                if args[:2] == ["pane", "split"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:auto"}}}), "")
                if args[:2] == ["pane", "close"]:
                    closed.append(args[2])
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
                if args[:2] == ["agent", "get"]:
                    if race_point == "before_start" and started == [] and args[2].startswith("planner-"):
                        register_session_hook(st, session_id=sid, pane_id="w:manual", harness_session_ref="native-manual", state_dir=st_dir)
                        return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                    if started:
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "claude", "agent_status": "idle", "pane_id": "w:auto", "agent_session": "native-auto"}}}), "")
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                if args[:2] == ["agent", "start"]:
                    started.append(args[2])
                    if race_point == "during_start":
                        register_session_hook(st, session_id=sid, pane_id="w:manual", harness_session_ref="native-manual", state_dir=st_dir)
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

            cond = Conductor(st, HerdrClient(proj, runner=race_runner), state_dir=st_dir)
            if race_point == "post_activation":
                orig_reg = register_session_hook

                def hook_after_act(*args: object, **kwargs: object) -> dict[str, object]:
                    if kwargs.get("expected_pane_id") == "w:auto":
                        orig_reg(st, session_id=sid, pane_id="w:manual", harness_session_ref="native-manual", state_dir=st_dir)
                    return orig_reg(*args, **kwargs)  # type: ignore[arg-type]

                with mock.patch("docket_cli.conductor.register_session_hook", side_effect=hook_after_act):
                    out = cond.ensure_session_pane(ses_row)
            else:
                out = cond.ensure_session_pane(ses_row)

            self.assertTrue(out.get("deferred"), out)
            self.assertIn("w:auto", closed)
            if race_point == "before_start":
                self.assertEqual(started, [])
            with st.read_tx() as conn:
                fin = conn.execute("SELECT pane_id, harness_session_ref FROM sessions WHERE session_id = ?", (sid,)).fetchone()
                self.assertEqual(fin["pane_id"], "w:manual")
                self.assertEqual(fin["harness_session_ref"], "native-manual")
            self.assertTrue((hook_roots_dir(st_dir) / "native-manual.json").is_file())
            self.assertFalse((hook_roots_dir(st_dir) / "native-auto.json").exists())

    def test_round10_vanished_docket_planner_pane_reaper_cas_and_nonvacuous_presend_gate(self) -> None:
        # R9-4: Vanished Docket-split planner pane is cleared via pane list and recovered via fresh split!
        proj = self.root / "proj_r10_vanish"
        proj.mkdir()
        st = DocketStore(proj)
        st.init_db()
        st_dir = self.root / "st_r10_v"
        eng = DocketEngine(st)
        r = eng.create_run("planner", title="Van", goal="Van", role_mode="2-role", planner_harness="claude")
        eng.add_milestone("planner", r["run_id"], code="M1", title="M1")
        eng.draft_contract("planner", r["run_id"], "M1", summary="S1", criteria=[_crit()], boundary_rows=_base_boundaries())
        eng.freeze_contract("planner", r["run_id"], "M1", user_instruction="Go")
        eng.submit_round("builder", r["run_id"], "M1", summary="OK")
        eng.decide_round("reviewer", r["run_id"], "M1", verdict="approve", summary="OK", probe_note="OK")
        reg = register_session_hook(st, role="planner", run_id=r["run_id"], harness_session_ref="nat-v", state_dir=st_dir)
        with st.write_tx() as conn:
            ev_fin = st.emit_event(conn, "run", r["run_id"], "run.ready_to_finish", target_role="planner")

        state_v = {"splits": 0, "vanish": False}
        prompts_v: list[str] = []

        def van_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                panes = [{"pane_id": "w:pNEW"}] if state_v["vanish"] else [{"pane_id": "w:pOLD"}]
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": panes}}), "")
            if args[:2] == ["pane", "split"]:
                state_v["splits"] += 1
                pid = "w:pOLD" if state_v["splits"] == 1 else "w:pNEW"
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": pid}}}), "")
            if args[:2] == ["agent", "start"]:
                if not state_v["vanish"]:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "boot"}}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            if args[:2] == ["agent", "get"]:
                if state_v["vanish"] and state_v["splits"] >= 2:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "claude", "agent_status": "idle", "pane_id": "w:pNEW"}}}), "")
                return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
            if args[:2] == ["agent", "prompt"]:
                prompts_v.append(args[3])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond_v = Conductor(st, HerdrClient(proj, runner=van_runner), state_dir=st_dir, nudge_backoff_s=0.0, max_nudge_attempts=4)
        cond_v.step(after_event_id=ev_fin - 1, auto_launch=True)  # splits w:pOLD and fails start
        state_v["vanish"] = True
        cond_v.step(after_event_id=ev_fin - 1, auto_launch=True)  # clears vanished w:pOLD, splits w:pNEW, prompts!
        self.assertEqual(state_v["splits"], 2)
        self.assertEqual(len(prompts_v), 1)
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = ?", (reg["session_id"],)).fetchone()["pane_id"], "w:pNEW")

        # R9-5: Capped reaper reconciliation does not clobber newer schema_meta state!
        with st.write_tx() as conn:
            conn.execute("INSERT INTO sessions (session_id, workflow_kind, workflow_id, role, agent_name, pane_id, generation, status, created_at, updated_at) VALUES ('ses_r95', 'run', ?, 'builder', 'b95', 'w9:p95', 1, 'retired', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')", (r["run_id"],))
        st.set_meta("reap_state:w9:p95", json.dumps({"attempts": 2, "next_retry_at": 0.0, "error": "err", "claim_holder": "", "claim_expires_at": 0.0}))

        def r95_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            if argv[1:3] == ["pane", "list"]:
                st.set_meta("reap_state:w9:p95", json.dumps({"attempts": 2, "next_retry_at": 9999999999.0, "error": "newer", "claim_holder": "", "claim_expires_at": 0.0}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": []}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        Conductor(st, HerdrClient(proj, runner=r95_runner), max_nudge_attempts=2)._reap_retired_worker_panes()
        with st.read_tx() as conn:
            self.assertEqual(conn.execute("SELECT pane_id FROM sessions WHERE session_id = 'ses_r95'").fetchone()["pane_id"], "w9:p95")
        self.assertIn("newer", st.get_meta("reap_state:w9:p95") or "")

        # Non-vacuous R8-3 pre-send gate: bump attempt AFTER claim during post-launch probe #4 -> 0 prompts sent!
        proj_g = self.root / "proj_r10_gate"
        proj_g.mkdir()
        st_g = DocketStore(proj_g)
        st_g.init_db()
        sb_g = CollabEngine(st_g).create_spawn_batch("planner", workers=[{"worker_name": "wgate", "harness": "codex", "brief": "Gate"}])
        wg_id = sb_g["spawns"][0]["session_id"]
        with st_g.read_tx() as conn:
            ev_g = conn.execute("SELECT event_id FROM events WHERE workflow_id = ? ORDER BY event_id DESC LIMIT 1", (sb_g["batch_id"],)).fetchone()["event_id"]
        sha_g = st_g.put_blob("Gate brief")
        with st_g.write_tx() as conn:
            conn.execute(
                "INSERT INTO deliveries (delivery_id, event_id, session_id, generation, payload_blob_sha256, method, status, attempt, created_at, updated_at) VALUES ('dlv_gate', ?, ?, 1, ?, 'launch_pending', 'pending', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (ev_g, wg_id, sha_g),
            )
        get_count = 0
        started_g = {"ok": False}
        prompts_g = 0

        def post_claim_gate_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal get_count, prompts_g
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tab": {"tab_id": "t"}, "root_pane": {"pane_id": "w:p0"}}}), "")
            if args[:2] == ["pane", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": [{"pane_id": "w:pG"}]}}), "")
            if args[:2] == ["pane", "split"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": "w:pG"}}}), "")
            if args[:2] == ["agent", "start"]:
                started_g["ok"] = True
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            if args[:2] == ["agent", "get"]:
                get_count += 1
                if not started_g["ok"]:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}))
                if get_count >= 4:
                    with st_g.write_tx() as conn:
                        conn.execute("UPDATE deliveries SET attempt = 99 WHERE delivery_id = 'dlv_gate'")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": "idle", "pane_id": "w:pG"}}}), "")
            if args[:2] == ["agent", "prompt"]:
                prompts_g += 1
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        Conductor(st_g, HerdrClient(proj_g, runner=post_claim_gate_runner), state_dir=self.root / "st_g", nudge_backoff_s=0.0, max_nudge_attempts=4).step(after_event_id=ev_g, auto_launch=True)
        self.assertEqual(prompts_g, 0)

    def test_conductor_early_exit_blocked_retry_and_2role_no_builder_split(self) -> None:
        from docket_cli.conductor import Conductor
        from docket_cli.herdr import HerdrClient

        # 1. Bound pane blocked on startup reports AGENT_BLOCKED across steps, and delivers immediately when unblocked
        proj = self.root / "proj_blk_retry"
        proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj, check=True)

        st = DocketStore(proj)
        st.init_db()
        eng = DocketEngine(st)
        run = eng.create_run(
            "planner",
            title="SmokeBlk",
            goal="Goal",
            role_mode="2-role",
            repo_root=str(proj),
            planner_harness="claude",
            planner_model="claude-opus-5-5",
            reviewer_harness="codex",
            reviewer_model="gpt-6.2-sol",
        )
        eng.add_milestone("planner", run["run_id"], code="M01", title="M1")
        eng.draft_contract(
            "planner",
            run["run_id"],
            "M01",
            summary="S",
            criteria=[_crit()],
            boundary_rows=_base_boundaries(),
        )
        eng.freeze_contract("planner", run["run_id"], "M01", user_instruction="Go")
        (proj / "app.py").write_text("x = 2\n", encoding="utf-8")
        sub = eng.submit_round(
            "builder",
            run["run_id"],
            "M01",
            summary="Changed x=2",
            capture_git=True, empty_delta_note="unchanged legacy fixture",
            run_verify=False,
        )

        # Builder in 2-role with no bound planner pane NEVER launches a duplicate builder pane!
        reviewer_state = {"started": False, "trusted": False, "status": "blocked"}
        prompts_seen: list[tuple[str, str]] = []
        split_panes: list[str] = []

        def blk_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w1:p0"}}}), ""
                )
            if args[:2] == ["pane", "list"]:
                panes = [{"pane_id": p} for p in split_panes]
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": panes}}), "")
            if args[:2] == ["pane", "split"]:
                pid = f"w1:p{len(split_panes) + 1}"
                split_panes.append(pid)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": pid}}}), "")
            if args[:2] == ["agent", "start"]:
                if "--kind" in args and args[args.index("--kind") + 1] == "claude":
                    raise AssertionError("2-role builder must not auto-launch a separate pane")
                reviewer_state["started"] = True
                return subprocess.CompletedProcess(
                    argv, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "blocked during startup"}})
                )
            if args[:2] == ["agent", "get"]:
                if not reviewer_state["started"]:
                    return subprocess.CompletedProcess(
                        argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}})
                    )
                st_str = "idle" if reviewer_state["trusted"] else reviewer_state["status"]
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"result": {"agent": {"agent": "codex", "agent_status": st_str, "pane_id": "w1:p1"}}}), ""
                )
            if args[:2] == ["agent", "prompt"]:
                prompts_seen.append((args[2], args[3]))
                reviewer_state["status"] = "working"
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        cond = Conductor(st, HerdrClient(proj, runner=blk_runner), state_dir=self.root / "st_blk_retry", nudge_backoff_s=60.0)
        # run_loop(timeout=30, max_steps=0) exits immediately with stop_reason='blocked' on trust prompt!
        loop_blk = cond.run_loop(after_event_id=0, max_steps=0, timeout=30.0, poll_interval=0.01)
        self.assertEqual(loop_blk["stop_reason"], "blocked")
        self.assertEqual(split_panes, ["w1:p1"])
        self.assertEqual(len(prompts_seen), 0)

        # Follow-up step while still blocked surfaces AGENT_BLOCKED
        step2 = cond.step(after_event_id=loop_blk["cursor"])
        self.assertTrue(any(b.get("code") == "AGENT_BLOCKED" and b.get("pane_id") == "w1:p1" for b in step2["blocked"]))
        self.assertEqual(len(prompts_seen), 0)

        # Trust confirmed -> immediate delivery on next step without waiting 60s nudge_backoff_s!
        reviewer_state["trusted"] = True
        step3 = cond.step(after_event_id=step2["cursor"])
        self.assertEqual(len(prompts_seen), 1)
        self.assertEqual(step3["blocked"], [])

        rev = eng.decide_round(
            "reviewer",
            run["run_id"],
            "M01",
            verdict="approve",
            probe_note="Verified",
            summary="LGTM",
            evidence_sha256=sub["evidence_sha256"],
            expected_revision=sub["revision"],
        )
        self.assertEqual(rev["milestone_status"], "approved")
        loop_done = cond.run_loop(after_event_id=step3["cursor"], max_steps=0, timeout=30.0, poll_interval=0.01)
        self.assertEqual(loop_done["stop_reason"], "planner_turn")
        ev_types = {e["event_type"] for e in loop_done["planner_events"]}
        self.assertTrue("round.approved" in ev_types or "run.ready_to_finish" in ev_types)
        eng.finish_run("planner", run["run_id"], integration_override=True, user_instruction="Legacy test: integration is not under test")
        cond.step(after_event_id=loop_done["cursor"], auto_launch=False)
        with st.read_tx() as conn:
            rev_row = conn.execute("SELECT pane_id, status FROM sessions WHERE session_id = (SELECT session_id FROM sessions WHERE workflow_id = ? AND role = 'reviewer' LIMIT 1)", (run["run_id"],)).fetchone()
            self.assertEqual(rev_row["status"], "closed")
            self.assertIsNone(rev_row["pane_id"])

        # 4. In 2-role mode, round.changes_requested returns planner_turn without splitting a builder pane!
        proj2 = self.root / "proj_2role_chg"
        proj2.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj2, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj2, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj2, check=True)
        (proj2 / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=proj2, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj2, check=True)
        st2 = DocketStore(proj2)
        st2.init_db()
        eng2 = DocketEngine(st2)
        r2 = eng2.create_run("planner", title="Chg", goal="G", role_mode="2-role", repo_root=str(proj2), reviewer_harness="codex", reviewer_model="gpt-6.2-sol")
        eng2.add_milestone("planner", r2["run_id"], code="M01", title="M1")
        crit2 = _crit()
        eng2.draft_contract("planner", r2["run_id"], "M01", summary="S", criteria=[crit2], boundary_rows=_base_boundaries())
        eng2.freeze_contract("planner", r2["run_id"], "M01", user_instruction="Go")
        (proj2 / "app.py").write_text("x = 2\n", encoding="utf-8")
        sub2 = eng2.submit_round("builder", r2["run_id"], "M01", summary="Try 1", capture_git=True, empty_delta_note="unchanged legacy fixture", run_verify=False)
        eng2.decide_round(
            "reviewer",
            r2["run_id"],
            "M01",
            verdict="changes_requested",
            probe_note="Need check",
            summary="Fix it",
            findings=[{"code": "F1", "bucket": "in_scope_defect", "scenario": "fixture scenario", "impact": "fixture impact", "criterion_id": crit2["criterion_id"], "title": "Fix", "observation": "Fix"}],
            evidence_sha256=sub2["evidence_sha256"],
            expected_revision=sub2["revision"],
        )
        splits2: list[str] = []

        def no_split_runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
            if argv[1:3] == ["pane", "split"]:
                splits2.append("split")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": [], "panes": []}}), "")

        cond2 = Conductor(st2, HerdrClient(proj2, runner=no_split_runner), state_dir=self.root / "st_2role_chg")
        loop_chg = cond2.run_loop(after_event_id=0, max_steps=0, timeout=30.0, poll_interval=0.01)
        self.assertEqual(loop_chg["stop_reason"], "planner_turn")
        self.assertEqual(splits2, [])
        self.assertTrue(any(e["event_type"] == "round.changes_requested" for e in loop_chg["planner_events"]))

    def test_capture_tree_when_docket_dir_is_gitignored(self) -> None:
        proj = self.root / "proj_gitignored_docket"
        proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.email", "t@e.st"], cwd=proj, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
        (proj / ".gitignore").write_text(".docket/\n__pycache__/\n", encoding="utf-8")
        (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
        (proj / ".docket").mkdir()
        (proj / ".docket" / "tracked.txt").write_text("legacy\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore", "app.py"], cwd=proj, check=True)
        subprocess.run(["git", "add", "-f", ".docket/tracked.txt"], cwd=proj, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj, check=True)

        st = DocketStore(proj)
        st.init_db()
        (proj / ".docket" / "untracked.txt").write_text("temp\n", encoding="utf-8")
        (proj / "app.py").write_text("x = 2\n", encoding="utf-8")
        (proj / "new_file.py").write_text("y = 3\n", encoding="utf-8")

        cap = capture_tree(st, proj, scope="run_gitign")
        listed = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", cap["tree_sha"]],
            cwd=proj,
            env={**os.environ, "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(st.git_objects_dir)},
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        self.assertIn("app.py", listed)
        self.assertIn("new_file.py", listed)
        self.assertIn(".gitignore", listed)
        self.assertFalse(any(p == ".docket" or p.startswith(".docket/") for p in listed))


if __name__ == "__main__":
    unittest.main()
