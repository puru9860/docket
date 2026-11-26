"""Phase 1 tests: unified discuss and spawn workflows (standalone + embedded) and CLI."""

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

from docket_cli.collab import CollabEngine
from docket_cli.engine import DocketEngine
from docket_cli.errors import AuthError, ConflictError, ValidationError
from docket_cli.storage import DocketStore


class Phase1CollabTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        self.store = DocketStore(self.project)
        self.store.init_db()
        self.engine = DocketEngine(self.store)
        self.collab = CollabEngine(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_standalone_pair_and_group_discussions(self) -> None:
        # Pair rejects != 2 participants
        with self.assertRaises(ValidationError):
            self.collab.create_discussion(
                "planner",
                topic="Bad pair",
                mode="pair",
                participants=[{"name": "a"}, {"name": "b"}, {"name": "c"}],
            )

        # Group with 3 peers, floor control, round wrap, dissent, conclude
        d = self.collab.create_discussion(
            "planner",
            topic="SQLite locking design",
            mode="group",
            participants=[
                {"name": "opus", "harness": "claude", "model": "claude-opus-5-5"},
                {"name": "sol", "harness": "codex", "model": "gpt-6.2-sol"},
                {"name": "flash", "harness": "agy", "model": "gemini-3-flash"},
            ],
            brief="Evaluate BEGIN IMMEDIATE vs lock files.",
            max_rounds=3,
        )
        cid = d["conversation_id"]
        self.assertEqual(cid, "D01")
        self.assertEqual(d["floor_holder"], "opus")

        # Out-of-turn sender refused
        with self.assertRaises(ConflictError) as ctx_turn:
            self.collab.post_message(
                "participant", cid, sender="sol", kind="critique", body="Speaking early"
            )
        self.assertEqual(ctx_turn.exception.code, "NOT_YOUR_TURN")

        p1 = self.collab.post_message(
            "participant", cid, sender="opus", kind="proposal", body="Use BEGIN IMMEDIATE."
        )
        self.assertEqual(p1["floor_holder"], "sol")
        self.assertEqual(p1["next_round_number"], 1)

        p2 = self.collab.post_message(
            "participant",
            cid,
            sender="sol",
            kind="dissent",
            body="Prefer retry wrapper around BEGIN IMMEDIATE.",
        )
        self.assertEqual(p2["floor_holder"], "flash")

        p3 = self.collab.post_message(
            "participant", cid, sender="flash", kind="synthesis", body="Agreed on both."
        )
        self.assertEqual(p3["floor_holder"], "opus")
        self.assertEqual(p3["next_round_number"], 2)

        con = self.collab.conclude_discussion(
            "planner", cid, summary="Adopted BEGIN IMMEDIATE with jittered retry."
        )
        self.assertEqual(con["status"], "concluded")
        self.assertEqual(len(con["dissent"]), 1)

        loaded = self.collab.get_discussion(cid)
        self.assertEqual(loaded["brief"], "Evaluate BEGIN IMMEDIATE vs lock files.")
        self.assertEqual(len(loaded["messages"]), 3)
        self.assertEqual(loaded["messages"][1]["kind"], "dissent")

    def test_embedded_discussion_and_zero_authority_leakage(self) -> None:
        run = self.engine.create_run("planner", title="Embedded", goal="Linked discuss/spawn")
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Work")

        d = self.collab.create_discussion(
            "planner",
            topic="Race in writer",
            mode="pair",
            participants=[{"name": "p1"}, {"name": "p2"}],
            run_id=rid,
            milestone_ref="M01",
            phase="plan",
        )
        snap = self.engine.get_snapshot(run_id=rid)
        self.assertEqual(len(snap["conversations"]), 1)
        self.assertEqual(snap["conversations"][0]["phase"], "plan")
        self.assertEqual(snap["conversations"][0]["conversation_id"], d["conversation_id"])

        # Zero authority leakage: discussion participant cannot freeze, approve, or add limitations
        with self.assertRaises(AuthError):
            self.engine.add_limitation(
                "participant",
                statement="Unauthorized",
                paths=["x.py"],
                rationale="Nope",
                user_instruction="fake",
            )
        with self.assertRaises(AuthError):
            self.engine.freeze_contract("participant", rid, "M01", user_instruction="fake")

    def test_spawn_batches_parallelism_wake_modes_and_guardrails(self) -> None:
        # Standalone spawn batch of 3 with max_parallel=2, wake_mode='each'
        batch1 = self.collab.create_spawn_batch(
            "planner",
            workers=[
                {"worker_name": "w1", "brief": "Audit storage"},
                {"worker_name": "w2", "brief": "Audit auth"},
                {"worker_name": "w3", "brief": "Audit cli"},
            ],
            wake_mode="each",
            max_parallel=2,
        )
        bid1 = batch1["batch_id"]
        self.assertEqual(
            [s["status"] for s in batch1["spawns"]],
            ["running", "running", "queued"],
        )
        s1_id, s2_id, s3_id = [s["spawn_id"] for s in batch1["spawns"]]

        # Completing S01 promotes S03 and emits spawn.started + spawn.worker_done
        comp1 = self.collab.complete_spawn(
            "spawn_worker", s1_id, summary="Storage clean", result_text="Details for w1"
        )
        self.assertEqual(comp1["promoted_spawn_id"], s3_id)
        self.assertFalse(comp1["batch_complete"])

        comp2 = self.collab.fail_spawn("spawn_worker", s2_id, error_text="Timed out")
        self.assertIsNone(comp2["promoted_spawn_id"])
        self.assertFalse(comp2["batch_complete"])

        comp3 = self.collab.complete_spawn("spawn_worker", s3_id, summary="CLI clean")
        self.assertTrue(comp3["batch_complete"])

        events_b1 = self.engine.get_events(workflow_kind="spawn", workflow_id=bid1)
        types_b1 = [e["event_type"] for e in events_b1]
        self.assertEqual(types_b1.count("spawn.worker_done"), 3)
        self.assertIn("spawn.started", types_b1)
        self.assertNotIn("spawn.batch_done", types_b1)

        # Batch 2 with wake_mode='all' embedded in a run phase; embedded forbids handoff_writer
        run = self.engine.create_run("planner", title="SpawnRun", goal="Test embedded spawn")
        rid = run["run_id"]
        self.engine.add_milestone("planner", rid, code="M01", title="Build")
        with self.assertRaises(ValidationError) as ctx_hw:
            self.collab.create_spawn_batch(
                "planner",
                workers=[{"worker_name": "bad", "brief": "Write", "write_policy": "handoff_writer"}],
                run_id=rid,
                milestone_ref="M01",
                phase="build",
            )
        self.assertEqual(ctx_hw.exception.code, "EMBEDDED_WRITER_FORBIDDEN")

        # spawn_worker cannot mutate coding run state
        with self.assertRaises(AuthError):
            self.engine.submit_round("spawn_worker", rid, "M01", summary="Sneak")

        batch2 = self.collab.create_spawn_batch(
            "planner",
            workers=[
                {"worker_name": "helper1", "brief": "Draft tests"},
                {"worker_name": "helper2", "brief": "Check edge cases"},
            ],
            wake_mode="all",
            max_parallel=2,
            run_id=rid,
            milestone_ref="M01",
            phase="build",
        )
        bid2 = batch2["batch_id"]
        h1, h2 = [s["spawn_id"] for s in batch2["spawns"]]
        c_h1 = self.collab.complete_spawn("spawn_worker", h1, summary="Done h1")
        self.assertIsNone(c_h1["event_id"])
        c_h2 = self.collab.complete_spawn("spawn_worker", h2, summary="Done h2")
        self.assertTrue(c_h2["batch_complete"])

        events_b2 = self.engine.get_events(workflow_kind="spawn", workflow_id=bid2)
        self.assertEqual([e["event_type"] for e in events_b2], ["spawn.created", "spawn.batch_done"])

        snap = self.engine.get_snapshot(run_id=rid)
        self.assertEqual(len(snap["spawns"]), 2)
        self.assertTrue(all(s["write_policy"] == "read_only" for s in snap["spawns"]))

    def test_cli_discuss_and_spawn(self) -> None:
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.project / ".pycache_cli")

        def run_cli(*args: str, caller: str = "planner") -> dict:
            res = subprocess.run(
                [str(BIN_DOCKET), "--project", str(self.project), "--caller", caller, "--json", *args],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(res.stdout)

        parts = json.dumps([{"name": "alice"}, {"name": "bob"}])
        d = run_cli("discuss", "create", "--topic", "CLI debate", "--mode", "pair", "--participants-json", parts)
        cid = d["conversation_id"]
        run_cli("discuss", "post", "--conversation", cid, "--sender", "alice", "--kind", "position", "--body", "Hi Bob", caller="participant")
        run_cli("discuss", "post", "--conversation", cid, "--sender", "bob", "--kind", "proposal", "--body", "Hi Alice", caller="participant")
        run_cli("discuss", "conclude", "--conversation", cid, "--summary", "Aligned")
        shown_d = run_cli("discuss", "show", "--conversation", cid)
        self.assertEqual(shown_d["status"], "concluded")
        self.assertEqual(len(shown_d["messages"]), 2)

        workers = json.dumps([{"worker_name": "w1", "brief": "Inspect logs"}])
        sb = run_cli("spawn", "create", "--workers-json", workers, "--wake", "all")
        sid = sb["spawns"][0]["spawn_id"]
        run_cli("spawn", "complete", "--spawn", sid, "--summary", "No errors", "--result", "0 errors found", caller="spawn_worker")
        shown_b = run_cli("spawn", "show", "--batch", sb["batch_id"])
        self.assertEqual(shown_b["workers"][0]["status"], "completed")
        self.assertEqual(shown_b["workers"][0]["result_text"], "0 errors found")


if __name__ == "__main__":
    unittest.main()
