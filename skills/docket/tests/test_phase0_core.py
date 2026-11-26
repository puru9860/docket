"""Phase 0 tests: SQLite WAL core, blob store, idempotency, concurrency, auth, and CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[1]
BIN_DOCKET = SKILL_DIR / "bin" / "docket"
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

from docket_cli.auth import PROTECTED_COMMANDS, authorize
from docket_cli.common import SCHEMA_VERSION, VERSION, canonical_json, sha256_bytes
from docket_cli.errors import AuthError, IdempotencyError, StorageError
from docket_cli.storage import CORE_TABLES, DocketStore


class Phase0CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name)
        self.store = DocketStore(self.project)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_db_pragmas_permissions_and_schema(self) -> None:
        with self.assertRaises(StorageError) as ctx:
            self.store.db_info()
        self.assertEqual(ctx.exception.code, "NOT_INITIALIZED")

        info = self.store.init_db()
        self.assertEqual(info["schema_version"], SCHEMA_VERSION)
        self.assertEqual(info["journal_mode"].lower(), "wal")
        self.assertEqual(info["foreign_keys"], 1)
        self.assertEqual(info["synchronous"], 2)  # FULL
        self.assertEqual(set(info["tables"]), set(CORE_TABLES))
        self.assertEqual(info["cursor"], 0)

        data_mode = stat.S_IMODE(self.store.data_root.stat().st_mode)
        db_mode = stat.S_IMODE(self.store.db_path.stat().st_mode)
        self.assertEqual(data_mode, 0o700)
        self.assertEqual(db_mode, 0o600)

        # Idempotent re-init keeps state intact
        info2 = self.store.init_db()
        self.assertEqual(info2["schema_version"], SCHEMA_VERSION)

        # Foreign keys enforced
        with self.store.write_tx() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO milestones (
                        milestone_id, run_id, code, seq, title, status, created_at, updated_at
                    ) VALUES ('m1', 'missing_run', 'M01', 1, 'Title', 'planning', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                    """
                )

    def test_blob_store_roundtrip_dedup_missing_and_tamper(self) -> None:
        self.store.init_db()
        payload = "hello\nworld\n"
        digest = self.store.put_blob(payload)
        self.assertEqual(digest, sha256_bytes(payload.encode("utf-8")))
        self.assertEqual(self.store.get_blob_text(digest), payload)

        # Deduplication returns identical digest
        self.assertEqual(self.store.put_blob(payload.encode("utf-8")), digest)

        # Missing blob fails closed
        missing = "0" * 64
        with self.assertRaises(StorageError) as ctx_missing:
            self.store.get_blob(missing)
        self.assertEqual(ctx_missing.exception.code, "BLOB_MISSING")

        # Tampered blob fails closed on both get_blob and re-put
        blob_path = self.store.blobs_dir / digest[:2] / digest
        blob_path.chmod(0o600)
        blob_path.write_bytes(b"tampered!")

        with self.assertRaises(StorageError) as ctx_corrupt:
            self.store.get_blob(digest)
        self.assertEqual(ctx_corrupt.exception.code, "BLOB_CORRUPT")

        with self.assertRaises(StorageError) as ctx_reput:
            self.store.put_blob(payload)
        self.assertEqual(ctx_reput.exception.code, "BLOB_CORRUPT")

    def test_run_idempotent_replay_conflict_and_rollback(self) -> None:
        self.store.init_db()
        calls = 0

        def create_row(conn: sqlite3.Connection) -> dict[str, str]:
            nonlocal calls
            calls += 1
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('k1', 'v1')"
            )
            return {"ok": True, "calls": calls}

        res1 = self.store.run_idempotent(
            "req_fixed_1",
            "test.op",
            "planner",
            {"a": 1, "b": 2},
            create_row,
        )
        # Reordered keys with same canonical payload must replay cleanly
        res2 = self.store.run_idempotent(
            "req_fixed_1",
            "test.op",
            "planner",
            {"b": 2, "a": 1},
            create_row,
        )
        self.assertEqual(calls, 1)
        self.assertEqual(canonical_json(res1), canonical_json(res2))

        # Different payload -> IdempotencyError
        with self.assertRaises(IdempotencyError):
            self.store.run_idempotent(
                "req_fixed_1",
                "test.op",
                "planner",
                {"a": 999},
                create_row,
            )

        # Different command -> IdempotencyError
        with self.assertRaises(IdempotencyError):
            self.store.run_idempotent(
                "req_fixed_1",
                "other.op",
                "planner",
                {"a": 1, "b": 2},
                create_row,
            )

        # Different caller -> IdempotencyError
        with self.assertRaises(IdempotencyError):
            self.store.run_idempotent(
                "req_fixed_1",
                "test.op",
                "human",
                {"a": 1, "b": 2},
                create_row,
            )

        # Exception inside fn rolls back domain writes AND operations row
        def failing_op(conn: sqlite3.Connection) -> dict[str, str]:
            conn.execute("INSERT INTO schema_meta (key, value) VALUES ('k_fail', 'bad')")
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.store.run_idempotent("req_fail_1", "test.fail", "planner", {}, failing_op)

        with self.store.read_tx() as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM schema_meta WHERE key = 'k_fail'").fetchone()
            )
            self.assertIsNone(
                conn.execute("SELECT 1 FROM operations WHERE request_id = 'req_fail_1'").fetchone()
            )

    def test_concurrent_write_tx_serialization(self) -> None:
        self.store.init_db()
        with self.store.write_tx() as conn:
            conn.execute("INSERT INTO schema_meta (key, value) VALUES ('counter', '0')")

        errors: list[BaseException] = []
        barrier = threading.Barrier(6)

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                for step in range(5):
                    req_id = f"req_{idx}_{step}"

                    def inc(conn: sqlite3.Connection) -> dict[str, int]:
                        cur = int(
                            conn.execute(
                                "SELECT value FROM schema_meta WHERE key = 'counter'"
                            ).fetchone()["value"]
                        )
                        nxt = cur + 1
                        conn.execute(
                            "UPDATE schema_meta SET value = ? WHERE key = 'counter'",
                            (str(nxt),),
                        )
                        return {"counter": nxt}

                    self.store.run_idempotent(req_id, "test.inc", "planner", {"i": idx, "s": step}, inc)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        with self.store.read_tx() as conn:
            final_val = int(
                conn.execute("SELECT value FROM schema_meta WHERE key = 'counter'").fetchone()["value"]
            )
        self.assertEqual(final_val, 30)

    def test_outbox_events(self) -> None:
        self.store.init_db()
        with self.store.write_tx() as conn:
            e1 = self.store.emit_event(conn, "run", "R1", "run.created", payload={"step": 1})
            e2 = self.store.emit_event(conn, "discuss", "D1", "discuss.created", target_role="participant")
        self.assertLess(e1, e2)
        all_events = self.store.read_events(after_event_id=0)
        self.assertEqual(len(all_events), 2)
        only_after_e1 = self.store.read_events(after_event_id=e1)
        self.assertEqual(len(only_after_e1), 1)
        self.assertEqual(only_after_e1[0]["workflow_id"], "D1")

    def test_authorize_matrix(self) -> None:
        # Protected commands
        for cmd in sorted(PROTECTED_COMMANDS):
            authorize("human", cmd, authority_mode="planner-proxy")
            authorize("ui", cmd, authority_mode="direct-ui")
            authorize("human", cmd, authority_mode="os-isolated")
            authorize(
                "planner",
                cmd,
                authority_mode="planner-proxy",
                user_instruction="User approved in chat",
            )
            with self.assertRaises(AuthError) as ctx_no_instr:
                authorize("planner", cmd, authority_mode="planner-proxy", user_instruction="   ")
            self.assertEqual(ctx_no_instr.exception.code, "USER_INSTRUCTION_REQUIRED")

            with self.assertRaises(AuthError) as ctx_direct:
                authorize(
                    "planner",
                    cmd,
                    authority_mode="direct-ui",
                    user_instruction="User approved in chat",
                )
            self.assertEqual(ctx_direct.exception.code, "HUMAN_AUTHORITY_REQUIRED")

            for forbidden in ("builder", "reviewer", "participant", "spawn_worker", "conductor"):
                with self.assertRaises(AuthError):
                    authorize(
                        forbidden,
                        cmd,
                        authority_mode="planner-proxy",
                        user_instruction="attempt bypass",
                    )

        # 2-role vs 3-role builder permissions
        authorize("planner", "round.submit", role_mode="2-role")
        authorize("planner", "finding.dispute", role_mode="2-role")
        authorize("builder", "round.submit", role_mode="3-role")
        with self.assertRaises(AuthError):
            authorize("planner", "round.submit", role_mode="3-role")
        with self.assertRaises(AuthError):
            authorize("planner", "round.decide", role_mode="2-role")

        # Helpers cannot touch any coding-run command (zero authority leakage)
        for helper in ("participant", "spawn_worker", "conductor"):
            for cmd in ("run.create", "milestone.add", "contract.draft", "round.submit", "round.decide"):
                with self.assertRaises(AuthError):
                    authorize(helper, cmd)

        # Unknown commands fail closed
        with self.assertRaises(AuthError) as ctx_unknown:
            authorize("human", "unknown.command")
        self.assertEqual(ctx_unknown.exception.code, "UNKNOWN_COMMAND")

    def test_cli_bin_docket_subprocess_and_no_pycache(self) -> None:
        env = dict(os.environ)
        env["PYTHONPYCACHEPREFIX"] = str(self.project / ".pycache_test")

        def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(BIN_DOCKET), "--project", str(self.project), "--json", *args],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        res_ver = run_cli("version")
        self.assertEqual(res_ver.returncode, 0, res_ver.stderr)
        ver_data = json.loads(res_ver.stdout)
        self.assertEqual(ver_data["version"], VERSION)
        self.assertEqual(ver_data["schema_version"], SCHEMA_VERSION)

        # db-info before init fails with exit 1 and structured JSON error
        res_before = run_cli("db-info")
        self.assertEqual(res_before.returncode, 1)
        err_data = json.loads(res_before.stderr)
        self.assertEqual(err_data["error"]["code"], "NOT_INITIALIZED")

        res_init = run_cli("init")
        self.assertEqual(res_init.returncode, 0, res_init.stderr)
        init_data = json.loads(res_init.stdout)
        self.assertEqual(init_data["journal_mode"].lower(), "wal")

        res_info = run_cli("db-info")
        self.assertEqual(res_info.returncode, 0, res_info.stderr)
        self.assertEqual(set(json.loads(res_info.stdout)["tables"]), set(CORE_TABLES))

        # No __pycache__ written inside skills/docket
        found_pycache = list(SKILL_DIR.rglob("__pycache__"))
        self.assertEqual(found_pycache, [])


if __name__ == "__main__":
    unittest.main()
