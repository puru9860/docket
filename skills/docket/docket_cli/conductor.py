"""Unified token-free foreground conductor across run, discuss, and spawn."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .common import utc_now
from .herdr import HerdrClient, HerdrError, deliver_to_session
from .storage import DocketStore


def _session_is_idle(agent_info: dict[str, Any]) -> bool:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    state = str((agent or {}).get("state", "")).strip().lower()
    return state == "idle"


def _session_is_busy(agent_info: dict[str, Any]) -> bool:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    state = str((agent or {}).get("state", "")).strip().lower()
    return state in {"working", "busy", "running", "active"}


class Conductor:
    """Delivers events and nudges stalled idle panes across run, discuss, and spawn."""

    def __init__(self, store: DocketStore, herdr: HerdrClient) -> None:
        self.store = store
        self.herdr = herdr

    def _matching_sessions(
        self, conn: sqlite3.Connection, ev: dict[str, Any]
    ) -> list[sqlite3.Row]:
        kind = ev["workflow_kind"]
        wid = ev["workflow_id"]
        target = ev.get("target_role")

        if kind == "spawn":
            rows = conn.execute(
                """
                SELECT s.*
                FROM sessions s
                JOIN spawns sp ON sp.session_id = s.session_id
                WHERE sp.batch_id = ?
                  AND s.status IN ('pending', 'active', 'idle')
                  AND s.pane_id IS NOT NULL AND s.pane_id != ''
                ORDER BY s.created_at
                """,
                (wid,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM sessions
                WHERE workflow_kind = ? AND workflow_id = ?
                  AND status IN ('pending', 'active', 'idle')
                  AND pane_id IS NOT NULL AND pane_id != ''
                ORDER BY generation DESC
                """,
                (kind, wid),
            ).fetchall()

        if not target:
            return list(rows)
        return [
            r for r in rows if r["role"] == target or r["agent_name"] == target
        ]

    def step(self, *, after_event_id: int = 0) -> dict[str, Any]:
        """Process one batch of events and nudge any unpicked idle panes."""
        events = self.store.read_events(after_event_id=after_event_id, limit=200)
        cursor = int(after_event_id)
        deliveries_out: list[dict[str, Any]] = []
        freshly_delivered_ids: set[str] = set()

        for ev in events:
            cursor = max(cursor, int(ev["event_id"]))
            with self.store.read_tx() as conn:
                targets = self._matching_sessions(conn, ev)
            if not targets:
                continue
            payload_text = (
                f"[docket {ev['workflow_kind']} {ev['event_type']}] "
                f"id={ev['workflow_id']} event={ev['event_id']} "
                f"payload={json.dumps(ev['payload'], sort_keys=True)}"
            )
            for ses in targets:
                with self.store.read_tx() as conn:
                    already = conn.execute(
                        "SELECT 1 FROM deliveries WHERE event_id = ? AND session_id = ? LIMIT 1",
                        (int(ev["event_id"]), str(ses["session_id"])),
                    ).fetchone()
                if already is not None:
                    continue
                dlv = deliver_to_session(
                    self.store,
                    self.herdr,
                    event_id=int(ev["event_id"]),
                    session_id=str(ses["session_id"]),
                    payload_text=payload_text,
                )
                deliveries_out.append(dlv)
                freshly_delivered_ids.add(dlv["delivery_id"])

        # Idle fallback check: nudge deliveries stuck unpicked on idle panes (e.g. early hook exit).
        with self.store.read_tx() as conn:
            stale_rows = conn.execute(
                """
                SELECT d.delivery_id, d.payload_blob_sha256, d.attempt, d.session_id,
                       s.agent_name
                FROM deliveries d
                JOIN sessions s ON s.session_id = d.session_id
                WHERE d.status IN ('sent', 'pending')
                  AND d.generation = s.generation
                  AND s.status IN ('pending', 'active', 'idle')
                  AND s.pane_id IS NOT NULL AND s.pane_id != ''
                ORDER BY d.created_at
                """
            ).fetchall()

        nudges_out: list[dict[str, Any]] = []
        for row in stale_rows:
            dlv_id = str(row["delivery_id"])
            if dlv_id in freshly_delivered_ids:
                continue
            agent_name = str(row["agent_name"])
            try:
                info = self.herdr.get_agent(agent_name)
            except HerdrError:
                continue
            if not _session_is_idle(info):
                continue

            payload_text = self.store.get_blob_text(str(row["payload_blob_sha256"]))
            try:
                self.herdr.prompt_agent(agent_name, payload_text)
                after_info = self.herdr.get_agent(agent_name)
                confirmed = _session_is_busy(after_info)
                new_status = "started" if confirmed else "sent"
                err = None
            except HerdrError as exc:
                confirmed = False
                new_status = "failed"
                err = f"[{exc.code}] {exc.message}"

            new_attempt = int(row["attempt"]) + 1
            with self.store.write_tx() as conn:
                conn.execute(
                    """
                    UPDATE deliveries
                    SET attempt = ?, status = ?, error_text = ?, method = 'herdr_fallback',
                        updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (new_attempt, new_status, err, utc_now(), dlv_id),
                )
            nudges_out.append(
                {
                    "delivery_id": dlv_id,
                    "agent_name": agent_name,
                    "attempt": new_attempt,
                    "status": new_status,
                    "turn_confirmed": confirmed,
                }
            )

        return {
            "cursor": cursor,
            "events_seen": len(events),
            "deliveries": deliveries_out,
            "fallback_nudges": nudges_out,
        }

    def run_loop(
        self,
        *,
        after_event_id: int = 0,
        max_steps: int = 1,
        poll_interval: float = 0.2,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        cursor = int(after_event_id)
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        all_deliveries: list[dict[str, Any]] = []
        all_nudges: list[dict[str, Any]] = []
        steps = 0

        while steps < max(1, int(max_steps)):
            res = self.step(after_event_id=cursor)
            steps += 1
            cursor = int(res["cursor"])
            all_deliveries.extend(res["deliveries"])
            all_nudges.extend(res["fallback_nudges"])
            if steps >= max_steps:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            time.sleep(max(0.01, float(poll_interval)))

        return {
            "steps": steps,
            "cursor": cursor,
            "deliveries": all_deliveries,
            "fallback_nudges": all_nudges,
        }
