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
from docket_cli.usage import parse_transcript_usage, sync_skill
from docket_cli.wakes import ack_pickup, run_doctor, watch_for_wake


class FakeHerdr:
    """In-memory deterministic fake Herdr runner recording invocations."""

    def __init__(self, *, idle_agents: set[str] | None = None, turn_transitions: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.prompts: list[tuple[str, str]] = []
        self.agent_states: dict[str, str] = {}
        self.idle_agents = set(idle_agents or set())
        self.turn_transitions = dict(turn_transitions or {})

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        args = argv[1:]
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
            st = self.agent_states.get(name, "idle" if name in self.idle_agents else "working")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"result": {"agent": {"name": name, "state": st}}}), "")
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
        self.assertEqual(dlv["status"], "started")
        self.assertTrue(dlv["turn_confirmed"])
        with self.store.read_tx() as conn:
            row = conn.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (dlv["delivery_id"],)).fetchone()
        self.assertEqual(row["status"], "started")
        self.assertEqual(self.store.get_blob_text(row["payload_blob_sha256"]), "Start implementing M01")

    def test_unified_conductor_across_workflows_and_idle_fallback_nudge(self) -> None:
        # First create an older event with an unpicked 'sent' delivery whose pane sits idle
        ses_idle = new_id("ses")
        now = utc_now()
        sha_stale = self.store.put_blob("Nudge payload")
        dlv_idle = new_id("dlv")
        with self.store.write_tx() as conn:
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
                (dlv_idle, ev_old, ses_idle, sha_stale, now, now),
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
        self.assertEqual(res["fallback_nudges"][0]["status"], "started")

    def test_wakes_generation_ack_hook_wrapper_and_doctor(self) -> None:
        # doctor --test-wake passes self-test cleanly
        doc = run_doctor(self.store, test_wake=True, config_dir=self.cfg_dir)
        self.assertTrue(doc["ok"])
        self.assertTrue(doc["test_wake"]["passed"])
        self.assertTrue(doc["test_wake"]["stale_generation_rejected"])

        # Empty store watch times out with exit 0
        code0, _ = watch_for_wake(self.store, after_event_id=0, timeout=0.05)
        self.assertEqual(code0, 0)

        # Hook wrapper wake.sh maps exit 0 -> 0 cleanly, and exit 3 -> exit 2 with banner on stderr
        wake_sh = SKILL_DIR / "hooks" / "wake.sh"
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.root / ".pycache_hook")
        env["DOCKET_WATCH_TIMEOUT"] = "0.05"
        env.pop("DOCKET_ROLE", None)
        env.pop("DOCKET_WORKFLOW_KIND", None)
        env.pop("DOCKET_WORKFLOW_ID", None)

        r_quiet = subprocess.run(
            ["bash", str(wake_sh)],
            cwd=str(self.project),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_quiet.returncode, 0, r_quiet.stderr)

        with self.store.write_tx() as conn:
            self.store.emit_event(conn, "run", "R1", "contract.frozen", target_role="builder")

        env["DOCKET_ROLE"] = "builder"
        r_wake = subprocess.run(
            ["bash", str(wake_sh)],
            cwd=str(self.project),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_wake.returncode, 2, r_wake.stderr)
        self.assertIn("[docket wake]", r_wake.stderr)

        # Direct stale ack_pickup rejection check
        ses_id = new_id("ses")
        dlv_id = new_id("dlv")
        sha = self.store.put_blob("hi")
        now = utc_now()
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, role, agent_name,
                    generation, status, created_at, updated_at
                ) VALUES (?, 'run', 'R1', 'builder', 'b1', 2, 'active', ?, ?)
                """,
                (ses_id, now, now),
            )
            ev = self.store.emit_event(conn, "run", "R1", "round.changes_requested")
            conn.execute(
                """
                INSERT INTO deliveries (
                    delivery_id, event_id, session_id, generation, payload_blob_sha256,
                    method, status, attempt, created_at, updated_at
                ) VALUES (?, ?, ?, 2, ?, 'herdr_prompt', 'sent', 1, ?, ?)
                """,
                (dlv_id, ev, ses_id, sha, now, now),
            )
        with self.assertRaises(ConflictError) as ctx_stale:
            ack_pickup(self.store, delivery_id=dlv_id, session_id=ses_id, generation=1)
        self.assertEqual(ctx_stale.exception.code, "STALE_GENERATION")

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

        # Codex JSONL fixture
        x_log = self.root / "codex.jsonl"
        x_log.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "model": "gpt-6.2-sol",
                            "last_token_usage": {
                                "input_tokens": 300,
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

        # finish_run cleans temporary checkouts directory for run_id
        run = self.engine.create_run("planner", title="Cleanup", goal="Test cleanup")
        rid = run["run_id"]
        chk_dir = self.store.data_root / "checkouts" / rid / "M01-r1-candidate"
        chk_dir.mkdir(parents=True, exist_ok=True)
        (chk_dir / "file.txt").write_text("temp", encoding="utf-8")

        fin = self.engine.finish_run("planner", rid)
        self.assertTrue(fin["cleanup"]["removed_checkout"])
        self.assertFalse((self.store.data_root / "checkouts" / rid).exists())


if __name__ == "__main__":
    unittest.main()
