"""Phase 4 tests: Herdr transport, wakes, unified conductor, usage, sync, and finish cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from docket_cli.catalog import set_harness
from docket_cli.collab import CollabEngine
from docket_cli.common import new_id, utc_now
from docket_cli.conductor import Conductor
from docket_cli.engine import DocketEngine
from docket_cli.errors import ConflictError
from docket_cli.herdr import HerdrClient, build_launch_args, deliver_to_session
from docket_cli.storage import DocketStore
from docket_cli.usage import collect_run_usage, parse_transcript_usage, sync_skill
from docket_cli.wakes import ack_pickup, register_session_hook, run_doctor, watch_for_wake


class FakeHerdr:
    """In-memory deterministic fake Herdr runner recording invocations."""

    def __init__(self, *, idle_agents: set[str] | None = None, turn_transitions: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.prompts: list[tuple[str, str]] = []
        self.agent_states: dict[str, str] = {}
        self.agent_sessions: dict[str, str] = {}
        self.idle_agents = set(idle_agents or set())
        self.turn_transitions = dict(turn_transitions or {})
        self.pane_counter = 10

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        args = argv[1:]
        if args[:2] == ["tab", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
        if args[:2] == ["tab", "create"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w1:p0"}}}),
                "",
            )
        if args[:2] == ["pane", "split"]:
            self.pane_counter += 1
            pid = f"w1:p{self.pane_counter}"
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"pane": {"pane_id": pid}}}), "")
        if args[:2] == ["agent", "start"]:
            name = args[2]
            self.agent_sessions[name] = f"native-{name}"
            self.agent_states[name] = "idle"
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["agent", "prompt"]:
            name, text = args[2], args[3]
            self.prompts.append((name, text))
            if name in self.turn_transitions:
                self.agent_states[name] = self.turn_transitions[name]
            elif name in self.idle_agents:
                self.agent_states[name] = "working"
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"ok": True}}), "")
        if args[:2] == ["agent", "get"]:
            name = args[2]
            if (
                name not in self.agent_sessions
                and name not in self.turn_transitions
                and not name.startswith("sol-idle")
            ):
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    "",
                    json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}),
                )
            st = self.agent_states.get(name, "idle" if name in self.idle_agents else "working")
            sid = self.agent_sessions.get(name, f"native-{name}")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"result": {"agent": {"agent": name, "agent_status": st, "agent_session": sid}}}), ""
            )
        if args[:2] == ["pane", "read"]:
            return subprocess.CompletedProcess(argv, 0, "working...\n", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")


class Phase4TransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project = self.root / "proj"
        self.project.mkdir()
        self.cfg_dir = self.root / "cfg"
        self.store = DocketStore(self.project)
        self.store.init_db()
        self.engine = DocketEngine(self.store)
        self.collab = CollabEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_launch_args_no_duplicate_yolo_and_delivery_persistence(self) -> None:
        set_harness(
            "codex",
            launch_args=["--yolo", "-c", 'model_reasoning_effort="high"'],
            alias_quirks={"already_passes_yolo": True},
            config_dir=self.cfg_dir,
        )
        args = build_launch_args("codex", "gpt-6.2-sol", config_dir=self.cfg_dir)
        self.assertNotIn("--yolo", args)
        self.assertEqual(args[-2:], ["-m", "gpt-6.2-sol"])

        oc_args = build_launch_args("opencode", "muse-spark", config_dir=self.cfg_dir)
        self.assertEqual(oc_args, ["--auto"])

        # Absent alias_quirks defaults to False (does not silently strip --yolo)
        cfg_empty = self.root / "cfg_empty"
        set_harness("codex", launch_args=["--yolo"], config_dir=cfg_empty)
        raw_rc_less = build_launch_args("codex", "gpt-6.2-sol", config_dir=cfg_empty, rc_files=[])
        self.assertEqual(raw_rc_less, ["--yolo", "-m", "gpt-6.2-sol"])

        set_harness(
            "agy",
            launch_args=["--dangerously-skip-permissions"],
            alias_quirks={"already_passes_skip_permissions": True},
            config_dir=self.cfg_dir,
        )
        agy_args = build_launch_args("agy", "gemini-4-hydrogen-high", config_dir=self.cfg_dir)
        self.assertEqual(agy_args, ["--model", "gemini-4-hydrogen-high"])

        c_args = build_launch_args("claude", "claude-opus-5-5", config_dir=self.cfg_dir)
        self.assertEqual(c_args, ["--model", "claude-opus-5-5"])

        # Persisted delivery: pending row exists even if Herdr fails, transitions cleanly when OK
        ses_id = new_id("ses")
        now = utc_now()
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, role, agent_name,
                    pane_id, generation, status, created_at, updated_at
                ) VALUES (?, 'run', 'R1', 'builder', 'b1', 'w1:p1', 1, 'active', ?, ?)
                """,
                (ses_id, now, now),
            )
            ev_id = self.store.emit_event(conn, "run", "R1", "contract.frozen", target_role="builder")

        fake = FakeHerdr(turn_transitions={"b1": "working"})
        client = HerdrClient(self.project, runner=fake)
        dlv = deliver_to_session(
            self.store,
            client,
            event_id=ev_id,
            session_id=ses_id,
            payload_text="Start implementing M01",
        )
        self.assertEqual(dlv["status"], "sent")
        self.assertTrue(dlv["turn_confirmed"])
        with self.store.read_tx() as conn:
            row = conn.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (dlv["delivery_id"],)).fetchone()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(self.store.get_blob_text(row["payload_blob_sha256"]), "Start implementing M01")

    def test_unified_conductor_across_workflows_and_idle_fallback_nudge(self) -> None:
        # First create an older event with an unpicked 'sent' delivery whose pane sits idle
        ses_idle = new_id("ses")
        now = utc_now()
        old_ts = "2020-01-01T00:00:00Z"
        sha_stale = self.store.put_blob("Nudge payload")
        dlv_idle = new_id("dlv")
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, title, goal, role_mode, authority_mode, status,
                    revision, created_at, updated_at
                ) VALUES ('R99', 'IdleTest', 'Test fallback nudge', '2-role', 'planner-proxy', 'active', 1, ?, ?)
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, role, agent_name,
                    pane_id, generation, status, created_at, updated_at
                ) VALUES (?, 'run', 'R99', 'reviewer', 'sol-idle', 'w1:p4', 1, 'idle', ?, ?)
                """,
                (ses_idle, now, now),
            )
            ev_old = self.store.emit_event(conn, "run", "R99", "round.submitted", target_role="reviewer")
            conn.execute(
                """
                INSERT INTO deliveries (
                    delivery_id, event_id, session_id, generation, payload_blob_sha256,
                    method, status, attempt, created_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, 'herdr_prompt', 'sent', 1, ?, ?)
                """,
                (dlv_idle, ev_old, ses_idle, sha_stale, old_ts, old_ts),
            )

        # Then setup one discuss and one spawn session with pane_ids
        d = self.collab.create_discussion(
            "planner",
            topic="Debate",
            mode="pair",
            participants=[{"name": "opus"}, {"name": "sol"}],
        )
        cid = d["conversation_id"]
        sb = self.collab.create_spawn_batch(
            "planner",
            workers=[{"worker_name": "w1", "brief": "Scan storage"}],
        )
        sid_spawn = sb["spawns"][0]["session_id"]

        with self.store.write_tx() as conn:
            conn.execute(
                "UPDATE sessions SET pane_id = 'w1:p2', status = 'active' WHERE workflow_kind = 'discuss' AND workflow_id = ? AND agent_name = 'opus'",
                (cid,),
            )
            conn.execute(
                "UPDATE sessions SET pane_id = 'w1:p3', status = 'active' WHERE session_id = ?",
                (sid_spawn,),
            )

        fake = FakeHerdr(idle_agents={"sol-idle"})
        conductor = Conductor(self.store, HerdrClient(self.project, runner=fake))
        res = conductor.step(after_event_id=ev_old)

        delivered_agents = {d_item["agent_name"] for d_item in res["deliveries"]}
        self.assertIn("opus", delivered_agents)
        self.assertIn("w1", delivered_agents)
        self.assertEqual(len(res["fallback_nudges"]), 1)
        self.assertEqual(res["fallback_nudges"][0]["agent_name"], "sol-idle")
        self.assertEqual(res["fallback_nudges"][0]["attempt"], 2)
        self.assertEqual(res["fallback_nudges"][0]["status"], "sent")

    def test_wakes_generation_ack_hook_wrapper_and_doctor(self) -> None:
        # doctor --test-wake exercises wake.sh and agy-wake.sh end-to-end
        doc = run_doctor(self.store, test_wake=True, config_dir=self.cfg_dir)
        self.assertTrue(doc["ok"])
        self.assertTrue(doc["test_wake"]["passed"])
        self.assertTrue(doc["test_wake"]["stale_generation_rejected"])
        self.assertEqual(doc["test_wake"]["wake_exit_code"], 2)
        self.assertEqual(doc["test_wake"]["agy_decision"], "continue")
        self.assertEqual(doc["test_wake"]["after_pickup_exit_code"], 0)
        self.assertEqual(doc["test_wake"]["finished_run_exit_code"], 0)

        # Empty store watch times out with exit 0
        code0, _ = watch_for_wake(self.store, after_event_id=0, timeout=0.05)
        self.assertEqual(code0, 0)

        # Register session with native ref & test wake.sh from an unrelated cwd via stdin JSON
        wake_sh = SKILL_DIR / "hooks" / "wake.sh"
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.root / ".pycache_hook")
        env["DOCKET_STATE_DIR"] = str(self.root / "hook_state")
        env["DOCKET_CONFIG_DIR"] = str(self.cfg_dir)
        env["DOCKET_WATCH_TIMEOUT"] = "0.05"
        env.pop("DOCKET_ROLE", None)
        env.pop("DOCKET_SESSION_ID", None)

        run_id = "run_hook_1"
        ses_id = new_id("ses")
        dlv_id = new_id("dlv")
        sha = self.store.put_blob("hi")
        now = utc_now()
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, title, goal, role_mode, authority_mode, status,
                    revision, created_at, updated_at
                ) VALUES (?, 'Wake', 'Test', '2-role', 'planner-proxy', 'active', 1, ?, ?)
                """,
                (run_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, role, agent_name,
                    harness_session_ref, generation, status, created_at, updated_at
                ) VALUES (?, 'run', ?, 'builder', 'b1', 'native-b1', 2, 'active', ?, ?)
                """,
                (ses_id, run_id, now, now),
            )
            ev = self.store.emit_event(conn, "run", run_id, "round.changes_requested", target_role="builder")
            conn.execute(
                """
                INSERT INTO deliveries (
                    delivery_id, event_id, session_id, generation, payload_blob_sha256,
                    method, status, attempt, created_at, updated_at
                ) VALUES (?, ?, ?, 2, ?, 'herdr_prompt', 'sent', 1, ?, ?)
                """,
                (dlv_id, ev, ses_id, sha, now, now),
            )
        register_session_hook(
            self.store,
            session_id=ses_id,
            harness_session_ref="native-b1",
            state_dir=self.root / "hook_state",
        )

        # Unrelated outside cwd resolves via stdin session_id & hook-roots and wakes (exit 2)
        outside = self.root / "unrelated_cwd"
        outside.mkdir()
        r_wake = subprocess.run(
            ["bash", str(wake_sh)],
            cwd=str(outside),
            env=env,
            input=json.dumps({"session_id": "native-b1"}),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_wake.returncode, 2, r_wake.stderr)
        self.assertIn("[docket wake]", r_wake.stderr)

        with self.assertRaises(ConflictError) as ctx_stale:
            ack_pickup(self.store, delivery_id=dlv_id, session_id=ses_id, generation=1)
        self.assertEqual(ctx_stale.exception.code, "STALE_GENERATION")

    def test_conductor_auto_pane_launch_and_transcript_discovery(self) -> None:
        # Auto-launch opencode session via Conductor on a newly frozen milestone
        run = self.engine.create_run(
            "planner",
            title="AutoLaunch",
            goal="Launch visible panes",
            role_mode="3-role",
            planner_harness="opencode",
            planner_model="muse-spark",
            reviewer_harness="codex",
            reviewer_model="gpt-6.2-sol",
        )
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Auto")
        self.engine.draft_contract(
            "planner",
            rid,
            "M01",
            summary="Contract",
            criteria=[{"criterion_id": "A1", "kind": "feature", "description": "x", "boundary_check": "y"}],
            boundary_rows=[
                {
                    "entry_point": "e",
                    "state_read": "s",
                    "write_side_effect": "w",
                    "overlapping_actor": "n",
                    "distinguishing_check": "c",
                    "trigger_facts": {
                        "shared_durable_state": {"answer": "no", "citation": "x"},
                        "retry_across_commit_and_io": {"answer": "no", "citation": "x"},
                        "unproven_native_integration": {"answer": "no", "citation": "x"},
                        "unclear_boundaries": {"answer": "no", "citation": "x"},
                    },
                }
            ],
        )
        self.engine.freeze_contract("planner", rid, "M01", user_instruction="Freeze M01")

        fake = FakeHerdr()
        st_dir = self.root / "st_auto"
        conductor = Conductor(
            self.store,
            HerdrClient(self.project, runner=fake),
            config_dir=self.cfg_dir,
            state_dir=st_dir,
        )
        res = conductor.step(after_event_id=0, auto_launch=True)
        self.assertEqual(len(res["launched"]), 1)
        self.assertEqual(res["launched"][0]["harness"], "opencode")
        start_call = next(c for c in fake.calls if c[1:3] == ["agent", "start"])
        self.assertIn("--auto", start_call)
        self.assertNotIn("--model", start_call)
        self.assertEqual(len(res["deliveries"]), 1)
        # Verify rich builder prompt rendered cleanly starting with markdown heading
        self.assertTrue(fake.prompts[0][1].startswith("# Builder Task: M01"))
        self.assertIn("--project", fake.prompts[0][1])

        # Verify spawn and discuss prompts include their exact actionable CLI commands
        self.collab.create_spawn_batch(
            "planner",
            workers=[{"worker_name": "spw-a", "harness": "codex", "brief": "Inspect calc"}],
        )
        disc = self.collab.create_discussion(
            "planner",
            topic="Check design",
            mode="pair",
            participants=[
                {"name": "p-a", "harness": "claude"},
                {"name": "p-b", "harness": "codex"},
            ],
            brief="Debate A vs B",
        )
        res_collab = conductor.step(after_event_id=res["cursor"], auto_launch=True)
        self.assertEqual(len(res_collab["launched"]), 2)
        delivered_texts = [t for _, t in fake.prompts]
        self.assertTrue(any("spawn complete --spawn" in t and "Inspect calc" in t for t in delivered_texts))
        self.assertTrue(any(f"discuss post --conversation {disc['conversation_id']}" in t for t in delivered_texts))

        # Populate Claude, multi-shard Codex, and agy transcripts matching session refs
        c_dir = self.root / "claude_home"
        x_dir = self.root / "codex_home"
        a_dir = self.root / "agy_home"
        c_proj = c_dir / "projects" / "p1"
        c_proj.mkdir(parents=True)
        (c_proj / "native-M01-builder.jsonl").write_text(
            json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 50, "output_tokens": 20}}}) + "\n",
            encoding="utf-8",
        )
        x_sess = x_dir / "sessions" / "2026" / "11" / "26"
        x_sess.mkdir(parents=True)
        (x_sess / "rollout-20261126-native-codex-1.jsonl").write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"model": "gpt-6.2-sol", "last_token_usage": {"input_tokens": 100, "output_tokens": 40}}}}) + "\n",
            encoding="utf-8",
        )
        (x_sess / "rollout-20261126-native-codex-1_shard2.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "native-codex-1"}}) + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {"model": "gpt-6.2-sol", "last_token_usage": {"input_tokens": 30, "output_tokens": 10}}}}) + "\n",
            encoding="utf-8",
        )
        a_log = a_dir / "brain" / "native-agy-1" / ".system_generated" / "logs"
        a_log.mkdir(parents=True)
        (a_log / "transcript_full.jsonl").write_text(
            json.dumps({"model": "gemini-4-hydrogen-high", "usage": {"input_tokens": 25, "output_tokens": 15}}) + "\n",
            encoding="utf-8",
        )

        # Bind sessions directly to test all 3 harnesses on the same run
        with self.store.write_tx() as conn:
            conn.execute(
                "UPDATE sessions SET harness = 'claude', harness_session_ref = 'native-M01-builder' WHERE workflow_id = ? AND role = 'builder'",
                (rid,),
            )
            conn.execute(
                "UPDATE sessions SET harness = 'codex', harness_session_ref = 'native-codex-1' WHERE workflow_id = ? AND role = 'reviewer'",
                (rid,),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, role, agent_name,
                    harness, harness_session_ref, generation, status, created_at, updated_at
                ) VALUES ('ses_agy_test', 'run', ?, 'planner', 'p1', 'agy', 'native-agy-1', 1, 'active', ?, ?)
                """,
                (rid, utc_now(), utc_now()),
            )

        collected = collect_run_usage(
            self.store,
            rid,
            record=True,
            state_dir=st_dir,
            claude_dir=c_dir,
            codex_dir=x_dir,
            agy_dir=a_dir,
        )
        self.assertEqual(collected["total"], 70 + 180 + 40)
        self.assertTrue((st_dir / "feedback.jsonl").is_file())

    def test_conductor_agent_not_ready_persists_pane_without_duplicate_split(self) -> None:
        # Simulate Herdr failing agent start with agent_not_ready (e.g. trust dialog)
        calls: list[list[str]] = []
        split_count = 0
        started_once = False

        def blocked_runner(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            nonlocal split_count, started_once
            calls.append(list(argv))
            args = argv[1:]
            if args[:2] == ["tab", "list"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"tabs": []}}), "")
            if args[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"result": {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "w1:p0"}}}), ""
                )
            if args[:2] == ["pane", "split"]:
                split_count += 1
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"result": {"pane": {"pane_id": f"w1:p{split_count}"}}}), ""
                )
            if args[:2] == ["agent", "start"]:
                started_once = True
                return subprocess.CompletedProcess(
                    argv, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "blocked on trust prompt"}})
                )
            if args[:2] == ["agent", "get"]:
                if not started_once:
                    return subprocess.CompletedProcess(
                        argv, 1, "", json.dumps({"error": {"code": "agent_not_found", "message": "not found"}})
                    )
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"result": {"agent": {"agent": "claude", "agent_status": "blocked", "pane_id": "w1:p1"}}}), ""
                )
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {}}), "")

        self.collab.create_spawn_batch(
            "planner",
            workers=[{"worker_name": "blk-w1", "harness": "claude", "brief": "Wait on trust"}],
        )
        cond = Conductor(self.store, HerdrClient(self.project, runner=blocked_runner), config_dir=self.cfg_dir, state_dir=self.root / "st_blk")
        r1 = cond.step(after_event_id=0, auto_launch=True)
        self.assertEqual(len(r1["blocked"]), 1)
        self.assertEqual(split_count, 1)

        # Second step reuses persisted w1:p1 and NEVER splits a duplicate pane or calls start_agent again!
        r2 = cond.step(after_event_id=0, auto_launch=True)
        self.assertEqual(len(r2["blocked"]), 1)
        self.assertEqual(split_count, 1)
        self.assertEqual(sum(1 for c in calls if c[1:3] == ["agent", "start"]), 1)

    def test_usage_readers_sync_and_finish_cleanup(self) -> None:
        # Claude JSONL fixture
        c_log = self.root / "claude.jsonl"
        c_log.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "model": "claude-opus-5-5",
                                "usage": {
                                    "input_tokens": 100,
                                    "output_tokens": 50,
                                    "cache_read_input_tokens": 200,
                                    "cache_creation_input_tokens": 25,
                                },
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "model": "claude-opus-5-5",
                                "usage": {"input_tokens": 20, "output_tokens": 10},
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        u_claude = parse_transcript_usage("claude", c_log)
        self.assertEqual(u_claude["calls"], 2)
        self.assertEqual(u_claude["total"], 405)
        self.assertEqual(u_claude["by_model"]["claude-opus-5-5"]["cache_read"], 200)

        # Codex JSONL fixture (cached_input_tokens is a subset of input_tokens)
        x_log = self.root / "codex.jsonl"
        x_log.write_text(
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}})
            + "\n"
            + json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": 800,
                                "output_tokens": 80,
                                "cached_input_tokens": 500,
                                "reasoning_output_tokens": 40,
                            },
                        },
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        u_codex = parse_transcript_usage("codex", x_log)
        self.assertEqual(u_codex["total"], 880)
        self.assertEqual(u_codex["reasoning"], 40)
        self.assertIn("gpt-6.2-sol", u_codex["by_model"])

        # Sync dry-run leaves target absent; apply=True copies with +x bin and 0 __pycache__
        dst_skill = self.root / "installed-docket"
        dry = sync_skill(SKILL_DIR, dst_skill, apply=False)
        self.assertFalse(dry["applied"])
        self.assertFalse(dst_skill.exists())

        applied = sync_skill(SKILL_DIR, dst_skill, apply=True)
        self.assertTrue(applied["applied"])
        self.assertTrue((dst_skill / "SKILL.md").is_file())
        self.assertEqual(list(dst_skill.rglob("__pycache__")), [])
        self.assertTrue(bool(stat.S_IMODE((dst_skill / "bin" / "docket").stat().st_mode) & stat.S_IXUSR))

        # finish_run cleans temporary owned checkouts directory for run_id
        from docket_cli.common import CHECKOUT_NONCE_RELPATH

        run = self.engine.create_run("planner", title="Cleanup", goal="Test cleanup")
        rid = run["run_id"]
        chk_dir = self.store.data_root / "checkouts" / rid / "M01-r1-candidate"
        chk_dir.mkdir(parents=True, exist_ok=True)
        (chk_dir / "file.txt").write_text("temp", encoding="utf-8")
        marker = chk_dir / CHECKOUT_NONCE_RELPATH
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps({"docket_managed": True, "run_id": rid, "name": chk_dir.name, "nonce": "n1"}),
            encoding="utf-8",
        )
        st_chk = os.lstat(chk_dir)
        self.store.register_managed_checkout(rid, chk_dir.name, st_chk.st_dev, st_chk.st_ino, "tree_t", "n1")

        fin = self.engine.finish_run("planner", rid)
        self.assertTrue(fin["cleanup"]["removed_checkout"])
        self.assertFalse((self.store.data_root / "checkouts" / rid).exists())


if __name__ == "__main__":
    unittest.main()
