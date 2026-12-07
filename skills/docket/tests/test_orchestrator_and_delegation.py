"""Tests for standalone spawn/discuss notifications, delegated 2-role runs, and the FirstMate orchestrator hub."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
WAKE_SH = SKILL_DIR / "hooks" / "wake.sh"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from docket_cli.collab import CollabEngine
from docket_cli.conductor import Conductor
from docket_cli.engine import DocketEngine
from docket_cli.errors import AuthError
from docket_cli.herdr import HerdrClient
from docket_cli.orchestrator import OrchestratorHub
from docket_cli.prompts import get_help_text
from docket_cli.storage import DocketStore
from docket_cli.wakes import ack_pickup


def _ts_after(iso_ts: str, seconds: int) -> str:
    base = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    return (base + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _claude_user(text: str, ts: str) -> dict:
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}


def _base_boundaries() -> list[dict]:
    return [
        {
            "entry_point": "api.handle",
            "state_read": "state.db",
            "write_side_effect": "update row",
            "overlapping_actor": "none",
            "distinguishing_check": "unit test",
            "paths": ["app.py"],
            "trigger_facts": {
                "shared_durable_state": {"answer": "no", "citation": "app.py:1"},
                "retry_across_commit_and_io": {"answer": "no", "citation": "app.py:2"},
                "unproven_native_integration": {"answer": "no", "citation": "app.py:3"},
                "unclear_boundaries": {"answer": "no", "citation": "app.py:4"},
            },
        }
    ]


class InteractiveFakeHerdr:
    """Fake Herdr runner supporting pre-existing user panes, agent states, splits, and pane run."""

    def __init__(self, *, pane_states: dict[str, tuple[str, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.prompts: list[tuple[str, str]] = []
        self.pane_runs: list[tuple[str, list[str]]] = []
        self.closed_panes: list[str] = []
        self.pane_envs: dict[str, dict[str, str]] = {}
        self.pane_states: dict[str, tuple[str, str]] = dict(pane_states or {})
        self.agent_to_pane: dict[str, str] = {}
        self.agent_sessions: dict[str, str] = {}
        self.pane_counter = 10

    def set_pane_state(self, pane_id: str, status: str) -> None:
        ref = self.pane_states.get(pane_id, (f"native-{pane_id}", status))[0]
        self.pane_states[pane_id] = (ref, status)

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        args = argv[1:]
        if args[:2] == ["tab", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
        if args[:2] == ["tab", "create"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w9:p0"}}}),
                "",
            )
        if args[:2] == ["pane", "list"]:
            panes = [{"pane_id": p, "tab_id": "t1"} for p in sorted(self.pane_states)]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"panes": panes}}), "")
        if args[:2] == ["pane", "split"]:
            self.pane_counter += 1
            pid = f"w9:p{self.pane_counter}"
            env_map: dict[str, str] = {}
            i = 0
            while i < len(args):
                if args[i] == "--env" and i + 1 < len(args):
                    k, _, v = args[i + 1].partition("=")
                    env_map[k] = v
                    i += 2
                    continue
                i += 1
            self.pane_envs[pid] = env_map
            self.pane_states[pid] = (f"native-{pid}", "idle")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": pid}}}), "")
        if args[:2] == ["pane", "run"]:
            pid = args[2]
            self.pane_runs.append((pid, list(args[3:])))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["pane", "close"]:
            pid = args[2]
            self.closed_panes.append(pid)
            self.pane_states.pop(pid, None)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["agent", "start"]:
            name = args[2]
            pid = args[args.index("--pane") + 1]
            self.agent_to_pane[name] = pid
            self.agent_sessions[name] = f"native-{name}"
            self.pane_states[pid] = (f"native-{name}", "idle")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["agent", "get"]:
            target = args[2]
            pid = self.agent_to_pane.get(target, target)
            if pid not in self.pane_states:
                return subprocess.CompletedProcess(
                    argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}})
                )
            ref, st = self.pane_states[pid]
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "result": {
                            "agent": {
                                "agent": target,
                                "pane_id": pid,
                                "agent_status": st,
                                "agent_session": self.agent_sessions.get(target, ref),
                            }
                        }
                    }
                ),
                "",
            )
        if args[:2] == ["agent", "prompt"]:
            target, text = args[2], args[3]
            pid = self.agent_to_pane.get(target, target)
            if pid not in self.pane_states:
                return subprocess.CompletedProcess(
                    argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}})
                )
            self.prompts.append((pid, text))
            ref, _ = self.pane_states[pid]
            self.pane_states[pid] = (ref, "working")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")


class OrchestratorAndDelegationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.cfg_dir = self.root / "cfg"
        self.claude_dir = self.root / "claude"
        self.pycache = self.root / "pycache"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cli(self, *args: str, env_extra: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        for k in ("DOCKET_SESSION_ID", "DOCKET_ROLE", "DOCKET_CALLER", "DOCKET_ORCHESTRATOR_ID", "HERDR_PANE_ID",
                  "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"):
            env.pop(k, None)
        env["DOCKET_STATE_DIR"] = str(self.state_dir)
        env["DOCKET_CONFIG_DIR"] = str(self.cfg_dir)
        env["CLAUDE_CONFIG_DIR"] = str(self.claude_dir)
        env["PYTHONPYCACHEPREFIX"] = str(self.pycache)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run([str(BIN_DOCKET), *args], capture_output=True, text=True, env=env, check=False)
        if check and proc.returncode != 0:
            self.fail(f"CLI failed ({proc.returncode}): {args}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc

    def _run_wake_sh(self, payload: dict, *, cwd: Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        for k in ("DOCKET_SESSION_ID", "DOCKET_ROLE", "DOCKET_CALLER", "DOCKET_ORCHESTRATOR_ID", "HERDR_PANE_ID",
                  "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"):
            env.pop(k, None)
        env["DOCKET_STATE_DIR"] = str(self.state_dir)
        env["DOCKET_CONFIG_DIR"] = str(self.cfg_dir)
        env["DOCKET_WATCH_TIMEOUT"] = "0.1"
        env["PYTHONPYCACHEPREFIX"] = str(self.pycache)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            ["bash", str(WAKE_SH)],
            cwd=str(cwd),
            env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )

    def _make_transcript(self, session_ref: str) -> Path:
        path = self.claude_dir / "projects" / "-proj" / f"{session_ref}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        return path

    # ------------------------------------------------------------------
    # Bug #2: Standalone spawn completion notifies spawning Claude session
    # ------------------------------------------------------------------

    def test_standalone_spawn_notifies_creator_via_conductor_and_stop_hook(self) -> None:
        proj = self.root / "pr_repo"
        proj.mkdir()
        self._cli("init", "--project", str(proj))

        workers_file = self.root / "pr_reviewers.json"
        workers_file.write_text(
            json.dumps(
                [
                    {"worker_name": "sol-reviewer", "harness": "codex", "model": "gpt-6.2-sol", "brief": "Review PR #42"},
                    {"worker_name": "neon-reviewer", "harness": "agy", "model": "gemini-4-neon", "brief": "Review PR #42"},
                ]
            ),
            encoding="utf-8",
        )
        creator_env = {"HERDR_PANE_ID": "w1:p1", "CLAUDE_CODE_SESSION_ID": "claude-pr-session-1"}
        created = json.loads(
            self._cli(
                "spawn", "create",
                "--project", str(proj),
                "--workers-json", f"@{workers_file}",
                "--wake", "all",
                "--max-parallel", "2",
                "--json",
                env_extra=creator_env,
            ).stdout
        )
        batch_id = created["batch_id"]
        creator_sid = created["creator_session_id"]
        self.assertTrue(creator_sid)
        sp1, sp2 = created["spawns"][0]["spawn_id"], created["spawns"][1]["spawn_id"]

        store = DocketStore(proj)
        fake = InteractiveFakeHerdr(pane_states={"w1:p1": ("claude-pr-session-1", "working")})
        cond = Conductor(store, HerdrClient(proj, runner=fake), config_dir=self.cfg_dir, state_dir=self.state_dir)

        # Step 1 launches both Sol and Neon panes
        res1 = cond.step(after_event_id=0)
        self.assertEqual(len(res1["launched"]), 2)
        self.assertEqual([p for p, _ in fake.prompts if p == "w1:p1"], [])

        # Sol completes -> wake_mode=all means creator is NOT woken yet
        self._cli("spawn", "complete", "--project", str(proj), "--caller", "spawn_worker",
                  "--spawn", sp1, "--summary", "Sol found 1 race condition", "--result", "Details from Sol")
        res2 = cond.step(after_event_id=res1["cursor"])
        self.assertEqual([p for p, _ in fake.prompts if p == "w1:p1"], [])

        # Neon completes -> batch_done fires! While w1:p1 is busy ('working'), Conductor holds off (never interrupts)
        self._cli("spawn", "complete", "--project", str(proj), "--caller", "spawn_worker",
                  "--spawn", sp2, "--summary", "Neon found 1 missing null check", "--result", "Details from Neon")
        res3 = cond.step(after_event_id=res2["cursor"])
        self.assertEqual([p for p, _ in fake.prompts if p == "w1:p1"], [])

        # Once w1:p1 goes idle, Conductor delivers the combined completion prompt directly into w1:p1
        fake.set_pane_state("w1:p1", "idle")
        res4 = cond.step(after_event_id=res3["cursor"])
        w1_prompts = [txt for p, txt in fake.prompts if p == "w1:p1"]
        self.assertEqual(len(w1_prompts), 1)
        self.assertIn(batch_id, w1_prompts[0])
        self.assertIn("Sol found 1 race condition", w1_prompts[0])
        self.assertIn("Neon found 1 missing null check", w1_prompts[0])
        self.assertIn("spawn show --batch", w1_prompts[0])
        self.assertEqual(len(res4["deliveries"]), 1)

        # Also test Stop-hook path on a second standalone batch (before Conductor delivers)
        created2 = json.loads(
            self._cli(
                "spawn", "create",
                "--project", str(proj),
                "--workers-json", f"@{workers_file}",
                "--wake", "all",
                "--json",
                env_extra=creator_env,
            ).stdout
        )
        for sp in created2["spawns"]:
            self._cli("spawn", "complete", "--project", str(proj), "--caller", "spawn_worker",
                      "--spawn", sp["spawn_id"], "--summary", f"Done {sp['worker_name']}")

        # Ack batch 1 first so Stop hook focuses on batch 2
        ack_pickup(store, delivery_id=res4["deliveries"][0]["delivery_id"], session_id=creator_sid, generation=1)
        outside = self.root / "outside"
        outside.mkdir()
        hook = self._run_wake_sh({"session_id": "claude-pr-session-1"}, cwd=outside)
        self.assertEqual(hook.returncode, 2, hook.stderr)
        self.assertIn("spawn.batch_done", hook.stderr)
        self.assertIn(created2["batch_id"], hook.stderr)

        # After acking batch 2, Stop hook exits 0 quietly (no wake loop)
        with store.read_tx() as conn:
            dlv2 = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
                (created2["creator_session_id"],),
            ).fetchone()
        self.assertIsNotNone(dlv2)
        ack_pickup(store, delivery_id=str(dlv2["delivery_id"]), session_id=created2["creator_session_id"], generation=1)
        hook_after = self._run_wake_sh({"session_id": "claude-pr-session-1"}, cwd=outside)
        self.assertEqual(hook_after.returncode, 0, hook_after.stderr)

    def test_standalone_spawn_wake_each_and_discuss_round_cap_notify_creator(self) -> None:
        proj = self.root / "collab_repo"
        proj.mkdir()
        self._cli("init", "--project", str(proj))
        creator_env = {"HERDR_PANE_ID": "w2:p1", "CLAUDE_CODE_SESSION_ID": "claude-collab-1"}

        w_file = self.root / "w_each.json"
        w_file.write_text(
            json.dumps([
                {"worker_name": "w1", "harness": "codex", "brief": "Task 1"},
                {"worker_name": "w2", "harness": "codex", "brief": "Task 2"},
            ]),
            encoding="utf-8",
        )
        sp_res = json.loads(
            self._cli("spawn", "create", "--project", str(proj), "--workers-json", f"@{w_file}",
                      "--wake", "each", "--json", env_extra=creator_env).stdout
        )
        store = DocketStore(proj)
        fake = InteractiveFakeHerdr(pane_states={"w2:p1": ("claude-collab-1", "idle")})
        cond = Conductor(store, HerdrClient(proj, runner=fake), config_dir=self.cfg_dir, state_dir=self.state_dir)
        c1 = cond.step(after_event_id=0)
        self._cli("spawn", "complete", "--project", str(proj), "--caller", "spawn_worker",
                  "--spawn", sp_res["spawns"][0]["spawn_id"], "--summary", "First done")
        c2 = cond.step(after_event_id=c1["cursor"])
        w2_prompts = [t for p, t in fake.prompts if p == "w2:p1"]
        self.assertEqual(len(w2_prompts), 1)
        self.assertIn("First done", w2_prompts[0])

        # Standalone discussion round cap wakes creator pane too
        peers_file = self.root / "peers.json"
        peers_file.write_text(
            json.dumps([
                {"name": "opus", "harness": "claude"},
                {"name": "sol", "harness": "codex"},
            ]),
            encoding="utf-8",
        )
        disc = json.loads(
            self._cli("discuss", "create", "--project", str(proj), "--topic", "Cache design",
                      "--mode", "pair", "--max-rounds", "1", "--participants-json", f"@{peers_file}",
                      "--json", env_extra=creator_env).stdout
        )
        conv_id = disc["conversation_id"]
        self._cli("discuss", "post", "--project", str(proj), "--caller", "participant",
                  "--conversation", conv_id, "--sender", "opus", "--kind", "proposal", "--body", "Use Redis")
        self._cli("discuss", "post", "--project", str(proj), "--caller", "participant",
                  "--conversation", conv_id, "--sender", "sol", "--kind", "critique", "--body", "SQLite is enough")
        fake.set_pane_state("w2:p1", "idle")
        cond.step(after_event_id=c2["cursor"])
        w2_prompts_after = [t for p, t in fake.prompts if p == "w2:p1"]
        self.assertEqual(len(w2_prompts_after), 2)
        self.assertIn("Round Cap Reached", w2_prompts_after[1])
        self.assertIn(conv_id, w2_prompts_after[1])

    # ------------------------------------------------------------------
    # Item 1 & 3: Delegated 2-role coding run + Full Single-Chat Relay
    # ------------------------------------------------------------------

    def test_delegated_2role_run_end_to_end_single_chat_relay(self) -> None:
        proj = self.root / "feat_repo"
        proj.mkdir()
        self._cli("init", "--project", str(proj))

        orch_ref = "11111111-aaaa-bbbb-cccc-222222222222"
        transcript = self._make_transcript(orch_ref)
        orch_env = {"HERDR_PANE_ID": "w1:p1", "CLAUDE_CODE_SESSION_ID": orch_ref}

        # Attach user's Claude pane as FirstMate orchestrator
        att = json.loads(
            self._cli("orchestrator", "attach", "--name", "firstmate", "--harness", "claude", "--json",
                      env_extra=orch_env).stdout
        )
        orch_id = att["orchestrator_id"]
        self.assertEqual(att["pane_id"], "w1:p1")
        self.assertEqual(Path(att["transcript_path"]), transcript.resolve())

        # Create a 2-role run from the orchestrator pane -> auto-delegates (does NOT bind w1:p1 as planner!)
        created = json.loads(
            self._cli(
                "run", "create",
                "--project", str(proj),
                "--title", "Add rate limiter",
                "--goal", "Implement token bucket limiter",
                "--role-mode", "2-role",
                "--planner-harness", "claude",
                "--planner-model", "opus",
                "--reviewer-harness", "codex",
                "--reviewer-model", "gpt-6.2-sol",
                "--json",
                env_extra=orch_env,
            ).stdout
        )
        run_id = created["run_id"]
        self.assertTrue(created["delegated"])
        self.assertEqual(created["orchestrator_id"], orch_id)
        planner_sid = created["planner_session_id"]
        self.assertTrue(planner_sid)

        store = DocketStore(proj)
        fake = InteractiveFakeHerdr(pane_states={"w1:p1": (orch_ref, "idle")})
        cond = Conductor(store, HerdrClient(proj, runner=fake), config_dir=self.cfg_dir, state_dir=self.state_dir)

        # Step 1: Conductor launches a SEPARATE visible pane for the delegated 2-role planner/builder
        s1 = cond.step(after_event_id=0)
        self.assertEqual(len(s1["launched"]), 1)
        delegated_pane = s1["launched"][0]["pane_id"]
        self.assertNotEqual(delegated_pane, "w1:p1")
        self.assertEqual(fake.pane_envs[delegated_pane]["DOCKET_SESSION_ID"], planner_sid)
        self.assertEqual([t for p, t in fake.prompts if p == "w1:p1"], [])
        del_prompts = [t for p, t in fake.prompts if p == delegated_pane]
        self.assertEqual(len(del_prompts), 1)
        self.assertIn("Delegated Docket Run", del_prompts[0])
        self.assertIn("2-role", del_prompts[0])

        # Delegated planner adds M01 and drafts a contract with Q1
        del_env = {"DOCKET_SESSION_ID": planner_sid, "DOCKET_ROLE": "planner", "DOCKET_CALLER": "planner"}
        self._cli("milestone", "add", "--project", str(proj), "--run-id", run_id,
                  "--code", "M01", "--title", "Limiter core", env_extra=del_env)
        spec_file = self.root / "spec.json"
        spec_file.write_text(
            json.dumps({
                "summary": "Implement token bucket",
                "criteria": [{"criterion_id": "A1", "kind": "feature", "description": "Rate limits requests", "boundary_check": "unit test"}],
                "boundary_rows": _base_boundaries(),
                "questions": [{"prompt": "Burst limit?", "options": ["10", "50"], "proposed_default": "10"}],
            }),
            encoding="utf-8",
        )
        self._cli("plan", "draft", "--project", str(proj), "--run-id", run_id,
                  "--milestone", "M01", "--spec-json", f"@{spec_file}", env_extra=del_env)

        # Security check: delegated planner pane CANNOT freeze its own contract!
        bad_freeze = self._cli(
            "plan", "freeze", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
            "--answers-json", '{"Q1":"10"}', "--user-instruction", "Yes please use burst 10 and freeze now",
            env_extra=del_env, check=False,
        )
        self.assertNotEqual(bad_freeze.returncode, 0)
        self.assertIn("FORBIDDEN_ROLE", bad_freeze.stderr)

        # Step 2: Conductor wakes Orchestrator pane w1:p1 with the drafted plan + Q1
        s2 = cond.step(after_event_id=s1["cursor"])
        orch_prompts = [t for p, t in fake.prompts if p == "w1:p1"]
        self.assertEqual(len(orch_prompts), 1)
        self.assertIn("Delegated Plan Ready for User Approval", orch_prompts[0])
        self.assertIn("Burst limit?", orch_prompts[0])
        self.assertIn("--caller orchestrator plan freeze", orch_prompts[0])

        # Human authority check: Orchestrator cannot freeze BEFORE user types reply in Orchestrator transcript
        unverified = self._cli(
            "plan", "freeze", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
            "--answers-json", '{"Q1":"10"}', "--user-instruction", "Yes, approve burst 10 and freeze M01",
            env_extra=orch_env, check=False,
        )
        self.assertNotEqual(unverified.returncode, 0)
        self.assertIn("HUMAN_INPUT_UNVERIFIED", unverified.stderr)

        # User replies in Orchestrator's Claude transcript -> Orchestrator freezes cleanly!
        with store.read_tx() as conn:
            q1_created = str(conn.execute("SELECT created_at FROM questions WHERE run_id = ? AND code = 'Q1'", (run_id,)).fetchone()[0])
        reply1 = "Yes, approve burst 10 and freeze M01"
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_claude_user(reply1, _ts_after(q1_created, 5))) + "\n")

        self._cli(
            "plan", "freeze", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
            "--answers-json", '{"Q1":"10"}', "--user-instruction", reply1,
            env_extra=orch_env,
        )

        # Step 3: contract.frozen routes to DELEGATED 2-role pane (NOT Orchestrator w1:p1!)
        fake.set_pane_state(delegated_pane, "idle")
        fake.set_pane_state("w1:p1", "idle")
        s3 = cond.step(after_event_id=s2["cursor"])
        self.assertEqual(len([t for p, t in fake.prompts if p == "w1:p1"]), 1)
        self.assertEqual(len([t for p, t in fake.prompts if p == delegated_pane]), 2)

        # Delegated 2-role pane submits round 1 -> Conductor launches fresh Reviewer pane
        sub1 = json.loads(
            self._cli(
                "submit", "--project", str(proj), "--caller", "builder",
                "--run-id", run_id, "--milestone", "M01", "--summary", "Implemented limiter", "--json",
                env_extra=del_env,
            ).stdout
        )
        s4 = cond.step(after_event_id=s3["cursor"])
        self.assertEqual(len(s4["launched"]), 1)
        rev_pane = s4["launched"][0]["pane_id"]
        self.assertNotIn(rev_pane, {"w1:p1", delegated_pane})
        rev_sid = fake.pane_envs[rev_pane]["DOCKET_SESSION_ID"]
        rev_env = {"DOCKET_SESSION_ID": rev_sid, "DOCKET_ROLE": "reviewer", "DOCKET_CALLER": "reviewer"}

        # Reviewer returns changes_requested -> routes straight to delegated pane; ZERO interruption to Orchestrator!
        f_chg = json.dumps([{"bucket": "in_scope_defect", "criterion_id": "A1", "title": "Off-by-one",
                             "observation": "Allows N+1", "scenario": "send N+1", "impact": "extra req"}])
        self._cli("decide", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
                  "--verdict", "changes_requested", "--summary", "Fix off-by-one", "--probe-note", "checked burst",
                  "--findings-json", f_chg, "--expected-revision", str(sub1["revision"]), env_extra=rev_env)
        fake.set_pane_state(delegated_pane, "idle")
        s5 = cond.step(after_event_id=s4["cursor"])
        self.assertEqual(len([t for p, t in fake.prompts if p == "w1:p1"]), 1)
        self.assertEqual(len([t for p, t in fake.prompts if p == delegated_pane]), 3)

        # Delegated pane submits round 2 -> Reviewer flags holding_for_user -> wakes Orchestrator w1:p1!
        sub2 = json.loads(
            self._cli("submit", "--project", str(proj), "--caller", "builder",
                      "--run-id", run_id, "--milestone", "M01", "--summary", "Fixed off-by-one", "--json",
                      env_extra=del_env).stdout
        )
        s6 = cond.step(after_event_id=s5["cursor"])
        f_hold = json.dumps([{"bucket": "holding_question", "title": "Header name?",
                              "observation": "Spec omitted header name", "options": ["Retry-After", "X-Retry-After"]}])
        dec2 = json.loads(
            self._cli("decide", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
                      "--verdict", "holding_for_user", "--summary", "Need header name", "--probe-note", "checked headers",
                      "--findings-json", f_hold, "--resolved", "K1", "--expected-revision", str(sub2["revision"]), "--json",
                      env_extra=rev_env).stdout
        )
        q2_code = dec2["question_codes"][0]
        fake.set_pane_state("w1:p1", "idle")
        s7 = cond.step(after_event_id=s6["cursor"])
        orch_prompts2 = [t for p, t in fake.prompts if p == "w1:p1"]
        self.assertEqual(len(orch_prompts2), 2)
        self.assertIn("User Decision Needed", orch_prompts2[1])
        self.assertIn(q2_code, orch_prompts2[1])

        # User answers in Orchestrator chat -> Orchestrator relays answer -> delegated pane resumes!
        with store.read_tx() as conn:
            q2_created = str(conn.execute("SELECT created_at FROM questions WHERE run_id = ? AND code = ?", (run_id, q2_code)).fetchone()[0])
        reply2 = "Use standard Retry-After header please"
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_claude_user(reply2, _ts_after(q2_created, 5))) + "\n")
        self._cli("answer", "--project", str(proj), "--run-id", run_id, "--question", q2_code,
                  "--choice", "Retry-After", "--user-instruction", reply2, env_extra=orch_env)
        fake.set_pane_state(delegated_pane, "idle")
        s8 = cond.step(after_event_id=s7["cursor"])
        self.assertEqual(len([t for p, t in fake.prompts if p == delegated_pane]), 4)

        # Round 3 approved -> wakes Orchestrator with ready_to_finish!
        sub3 = json.loads(
            self._cli("submit", "--project", str(proj), "--caller", "builder",
                      "--run-id", run_id, "--milestone", "M01", "--summary", "Added Retry-After", "--json",
                      env_extra=del_env).stdout
        )
        s9 = cond.step(after_event_id=s8["cursor"])
        self._cli("decide", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
                  "--verdict", "approve", "--summary", "LGTM", "--probe-note", "verified Retry-After",
                  "--expected-revision", str(sub3["revision"]), env_extra=rev_env)
        fake.set_pane_state("w1:p1", "idle")
        s10 = cond.step(after_event_id=s9["cursor"])
        orch_prompts3 = [t for p, t in fake.prompts if p == "w1:p1"]
        self.assertTrue(any("Approved" in t or "Ready to Finish" in t for t in orch_prompts3[2:]))

        # Orchestrator finishes the run; Conductor reaps worker panes but NEVER closes Orchestrator pane w1:p1!
        self._cli("run", "finish", "--project", str(proj), "--run-id", run_id, env_extra=orch_env)
        cond.step(after_event_id=s10["cursor"])
        self.assertNotIn("w1:p1", fake.closed_panes)

    # ------------------------------------------------------------------
    # Item 3 + Item 1: Concurrent workflows across multiple projects
    # ------------------------------------------------------------------

    def test_no_session_trapping_concurrent_delegated_run_and_spawns_across_projects(self) -> None:
        proj_a = self.root / "repo_a"
        proj_b = self.root / "repo_b"
        proj_a.mkdir()
        proj_b.mkdir()
        self._cli("init", "--project", str(proj_a))
        self._cli("init", "--project", str(proj_b))

        orch_ref = "22222222-aaaa-bbbb-cccc-333333333333"
        orch_env = {"HERDR_PANE_ID": "w5:p1", "CLAUDE_CODE_SESSION_ID": orch_ref}
        att = json.loads(
            self._cli("orchestrator", "attach", "--name", "captain", "--harness", "claude", "--json",
                      env_extra=orch_env).stdout
        )
        orch_id = att["orchestrator_id"]

        # 1. Delegate a 2-role feature run in Project A
        run_a = json.loads(
            self._cli("run", "create", "--project", str(proj_a), "--title", "Feature A", "--goal", "Build A",
                      "--role-mode", "2-role", "--delegate", "--planner-harness", "claude", "--json",
                      env_extra=orch_env).stdout
        )
        self.assertTrue(run_a["delegated"])

        # 2. Immediately spawn a feedback agent in Project A from the SAME Claude session (zero trapping!)
        w_a = self.root / "w_a.json"
        w_a.write_text(json.dumps([{"worker_name": "feedback-agent", "harness": "codex", "brief": "Give feedback"}]), encoding="utf-8")
        sp_a = json.loads(
            self._cli("spawn", "create", "--project", str(proj_a), "--workers-json", f"@{w_a}", "--wake", "all",
                      "--json", env_extra=orch_env).stdout
        )

        # 3. Also spawn Sol + Neon PR review in Project B from the SAME Claude session!
        w_b = self.root / "w_b.json"
        w_b.write_text(json.dumps([
            {"worker_name": "sol", "harness": "codex", "brief": "Review PR in B"},
            {"worker_name": "neon", "harness": "agy", "brief": "Review PR in B"},
        ]), encoding="utf-8")
        sp_b = json.loads(
            self._cli("spawn", "create", "--project", str(proj_b), "--workers-json", f"@{w_b}", "--wake", "all",
                      "--json", env_extra=orch_env).stdout
        )

        # Unified cross-project status shows both projects and all 3 delegations
        st_plain = self._cli("orchestrator", "status", env_extra=orch_env).stdout
        self.assertIn(run_a["run_id"], st_plain)
        self.assertIn(sp_a["batch_id"], st_plain)
        self.assertIn(sp_b["batch_id"], st_plain)
        self.assertIn(str(proj_a.resolve()), st_plain)
        self.assertIn(str(proj_b.resolve()), st_plain)

        # Multi-project hub conduct launches workers across BOTH projects in one step
        hub = OrchestratorHub(state_dir=self.state_dir)
        fake = InteractiveFakeHerdr(pane_states={"w5:p1": (orch_ref, "idle")})
        herdr_client = HerdrClient(proj_a, runner=fake)
        c1 = hub.conduct_step(orch_id, herdr=herdr_client, config_dir=self.cfg_dir)
        self.assertEqual(c1["projects_checked"], 2)
        self.assertEqual(c1["launched_count"], 4)  # 1 delegated planner in A + 1 worker in A + 2 workers in B

        # Complete PR review in Project B -> Stop hook wakes w5:p1 from Project B even while cwd is outside both repos!
        for sp in sp_b["spawns"]:
            self._cli("spawn", "complete", "--project", str(proj_b), "--caller", "spawn_worker",
                      "--spawn", sp["spawn_id"], "--summary", f"{sp['worker_name']} approved PR")
        outside = self.root / "neutral"
        outside.mkdir()
        wake_b = self._run_wake_sh({"session_id": orch_ref}, cwd=outside)
        self.assertEqual(wake_b.returncode, 2, wake_b.stderr)
        self.assertIn("spawn.batch_done", wake_b.stderr)
        self.assertIn(sp_b["batch_id"], wake_b.stderr)

        # Complete feedback agent in Project A -> Stop hook wakes w5:p1 from Project A too!
        self._cli("spawn", "complete", "--project", str(proj_a), "--caller", "spawn_worker",
                  "--spawn", sp_a["spawns"][0]["spawn_id"], "--summary", "Feedback ready")
        # Ack Project B delivery first
        store_b = DocketStore(proj_b)
        with store_b.read_tx() as conn:
            dlv_b = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE session_id = ?", (sp_b["creator_session_id"],)
            ).fetchone()
        ack_pickup(store_b, delivery_id=str(dlv_b["delivery_id"]), session_id=sp_b["creator_session_id"], generation=1)

        wake_a = self._run_wake_sh({"session_id": orch_ref}, cwd=outside)
        self.assertEqual(wake_a.returncode, 2, wake_a.stderr)
        self.assertIn("spawn.batch_done", wake_a.stderr)
        self.assertIn(sp_a["batch_id"], wake_a.stderr)

    # ------------------------------------------------------------------
    # One-command Herdr launcher (orchestrator start / stop) & help topic
    # ------------------------------------------------------------------

    def test_orchestrator_start_launcher_stop_and_help(self) -> None:
        self.assertIn("FirstMate", get_help_text("orchestrator"))
        hub = OrchestratorHub(state_dir=self.state_dir)
        fake = InteractiveFakeHerdr()
        herdr_client = HerdrClient(self.root, runner=fake)

        started = hub.start(
            herdr_client,
            name="firstmate",
            harness="claude",
            model="opus",
            cwd=self.root,
            start_conductor=True,
            config_dir=self.cfg_dir,
        )
        orch_id = started["orchestrator_id"]
        orch_pane = started["pane_id"]
        cond_pane = started["conductor_pane_id"]
        self.assertTrue(orch_pane)
        self.assertTrue(cond_pane)
        self.assertEqual(fake.pane_envs[orch_pane]["DOCKET_ORCHESTRATOR_ID"], orch_id)
        self.assertEqual(fake.pane_envs[orch_pane]["DOCKET_ROLE"], "orchestrator")
        # Companion conductor pane was started with `orchestrator conduct --orchestrator <id> --timeout 0`
        self.assertEqual(len(fake.pane_runs), 1)
        self.assertEqual(fake.pane_runs[0][0], cond_pane)
        self.assertIn("orchestrator", fake.pane_runs[0][1])
        self.assertIn("conduct", fake.pane_runs[0][1])
        self.assertIn(orch_id, fake.pane_runs[0][1])

        # Stop closes companion conductor pane and marks orchestrator closed
        stopped = hub.stop(orch_id, herdr=herdr_client)
        self.assertEqual(stopped["status"], "closed")
        self.assertTrue(stopped["closed_conductor_pane"])
        self.assertIn(cond_pane, fake.closed_panes)
        self.assertNotIn(orch_pane, fake.closed_panes)

        # Continuous conduct_loop exits immediately once orchestrator is closed
        loop_res = hub.conduct_loop(orch_id, herdr=herdr_client, max_steps=0, timeout=0)
        self.assertEqual(loop_res["stop_reason"], "orchestrator_closed")

    def test_delegated_run_precode_critique_wakes_orchestrator(self) -> None:
        proj = self.root / "crit_repo"
        proj.mkdir()
        self._cli("init", "--project", str(proj))
        orch_ref = "33333333-aaaa-bbbb-cccc-444444444444"
        orch_env = {"HERDR_PANE_ID": "w3:p1", "CLAUDE_CODE_SESSION_ID": orch_ref}
        self._cli("orchestrator", "attach", "--name", "firstmate", "--harness", "claude", env_extra=orch_env)

        created = json.loads(
            self._cli(
                "run", "create", "--project", str(proj), "--title", "Race fix", "--goal", "Fix shared lock",
                "--role-mode", "2-role", "--delegate", "--planner-harness", "claude", "--reviewer-harness", "codex",
                "--json", env_extra=orch_env,
            ).stdout
        )
        run_id = created["run_id"]
        planner_sid = created["planner_session_id"]
        del_env = {"DOCKET_SESSION_ID": planner_sid, "DOCKET_ROLE": "planner", "DOCKET_CALLER": "planner"}

        store = DocketStore(proj)
        fake = InteractiveFakeHerdr(pane_states={"w3:p1": (orch_ref, "idle")})
        cond = Conductor(store, HerdrClient(proj, runner=fake), config_dir=self.cfg_dir, state_dir=self.state_dir)
        s1 = cond.step(after_event_id=0)

        self._cli("milestone", "add", "--project", str(proj), "--run-id", run_id,
                  "--code", "M01", "--title", "Locking", env_extra=del_env)
        spec_file = self.root / "crit_spec.json"
        spec_file.write_text(
            json.dumps({
                "summary": "Shared WAL lock",
                "criteria": [{"criterion_id": "A1", "kind": "feature", "description": "No lock race", "boundary_check": "multi-proc"}],
                "boundary_rows": [{
                    "entry_point": "lock.acquire",
                    "state_read": "state.db",
                    "write_side_effect": "write lock",
                    "overlapping_actor": "second process",
                    "distinguishing_check": "multi-proc test",
                    "paths": ["lock.py"],
                    "trigger_facts": {
                        "shared_durable_state": {"answer": "yes", "citation": "lock.py:10"},
                    },
                }],
            }),
            encoding="utf-8",
        )
        self._cli("plan", "draft", "--project", str(proj), "--run-id", run_id,
                  "--milestone", "M01", "--spec-json", f"@{spec_file}", env_extra=del_env)

        # Conductor launches reviewer for 1-turn pre-code critique (Orchestrator NOT woken yet)
        s2 = cond.step(after_event_id=s1["cursor"])
        self.assertEqual(len(s2["launched"]), 1)
        rev_pane = s2["launched"][0]["pane_id"]
        rev_sid = fake.pane_envs[rev_pane]["DOCKET_SESSION_ID"]
        self.assertEqual([t for p, t in fake.prompts if p == "w3:p1"], [])

        # Reviewer posts critique -> Conductor wakes Orchestrator with critique notes!
        rev_env = {"DOCKET_SESSION_ID": rev_sid, "DOCKET_ROLE": "reviewer", "DOCKET_CALLER": "reviewer"}
        self._cli("plan", "critique", "--project", str(proj), "--run-id", run_id, "--milestone", "M01",
                  "--notes", "Also check stale lock recovery on crash", env_extra=rev_env)
        cond.step(after_event_id=s2["cursor"])
        orch_prompts = [t for p, t in fake.prompts if p == "w3:p1"]
        self.assertEqual(len(orch_prompts), 1)
        self.assertIn("Delegated Plan Critiqued", orch_prompts[0])
        self.assertIn("Also check stale lock recovery on crash", orch_prompts[0])


if __name__ == "__main__":
    unittest.main()
