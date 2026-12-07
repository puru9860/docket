"""FirstMate-style multi-project orchestrator hub for Docket V2."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import sqlite3
import time
from typing import Any, Iterator

from .common import ensure_private_dir, new_id, normalize_herdr_name, utc_now
from .conductor import Conductor
from .errors import ConflictError, NotFoundError, StorageError, ValidationError
from .feedback import resolve_state_dir
from .herdr import HerdrClient, HerdrError, build_launch_args
from .storage import DocketStore
from .usage import main_transcript
from .wakes import (
    remove_hook_subscription,
    upsert_hook_subscription,
    watch_for_wake,
)

_DOCKET_BIN = Path(__file__).resolve().parent.parent / "bin" / "docket"

HUB_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS hub_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orchestrators (
    orchestrator_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    harness TEXT,
    model TEXT,
    pane_id TEXT,
    herdr_name TEXT,
    harness_session_ref TEXT,
    transcript_path TEXT,
    conductor_pane_id TEXT,
    launched_by_docket INTEGER NOT NULL DEFAULT 0 CHECK (launched_by_docket IN (0, 1)),
    status TEXT NOT NULL CHECK (status IN ('active', 'closed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS delegations (
    delegation_id TEXT PRIMARY KEY,
    orchestrator_id TEXT NOT NULL REFERENCES orchestrators(orchestrator_id),
    project_root TEXT NOT NULL,
    workflow_kind TEXT NOT NULL CHECK (workflow_kind IN ('run', 'spawn', 'discuss')),
    workflow_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('active', 'completed', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (orchestrator_id, project_root, workflow_kind, workflow_id)
);

CREATE INDEX IF NOT EXISTS idx_orchestrators_status_pane ON orchestrators(status, pane_id);
CREATE INDEX IF NOT EXISTS idx_delegations_orch_status ON delegations(orchestrator_id, status);
"""


def _detect_env_session_ref(env: dict[str, str] | None = None) -> str | None:
    env_map = env if env is not None else os.environ
    for key in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        val = str(env_map.get(key) or "").strip()
        if val:
            return val
    return None


def _agent_field(agent_info: dict[str, Any], key: str) -> str:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    return str((agent or {}).get(key) or "").strip()


class OrchestratorHub:
    """User-level SQLite WAL hub tracking cross-project orchestrators and delegations."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.db_path = self.state_dir / "hub.db"
        self._initialized = False

    def _connect(self, *, set_wal: bool = False) -> sqlite3.Connection:
        ensure_private_dir(self.state_dir)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        if set_wal:
            wal_row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            mode = str(wal_row[0]).strip().lower() if wal_row is not None else ""
            if mode != "wal":
                conn.close()
                raise StorageError("WAL_UNSUPPORTED", f"Expected SQLite WAL journal_mode, got {mode!r}.")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def ensure_db(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        conn = self._connect(set_wal=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in HUB_SCHEMA_SQL.split(";"):
                    clean = stmt.strip()
                    if clean:
                        conn.execute(clean)
                conn.execute("INSERT OR IGNORE INTO hub_meta (key, value) VALUES ('schema_version', '1')")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        self._initialized = True

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        self.ensure_db()
        conn = self._connect()
        try:
            conn.execute("BEGIN DEFERRED")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        self.ensure_db()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "orchestrator_id": str(row["orchestrator_id"]),
            "name": str(row["name"]),
            "harness": row["harness"],
            "model": row["model"],
            "pane_id": row["pane_id"],
            "herdr_name": row["herdr_name"],
            "harness_session_ref": row["harness_session_ref"],
            "transcript_path": row["transcript_path"],
            "conductor_pane_id": row["conductor_pane_id"],
            "launched_by_docket": bool(row["launched_by_docket"]),
            "status": str(row["status"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "closed_at": row["closed_at"],
        }

    def get_orchestrator(self, orchestrator_id: str) -> dict[str, Any] | None:
        if not self.db_path.is_file():
            return None
        with self.read_tx() as conn:
            row = conn.execute(
                "SELECT * FROM orchestrators WHERE orchestrator_id = ?", (orchestrator_id,)
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def find_active(
        self,
        *,
        orchestrator_id: str | None = None,
        pane_id: str | None = None,
        harness_session_ref: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.db_path.is_file():
            return None
        with self.read_tx() as conn:
            if orchestrator_id:
                row = conn.execute(
                    "SELECT * FROM orchestrators WHERE orchestrator_id = ? AND status = 'active'",
                    (orchestrator_id,),
                ).fetchone()
                return self._row_to_dict(row) if row is not None else None
            if pane_id:
                row = conn.execute(
                    "SELECT * FROM orchestrators WHERE pane_id = ? AND status = 'active' ORDER BY updated_at DESC LIMIT 1",
                    (pane_id,),
                ).fetchone()
                if row is not None:
                    return self._row_to_dict(row)
            if harness_session_ref:
                row = conn.execute(
                    "SELECT * FROM orchestrators WHERE harness_session_ref = ? AND status = 'active' ORDER BY updated_at DESC LIMIT 1",
                    (harness_session_ref,),
                ).fetchone()
                if row is not None:
                    return self._row_to_dict(row)
            if not pane_id and not harness_session_ref:
                rows = conn.execute(
                    "SELECT * FROM orchestrators WHERE status = 'active' ORDER BY updated_at DESC LIMIT 2"
                ).fetchall()
                if len(rows) == 1:
                    return self._row_to_dict(rows[0])
        return None

    def list_orchestrators(self, *, include_closed: bool = False) -> list[dict[str, Any]]:
        if not self.db_path.is_file():
            return []
        with self.read_tx() as conn:
            if include_closed:
                rows = conn.execute("SELECT * FROM orchestrators ORDER BY created_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM orchestrators WHERE status = 'active' ORDER BY created_at DESC"
                ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def _start_companion_conductor(
        self,
        herdr: HerdrClient,
        anchor_pane: str,
        orch_id: str,
        *,
        config_dir: Path | str | None = None,
        cwd: Path | str | None = None,
    ) -> str:
        bin_dir = str(_DOCKET_BIN.parent)
        cur_path = os.environ.get("PATH", "")
        pane_path = f"{bin_dir}:{cur_path}" if bin_dir not in cur_path.split(":") else cur_path
        pane_env = {
            "DOCKET_STATE_DIR": str(self.state_dir),
            "PATH": pane_path,
        }
        if config_dir is not None:
            pane_env["DOCKET_CONFIG_DIR"] = str(Path(config_dir).resolve())
        elif os.environ.get("DOCKET_CONFIG_DIR", "").strip():
            pane_env["DOCKET_CONFIG_DIR"] = os.environ["DOCKET_CONFIG_DIR"].strip()
        if os.environ.get("PYTHONPYCACHEPREFIX", "").strip():
            pane_env["PYTHONPYCACHEPREFIX"] = os.environ["PYTHONPYCACHEPREFIX"].strip()
        split_res = herdr.split_pane(anchor_pane, cwd=cwd or Path.cwd(), env=pane_env)
        pane_obj = split_res.get("pane") if isinstance(split_res, dict) else None
        cond_pane = str((pane_obj or {}).get("pane_id") or "").strip()
        if not cond_pane:
            raise HerdrError("HERDR_SPLIT_FAILED", "Could not create companion conductor pane.")
        cmd = [
            "python3",
            str(_DOCKET_BIN),
            "orchestrator",
            "conduct",
            "--orchestrator",
            orch_id,
            "--timeout",
            "0",
        ]
        herdr.run_in_pane(cond_pane, cmd)
        return cond_pane

    def attach(
        self,
        *,
        name: str = "firstmate",
        pane_id: str | None = None,
        harness: str | None = None,
        model: str | None = None,
        harness_session_ref: str | None = None,
        herdr: HerdrClient | None = None,
        start_conductor: bool = False,
        config_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Attach an existing live chat pane/session as a multi-project orchestrator."""
        clean_name = (name or "firstmate").strip() or "firstmate"
        clean_pane = (pane_id or os.environ.get("HERDR_PANE_ID") or "").strip() or None
        clean_harness = (harness or "").strip() or None
        clean_model = (model or "").strip() or None
        clean_ref = (harness_session_ref or "").strip() or _detect_env_session_ref()

        if clean_pane and herdr is not None and (not clean_ref or not clean_harness):
            try:
                info = herdr.get_agent(clean_pane)
                if not clean_ref:
                    clean_ref = _agent_field(info, "agent_session") or None
                if not clean_harness:
                    clean_harness = _agent_field(info, "kind") or _agent_field(info, "agent_kind") or None
            except HerdrError:
                pass

        if not clean_pane and not clean_ref:
            raise ValidationError(
                "ORCHESTRATOR_TARGET_REQUIRED",
                "orchestrator attach needs --pane-id (or HERDR_PANE_ID) or --harness-session-ref.",
            )

        transcript = main_transcript(clean_harness or "", clean_ref) if (clean_harness and clean_ref) else None
        transcript_str = str(transcript) if transcript else None
        now = utc_now()
        old_ref: str | None = None

        with self.write_tx() as conn:
            existing = None
            if clean_pane:
                existing = conn.execute(
                    "SELECT * FROM orchestrators WHERE pane_id = ? AND status = 'active' ORDER BY updated_at DESC LIMIT 1",
                    (clean_pane,),
                ).fetchone()
            if existing is None and clean_ref:
                existing = conn.execute(
                    "SELECT * FROM orchestrators WHERE harness_session_ref = ? AND status = 'active' ORDER BY updated_at DESC LIMIT 1",
                    (clean_ref,),
                ).fetchone()

            if existing is not None:
                orch_id = str(existing["orchestrator_id"])
                old_ref = str(existing["harness_session_ref"] or "").strip() or None
                eff_harness = clean_harness or existing["harness"]
                eff_model = clean_model or existing["model"]
                eff_pane = clean_pane or existing["pane_id"]
                eff_ref = clean_ref or existing["harness_session_ref"]
                eff_transcript = transcript_str or existing["transcript_path"]
                conn.execute(
                    """
                    UPDATE orchestrators
                    SET name = ?, harness = ?, model = ?, pane_id = ?,
                        harness_session_ref = ?, transcript_path = ?, updated_at = ?
                    WHERE orchestrator_id = ?
                    """,
                    (clean_name, eff_harness, eff_model, eff_pane, eff_ref, eff_transcript, now, orch_id),
                )
            else:
                orch_id = new_id("orch")
                h_name = normalize_herdr_name(f"{clean_name}-{orch_id[-6:]}")
                conn.execute(
                    """
                    INSERT INTO orchestrators (
                        orchestrator_id, name, harness, model, pane_id, herdr_name,
                        harness_session_ref, transcript_path, launched_by_docket,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'active', ?, ?)
                    """,
                    (
                        orch_id,
                        clean_name,
                        clean_harness,
                        clean_model,
                        clean_pane,
                        h_name,
                        clean_ref,
                        transcript_str,
                        now,
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM orchestrators WHERE orchestrator_id = ?", (orch_id,)).fetchone()
            assert row is not None
            rec = self._row_to_dict(row)

        if old_ref and old_ref != rec["harness_session_ref"]:
            remove_hook_subscription(old_ref, orchestrator_id=orch_id, state_dir=self.state_dir)

        sub_record = {
            "kind": "orchestrator",
            "orchestrator_id": orch_id,
            "harness_session_ref": rec["harness_session_ref"],
            "pane_id": rec["pane_id"],
            "updated_at": now,
        }
        upsert_hook_subscription(orch_id, sub_record, state_dir=self.state_dir)
        if rec["harness_session_ref"]:
            upsert_hook_subscription(str(rec["harness_session_ref"]), sub_record, state_dir=self.state_dir)

        if start_conductor:
            if herdr is None or not rec["pane_id"]:
                raise ValidationError(
                    "CONDUCTOR_PANE_REQUIRED",
                    "--start-conductor requires an active Herdr pane_id.",
                )
            cond_pane = self._start_companion_conductor(
                herdr, str(rec["pane_id"]), orch_id, config_dir=config_dir
            )
            with self.write_tx() as conn:
                conn.execute(
                    "UPDATE orchestrators SET conductor_pane_id = ?, updated_at = ? WHERE orchestrator_id = ?",
                    (cond_pane, utc_now(), orch_id),
                )
            rec["conductor_pane_id"] = cond_pane

        return rec

    def start(
        self,
        herdr: HerdrClient,
        *,
        name: str = "firstmate",
        harness: str = "claude",
        model: str | None = None,
        cwd: Path | str | None = None,
        start_conductor: bool = True,
        config_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Launch a dedicated visible Herdr orchestrator pane and optional companion conductor."""
        clean_name = (name or "firstmate").strip() or "firstmate"
        clean_harness = (harness or "claude").strip()
        clean_model = (model or "").strip() or None
        if not clean_harness:
            raise ValidationError("HARNESS_MISSING", "orchestrator start requires --harness.")

        target_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        orch_id = new_id("orch")
        herdr_name = normalize_herdr_name(f"{clean_name}-{orch_id[-6:]}")
        tab_label = normalize_herdr_name(f"docket-orch-{clean_name}")

        tabs = herdr.list_tabs()
        existing_tab = next((t for t in tabs if t.get("label") == tab_label), None)
        anchor_pane = ""
        if existing_tab:
            tab_id = existing_tab.get("tab_id")
            panes = herdr.list_panes()
            anchor_pane = str(next((p.get("pane_id") for p in panes if p.get("tab_id") == tab_id), "") or "")
        if not anchor_pane:
            created_tab = herdr.create_tab(tab_label, cwd=target_cwd)
            root_pane = created_tab.get("root_pane") if isinstance(created_tab, dict) else None
            anchor_pane = str((root_pane or {}).get("pane_id") or "")
        if not anchor_pane:
            raise HerdrError("HERDR_NO_ANCHOR_PANE", "Could not obtain Herdr pane for orchestrator.")

        bin_dir = str(_DOCKET_BIN.parent)
        cur_path = os.environ.get("PATH", "")
        pane_path = f"{bin_dir}:{cur_path}" if bin_dir not in cur_path.split(":") else cur_path
        pane_env = {
            "DOCKET_ORCHESTRATOR_ID": orch_id,
            "DOCKET_ROLE": "orchestrator",
            "DOCKET_CALLER": "orchestrator",
            "DOCKET_STATE_DIR": str(self.state_dir),
            "PATH": pane_path,
        }
        if config_dir is not None:
            pane_env["DOCKET_CONFIG_DIR"] = str(Path(config_dir).resolve())
        elif os.environ.get("DOCKET_CONFIG_DIR", "").strip():
            pane_env["DOCKET_CONFIG_DIR"] = os.environ["DOCKET_CONFIG_DIR"].strip()
        if os.environ.get("PYTHONPYCACHEPREFIX", "").strip():
            pane_env["PYTHONPYCACHEPREFIX"] = os.environ["PYTHONPYCACHEPREFIX"].strip()

        split_res = herdr.split_pane(anchor_pane, cwd=target_cwd, env=pane_env)
        pane_obj = split_res.get("pane") if isinstance(split_res, dict) else None
        pane_id = str((pane_obj or {}).get("pane_id") or "").strip()
        if not pane_id:
            raise HerdrError("HERDR_SPLIT_FAILED", "Could not split Herdr pane for orchestrator.")

        launch_args = build_launch_args(clean_harness, clean_model, config_dir=config_dir)
        herdr.start_agent(herdr_name, clean_harness, pane_id, launch_args=launch_args)

        harness_ref: str | None = None
        for probe in (herdr_name, pane_id):
            try:
                info = herdr.get_agent(probe)
                harness_ref = _agent_field(info, "agent_session") or None
                if harness_ref:
                    break
            except HerdrError:
                continue

        transcript = main_transcript(clean_harness, harness_ref) if harness_ref else None
        transcript_str = str(transcript) if transcript else None
        now = utc_now()

        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO orchestrators (
                    orchestrator_id, name, harness, model, pane_id, herdr_name,
                    harness_session_ref, transcript_path, launched_by_docket,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?)
                """,
                (
                    orch_id,
                    clean_name,
                    clean_harness,
                    clean_model,
                    pane_id,
                    herdr_name,
                    harness_ref,
                    transcript_str,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM orchestrators WHERE orchestrator_id = ?", (orch_id,)).fetchone()
            assert row is not None
            rec = self._row_to_dict(row)

        sub_record = {
            "kind": "orchestrator",
            "orchestrator_id": orch_id,
            "harness_session_ref": harness_ref,
            "pane_id": pane_id,
            "updated_at": now,
        }
        upsert_hook_subscription(orch_id, sub_record, state_dir=self.state_dir)
        if harness_ref:
            upsert_hook_subscription(harness_ref, sub_record, state_dir=self.state_dir)

        if start_conductor:
            cond_pane = self._start_companion_conductor(
                herdr, pane_id, orch_id, config_dir=config_dir, cwd=target_cwd
            )
            with self.write_tx() as conn:
                conn.execute(
                    "UPDATE orchestrators SET conductor_pane_id = ?, updated_at = ? WHERE orchestrator_id = ?",
                    (cond_pane, utc_now(), orch_id),
                )
            rec["conductor_pane_id"] = cond_pane

        docket_cmd = f"python3 {shlex.quote(str(_DOCKET_BIN))}"
        startup_prompt = (
            f"# Docket Orchestrator Ready: {clean_name} ({orch_id})\n"
            "You are the user's single-chat Docket orchestrator (FirstMate) across projects.\n"
            f"Read your playbook once via `{docket_cmd} help orchestrator`.\n"
            f"Check active work across projects via `{docket_cmd} orchestrator status --orchestrator {orch_id}`.\n"
            "Wait for the user's instructions and delegate coding runs (`run create --delegate`), "
            "parallel reviews (`spawn create`), and peer debates (`discuss create`) without binding this pane to a single run."
        )
        try:
            herdr.prompt_agent(herdr_name, startup_prompt, wait_working=False)
        except HerdrError:
            pass

        return rec

    def register_delegation(
        self,
        orchestrator_id: str,
        *,
        project_root: Path | str,
        workflow_kind: str,
        workflow_id: str,
        title: str = "",
    ) -> dict[str, Any]:
        if workflow_kind not in {"run", "spawn", "discuss"}:
            raise ValidationError("INVALID_WORKFLOW", f"Invalid workflow_kind {workflow_kind!r}.")
        resolved_root = str(Path(project_root).resolve())
        now = utc_now()
        with self.write_tx() as conn:
            orch = conn.execute(
                "SELECT orchestrator_id, status FROM orchestrators WHERE orchestrator_id = ?",
                (orchestrator_id,),
            ).fetchone()
            if orch is None:
                raise NotFoundError("ORCHESTRATOR_NOT_FOUND", f"Orchestrator {orchestrator_id!r} not found.")
            if orch["status"] != "active":
                raise ConflictError("ORCHESTRATOR_CLOSED", f"Orchestrator {orchestrator_id!r} is closed.")
            existing = conn.execute(
                """
                SELECT delegation_id FROM delegations
                WHERE orchestrator_id = ? AND project_root = ? AND workflow_kind = ? AND workflow_id = ?
                """,
                (orchestrator_id, resolved_root, workflow_kind, workflow_id),
            ).fetchone()
            if existing is not None:
                del_id = str(existing["delegation_id"])
                conn.execute(
                    "UPDATE delegations SET title = COALESCE(NULLIF(?, ''), title), status = 'active', updated_at = ? WHERE delegation_id = ?",
                    (title.strip(), now, del_id),
                )
            else:
                del_id = new_id("del")
                conn.execute(
                    """
                    INSERT INTO delegations (
                        delegation_id, orchestrator_id, project_root, workflow_kind, workflow_id,
                        title, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (del_id, orchestrator_id, resolved_root, workflow_kind, workflow_id, title.strip(), now, now),
                )
        return {
            "delegation_id": del_id,
            "orchestrator_id": orchestrator_id,
            "project_root": resolved_root,
            "workflow_kind": workflow_kind,
            "workflow_id": workflow_id,
            "title": title.strip(),
            "status": "active",
        }

    def list_delegations(self, orchestrator_id: str, *, active_only: bool = False) -> list[dict[str, Any]]:
        if not self.db_path.is_file():
            return []
        with self.read_tx() as conn:
            if active_only:
                rows = conn.execute(
                    "SELECT * FROM delegations WHERE orchestrator_id = ? AND status = 'active' ORDER BY created_at",
                    (orchestrator_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM delegations WHERE orchestrator_id = ? ORDER BY created_at",
                    (orchestrator_id,),
                ).fetchall()
        return [
            {
                "delegation_id": str(r["delegation_id"]),
                "orchestrator_id": str(r["orchestrator_id"]),
                "project_root": str(r["project_root"]),
                "workflow_kind": str(r["workflow_kind"]),
                "workflow_id": str(r["workflow_id"]),
                "title": str(r["title"]),
                "status": str(r["status"]),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
            }
            for r in rows
        ]

    def _inspect_workflow(self, project_root: Path, kind: str, wid: str) -> dict[str, Any]:
        db_file = project_root / ".docket" / "v2" / "state.db"
        if not db_file.is_file():
            return {"live_status": "missing_store"}
        store = DocketStore(project_root)
        with store.read_tx() as conn:
            if kind == "run":
                r = conn.execute("SELECT * FROM runs WHERE run_id = ?", (wid,)).fetchone()
                if r is None:
                    return {"live_status": "not_found"}
                ms_rows = conn.execute(
                    "SELECT code, status, current_round, hold_reason FROM milestones WHERE run_id = ? ORDER BY seq",
                    (wid,),
                ).fetchall()
                q_rows = conn.execute(
                    "SELECT code, kind, prompt FROM questions WHERE run_id = ? AND status = 'open' ORDER BY code",
                    (wid,),
                ).fetchall()
                return {
                    "live_status": str(r["status"]),
                    "title": str(r["title"]),
                    "role_mode": str(r["role_mode"]),
                    "delegated": bool(r["delegated"]),
                    "milestones": [
                        {
                            "code": str(m["code"]),
                            "status": str(m["status"]),
                            "round": int(m["current_round"]),
                            "hold_reason": m["hold_reason"],
                        }
                        for m in ms_rows
                    ],
                    "open_questions": [
                        {"code": str(q["code"]), "kind": str(q["kind"]), "prompt": str(q["prompt"])}
                        for q in q_rows
                    ],
                }
            if kind == "spawn":
                sp_rows = conn.execute(
                    "SELECT spawn_id, worker_name, status, result_summary, error_text FROM spawns WHERE batch_id = ? ORDER BY seq, spawn_id",
                    (wid,),
                ).fetchall()
                if not sp_rows:
                    return {"live_status": "not_found"}
                statuses = [str(s["status"]) for s in sp_rows]
                live_st = "active" if any(st in {"queued", "running"} for st in statuses) else "completed"
                return {
                    "live_status": live_st,
                    "workers": [
                        {
                            "spawn_id": str(s["spawn_id"]),
                            "worker_name": str(s["worker_name"]),
                            "status": str(s["status"]),
                            "summary": s["result_summary"],
                            "error": s["error_text"],
                        }
                        for s in sp_rows
                    ],
                }
            if kind == "discuss":
                c = conn.execute(
                    "SELECT topic, mode, status, round_number, max_rounds, floor_holder, conclusion_summary FROM conversations WHERE conversation_id = ?",
                    (wid,),
                ).fetchone()
                if c is None:
                    return {"live_status": "not_found"}
                return {
                    "live_status": "active" if c["status"] == "open" else str(c["status"]),
                    "topic": str(c["topic"]),
                    "mode": str(c["mode"]),
                    "round": int(c["round_number"]),
                    "max_rounds": int(c["max_rounds"]),
                    "floor_holder": c["floor_holder"],
                    "conclusion_summary": c["conclusion_summary"],
                }
        return {"live_status": "unknown"}

    def status(self, *, orchestrator_id: str | None = None, pane_id: str | None = None) -> dict[str, Any]:
        """Return a unified cross-project status snapshot for the orchestrator(s)."""
        if orchestrator_id:
            orch = self.get_orchestrator(orchestrator_id)
            if orch is None:
                raise NotFoundError("ORCHESTRATOR_NOT_FOUND", f"Orchestrator {orchestrator_id!r} not found.")
            orchs = [orch]
        elif pane_id:
            found = self.find_active(pane_id=pane_id)
            orchs = [found] if found is not None else self.list_orchestrators()
        else:
            orchs = self.list_orchestrators()

        out_orchs: list[dict[str, Any]] = []
        for orch in orchs:
            oid = orch["orchestrator_id"]
            dels = self.list_delegations(oid, active_only=False)
            items: list[dict[str, Any]] = []
            for d in dels:
                proj = Path(d["project_root"])
                detail = self._inspect_workflow(proj, d["workflow_kind"], d["workflow_id"])
                live_st = str(detail.get("live_status") or d["status"])
                items.append({**d, **detail})
                if d["status"] == "active" and live_st in {"completed", "concluded", "cancelled"}:
                    mapped = "cancelled" if live_st == "cancelled" else "completed"
                    with self.write_tx() as conn:
                        conn.execute(
                            "UPDATE delegations SET status = ?, updated_at = ? WHERE delegation_id = ?",
                            (mapped, utc_now(), d["delegation_id"]),
                        )
            out_orchs.append({**orch, "delegations": items})
        return {"orchestrators": out_orchs}

    def _orchestrator_projects(self, orchestrator_id: str) -> list[Path]:
        dels = self.list_delegations(orchestrator_id, active_only=False)
        seen: list[Path] = []
        seen_str: set[str] = set()
        for d in dels:
            # Keep inspecting recently active/completed workflows in case final wake hasn't been picked up yet.
            p_str = d["project_root"]
            if p_str not in seen_str:
                p = Path(p_str)
                if (p / ".docket" / "v2" / "state.db").is_file():
                    seen.append(p)
                    seen_str.add(p_str)
        return seen

    def conduct_step(
        self,
        orchestrator_id: str,
        *,
        herdr: HerdrClient | None = None,
        config_dir: Path | str | None = None,
        auto_launch: bool = True,
        nudge_backoff_s: float = 60.0,
    ) -> dict[str, Any]:
        """Run one conductor step across every project tracked by orchestrator_id."""
        orch = self.get_orchestrator(orchestrator_id)
        if orch is None:
            raise NotFoundError("ORCHESTRATOR_NOT_FOUND", f"Orchestrator {orchestrator_id!r} not found.")
        projects = self._orchestrator_projects(orchestrator_id)
        per_project: list[dict[str, Any]] = []
        total_launched = 0
        total_deliveries = 0
        total_nudges = 0
        total_blocked = 0
        for proj in projects:
            store = DocketStore(proj)
            proj_herdr = herdr if herdr is not None else HerdrClient(proj)
            cond = Conductor(
                store,
                proj_herdr,
                config_dir=config_dir,
                state_dir=self.state_dir,
                nudge_backoff_s=nudge_backoff_s,
            )
            after_cursor = int(store.get_meta("conductor_cursor", "0") or "0")
            res = cond.step(after_event_id=after_cursor, auto_launch=auto_launch)
            total_launched += len(res.get("launched") or [])
            total_deliveries += len(res.get("deliveries") or [])
            total_nudges += len(res.get("fallback_nudges") or [])
            total_blocked += len(res.get("blocked") or [])
            per_project.append({"project_root": str(proj), **res})
        return {
            "orchestrator_id": orchestrator_id,
            "projects_checked": len(projects),
            "launched_count": total_launched,
            "deliveries_count": total_deliveries,
            "nudges_count": total_nudges,
            "blocked_count": total_blocked,
            "projects": per_project,
        }

    def conduct_loop(
        self,
        orchestrator_id: str,
        *,
        herdr: HerdrClient | None = None,
        config_dir: Path | str | None = None,
        max_steps: int = 0,
        poll_interval: float = 0.5,
        timeout: float | None = None,
        auto_launch: bool = True,
        nudge_backoff_s: float = 60.0,
    ) -> dict[str, Any]:
        """Continuously conduct all projects tracked by orchestrator_id until stopped or timeout."""
        unbounded = int(max_steps) <= 0
        deadline = (time.monotonic() + float(timeout)) if (timeout is not None and float(timeout) > 0) else None
        steps = 0
        last_res: dict[str, Any] = {}
        stop_reason = "max_steps"
        while unbounded or steps < int(max_steps):
            orch = self.get_orchestrator(orchestrator_id)
            if orch is None or orch["status"] != "active":
                stop_reason = "orchestrator_closed"
                break
            last_res = self.conduct_step(
                orchestrator_id,
                herdr=herdr,
                config_dir=config_dir,
                auto_launch=auto_launch,
                nudge_backoff_s=nudge_backoff_s,
            )
            steps += 1
            if not unbounded and steps >= int(max_steps):
                stop_reason = "max_steps"
                break
            if deadline is not None and time.monotonic() >= deadline:
                stop_reason = "timeout"
                break
            time.sleep(max(0.05, float(poll_interval)))
        return {
            "orchestrator_id": orchestrator_id,
            "steps": steps,
            "stop_reason": stop_reason,
            "last_step": last_res,
        }

    def _orchestrator_project_sessions(self, orchestrator_id: str) -> list[tuple[Path, str]]:
        orch = self.get_orchestrator(orchestrator_id)
        if orch is None or orch["status"] != "active":
            return []
        orch_pane = str(orch.get("pane_id") or "").strip()
        orch_ref = str(orch.get("harness_session_ref") or "").strip()
        pairs: list[tuple[Path, str]] = []
        seen: set[tuple[str, str]] = set()
        for d in self.list_delegations(orchestrator_id, active_only=False):
            proj = Path(d["project_root"])
            db_file = proj / ".docket" / "v2" / "state.db"
            if not db_file.is_file():
                continue
            store = DocketStore(proj)
            with store.read_tx() as conn:
                kind = d["workflow_kind"]
                wid = d["workflow_id"]
                if kind == "run":
                    rows = conn.execute(
                        """
                        SELECT session_id FROM sessions
                        WHERE workflow_kind = 'run' AND workflow_id = ?
                          AND role = 'orchestrator' AND status NOT IN ('retired', 'closed')
                        """,
                        (wid,),
                    ).fetchall()
                elif kind == "spawn":
                    rows = conn.execute(
                        """
                        SELECT session_id FROM sessions
                        WHERE workflow_kind = 'spawn' AND workflow_id = ?
                          AND role = 'creator' AND status NOT IN ('retired', 'closed')
                        """,
                        (wid,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT session_id FROM sessions
                        WHERE workflow_kind = 'discuss' AND workflow_id = ?
                          AND role = 'creator' AND status NOT IN ('retired', 'closed')
                        """,
                        (wid,),
                    ).fetchall()
                for r in rows:
                    key = (str(proj), str(r["session_id"]))
                    if key not in seen:
                        seen.add(key)
                        pairs.append((proj, str(r["session_id"])))
        # Also include any active creator/orchestrator sessions matching pane/ref in tracked projects.
        for proj in self._orchestrator_projects(orchestrator_id):
            if not orch_pane and not orch_ref:
                continue
            store = DocketStore(proj)
            with store.read_tx() as conn:
                rows = conn.execute(
                    """
                    SELECT session_id FROM sessions
                    WHERE role IN ('orchestrator', 'creator')
                      AND status NOT IN ('retired', 'closed')
                      AND ((? != '' AND pane_id = ?) OR (? != '' AND harness_session_ref = ?))
                    """,
                    (orch_pane, orch_pane, orch_ref, orch_ref),
                ).fetchall()
            for r in rows:
                key = (str(proj), str(r["session_id"]))
                if key not in seen:
                    seen.add(key)
                    pairs.append((proj, str(r["session_id"])))
        return pairs

    def watch_orchestrator(
        self,
        orchestrator_id: str,
        *,
        timeout: float = 1.0,
        poll_interval: float = 0.05,
        skip_sent: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Poll across all projects tracked by orchestrator_id for any actionable event."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            pairs = self._orchestrator_project_sessions(orchestrator_id)
            for proj, ses_id in pairs:
                store = DocketStore(proj)
                code, payload = watch_for_wake(
                    store,
                    session_id=ses_id,
                    skip_sent=skip_sent,
                    timeout=0.0,
                    poll_interval=poll_interval,
                )
                if code == 3:
                    return 3, {"project_root": str(proj), "orchestrator_id": orchestrator_id, **payload}
            if time.monotonic() >= deadline:
                return 0, {"wake": False, "exit_code": 0, "orchestrator_id": orchestrator_id}
            time.sleep(max(0.01, float(poll_interval)))

    def stop(self, orchestrator_id: str, *, herdr: HerdrClient | None = None) -> dict[str, Any]:
        """Close an orchestrator registration and clean up its companion conductor pane."""
        orch = self.get_orchestrator(orchestrator_id)
        if orch is None:
            raise NotFoundError("ORCHESTRATOR_NOT_FOUND", f"Orchestrator {orchestrator_id!r} not found.")
        now = utc_now()
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE orchestrators SET status = 'closed', updated_at = ?, closed_at = ? WHERE orchestrator_id = ?",
                (now, now, orchestrator_id),
            )
        remove_hook_subscription(orchestrator_id, orchestrator_id=orchestrator_id, state_dir=self.state_dir)
        if orch.get("harness_session_ref"):
            remove_hook_subscription(
                str(orch["harness_session_ref"]), orchestrator_id=orchestrator_id, state_dir=self.state_dir
            )
        closed_conductor = False
        cond_pane = str(orch.get("conductor_pane_id") or "").strip()
        if cond_pane and herdr is not None:
            try:
                herdr.close_pane(cond_pane)
                closed_conductor = True
            except HerdrError:
                closed_conductor = False
        return {
            "orchestrator_id": orchestrator_id,
            "status": "closed",
            "closed_conductor_pane": closed_conductor,
        }
