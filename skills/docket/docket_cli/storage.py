"""SQLite WAL state store and content-addressed blob storage for Docket V2."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Iterator

from .common import (
    SCHEMA_VERSION,
    _fsync_dir,
    atomic_write_bytes,
    canonical_json,
    ensure_private_dir,
    new_id,
    sha256_bytes,
    sha256_json,
    utc_now,
)
from .errors import IdempotencyError, StorageError

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

CORE_TABLES: tuple[str, ...] = (
    "schema_meta",
    "runs",
    "milestones",
    "contracts",
    "criteria",
    "boundary_rows",
    "rounds",
    "findings",
    "questions",
    "accepted_limitations",
    "conversations",
    "messages",
    "spawns",
    "sessions",
    "deliveries",
    "operations",
    "events",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    role_mode TEXT NOT NULL CHECK (role_mode IN ('2-role', '3-role')),
    authority_mode TEXT NOT NULL CHECK (authority_mode IN ('planner-proxy', 'direct-ui', 'os-isolated')),
    status TEXT NOT NULL CHECK (status IN ('active', 'completed', 'cancelled')),
    repo_root TEXT,
    planner_harness TEXT,
    planner_model TEXT,
    reviewer_harness TEXT,
    reviewer_model TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    integration_json TEXT,
    delegated INTEGER NOT NULL DEFAULT 0 CHECK (delegated IN (0, 1)),
    orchestrator_id TEXT,
    orchestrator_pane_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS milestones (
    milestone_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    code TEXT NOT NULL,
    seq INTEGER NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'planning',
            'critique',
            'building',
            'submitted',
            'changes_requested',
            'holding_for_user',
            'escalated',
            'approved',
            'cancelled'
        )
    ),
    builder_harness TEXT,
    builder_model TEXT,
    reviewer_harness TEXT,
    reviewer_model TEXT,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    active_contract_id TEXT,
    frozen_contract_id TEXT,
    baseline_tree TEXT,
    baseline_ref_json TEXT,
    baseline_verify_json TEXT,
    current_round INTEGER NOT NULL DEFAULT 0,
    correction_rounds INTEGER NOT NULL DEFAULT 0,
    max_correction_rounds INTEGER NOT NULL DEFAULT 2 CHECK (max_correction_rounds >= 0),
    hold_reason TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (run_id, code)
);

CREATE TABLE IF NOT EXISTS contracts (
    contract_id TEXT PRIMARY KEY,
    milestone_id TEXT NOT NULL REFERENCES milestones(milestone_id),
    version INTEGER NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'critique_pending', 'critiqued', 'frozen', 'superseded')
    ),
    summary TEXT NOT NULL,
    checklist_json TEXT NOT NULL DEFAULT '[]',
    verify_cmds_json TEXT NOT NULL DEFAULT '[]',
    critique_required INTEGER NOT NULL DEFAULT 0 CHECK (critique_required IN (0, 1)),
    critique_triggers_json TEXT NOT NULL DEFAULT '[]',
    critique_override TEXT CHECK (critique_override IS NULL OR critique_override IN ('skip', 'force')),
    critique_notes TEXT,
    contract_sha256 TEXT NOT NULL,
    frozen_by TEXT,
    frozen_instruction TEXT,
    frozen_at TEXT,
    is_post_freeze_amendment INTEGER NOT NULL DEFAULT 0 CHECK (is_post_freeze_amendment IN (0, 1)),
    amendment_reason TEXT,
    expects_edits INTEGER NOT NULL DEFAULT 1 CHECK (expects_edits IN (0, 1)),
    critique_scope_json TEXT,
    non_goals_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (milestone_id, version)
);

CREATE TABLE IF NOT EXISTS criteria (
    criterion_pk TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL REFERENCES contracts(contract_id),
    criterion_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('feature', 'fix')),
    description TEXT NOT NULL,
    boundary_check TEXT NOT NULL,
    check_cmd TEXT,
    check_spec_json TEXT,
    supersedes_limitation_id TEXT,
    UNIQUE (contract_id, criterion_id)
);

CREATE TABLE IF NOT EXISTS boundary_rows (
    row_id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL REFERENCES contracts(contract_id),
    seq INTEGER NOT NULL CHECK (seq >= 1),
    entry_point TEXT NOT NULL,
    state_read TEXT NOT NULL,
    write_side_effect TEXT NOT NULL,
    overlapping_actor TEXT NOT NULL,
    distinguishing_check TEXT NOT NULL,
    paths_json TEXT NOT NULL DEFAULT '[]',
    trigger_facts_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (contract_id, seq)
);

CREATE TABLE IF NOT EXISTS rounds (
    round_id TEXT PRIMARY KEY,
    milestone_id TEXT NOT NULL REFERENCES milestones(milestone_id),
    contract_id TEXT NOT NULL REFERENCES contracts(contract_id),
    round_number INTEGER NOT NULL CHECK (round_number >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('initial', 'correction', 'blocked')),
    status TEXT NOT NULL CHECK (
        status IN (
            'submitted',
            'blocked',
            'approved',
            'changes_requested',
            'holding_for_user',
            'escalated',
            'cancelled'
        )
    ),
    submitted_by TEXT NOT NULL,
    summary TEXT NOT NULL,
    candidate_tree TEXT,
    diff_blob_sha256 TEXT,
    changed_paths_json TEXT NOT NULL DEFAULT '[]',
    verify_status TEXT NOT NULL CHECK (verify_status IN ('not_run', 'passed', 'failed', 'skipped')),
    verify_log_blob_sha256 TEXT,
    verify_results_sha256 TEXT,
    empty_delta_note TEXT,
    fix_gate_json TEXT,
    evidence_sha256 TEXT NOT NULL,
    verdict TEXT CHECK (
        verdict IS NULL OR verdict IN ('approve', 'changes_requested', 'holding_for_user', 'escalated')
    ),
    verdict_by TEXT,
    verdict_summary TEXT,
    probe_note TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE (milestone_id, round_number)
);

CREATE TABLE IF NOT EXISTS findings (
    finding_id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL REFERENCES rounds(round_id),
    milestone_id TEXT NOT NULL REFERENCES milestones(milestone_id),
    code TEXT NOT NULL,
    bucket TEXT NOT NULL CHECK (bucket IN ('in_scope_defect', 'holding_question', 'queued_note')),
    criterion_id TEXT,
    title TEXT NOT NULL,
    observation TEXT NOT NULL,
    paths_json TEXT NOT NULL DEFAULT '[]',
    baseline_reproduced INTEGER NOT NULL DEFAULT 0 CHECK (baseline_reproduced IN (0, 1)),
    limitation_id TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('open', 'carried_regression', 'disputed', 'dropped_covered', 'resolved', 'waived', 'queued')
    ),
    resolution_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finding_key TEXT,
    scenario TEXT,
    impact TEXT,
    UNIQUE (round_id, code)
);

CREATE TABLE IF NOT EXISTS accepted_limitations (
    limitation_id TEXT PRIMARY KEY,
    statement TEXT NOT NULL,
    paths_json TEXT NOT NULL DEFAULT '[]',
    failure_signature TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL,
    accepted_by TEXT NOT NULL,
    accepted_instruction TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'retired')),
    retired_by TEXT,
    retired_reason TEXT,
    retired_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS questions (
    question_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    milestone_id TEXT REFERENCES milestones(milestone_id),
    round_id TEXT REFERENCES rounds(round_id),
    source_revision INTEGER,
    code TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (
        kind IN (
            'plan_decision',
            'holding_question',
            'dispute_limitation',
            'blocked_escalation',
            'round_cap_escalation'
        )
    ),
    finding_id TEXT REFERENCES findings(finding_id),
    limitation_id TEXT REFERENCES accepted_limitations(limitation_id),
    prompt TEXT NOT NULL,
    proposed_default TEXT,
    options_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('open', 'answered', 'cancelled')),
    answer_choice TEXT,
    answer_note TEXT,
    answered_by TEXT,
    question_key TEXT,
    origin TEXT,
    answered_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, code)
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(run_id),
    milestone_id TEXT REFERENCES milestones(milestone_id),
    phase TEXT CHECK (phase IS NULL OR phase IN ('plan', 'build', 'review')),
    mode TEXT NOT NULL CHECK (mode IN ('pair', 'group')),
    topic TEXT NOT NULL,
    brief_blob_sha256 TEXT,
    participants_json TEXT NOT NULL,
    floor_holder TEXT,
    round_number INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    max_rounds INTEGER NOT NULL DEFAULT 4 CHECK (max_rounds >= 1),
    status TEXT NOT NULL CHECK (status IN ('open', 'concluded', 'cancelled')),
    conclusion_summary TEXT,
    dissent_json TEXT NOT NULL DEFAULT '[]',
    creator_session_id TEXT,
    creator_pane_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
    seq INTEGER NOT NULL CHECK (seq >= 1),
    round_number INTEGER NOT NULL CHECK (round_number >= 1),
    sender TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (
        kind IN ('position', 'question', 'proposal', 'critique', 'dissent', 'synthesis', 'answer', 'note', 'comment')
    ),
    body_blob_sha256 TEXT NOT NULL,
    body_preview TEXT NOT NULL,
    reply_to_seq INTEGER,
    next_floor TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (conversation_id, seq)
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    workflow_kind TEXT NOT NULL CHECK (workflow_kind IN ('run', 'discuss', 'spawn')),
    workflow_id TEXT NOT NULL,
    milestone_id TEXT REFERENCES milestones(milestone_id),
    role TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    herdr_name TEXT,
    harness TEXT,
    model TEXT,
    pane_id TEXT,
    harness_session_ref TEXT,
    transcript_path TEXT,
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    last_seen_event_id INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'idle', 'retired', 'closed')),
    retired_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS spawns (
    spawn_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    run_id TEXT REFERENCES runs(run_id),
    milestone_id TEXT REFERENCES milestones(milestone_id),
    phase TEXT CHECK (phase IS NULL OR phase IN ('plan', 'build', 'review')),
    worker_name TEXT NOT NULL,
    harness TEXT,
    model TEXT,
    write_policy TEXT NOT NULL CHECK (write_policy IN ('read_only', 'isolated_output', 'handoff_writer')),
    wake_mode TEXT NOT NULL CHECK (wake_mode IN ('each', 'all')),
    max_parallel INTEGER NOT NULL DEFAULT 4 CHECK (max_parallel >= 1),
    brief_blob_sha256 TEXT NOT NULL,
    output_path TEXT,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    result_blob_sha256 TEXT,
    result_summary TEXT,
    error_text TEXT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    creator_session_id TEXT,
    creator_pane_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_kind TEXT NOT NULL CHECK (workflow_kind IN ('run', 'discuss', 'spawn', 'limitation', 'system')),
    workflow_id TEXT NOT NULL,
    milestone_id TEXT,
    event_type TEXT NOT NULL,
    target_role TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    event_id INTEGER NOT NULL REFERENCES events(event_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    generation INTEGER NOT NULL CHECK (generation >= 1),
    payload_blob_sha256 TEXT NOT NULL,
    method TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'started', 'picked_up', 'failed')),
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    last_nudge_at TEXT,
    unconfirmed_alerted_at TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    request_id TEXT PRIMARY KEY,
    command TEXT NOT NULL,
    caller TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_milestones_run_seq ON milestones(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_contracts_milestone_version ON contracts(milestone_id, version);
CREATE INDEX IF NOT EXISTS idx_rounds_milestone_num ON rounds(milestone_id, round_number);
CREATE INDEX IF NOT EXISTS idx_findings_milestone_status ON findings(milestone_id, status);
CREATE INDEX IF NOT EXISTS idx_questions_run_status ON questions(run_id, status);
CREATE INDEX IF NOT EXISTS idx_limitations_status ON accepted_limitations(status);
CREATE INDEX IF NOT EXISTS idx_messages_conv_seq ON messages(conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_spawns_batch_status ON spawns(batch_id, status);
CREATE INDEX IF NOT EXISTS idx_sessions_workflow_status ON sessions(workflow_kind, workflow_id, status);
CREATE INDEX IF NOT EXISTS idx_deliveries_session_status ON deliveries(session_id, status);
CREATE INDEX IF NOT EXISTS idx_events_workflow_cursor ON events(workflow_kind, workflow_id, event_id);
"""



# Columns added after a table's first release; the open-time check and the migration both read this list.
ADDITIVE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("criteria", "check_cmd", "TEXT"),
    ("criteria", "check_spec_json", "TEXT"),
    ("milestones", "baseline_verify_json", "TEXT"),
    ("rounds", "verify_results_sha256", "TEXT"),
    ("rounds", "empty_delta_note", "TEXT"),
    ("contracts", "expects_edits", "INTEGER NOT NULL DEFAULT 1"),
    ("runs", "integration_json", "TEXT"),
    ("questions", "round_id", "TEXT REFERENCES rounds(round_id)"),
    ("questions", "source_revision", "INTEGER"),
    ("sessions", "herdr_name", "TEXT"),
    ("sessions", "last_seen_event_id", "INTEGER NOT NULL DEFAULT 0"),
    ("spawns", "seq", "INTEGER NOT NULL DEFAULT 0"),
    ("deliveries", "last_nudge_at", "TEXT"),
    ("conversations", "creator_session_id", "TEXT"),
    ("findings", "finding_key", "TEXT"),
    ("findings", "scenario", "TEXT"),
    ("findings", "impact", "TEXT"),
    ("sessions", "transcript_path", "TEXT"),
    ("questions", "question_key", "TEXT"),
    ("questions", "origin", "TEXT"),
    ("contracts", "critique_scope_json", "TEXT"),
    ("deliveries", "unconfirmed_alerted_at", "TEXT"),
    ("contracts", "non_goals_json", "TEXT"),
    ("runs", "delegated", "INTEGER NOT NULL DEFAULT 0"),
    ("runs", "orchestrator_id", "TEXT"),
    ("runs", "orchestrator_pane_id", "TEXT"),
    ("conversations", "creator_pane_id", "TEXT"),
    ("spawns", "creator_session_id", "TEXT"),
    ("spawns", "creator_pane_id", "TEXT"),
)

class DocketStore:
    """Single-writer SQLite WAL store with fsynced content-addressed blobs."""

    def __init__(self, project_root: Path | str) -> None:
        self.project_root = Path(project_root).resolve()
        self.data_root = self.project_root / ".docket" / "v2"
        self.db_path = self.data_root / "state.db"
        self.blobs_dir = self.data_root / "blobs"
        self.git_objects_dir = self.data_root / "git-objects"
        self._schema_checked = False
        self.bound_session: dict[str, Any] | None = None

    def _ensure_dirs(self) -> None:
        docket_parent = self.project_root / ".docket"
        docket_parent.mkdir(parents=True, exist_ok=True)
        ensure_private_dir(self.data_root)
        ensure_private_dir(self.blobs_dir)
        ensure_private_dir(self.git_objects_dir)

    def _connect(self, *, set_wal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        if set_wal:
            wal_row = self._execute_locked(conn, "PRAGMA journal_mode = WAL").fetchone()
            mode = str(wal_row[0]).strip().lower() if wal_row is not None else ""
            if mode != "wal":
                conn.close()
                raise StorageError(
                    "WAL_UNSUPPORTED",
                    f"Expected SQLite WAL journal_mode, got {mode!r}.",
                    details={"journal_mode": mode, "db_path": str(self.db_path)},
                )
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _execute_locked(self, conn: sqlite3.Connection, statement: str) -> sqlite3.Cursor:
        try:
            return conn.execute(statement)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                raise StorageError(
                    "DB_BUSY",
                    f"SQLite store at {self.db_path} remained busy after lock wait: {exc}",
                    details={"db_path": str(self.db_path)},
                ) from exc
            raise

    def _begin_with_retry(self, conn: sqlite3.Connection, statement: str) -> None:
        self._execute_locked(conn, statement)

    def _ensure_column(
        self, conn: sqlite3.Connection, table: str, column: str, ddl_type: str
    ) -> None:
        cols = {
            str(r["name"])
            for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        if column not in cols:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl_type}')

    def _migrate_schema_in_tx(
        self, conn: sqlite3.Connection, *, authority_mode: str = "planner-proxy"
    ) -> None:
        expected_int = int(SCHEMA_VERSION)
        meta_tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
        ).fetchone()
        if meta_tbl is not None:
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is not None:
                try:
                    found_int = int(str(row["value"]).strip())
                except ValueError as exc:
                    raise StorageError(
                        "SCHEMA_VERSION_MISMATCH",
                        f"Unsupported schema_version {row['value']!r}; expected {expected_int!r}.",
                        details={"found": row["value"], "expected": str(expected_int)},
                    ) from exc
                if found_int > expected_int:
                    raise StorageError(
                        "SCHEMA_VERSION_MISMATCH",
                        f"Unsupported schema_version {row['value']!r}; expected <= {expected_int!r}.",
                        details={"found": row["value"], "expected": str(expected_int)},
                    )

        for table, column, ddl_type in ADDITIVE_COLUMNS:
            self._ensure_column(conn, table, column, ddl_type)

        conn.execute(
            """
            DELETE FROM deliveries
            WHERE rowid NOT IN (
                SELECT best_rowid FROM (
                    SELECT rowid AS best_rowid,
                           ROW_NUMBER() OVER (
                               PARTITION BY event_id, session_id, generation
                               ORDER BY CASE status
                                   WHEN 'picked_up' THEN 5
                                   WHEN 'started' THEN 4
                                   WHEN 'sent' THEN 3
                                   WHEN 'pending' THEN 2
                                   WHEN 'failed' THEN 1
                                   ELSE 0
                               END DESC, updated_at DESC, rowid DESC
                           ) AS rn
                    FROM deliveries
                ) WHERE rn = 1
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_unique_esg ON deliveries(event_id, session_id, generation)"
        )
        prov_row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'question_round_provenance_v1'"
        ).fetchone()
        if prov_row is None or prov_row["value"] != "1":
            conn.execute(
                """
                UPDATE questions
                SET round_id = (
                    SELECT f.round_id
                    FROM findings f
                    WHERE f.finding_id = questions.finding_id
                )
                WHERE finding_id IS NOT NULL
                  AND (
                      round_id IS NULL
                      OR round_id != (
                          SELECT f.round_id FROM findings f WHERE f.finding_id = questions.finding_id
                      )
                  )
                """
            )
            conn.execute(
                """
                INSERT INTO schema_meta (key, value) VALUES ('question_round_provenance_v1', '1')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """
            )
        conn.execute(
            """
            UPDATE questions
            SET round_id = (
                SELECT f.round_id
                FROM findings f
                WHERE f.finding_id = questions.finding_id
            )
            WHERE round_id IS NULL AND finding_id IS NOT NULL
            """
        )
        conn.execute(
            """
            UPDATE questions
            SET round_id = (
                SELECT r.round_id
                FROM milestones m
                JOIN rounds r ON r.milestone_id = m.milestone_id AND r.round_number = m.current_round
                WHERE m.milestone_id = questions.milestone_id
            )
            WHERE status = 'open'
              AND round_id IS NULL
              AND finding_id IS NULL
              AND milestone_id IS NOT NULL
              AND kind IN ('blocked_escalation', 'round_cap_escalation')
            """
        )

        conn.execute(
            """
            INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(expected_int),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('created_at', ?)",
            (utc_now(),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('authority_mode', ?)",
            (authority_mode,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('conductor_cursor', '0')"
        )

    def _require_db(self) -> None:
        if not self.db_path.exists():
            raise StorageError(
                "NOT_INITIALIZED",
                f"Docket V2 store not initialized at {self.db_path}; run `docket init` first.",
                details={"db_path": str(self.db_path)},
            )
        if self._schema_checked:
            return
        conn = self._connect()
        try:
            self._begin_with_retry(conn, "BEGIN DEFERRED")
            try:
                meta_tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
                ).fetchone()
                if meta_tbl is None:
                    raise StorageError(
                        "SCHEMA_VERSION_MISMATCH",
                        f"Store at {self.db_path} is missing schema_meta; run `docket init`.",
                    )
                row = conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                raw_ver = str(row["value"]).strip() if row is not None else "0"
                try:
                    found_ver = int(raw_ver)
                except ValueError as exc:
                    raise StorageError(
                        "SCHEMA_VERSION_MISMATCH",
                        f"Unsupported schema_version {raw_ver!r}; expected {SCHEMA_VERSION}.",
                    ) from exc
                if found_ver > SCHEMA_VERSION:
                    raise StorageError(
                        "SCHEMA_VERSION_MISMATCH",
                        f"Unsupported schema_version {raw_ver!r}; expected <= {SCHEMA_VERSION}.",
                        details={"found": raw_ver, "expected": str(SCHEMA_VERSION)},
                    )
                idx_row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_deliveries_unique_esg'"
                ).fetchone()
                f_tbl_row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'findings'"
                ).fetchone()
                prov_row = conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'question_round_provenance_v1'"
                ).fetchone()
                missing_columns = any(
                    column not in {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
                    for table, column, _ in ADDITIVE_COLUMNS
                )
                needs_findings_rebuild = f_tbl_row is not None and "'waived'" not in str(f_tbl_row["sql"] or "")
                needs_migrate = (
                    found_ver < SCHEMA_VERSION
                    or idx_row is None
                    or needs_findings_rebuild
                    or prov_row is None
                    or prov_row["value"] != "1"
                    or missing_columns
                )
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        finally:
            conn.close()

        if needs_migrate:
            self._open_and_migrate_db(authority_mode="planner-proxy", create_missing=False)
        self._schema_checked = True

    def _open_and_migrate_db(
        self, *, authority_mode: str = "planner-proxy", create_missing: bool = False
    ) -> None:
        mconn = self._connect(set_wal=True)
        rebuild_findings = False
        try:
            f_ddl_row = mconn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'findings'"
            ).fetchone()
            rebuild_findings = f_ddl_row is not None and "'waived'" not in str(f_ddl_row["sql"] or "")
            if rebuild_findings:
                mconn.execute("PRAGMA foreign_keys = OFF")
            self._begin_with_retry(mconn, "BEGIN IMMEDIATE")
            try:
                if create_missing:
                    meta_tbl = mconn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
                    ).fetchone()
                    if meta_tbl is not None:
                        row = mconn.execute(
                            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                        ).fetchone()
                        if row is not None:
                            try:
                                found_int = int(str(row["value"]).strip())
                            except ValueError as exc:
                                raise StorageError(
                                    "SCHEMA_VERSION_MISMATCH",
                                    f"Unsupported schema_version {row['value']!r}; expected {SCHEMA_VERSION}.",
                                ) from exc
                            if found_int > SCHEMA_VERSION:
                                raise StorageError(
                                    "SCHEMA_VERSION_MISMATCH",
                                    f"Unsupported schema_version {row['value']!r}; expected <= {SCHEMA_VERSION}.",
                                    details={"found": row["value"], "expected": str(SCHEMA_VERSION)},
                                )
                    for stmt in SCHEMA_SQL.split(";"):
                        clean_stmt = stmt.strip()
                        if clean_stmt:
                            mconn.execute(clean_stmt)
                if rebuild_findings:
                    mconn.execute(
                        """
                        CREATE TABLE findings_v3 (
                            finding_id TEXT PRIMARY KEY,
                            round_id TEXT NOT NULL REFERENCES rounds(round_id),
                            milestone_id TEXT NOT NULL REFERENCES milestones(milestone_id),
                            code TEXT NOT NULL,
                            bucket TEXT NOT NULL CHECK (bucket IN ('in_scope_defect', 'holding_question', 'queued_note')),
                            criterion_id TEXT,
                            title TEXT NOT NULL,
                            observation TEXT NOT NULL,
                            paths_json TEXT NOT NULL DEFAULT '[]',
                            baseline_reproduced INTEGER NOT NULL DEFAULT 0 CHECK (baseline_reproduced IN (0, 1)),
                            limitation_id TEXT,
                            status TEXT NOT NULL CHECK (
                                status IN ('open', 'carried_regression', 'disputed', 'dropped_covered', 'resolved', 'waived', 'queued')
                            ),
                            resolution_note TEXT,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            UNIQUE (round_id, code)
                        )
                        """
                    )
                    mconn.execute(
                        """
                        INSERT INTO findings_v3 (
                            finding_id, round_id, milestone_id, code, bucket, criterion_id, title,
                            observation, paths_json, baseline_reproduced, limitation_id, status,
                            resolution_note, created_at, updated_at
                        )
                        SELECT finding_id, round_id, milestone_id, code, bucket, criterion_id, title,
                               observation, paths_json, baseline_reproduced, limitation_id, status,
                               resolution_note, created_at, updated_at
                        FROM findings
                        """
                    )
                    mconn.execute("DROP TABLE findings")
                    mconn.execute("ALTER TABLE findings_v3 RENAME TO findings")
                    mconn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_findings_milestone_status ON findings(milestone_id, status)"
                    )
                self._migrate_schema_in_tx(mconn, authority_mode=authority_mode)
                if rebuild_findings:
                    fk_errs = mconn.execute("PRAGMA foreign_key_check").fetchall()
                    if fk_errs:
                        raise StorageError(
                            "MIGRATION_FK_ERROR",
                            "Foreign key check failed after findings table migration.",
                        )
                mconn.execute("COMMIT")
            except BaseException:
                if mconn.in_transaction:
                    mconn.execute("ROLLBACK")
                raise
        finally:
            if rebuild_findings:
                try:
                    mconn.execute("PRAGMA foreign_keys = ON")
                except sqlite3.Error:
                    pass
            mconn.close()

    def init_db(self, *, authority_mode: str = "planner-proxy") -> dict[str, Any]:
        """Initialize private directories, SQLite WAL schema, and metadata atomically."""
        if authority_mode not in {"planner-proxy", "direct-ui", "os-isolated"}:
            raise StorageError(
                "INVALID_AUTHORITY_MODE",
                f"Unknown authority_mode {authority_mode!r}.",
            )
        self._ensure_dirs()
        self._open_and_migrate_db(authority_mode=authority_mode, create_missing=True)
        self._schema_checked = True
        os.chmod(self.db_path, 0o600)
        return self.db_info()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.read_tx() as conn:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO schema_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def project_authority_mode(self) -> str:
        mode = self.get_meta("authority_mode", "planner-proxy") or "planner-proxy"
        return mode if mode in {"planner-proxy", "direct-ui", "os-isolated"} else "planner-proxy"

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute a serialized SQLite write transaction using BEGIN IMMEDIATE."""
        self._require_db()
        conn = self._connect()
        try:
            self._begin_with_retry(conn, "BEGIN IMMEDIATE")
            try:
                yield conn
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                msg = str(exc).lower()
                if "locked" in msg or "busy" in msg:
                    raise StorageError(
                        "DB_BUSY",
                        f"SQLite store at {self.db_path} remained busy during write_tx: {exc}",
                        details={"db_path": str(self.db_path)},
                    ) from exc
                raise
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if conn.in_transaction:
                    self._execute_locked(conn, "COMMIT")
        finally:
            conn.close()

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute a point-in-time consistent WAL read snapshot."""
        self._require_db()
        conn = self._connect()
        try:
            self._begin_with_retry(conn, "BEGIN DEFERRED")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
        finally:
            conn.close()

    def _blob_path(self, digest: str) -> Path:
        if not _HEX64_RE.fullmatch(digest):
            raise StorageError(
                "INVALID_BLOB_DIGEST",
                f"Invalid SHA-256 blob digest: {digest!r}.",
                details={"digest": digest},
            )
        return self.blobs_dir / digest[:2] / digest

    def put_blob(self, data: bytes | str) -> str:
        """Write content-addressed data outside any SQLite transaction and return its SHA-256."""
        self._ensure_dirs()
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        digest = sha256_bytes(raw)
        path = self._blob_path(digest)
        if path.exists():
            try:
                existing = path.read_bytes()
            except OSError as exc:
                raise StorageError(
                    "BLOB_READ_FAILED",
                    f"Failed reading existing blob {digest}: {exc}",
                    details={"digest": digest, "path": str(path)},
                ) from exc
            if sha256_bytes(existing) != digest:
                raise StorageError(
                    "BLOB_CORRUPT",
                    f"Existing blob {digest} failed integrity verification.",
                    details={"digest": digest, "path": str(path)},
                )
            _fsync_dir(path.parent)
            return digest
        atomic_write_bytes(path, raw, mode=0o600)
        return digest

    def get_blob(self, digest: str) -> bytes:
        """Read and verify a content-addressed blob by SHA-256 digest."""
        path = self._blob_path(digest)
        if not path.exists():
            raise StorageError(
                "BLOB_MISSING",
                f"Blob {digest} is missing on disk.",
                details={"digest": digest, "path": str(path)},
            )
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise StorageError(
                "BLOB_READ_FAILED",
                f"Failed reading blob {digest}: {exc}",
                details={"digest": digest, "path": str(path)},
            ) from exc
        actual = sha256_bytes(raw)
        if actual != digest:
            raise StorageError(
                "BLOB_CORRUPT",
                f"Blob {digest} failed SHA-256 verification (got {actual}).",
                details={"digest": digest, "actual": actual, "path": str(path)},
            )
        return raw

    def get_blob_text(self, digest: str) -> str:
        """Read and UTF-8 decode a content-addressed blob."""
        try:
            return self.get_blob(digest).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StorageError(
                "BLOB_DECODE_FAILED",
                f"Blob {digest} is not valid UTF-8: {exc}",
                details={"digest": digest},
            ) from exc

    def lookup_operation(
        self,
        request_id: str | None,
        command: str,
        caller: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Look up a previously committed request_id outside write_tx before preflight/slow I/O."""
        req_id = (request_id or "").strip()
        if not req_id:
            return None
        payload_sha = sha256_json(payload)
        with self.read_tx() as conn:
            existing = conn.execute(
                "SELECT command, caller, payload_sha256, response_json FROM operations WHERE request_id = ?",
                (req_id,),
            ).fetchone()
        if existing is None:
            return None
        if (
            existing["command"] == command
            and existing["caller"] == caller
            and existing["payload_sha256"] == payload_sha
        ):
            return json.loads(existing["response_json"])
        raise IdempotencyError(
            "IDEMPOTENCY_CONFLICT",
            f"request_id {req_id!r} already used for a different command, caller, or payload.",
            details={
                "request_id": req_id,
                "recorded_command": existing["command"],
                "recorded_caller": existing["caller"],
                "command": command,
                "caller": caller,
            },
        )

    def run_idempotent_ex(
        self,
        request_id: str | None,
        command: str,
        caller: str,
        payload: dict[str, Any],
        fn: Callable[[sqlite3.Connection], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        """Run a mutating command inside write_tx with idempotency, returning (result, replayed)."""
        req_id = (request_id or "").strip() or new_id("req")
        payload_sha = sha256_json(payload)

        with self.write_tx() as conn:
            if self.bound_session is not None and command != "session.register":
                from .errors import AuthError

                bs_id = str(self.bound_session["session_id"])
                bs_gen = int(self.bound_session["generation"])
                bs_row = conn.execute(
                    "SELECT status, generation FROM sessions WHERE session_id = ?",
                    (bs_id,),
                ).fetchone()
                if bs_row is None:
                    raise AuthError("SESSION_NOT_FOUND", f"Bound session {bs_id!r} no longer exists.")
                if bs_row["status"] in {"retired", "closed"}:
                    raise AuthError(
                        "SESSION_RETIRED",
                        f"Bound session {bs_id!r} is {bs_row['status']!r} and can no longer mutate state.",
                    )
                if int(bs_row["generation"]) != bs_gen:
                    raise AuthError(
                        "SESSION_RETIRED",
                        f"Bound session {bs_id!r} generation changed ({bs_row['generation']} != {bs_gen}).",
                    )

            existing = conn.execute(
                "SELECT command, caller, payload_sha256, response_json FROM operations WHERE request_id = ?",
                (req_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["command"] == command
                    and existing["caller"] == caller
                    and existing["payload_sha256"] == payload_sha
                ):
                    return json.loads(existing["response_json"]), True
                raise IdempotencyError(
                    "IDEMPOTENCY_CONFLICT",
                    f"request_id {req_id!r} already used for a different command, caller, or payload.",
                    details={
                        "request_id": req_id,
                        "recorded_command": existing["command"],
                        "recorded_caller": existing["caller"],
                        "command": command,
                        "caller": caller,
                    },
                )

            result = dict(fn(conn))
            result["request_id"] = req_id
            conn.execute(
                """
                INSERT INTO operations (request_id, command, caller, payload_sha256, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (req_id, command, caller, payload_sha, canonical_json(result), utc_now()),
            )
            return result, False

    def update_operation_result(
        self, request_id: str, command: str, result: dict[str, Any]
    ) -> None:
        """Persist post-commit metadata (e.g. cleanup outcome) on a stored idempotent result."""
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE operations SET response_json = ? WHERE request_id = ? AND command = ?",
                (canonical_json(result), request_id, command),
            )

    def run_idempotent(
        self,
        request_id: str | None,
        command: str,
        caller: str,
        payload: dict[str, Any],
        fn: Callable[[sqlite3.Connection], dict[str, Any]],
    ) -> dict[str, Any]:
        """Run a mutating command inside write_tx with caller request_id idempotency."""
        result, _ = self.run_idempotent_ex(request_id, command, caller, payload, fn)
        return result

    def emit_event(
        self,
        conn: sqlite3.Connection,
        workflow_kind: str,
        workflow_id: str,
        event_type: str,
        *,
        milestone_id: str | None = None,
        target_role: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        """Append an outbox event within the active transaction and return event_id."""
        cursor = conn.execute(
            """
            INSERT INTO events (
                workflow_kind, workflow_id, milestone_id, event_type, target_role, payload_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workflow_kind,
                workflow_id,
                milestone_id,
                event_type,
                target_role,
                canonical_json(payload or {}),
                utc_now(),
            ),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    def read_events(
        self,
        *,
        after_event_id: int = 0,
        workflow_kind: str | None = None,
        workflow_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Read outbox events after after_event_id in ascending order."""
        clauses = ["event_id > ?"]
        params: list[Any] = [int(after_event_id)]
        if workflow_kind is not None:
            clauses.append("workflow_kind = ?")
            params.append(workflow_kind)
        if workflow_id is not None:
            clauses.append("workflow_id = ?")
            params.append(workflow_id)
        params.append(max(1, int(limit)))
        sql = (
            "SELECT event_id, workflow_kind, workflow_id, milestone_id, event_type, "
            "target_role, payload_json, created_at FROM events "
            f"WHERE {' AND '.join(clauses)} ORDER BY event_id ASC LIMIT ?"
        )
        with self.read_tx() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "event_id": int(row["event_id"]),
                "workflow_kind": row["workflow_kind"],
                "workflow_id": row["workflow_id"],
                "milestone_id": row["milestone_id"],
                "event_type": row["event_type"],
                "target_role": row["target_role"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def db_info(self) -> dict[str, Any]:
        """Inspect store configuration, PRAGMA state, tables, and cursor."""
        with self.read_tx() as conn:
            meta_rows = conn.execute("SELECT key, value FROM schema_meta").fetchall()
            meta = {row["key"]: row["value"] for row in meta_rows}
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            table_rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            tables = [row["name"] for row in table_rows]
            counts: dict[str, int] = {}
            for name in tables:
                counts[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            cursor_row = conn.execute("SELECT COALESCE(MAX(event_id), 0) AS cur FROM events").fetchone()
            cursor = int(cursor_row["cur"]) if cursor_row is not None else 0

        return {
            "project_root": str(self.project_root),
            "db_path": str(self.db_path),
            "blobs_dir": str(self.blobs_dir),
            "schema_version": int(meta.get("schema_version", 0)),
            "journal_mode": str(journal_mode),
            "foreign_keys": foreign_keys,
            "synchronous": synchronous,
            "tables": tables,
            "counts": counts,
            "cursor": cursor,
        }

    def register_managed_checkout(
        self, run_id: str, name: str, dev: int, ino: int, tree_sha: str, nonce: str
    ) -> None:
        """Record inode and random per-export nonce of a Docket-created managed checkout directory."""
        key = f"managed_checkout:{run_id}:{name}"
        val = canonical_json({"dev": int(dev), "ino": int(ino), "tree_sha": tree_sha, "nonce": nonce})
        self.set_meta(key, val)

    def get_managed_checkout(self, run_id: str, name: str) -> dict[str, Any] | None:
        """Return stored inode metadata for a managed checkout directory, if any."""
        raw = self.get_meta(f"managed_checkout:{run_id}:{name}")
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    def get_managed_checkouts(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Return all managed checkout records keyed by child directory name for run_id."""
        prefix = f"managed_checkout:{run_id}:"
        with self.read_tx() as conn:
            rows = conn.execute(
                "SELECT key, value FROM schema_meta WHERE key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            k = str(row["key"])
            name = k[len(prefix) :]
            try:
                val = json.loads(str(row["value"]))
            except ValueError:
                continue
            if isinstance(val, dict):
                out[name] = val
        return out

    def clear_managed_checkouts(self, run_id: str, names: list[str] | None = None) -> None:
        """Delete managed checkout inode records for run_id (all or selected names)."""
        with self.write_tx() as conn:
            if names is None:
                conn.execute(
                    "DELETE FROM schema_meta WHERE key LIKE ?",
                    (f"managed_checkout:{run_id}:%",),
                )
            else:
                for name in names:
                    conn.execute(
                        "DELETE FROM schema_meta WHERE key = ?",
                        (f"managed_checkout:{run_id}:{name}",),
                    )

    def set_pending_checkout(self, run_id: str, name: str, intent: dict[str, Any]) -> None:
        """Persist pre-publish checkout ownership intent under schema_meta for crash recovery."""
        self.set_meta(f"pending_checkout:{run_id}:{name}", canonical_json(intent))

    def get_pending_checkout(self, run_id: str, name: str) -> dict[str, Any] | None:
        """Return any pending checkout publish intent for (run_id, name)."""
        raw = self.get_meta(f"pending_checkout:{run_id}:{name}")
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    def get_pending_checkouts(self, run_id: str) -> dict[str, dict[str, Any]]:
        """Return all pending checkout publish intents keyed by directory name for run_id."""
        prefix = f"pending_checkout:{run_id}:"
        with self.read_tx() as conn:
            rows = conn.execute(
                "SELECT key, value FROM schema_meta WHERE key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            k = str(row["key"])
            name = k[len(prefix) :]
            try:
                val = json.loads(str(row["value"]))
            except ValueError:
                continue
            if isinstance(val, dict):
                out[name] = val
        return out

    def clear_pending_checkout(self, run_id: str, name: str) -> None:
        """Delete any pending checkout publish intent for (run_id, name)."""
        with self.write_tx() as conn:
            conn.execute(
                "DELETE FROM schema_meta WHERE key = ?",
                (f"pending_checkout:{run_id}:{name}",),
            )
