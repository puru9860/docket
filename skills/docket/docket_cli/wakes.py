"""Stop-hook wake watching, generation-bound pickup receipts, and docket doctor."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any

from .catalog import detect_environment
from .common import new_id, utc_now
from .errors import ConflictError, NotFoundError
from .storage import DocketStore

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"


def watch_for_wake(
    store: DocketStore,
    *,
    after_event_id: int = 0,
    workflow_kind: str | None = None,
    workflow_id: str | None = None,
    target_role: str | None = None,
    session_id: str | None = None,
    timeout: float = 1.0,
    poll_interval: float = 0.05,
) -> tuple[int, dict[str, Any]]:
    """Wait up to timeout seconds for a matching actionable event; exit 3 on wake, 0 otherwise."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    cursor = int(after_event_id)

    while True:
        events = store.read_events(
            after_event_id=cursor,
            workflow_kind=workflow_kind,
            workflow_id=workflow_id,
            limit=50,
        )
        for ev in events:
            cursor = max(cursor, int(ev["event_id"]))
            if target_role is not None and ev.get("target_role") != target_role:
                continue
            banner = (
                f"[docket wake] {ev['event_type']} "
                f"({ev['workflow_kind']}:{ev['workflow_id']} event={ev['event_id']})"
            )
            return 3, {
                "wake": True,
                "exit_code": 3,
                "event": ev,
                "session_id": session_id,
                "banner": banner,
            }

        if time.monotonic() >= deadline:
            return 0, {"wake": False, "exit_code": 0, "cursor": cursor}
        time.sleep(max(0.01, float(poll_interval)))


def ack_pickup(
    store: DocketStore,
    *,
    delivery_id: str,
    session_id: str,
    generation: int,
    caller: str = "builder",
    request_id: str | None = None,
) -> dict[str, Any]:
    """Acknowledge event pickup strictly bound to session_id and generation."""
    payload = {
        "delivery_id": delivery_id,
        "session_id": session_id,
        "generation": int(generation),
    }

    def op(conn: sqlite3.Connection) -> dict[str, Any]:
        dlv = conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()
        if dlv is None:
            raise NotFoundError("DELIVERY_NOT_FOUND", f"Delivery {delivery_id!r} not found.")
        ses = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if ses is None:
            raise NotFoundError("SESSION_NOT_FOUND", f"Session {session_id!r} not found.")
        if dlv["session_id"] != session_id:
            raise ConflictError(
                "SESSION_MISMATCH",
                f"Delivery {delivery_id!r} belongs to {dlv['session_id']!r}, not {session_id!r}.",
            )
        if int(dlv["generation"]) != int(generation) or int(ses["generation"]) != int(generation):
            raise ConflictError(
                "STALE_GENERATION",
                "Delivery pickup rejected because session generation does not match.",
                details={
                    "requested": int(generation),
                    "delivery_generation": int(dlv["generation"]),
                    "session_generation": int(ses["generation"]),
                },
            )
        now = utc_now()
        conn.execute(
            "UPDATE deliveries SET status = 'picked_up', updated_at = ? WHERE delivery_id = ?",
            (now, delivery_id),
        )
        conn.execute(
            "UPDATE sessions SET status = 'active', updated_at = ? WHERE session_id = ? AND status IN ('pending', 'idle')",
            (now, session_id),
        )
        return {
            "delivery_id": delivery_id,
            "session_id": session_id,
            "generation": int(generation),
            "status": "picked_up",
        }

    return store.run_idempotent(request_id, "delivery.ack", caller, payload, op)


def run_doctor(
    store: DocketStore,
    *,
    test_wake: bool = False,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Check runtime prerequisites, hook scripts, environment detection, and optional wake self-test."""
    py_ok = sys.version_info >= (3, 11)
    wake_sh = HOOKS_DIR / "wake.sh"
    agy_sh = HOOKS_DIR / "agy-wake.sh"
    hooks_info = {
        "wake_sh": {
            "path": str(wake_sh),
            "exists": wake_sh.is_file(),
            "executable": os.access(wake_sh, os.X_OK),
        },
        "agy_wake_sh": {
            "path": str(agy_sh),
            "exists": agy_sh.is_file(),
            "executable": os.access(agy_sh, os.X_OK),
        },
    }
    db_initialized = store.db_path.exists()
    db_state = store.db_info() if db_initialized else None
    env_info = detect_environment(config_dir=config_dir)

    test_wake_result: dict[str, Any] | None = None
    if test_wake:
        with tempfile.TemporaryDirectory() as tmp:
            tstore = DocketStore(Path(tmp))
            tstore.init_db()
            sha = tstore.put_blob("wake test payload")
            ses_id = new_id("ses")
            dlv_id = new_id("dlv")
            now = utc_now()
            with tstore.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, role, agent_name,
                        generation, status, created_at, updated_at
                    ) VALUES (?, 'run', 'R_TEST', 'builder', 'test-agent', 2, 'active', ?, ?)
                    """,
                    (ses_id, now, now),
                )
                ev_id = tstore.emit_event(
                    conn, "run", "R_TEST", "contract.frozen", target_role="builder"
                )
                conn.execute(
                    """
                    INSERT INTO deliveries (
                        delivery_id, event_id, session_id, generation, payload_blob_sha256,
                        method, status, attempt, created_at, updated_at
                    ) VALUES (?, ?, ?, 2, ?, 'test', 'sent', 1, ?, ?)
                    """,
                    (dlv_id, ev_id, ses_id, sha, now, now),
                )

            exit_code, wake_payload = watch_for_wake(
                tstore, after_event_id=0, workflow_kind="run", workflow_id="R_TEST", target_role="builder", timeout=0.2
            )
            stale_rejected = False
            try:
                ack_pickup(tstore, delivery_id=dlv_id, session_id=ses_id, generation=1)
            except ConflictError as exc:
                stale_rejected = exc.code == "STALE_GENERATION"
            ack_ok = ack_pickup(tstore, delivery_id=dlv_id, session_id=ses_id, generation=2)
            test_wake_result = {
                "passed": exit_code == 3 and stale_rejected and ack_ok["status"] == "picked_up",
                "watch_exit_code": exit_code,
                "stale_generation_rejected": stale_rejected,
                "pickup_status": ack_ok["status"],
                "banner": wake_payload.get("banner"),
            }

    all_ok = (
        py_ok
        and hooks_info["wake_sh"]["executable"]
        and hooks_info["agy_wake_sh"]["executable"]
        and (test_wake_result["passed"] if test_wake_result is not None else True)
    )
    return {
        "ok": all_ok,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "hooks": hooks_info,
        "store_initialized": db_initialized,
        "store": db_state,
        "environment": env_info,
        "test_wake": test_wake_result,
    }
