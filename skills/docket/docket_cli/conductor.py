"""Unified token-free foreground conductor across run, discuss, and spawn."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from .collab import CollabEngine
from .common import normalize_herdr_name, sha256_bytes, utc_now
from .engine import DocketEngine
from .errors import DocketError
from .herdr import HerdrClient, HerdrError, build_launch_args, deliver_to_session
from .prompts import render_builder_prompt, render_critique_prompt, render_reviewer_prompt
from .storage import DocketStore
from .wakes import register_session_hook

_DOCKET_BIN = Path(__file__).resolve().parent.parent / "bin" / "docket"


def _agent_status_str(agent_info: dict[str, Any]) -> str:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    return str((agent or {}).get("agent_status") or (agent or {}).get("state") or "").strip().lower()


def _session_is_idle(agent_info: dict[str, Any]) -> bool:
    return _agent_status_str(agent_info) == "idle"


def _session_is_busy(agent_info: dict[str, Any]) -> bool:
    return _agent_status_str(agent_info) in {"working", "busy", "running", "active"}


def _agent_field(agent_info: dict[str, Any], key: str) -> str:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    return str((agent or {}).get(key) or "").strip()


class Conductor:
    """Auto-launches visible Herdr panes, delivers events, and nudges stalled idle panes."""

    def __init__(
        self,
        store: DocketStore,
        herdr: HerdrClient,
        *,
        config_dir: Path | str | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self.store = store
        self.herdr = herdr
        self.config_dir = Path(config_dir).resolve() if config_dir is not None else None
        self.state_dir = Path(state_dir).resolve() if state_dir is not None else None

    def _find_or_create_anchor_pane(self) -> str:
        label = "docket-" + sha256_bytes(str(self.store.project_root).encode("utf-8"))[:10]
        tabs = self.herdr.list_tabs()
        existing = next((t for t in tabs if t.get("label") == label), None)
        if existing:
            tab_id = existing.get("tab_id")
            panes = self.herdr.list_panes()
            anchor = next((p.get("pane_id") for p in panes if p.get("tab_id") == tab_id), None)
            if anchor:
                return str(anchor)
        created = self.herdr.create_tab(label, cwd=self.store.project_root)
        root_pane = created.get("root_pane") if isinstance(created, dict) else None
        if isinstance(root_pane, dict) and root_pane.get("pane_id"):
            return str(root_pane["pane_id"])
        raise HerdrError("HERDR_NO_ANCHOR_PANE", "Could not obtain anchor pane from herdr tab create.")

    def ensure_session_pane(self, ses: sqlite3.Row) -> dict[str, Any]:
        """Split/reuse a visible Herdr pane, start interactive agent, and register hook routing."""
        session_id = str(ses["session_id"])
        agent_name = str(ses["agent_name"])
        herdr_name = normalize_herdr_name(agent_name)
        harness = str(ses["harness"] or "").strip()
        model = str(ses["model"] or "").strip() or None
        if not harness:
            raise HerdrError("HARNESS_MISSING", f"Session {session_id!r} has no harness configured.")

        pane_id = str(ses["pane_id"] or "").strip()
        if not pane_id:
            anchor_pane = self._find_or_create_anchor_pane()
            pane_env = {
                "DOCKET_PROJECT": str(self.store.project_root),
                "DOCKET_SESSION_ID": session_id,
                "DOCKET_ROLE": str(ses["role"]),
            }
            if self.state_dir is not None:
                pane_env["DOCKET_STATE_DIR"] = str(self.state_dir)
            elif os.environ.get("DOCKET_STATE_DIR", "").strip():
                pane_env["DOCKET_STATE_DIR"] = os.environ["DOCKET_STATE_DIR"].strip()
            if self.config_dir is not None:
                pane_env["DOCKET_CONFIG_DIR"] = str(self.config_dir)
            elif os.environ.get("DOCKET_CONFIG_DIR", "").strip():
                pane_env["DOCKET_CONFIG_DIR"] = os.environ["DOCKET_CONFIG_DIR"].strip()
            if os.environ.get("PYTHONPYCACHEPREFIX", "").strip():
                pane_env["PYTHONPYCACHEPREFIX"] = os.environ["PYTHONPYCACHEPREFIX"].strip()

            split_res = self.herdr.split_pane(
                anchor_pane,
                cwd=self.store.project_root,
                env=pane_env,
            )
            pane_obj = split_res.get("pane") if isinstance(split_res, dict) else None
            pane_id = str((pane_obj or {}).get("pane_id") or "")
            if not pane_id:
                raise HerdrError("HERDR_SPLIT_FAILED", f"split_pane returned no pane_id for {session_id!r}.")
            # Persist pane_id immediately so retries never split duplicate panes.
            with self.store.write_tx() as conn:
                conn.execute(
                    "UPDATE sessions SET pane_id = ?, updated_at = ? WHERE session_id = ?",
                    (pane_id, utc_now(), session_id),
                )

        existing_info: dict[str, Any] = {}
        try:
            existing_info = self.herdr.get_agent(herdr_name)
        except HerdrError:
            existing_info = {}

        if existing_info:
            cur_status = _agent_status_str(existing_info)
            if cur_status == "blocked":
                with self.store.write_tx() as conn:
                    conn.execute(
                        "UPDATE sessions SET status = 'idle', updated_at = ? WHERE session_id = ?",
                        (utc_now(), session_id),
                    )
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": pane_id,
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "error": "agent is blocked waiting for interactive confirmation",
                }
        else:
            launch_args = build_launch_args(harness, model, config_dir=self.config_dir)
            try:
                self.herdr.start_agent(herdr_name, harness, pane_id, launch_args=launch_args)
            except HerdrError as exc:
                if exc.code != "agent_not_ready":
                    raise
                with self.store.write_tx() as conn:
                    conn.execute(
                        "UPDATE sessions SET status = 'idle', updated_at = ? WHERE session_id = ?",
                        (utc_now(), session_id),
                    )
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": pane_id,
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "error": exc.message,
                }

        harness_ref: str | None = None
        for target in (herdr_name, pane_id):
            try:
                agent_info = self.herdr.get_agent(target)
                if _agent_status_str(agent_info) == "blocked":
                    return {
                        "session_id": session_id,
                        "agent_name": agent_name,
                        "pane_id": pane_id,
                        "harness": harness,
                        "model": model,
                        "ready": False,
                        "error": "agent is blocked waiting for interactive confirmation",
                    }
                harness_ref = _agent_field(agent_info, "agent_session") or None
                if harness_ref:
                    break
            except HerdrError:
                continue

        now = utc_now()
        with self.store.write_tx() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET pane_id = ?, harness_session_ref = COALESCE(?, harness_session_ref),
                    status = 'active', updated_at = ?
                WHERE session_id = ?
                """,
                (pane_id, harness_ref, now, session_id),
            )

        register_session_hook(
            self.store,
            session_id=session_id,
            harness_session_ref=harness_ref,
            state_dir=self.state_dir,
        )
        return {
            "session_id": session_id,
            "agent_name": agent_name,
            "pane_id": pane_id,
            "harness": harness,
            "model": model,
            "harness_session_ref": harness_ref,
            "ready": True,
        }

    def _matching_sessions(
        self, conn: sqlite3.Connection, ev: dict[str, Any], *, include_unlaunched: bool
    ) -> list[sqlite3.Row]:
        kind = ev["workflow_kind"]
        wid = ev["workflow_id"]
        target = ev.get("target_role")
        pane_filter = (
            ""
            if include_unlaunched
            else "AND s.pane_id IS NOT NULL AND s.pane_id != ''"
        )

        if kind == "spawn":
            rows = conn.execute(
                f"""
                SELECT s.*
                FROM sessions s
                JOIN spawns sp ON sp.session_id = s.session_id
                WHERE sp.batch_id = ?
                  AND s.status IN ('pending', 'active', 'idle')
                  {pane_filter}
                ORDER BY s.created_at
                """,
                (wid,),
            ).fetchall()
        else:
            pane_filter_plain = (
                ""
                if include_unlaunched
                else "AND pane_id IS NOT NULL AND pane_id != ''"
            )
            rows = conn.execute(
                f"""
                SELECT * FROM sessions
                WHERE workflow_kind = ? AND workflow_id = ?
                  AND status IN ('pending', 'active', 'idle')
                  {pane_filter_plain}
                ORDER BY generation DESC
                """,
                (kind, wid),
            ).fetchall()

        if not target:
            return list(rows)
        return [
            r for r in rows if r["role"] == target or r["agent_name"] == target
        ]

    def _build_event_prompt(self, ev: dict[str, Any], ses: sqlite3.Row) -> str:
        """Render a complete, role-clean, actionable prompt for the target session."""
        proj = str(self.store.project_root)
        docket_cmd = f"python3 {_DOCKET_BIN} --project {proj}"
        kind = str(ev["workflow_kind"])
        wid = str(ev["workflow_id"])
        ev_type = str(ev["event_type"])

        try:
            if kind == "spawn":
                with self.store.read_tx() as conn:
                    sp = conn.execute(
                        "SELECT * FROM spawns WHERE session_id = ?", (ses["session_id"],)
                    ).fetchone()
                if sp is not None:
                    brief = self.store.get_blob_text(str(sp["brief_blob_sha256"]))
                    return (
                        f"# Docket Spawn Task: {sp['spawn_id']} ({sp['worker_name']})\n"
                        f"Write policy: `{sp['write_policy']}`\n\n"
                        f"{brief.strip()}\n\n"
                        "When finished, report your result via:\n"
                        f"`{docket_cmd} --caller spawn_worker spawn complete --spawn {sp['spawn_id']} --summary \"...\" --result \"...\"`"
                    )

            if kind == "discuss":
                disc = CollabEngine(self.store).get_discussion(wid)
                msgs = disc.get("messages") or []
                recent = "\n".join(
                    f"- [{m['seq']}] {m['sender']} ({m['kind']}): {m['body']}"
                    for m in msgs[-4:]
                )
                return (
                    f"# Docket Discussion: {wid} - {disc['topic']}\n"
                    f"Participant: `{ses['agent_name']}` | Mode: `{disc['mode']}` | Round: {disc['round_number']}/{disc['max_rounds']}\n"
                    + (f"\nBrief:\n{disc['brief']}\n" if disc.get("brief") else "")
                    + (f"\nRecent messages:\n{recent}\n" if recent else "")
                    + "\nReply on your turn via:\n"
                    f"`{docket_cmd} --caller participant discuss post --conversation {wid} --sender {ses['agent_name']} --kind proposal --body \"...\"`"
                )

            if kind == "run" and ev.get("milestone_id"):
                eng = DocketEngine(self.store)
                ms_id = str(ev["milestone_id"])
                cli_line = f"CLI: `{docket_cmd} --caller {ses['role']}`\n\n"
                if ev_type == "contract.frozen":
                    return cli_line + render_builder_prompt(
                        eng, wid, ms_id, delta=False, config_dir=self.config_dir, state_dir=self.state_dir
                    )
                if ev_type == "round.changes_requested":
                    return cli_line + render_builder_prompt(
                        eng, wid, ms_id, delta=True, config_dir=self.config_dir, state_dir=self.state_dir
                    )
                if ev_type == "round.submitted":
                    return cli_line + render_reviewer_prompt(
                        eng, wid, ms_id, config_dir=self.config_dir, state_dir=self.state_dir
                    )
                if ev_type in {"contract.critique_required", "contract.critique_overridden"}:
                    return cli_line + render_critique_prompt(eng, wid, ms_id)
        except DocketError:
            pass

        return (
            f"[docket {kind} {ev_type}] "
            f"id={wid} event={ev['event_id']} "
            f"payload={json.dumps(ev['payload'], sort_keys=True)}"
        )

    def step(self, *, after_event_id: int = 0, auto_launch: bool = True) -> dict[str, Any]:
        """Auto-launch missing panes (when configured), deliver events, and nudge idle panes."""
        events = self.store.read_events(after_event_id=after_event_id, limit=200)
        cursor = int(after_event_id)
        launched_out: list[dict[str, Any]] = []
        blocked_out: list[dict[str, Any]] = []
        deliveries_out: list[dict[str, Any]] = []
        freshly_delivered_ids: set[str] = set()

        for ev in events:
            cursor = max(cursor, int(ev["event_id"]))
            with self.store.read_tx() as conn:
                targets = self._matching_sessions(conn, ev, include_unlaunched=auto_launch)
            if not targets:
                continue
            for ses in targets:
                ses_id = str(ses["session_id"])
                has_pane = bool(str(ses["pane_id"] or "").strip())
                needs_launch = (not has_pane or ses["status"] in {"pending", "idle"}) and bool(
                    str(ses["harness"] or "").strip()
                )
                if needs_launch and auto_launch:
                    launch_res = self.ensure_session_pane(ses)
                    if not launch_res.get("ready", True):
                        blocked_out.append(launch_res)
                        continue
                    if not has_pane:
                        launched_out.append(launch_res)
                elif not has_pane:
                    continue

                with self.store.read_tx() as conn:
                    already = conn.execute(
                        "SELECT 1 FROM deliveries WHERE event_id = ? AND session_id = ? LIMIT 1",
                        (int(ev["event_id"]), ses_id),
                    ).fetchone()
                if already is not None:
                    continue
                payload_text = self._build_event_prompt(ev, ses)
                dlv = deliver_to_session(
                    self.store,
                    self.herdr,
                    event_id=int(ev["event_id"]),
                    session_id=ses_id,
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
            herdr_name = normalize_herdr_name(agent_name)
            try:
                info = self.herdr.get_agent(herdr_name)
            except HerdrError:
                continue
            if not _session_is_idle(info):
                continue

            payload_text = self.store.get_blob_text(str(row["payload_blob_sha256"]))
            try:
                self.herdr.prompt_agent(herdr_name, payload_text)
                after_info = self.herdr.get_agent(herdr_name)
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
            "launched": launched_out,
            "blocked": blocked_out,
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
        auto_launch: bool = True,
    ) -> dict[str, Any]:
        cursor = int(after_event_id)
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        all_launched: list[dict[str, Any]] = []
        all_deliveries: list[dict[str, Any]] = []
        all_nudges: list[dict[str, Any]] = []
        steps = 0

        while steps < max(1, int(max_steps)):
            res = self.step(after_event_id=cursor, auto_launch=auto_launch)
            steps += 1
            cursor = int(res["cursor"])
            all_launched.extend(res["launched"])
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
            "launched": all_launched,
            "deliveries": all_deliveries,
            "fallback_nudges": all_nudges,
        }
