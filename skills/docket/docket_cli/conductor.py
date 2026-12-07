"""Unified token-free foreground conductor across run, discuss, and spawn."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import sqlite3
import time
from typing import Any

from .collab import CollabEngine
from .common import new_id, normalize_herdr_name, sha256_bytes, utc_now
from .engine import DocketEngine
from .errors import DocketError
from .herdr import HerdrClient, HerdrError, build_launch_args, deliver_to_session
from .prompts import render_builder_prompt, render_critique_prompt, render_reviewer_prompt
from .storage import DocketStore
from .wakes import event_is_actionable, register_session_hook

_DOCKET_BIN = Path(__file__).resolve().parent.parent / "bin" / "docket"


def _agent_status_str(agent_info: dict[str, Any]) -> str:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    return str((agent or {}).get("agent_status") or (agent or {}).get("state") or "").strip().lower()


def _session_is_idle(agent_info: dict[str, Any]) -> bool:
    return _agent_status_str(agent_info) in {"idle", "done"}


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        return datetime.strptime(str(val), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _session_herdr_name(ses: sqlite3.Row) -> str:
    raw_h = str(ses["herdr_name"] or "").strip() if "herdr_name" in ses.keys() else ""
    return raw_h or normalize_herdr_name(str(ses["agent_name"]))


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
        nudge_backoff_s: float = 60.0,
        max_nudge_attempts: int = 3,
        idle_alert_s: float = 600.0,
    ) -> None:
        self.store = store
        self.herdr = herdr
        self.config_dir = Path(config_dir).resolve() if config_dir is not None else None
        self.state_dir = Path(state_dir).resolve() if state_dir is not None else None
        self.nudge_backoff_s = max(0.0, float(nudge_backoff_s))
        self.max_nudge_attempts = max(1, int(max_nudge_attempts))
        self.idle_alert_s = max(0.0, float(idle_alert_s))
        self._baseline_retry_after: dict[str, float] = {}

    _INFLIGHT_LEASE_S: float = 420.0

    def _lease_holder_matches(self, conn: sqlite3.Connection, lease_key: str, claim_id: str) -> bool:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (lease_key,)).fetchone()
        if row is None:
            return False
        try:
            obj = json.loads(str(row["value"]))
        except ValueError:
            return False
        return isinstance(obj, dict) and obj.get("holder") == claim_id

    def _refresh_launch_lease(self, lease_key: str, claim_id: str, ttl: float = 360.0) -> bool:
        new_val = json.dumps({"holder": claim_id, "expires_at": time.time() + ttl})
        with self.store.write_tx() as conn:
            if not self._lease_holder_matches(conn, lease_key, claim_id):
                return False
            conn.execute("UPDATE schema_meta SET value = ? WHERE key = ?", (new_val, lease_key))
            return True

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

    def _resolve_session_cwd(self, ses: sqlite3.Row) -> Path:
        if ses["workflow_kind"] == "run":
            with self.store.read_tx() as conn:
                r = conn.execute(
                    "SELECT repo_root FROM runs WHERE run_id = ?", (ses["workflow_id"],)
                ).fetchone()
            if r is not None and r["repo_root"]:
                candidate = Path(str(r["repo_root"])).resolve()
                if candidate.is_dir():
                    return candidate
        return self.store.project_root

    def ensure_session_pane(self, ses: sqlite3.Row, *, on_progress: Any = None) -> dict[str, Any]:
        """Split/reuse a visible Herdr pane, start interactive agent, and register hook routing."""
        session_id = str(ses["session_id"])
        generation = int(ses["generation"])
        agent_name = str(ses["agent_name"])
        herdr_name = _session_herdr_name(ses)
        harness = str(ses["harness"] or "").strip()
        model = str(ses["model"] or "").strip() or None
        if str(ses["role"]) == "builder" and str(ses["workflow_kind"]) == "run":
            with self.store.read_tx() as conn:
                mode = conn.execute("SELECT role_mode FROM runs WHERE run_id = ?", (str(ses["workflow_id"]),)).fetchone()
            if mode is not None and mode["role_mode"] == "2-role":
                # 2-role work runs in the planner's own pane; Docket never starts a separate builder agent.
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": "",
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "code": "PLANNER_PANE_UNBOUND",
                    "error": "2-role builder work runs in the planner pane; register it with "
                    "`docket session register --role planner --run-id <run> --pane-id <pane>`.",
                }
        if not harness:
            raise HerdrError("HARNESS_MISSING", f"Session {session_id!r} has no harness configured.")

        target_cwd = self._resolve_session_cwd(ses)
        lease_key = f"launch_lease:{session_id}"
        claim_id = new_id("lch")
        now_wall = time.time()
        with self.store.write_tx() as conn:
            fresh_ses = conn.execute(
                "SELECT pane_id, status, generation FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if (
                fresh_ses is None
                or fresh_ses["status"] in {"retired", "closed"}
                or int(fresh_ses["generation"]) != generation
            ):
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": str(fresh_ses["pane_id"] or "") if fresh_ses else "",
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "error": "session retired or closed before launch",
                }
            existing_lease = conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?", (lease_key,)
            ).fetchone()
            if existing_lease is not None:
                try:
                    lease_obj = json.loads(str(existing_lease["value"]))
                except ValueError:
                    lease_obj = {}
                if float(lease_obj.get("expires_at", 0.0)) > now_wall:
                    return {
                        "session_id": session_id,
                        "agent_name": agent_name,
                        "pane_id": str(fresh_ses["pane_id"] or ""),
                        "harness": harness,
                        "model": model,
                        "ready": False,
                        "deferred": True,
                        "error": "launch already in progress",
                    }
            conn.execute(
                """
                INSERT INTO schema_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (lease_key, json.dumps({"holder": claim_id, "expires_at": now_wall + 360.0})),
            )
            pane_id = str(fresh_ses["pane_id"] or "").strip()

        shares_planner = ses["role"] == "planner"
        split_key = f"docket_split_pane:{session_id}:{generation}"
        is_docket_split = bool(pane_id) and (self.store.get_meta(split_key) == pane_id)
        split_here = False

        def _cleanup_superseded_split() -> None:
            if (is_docket_split or split_here) and pane_id:
                try:
                    self.herdr.close_pane(pane_id)
                except HerdrError:
                    pass
                with self.store.write_tx() as conn:
                    conn.execute(
                        "DELETE FROM schema_meta WHERE key = ? AND value = ?",
                        (split_key, pane_id),
                    )

        try:
            existing_info: dict[str, Any] = {}
            if pane_id:
                for probe in (herdr_name, pane_id):
                    try:
                        info = self.herdr.get_agent(probe)
                    except HerdrError:
                        continue
                    if info:
                        info_pane = _agent_field(info, "pane_id")
                        if not info_pane or info_pane == pane_id:
                            existing_info = info
                            break

                with self.store.read_tx() as conn:
                    if not shares_planner:
                        shares_planner = (
                            conn.execute(
                                """
                                SELECT 1 FROM sessions
                                WHERE pane_id = ? AND role = 'planner'
                                  AND workflow_kind = ? AND workflow_id = ?
                                  AND status IN ('pending', 'active', 'idle')
                                LIMIT 1
                                """,
                                (pane_id, str(ses["workflow_kind"]), str(ses["workflow_id"])),
                            ).fetchone()
                            is not None
                        )
                if not existing_info and (not shares_planner or is_docket_split):
                    try:
                        live_panes = {str(p.get("pane_id") or "").strip() for p in self.herdr.list_panes()}
                        if pane_id not in live_panes:
                            cleared_pid = pane_id
                            with self.store.write_tx() as conn:
                                if self._lease_holder_matches(conn, lease_key, claim_id):
                                    conn.execute(
                                        """
                                        UPDATE sessions SET pane_id = NULL, updated_at = ?
                                        WHERE session_id = ? AND generation = ? AND pane_id = ?
                                          AND status NOT IN ('retired', 'closed')
                                        """,
                                        (utc_now(), session_id, generation, cleared_pid),
                                    )
                                    conn.execute(
                                        "DELETE FROM schema_meta WHERE key = ? AND value = ?",
                                        (split_key, cleared_pid),
                                    )
                            pane_id = ""
                            is_docket_split = False
                    except HerdrError:
                        pass

            if not pane_id:
                anchor_pane = self._find_or_create_anchor_pane()
                bin_dir = str(_DOCKET_BIN.parent)
                cur_path = os.environ.get("PATH", "")
                pane_path = f"{bin_dir}:{cur_path}" if bin_dir not in cur_path.split(":") else cur_path
                pane_env = {
                    "DOCKET_PROJECT": str(self.store.project_root),
                    "DOCKET_SESSION_ID": session_id,
                    "DOCKET_ROLE": str(ses["role"]),
                    "DOCKET_CALLER": str(ses["role"]),
                    "PATH": pane_path,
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

                if on_progress is not None:
                    on_progress()
                if not self._refresh_launch_lease(lease_key, claim_id, ttl=360.0):
                    return {
                        "session_id": session_id,
                        "agent_name": agent_name,
                        "pane_id": "",
                        "harness": harness,
                        "model": model,
                        "ready": False,
                        "deferred": True,
                        "error": "launch lease lost before pane split",
                    }
                split_res = self.herdr.split_pane(
                    anchor_pane,
                    cwd=target_cwd,
                    env=pane_env,
                )
                pane_obj = split_res.get("pane") if isinstance(split_res, dict) else None
                pane_id = str((pane_obj or {}).get("pane_id") or "")
                if not pane_id:
                    raise HerdrError("HERDR_SPLIT_FAILED", f"split_pane returned no pane_id for {session_id!r}.")
                # Persist pane_id immediately so retries never split duplicate panes, fenced by lease & empty pane.
                lease_ok = True
                concurrent_bound = False
                with self.store.write_tx() as conn:
                    if not self._lease_holder_matches(conn, lease_key, claim_id):
                        lease_ok = False
                        upd_rowcount = 0
                    else:
                        upd_pane = conn.execute(
                            """
                            UPDATE sessions SET pane_id = ?, updated_at = ?
                            WHERE session_id = ? AND generation = ?
                              AND status NOT IN ('retired', 'closed')
                              AND (pane_id IS NULL OR pane_id = '')
                            """,
                            (pane_id, utc_now(), session_id, generation),
                        )
                        upd_rowcount = upd_pane.rowcount
                        if upd_rowcount > 0:
                            conn.execute(
                                """
                                INSERT INTO schema_meta (key, value) VALUES (?, ?)
                                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                                """,
                                (split_key, pane_id),
                            )
                        else:
                            ses_after = conn.execute(
                                "SELECT status, pane_id FROM sessions WHERE session_id = ? AND generation = ?",
                                (session_id, generation),
                            ).fetchone()
                            concurrent_bound = (
                                ses_after is not None
                                and ses_after["status"] not in {"retired", "closed"}
                                and bool(str(ses_after["pane_id"] or "").strip())
                            )
                if not lease_ok or upd_rowcount == 0:
                    try:
                        self.herdr.close_pane(pane_id)
                    except HerdrError:
                        pass
                    return {
                        "session_id": session_id,
                        "agent_name": agent_name,
                        "pane_id": "",
                        "harness": harness,
                        "model": model,
                        "ready": False,
                        "deferred": (not lease_ok) or concurrent_bound,
                        "error": (
                            "launch lease lost during split"
                            if not lease_ok
                            else (
                                "session bound concurrently during split"
                                if concurrent_bound
                                else "session retired or closed during split"
                            )
                        ),
                    }
                is_docket_split = True
                split_here = True

            if not existing_info:
                try:
                    cand_info = self.herdr.get_agent(herdr_name)
                    cand_pane = _agent_field(cand_info, "pane_id")
                    if cand_info and (not cand_pane or cand_pane == pane_id):
                        existing_info = cand_info
                except HerdrError:
                    existing_info = {}

            with self.store.read_tx() as conn:
                ses_chk = conn.execute(
                    "SELECT pane_id, status, generation FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            if (
                ses_chk is None
                or ses_chk["status"] in {"retired", "closed"}
                or int(ses_chk["generation"]) != generation
                or str(ses_chk["pane_id"] or "").strip() != pane_id
            ):
                _cleanup_superseded_split()
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": "",
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "deferred": True,
                    "error": "session rebound concurrently before start",
                }

            is_docket_split = split_here or (bool(pane_id) and (self.store.get_meta(split_key) == pane_id))
            if existing_info:
                cur_status = _agent_status_str(existing_info)
                if cur_status == "blocked":
                    with self.store.write_tx() as conn:
                        if self._lease_holder_matches(conn, lease_key, claim_id):
                            conn.execute(
                                """
                                UPDATE sessions SET status = 'idle', updated_at = ?
                                WHERE session_id = ? AND generation = ? AND status NOT IN ('retired', 'closed')
                                """,
                                (utc_now(), session_id, generation),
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
            elif shares_planner and not is_docket_split:
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": pane_id,
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "error": "planner pane agent not reachable via herdr",
                }
            else:
                with self.store.read_tx() as conn:
                    ses_pre = conn.execute(
                        "SELECT pane_id, status, generation FROM sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                if (
                    ses_pre is None
                    or ses_pre["status"] in {"retired", "closed"}
                    or int(ses_pre["generation"]) != generation
                    or str(ses_pre["pane_id"] or "").strip() != pane_id
                ):
                    _cleanup_superseded_split()
                    return {
                        "session_id": session_id,
                        "agent_name": agent_name,
                        "pane_id": "",
                        "harness": harness,
                        "model": model,
                        "ready": False,
                        "deferred": True,
                        "error": "session rebound concurrently before start",
                    }
                launch_args = build_launch_args(harness, model, config_dir=self.config_dir)
                if on_progress is not None:
                    on_progress()
                if not self._refresh_launch_lease(lease_key, claim_id, ttl=360.0):
                    return {
                        "session_id": session_id,
                        "agent_name": agent_name,
                        "pane_id": pane_id,
                        "harness": harness,
                        "model": model,
                        "ready": False,
                        "deferred": True,
                        "error": "launch lease lost before agent start",
                    }
                try:
                    self.herdr.start_agent(herdr_name, harness, pane_id, launch_args=launch_args)
                    if on_progress is not None:
                        on_progress()
                except HerdrError as exc:
                    if exc.code != "agent_not_ready":
                        raise
                    with self.store.write_tx() as conn:
                        if self._lease_holder_matches(conn, lease_key, claim_id):
                            conn.execute(
                                """
                                UPDATE sessions SET status = 'idle', updated_at = ?
                                WHERE session_id = ? AND generation = ? AND status NOT IN ('retired', 'closed')
                                """,
                                (utc_now(), session_id, generation),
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
            lease_lost = False
            rebound = False
            with self.store.write_tx() as conn:
                if not self._lease_holder_matches(conn, lease_key, claim_id):
                    lease_lost = True
                else:
                    ses_cur = conn.execute(
                        "SELECT status, generation, pane_id FROM sessions WHERE session_id = ?", (session_id,)
                    ).fetchone()
                    if ses_cur is None or ses_cur["status"] in {"retired", "closed"} or int(ses_cur["generation"]) != generation:
                        return {
                            "session_id": session_id,
                            "agent_name": agent_name,
                            "pane_id": pane_id,
                            "harness": harness,
                            "model": model,
                            "ready": False,
                            "error": "session retired or closed during launch",
                        }
                    upd_act = conn.execute(
                        """
                        UPDATE sessions
                        SET pane_id = ?, herdr_name = COALESCE(herdr_name, ?),
                            harness_session_ref = COALESCE(?, harness_session_ref),
                            status = 'active', updated_at = ?
                        WHERE session_id = ? AND generation = ?
                          AND status NOT IN ('retired', 'closed')
                          AND (pane_id IS NULL OR pane_id = ?)
                        """,
                        (pane_id, herdr_name, harness_ref, now, session_id, generation, pane_id),
                    )
                    if upd_act.rowcount == 0:
                        rebound = True
            if lease_lost or rebound:
                if rebound:
                    _cleanup_superseded_split()
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": "",
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "deferred": True,
                    "error": "launch lease lost before activation" if lease_lost else "session rebound concurrently during launch",
                }

            reg_res = register_session_hook(
                self.store,
                session_id=session_id,
                harness_session_ref=harness_ref,
                state_dir=self.state_dir,
                expected_generation=generation,
                expected_pane_id=pane_id,
            )
            if isinstance(reg_res, dict) and reg_res.get("skipped"):
                _cleanup_superseded_split()
                return {
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "pane_id": "",
                    "harness": harness,
                    "model": model,
                    "ready": False,
                    "deferred": True,
                    "error": "session rebound before hook registration",
                }
            return {
                "session_id": session_id,
                "agent_name": agent_name,
                "herdr_name": herdr_name,
                "pane_id": pane_id,
                "harness": harness,
                "model": model,
                "harness_session_ref": harness_ref,
                "ready": True,
            }
        finally:
            with self.store.write_tx() as conn:
                if self._lease_holder_matches(conn, lease_key, claim_id):
                    conn.execute("DELETE FROM schema_meta WHERE key = ?", (lease_key,))

    def _event_is_actionable(
        self, conn: sqlite3.Connection, ev: dict[str, Any], ses: sqlite3.Row
    ) -> bool:
        return event_is_actionable(conn, ev, ses)

    def _matching_sessions(
        self, conn: sqlite3.Connection, ev: dict[str, Any], *, include_unlaunched: bool
    ) -> list[sqlite3.Row]:
        kind = ev["workflow_kind"]
        wid = ev["workflow_id"]
        target = ev.get("target_role")
        payload_obj = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        pane_filter = (
            ""
            if include_unlaunched
            else "AND s.pane_id IS NOT NULL AND s.pane_id != ''"
        )

        if kind == "spawn":
            if target == "planner":
                run_rows = conn.execute(
                    """
                    SELECT DISTINCT run_id FROM spawns
                    WHERE batch_id = ? AND run_id IS NOT NULL AND run_id != ''
                    """,
                    (wid,),
                ).fetchall()
                pane_filter_plain = "" if include_unlaunched else "AND pane_id IS NOT NULL AND pane_id != ''"
                if len(run_rows) == 1:
                    target_run_id = str(run_rows[0]["run_id"])
                    rows = conn.execute(
                        f"""
                        SELECT * FROM sessions
                        WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'planner'
                          AND status IN ('pending', 'active', 'idle')
                          {pane_filter_plain}
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (target_run_id,),
                    ).fetchall()
                    return [r for r in rows if self._event_is_actionable(conn, ev, r)]
                if len(run_rows) > 1:
                    return []
                creator_sid = str(payload_obj.get("creator_session_id") or "").strip()
                if not creator_sid:
                    c_rows = conn.execute(
                        """
                        SELECT DISTINCT creator_session_id FROM spawns
                        WHERE batch_id = ? AND creator_session_id IS NOT NULL AND creator_session_id != ''
                        """,
                        (wid,),
                    ).fetchall()
                    if len(c_rows) == 1:
                        creator_sid = str(c_rows[0]["creator_session_id"])
                if not creator_sid:
                    return []
                rows = conn.execute(
                    f"""
                    SELECT * FROM sessions
                    WHERE session_id = ?
                      AND status IN ('pending', 'active', 'idle')
                      {pane_filter_plain}
                    LIMIT 1
                    """,
                    (creator_sid,),
                ).fetchall()
                return [r for r in rows if self._event_is_actionable(conn, ev, r)]
            extra_clause = ""
            params: list[Any] = [wid]
            if payload_obj.get("spawn_id"):
                extra_clause = "AND sp.spawn_id = ?"
                params.append(str(payload_obj["spawn_id"]))
            rows = conn.execute(
                f"""
                SELECT s.*
                FROM sessions s
                JOIN spawns sp ON sp.session_id = s.session_id
                WHERE sp.batch_id = ?
                  AND sp.status = 'running'
                  AND s.status IN ('pending', 'active', 'idle')
                  {extra_clause}
                  {pane_filter}
                ORDER BY sp.seq, s.created_at
                """,
                params,
            ).fetchall()
        elif kind == "discuss" and target == "planner" and ev.get("event_type") == "discuss.round_cap":
            conv_row = conn.execute(
                "SELECT run_id, creator_session_id FROM conversations WHERE conversation_id = ?", (wid,)
            ).fetchone()
            pane_filter_plain = "" if include_unlaunched else "AND pane_id IS NOT NULL AND pane_id != ''"
            if conv_row is not None and conv_row["run_id"]:
                rows = conn.execute(
                    f"""
                    SELECT * FROM sessions
                    WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'planner'
                      AND status IN ('pending', 'active', 'idle')
                      {pane_filter_plain}
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (str(conv_row["run_id"]),),
                ).fetchall()
                return [r for r in rows if self._event_is_actionable(conn, ev, r)]
            if conv_row is not None and conv_row["creator_session_id"]:
                rows = conn.execute(
                    f"""
                    SELECT * FROM sessions
                    WHERE session_id = ?
                      AND status IN ('pending', 'active', 'idle')
                      {pane_filter_plain}
                    LIMIT 1
                    """,
                    (str(conv_row["creator_session_id"]),),
                ).fetchall()
                return [r for r in rows if self._event_is_actionable(conn, ev, r)]
            rows = []
        else:
            pane_filter_plain = (
                ""
                if include_unlaunched
                else "AND pane_id IS NOT NULL AND pane_id != ''"
            )
            explicit_sid = payload_obj.get("session_id")
            if kind == "run":
                r_meta = conn.execute(
                    "SELECT authority_mode, delegated FROM runs WHERE run_id = ?", (wid,)
                ).fetchone()
                is_delegated = r_meta is not None and int(r_meta["delegated"] or 0) == 1
                ev_type = str(ev.get("event_type") or "")
                orch_events = {
                    "contract.drafted",
                    "contract.critiqued",
                    "finding.disputed",
                    "round.holding_for_user",
                    "round.blocked",
                    "milestone.escalated",
                    "round.approved",
                    "run.ready_to_finish",
                    "delivery.unconfirmed",
                    "builder.idle",
                }
                is_orch_event = is_delegated and (
                    ev_type in orch_events
                    or (ev_type == "question.answered" and payload_obj.get("milestone_status") == "approved")
                )
                if is_orch_event:
                    orch_rows = conn.execute(
                        f"""
                        SELECT * FROM sessions
                        WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'orchestrator'
                          AND status IN ('pending', 'active', 'idle')
                          {pane_filter_plain}
                        ORDER BY generation DESC LIMIT 1
                        """,
                        (wid,),
                    ).fetchall()
                    return [r for r in orch_rows if self._event_is_actionable(conn, ev, r)]
            if kind == "run" and explicit_sid:
                rows = conn.execute(
                    f"""
                    SELECT * FROM sessions
                    WHERE session_id = ?
                      AND status IN ('pending', 'active', 'idle')
                      {pane_filter_plain}
                    """,
                    (str(explicit_sid),),
                ).fetchall()
            elif kind == "run" and ev.get("milestone_id"):
                rows = conn.execute(
                    f"""
                    SELECT * FROM sessions
                    WHERE workflow_kind = 'run' AND workflow_id = ?
                      AND (milestone_id = ? OR role = 'planner')
                      AND status IN ('pending', 'active', 'idle')
                      {pane_filter_plain}
                    ORDER BY generation DESC
                    """,
                    (wid, str(ev["milestone_id"])),
                ).fetchall()
            elif kind == "run":
                rows = conn.execute(
                    f"""
                    SELECT * FROM sessions
                    WHERE workflow_kind = 'run' AND workflow_id = ?
                      AND (milestone_id IS NULL OR role = 'planner')
                      AND status IN ('pending', 'active', 'idle')
                      {pane_filter_plain}
                    ORDER BY generation DESC
                    """,
                    (wid,),
                ).fetchall()
            else:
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

        candidates = list(rows)
        eff_target = target
        if kind == "run" and target == "human":
            r_auth = conn.execute(
                "SELECT authority_mode FROM runs WHERE run_id = ?", (wid,)
            ).fetchone()
            if r_auth is not None and r_auth["authority_mode"] == "planner-proxy":
                eff_target = "planner"
        if eff_target:
            candidates = [r for r in candidates if r["role"] == eff_target or r["agent_name"] == eff_target]
        return [r for r in candidates if self._event_is_actionable(conn, ev, r)]

    def _with_receipt(self, text: str, event_id: int, ses: sqlite3.Row) -> str:
        """End a delivered prompt with its pickup receipt command (the one receipt formatter)."""
        proj = str(self.store.project_root)
        docket_cmd = f"python3 {shlex.quote(str(_DOCKET_BIN))} --project {shlex.quote(proj)}"
        receipt = (
            f"\n\nReceipt (run this first): `{docket_cmd} --caller {shlex.quote(str(ses['role'] or 'builder'))} ack-pickup "
            f"--event {int(event_id)} --session {ses['session_id']} --generation {int(ses['generation'])}`"
        )
        if text.rstrip().endswith(receipt.strip()):
            return text
        return text.rstrip("\n") + receipt + "\n"

    def _build_event_prompt(self, ev: dict[str, Any], ses: sqlite3.Row) -> str:
        return self._with_receipt(self._render_event_prompt(ev, ses), int(ev["event_id"]), ses)

    def _render_event_prompt(self, ev: dict[str, Any], ses: sqlite3.Row) -> str:
        """Render a complete, role-clean, actionable prompt for the target session."""
        proj = str(self.store.project_root)
        docket_cmd = f"python3 {shlex.quote(str(_DOCKET_BIN))} --project {shlex.quote(proj)}"
        kind = str(ev["workflow_kind"])
        wid = str(ev["workflow_id"])
        ev_type = str(ev["event_type"])

        try:
            if kind == "spawn":
                if ev_type in {"spawn.batch_done", "spawn.worker_done"} and str(ses["role"]) in {
                    "creator",
                    "planner",
                    "orchestrator",
                }:
                    batch = CollabEngine(self.store).get_spawn_batch(wid)
                    worker_lines = []
                    for w in batch.get("workers") or []:
                        detail = w.get("result_summary") or w.get("error_text") or w.get("status")
                        worker_lines.append(f"- `{w['spawn_id']}` ({w['worker_name']}): [{w['status']}] {detail}")
                    header = (
                        f"# Docket Spawn Batch Complete: {wid}"
                        if ev_type == "spawn.batch_done"
                        else f"# Docket Spawn Worker Complete: {wid}"
                    )
                    return (
                        f"{header}\n"
                        f"Project: `{proj}`\n"
                        + ("\n".join(worker_lines) + "\n" if worker_lines else "")
                        + "\nInspect full results and synthesize your report via:\n"
                        + f"`{docket_cmd} spawn show --batch {shlex.quote(wid)} --json`"
                    )
                with self.store.read_tx() as conn:
                    sp = conn.execute(
                        "SELECT * FROM spawns WHERE session_id = ?", (ses["session_id"],)
                    ).fetchone()
                if sp is not None:
                    brief = self.store.get_blob_text(str(sp["brief_blob_sha256"]))
                    out_line = (
                        f"Expected output path: `{sp['output_path']}`\n"
                        if sp["output_path"]
                        else ""
                    )
                    return (
                        f"# Docket Spawn Task: {sp['spawn_id']} ({sp['worker_name']})\n"
                        f"Write policy: `{sp['write_policy']}`\n"
                        f"{out_line}\n"
                        f"{brief.strip()}\n\n"
                        "When finished, report your result via:\n"
                        f"`{docket_cmd} --caller spawn_worker spawn complete "
                        f"--spawn {shlex.quote(str(sp['spawn_id']))} --summary \"...\" --result \"...\"`"
                    )

            if kind == "discuss":
                disc = CollabEngine(self.store).get_discussion(wid)
                msgs = disc.get("messages") or []
                recent = "\n".join(
                    f"- [{m['seq']}] {m['sender']} ({m['kind']}): {m['body']}"
                    for m in msgs[-4:]
                )
                if ev_type == "discuss.round_cap" and str(ses["role"]) in {"creator", "planner", "orchestrator"}:
                    return (
                        f"# Docket Discussion Round Cap Reached: {wid} - {disc['topic']}\n"
                        f"Project: `{proj}` | Round: {disc['round_number']}/{disc['max_rounds']}\n"
                        + (f"\nRecent messages:\n{recent}\n" if recent else "")
                        + "\nInspect or conclude via:\n"
                        + f"`{docket_cmd} discuss show --conversation {shlex.quote(wid)}`\n"
                        + f"`{docket_cmd} discuss conclude --conversation {shlex.quote(wid)} --summary \"...\"`"
                    )
                return (
                    f"# Docket Discussion: {wid} - {disc['topic']}\n"
                    f"Participant: `{ses['agent_name']}` | Mode: `{disc['mode']}` | Round: {disc['round_number']}/{disc['max_rounds']}\n"
                    + (f"\nBrief:\n{disc['brief']}\n" if disc.get("brief") else "")
                    + (f"\nRecent messages:\n{recent}\n" if recent else "")
                    + "\nReply on your turn via:\n"
                    + f"`{docket_cmd} --caller participant discuss post --conversation {shlex.quote(wid)} "
                    + f"--sender {shlex.quote(str(ses['agent_name']))} --kind proposal --body \"...\"`"
                )

            if kind == "run" and ev_type == "run.created" and str(ses["role"]) == "planner":
                with self.store.read_tx() as conn:
                    run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (wid,)).fetchone()
                if run_row is not None and int(run_row["delegated"] or 0) == 1:
                    cli_prefix = f"{docket_cmd} --caller planner"
                    mode_note = (
                        "This is a delegated 2-role run: once the orchestrator freezes your drafted contract with the user's approval, "
                        "you will implement and submit in this same warm pane, and a fresh reviewer will check your evidence."
                        if run_row["role_mode"] == "2-role"
                        else "This is a delegated 3-role run: once the orchestrator freezes your drafted contract with the user's approval, "
                        "Docket will launch a separate builder pane and a fresh reviewer pane."
                    )
                    return (
                        f"# Delegated Docket Run: {wid} ({run_row['role_mode']})\n"
                        f"Title: {run_row['title']}\n"
                        f"Project: `{proj}`\n"
                        + (f"Repo root: `{run_row['repo_root']}`\n" if run_row["repo_root"] else "")
                        + f"\nGoal:\n{run_row['goal']}\n\n"
                        f"{mode_note}\n\n"
                        "Next steps:\n"
                        f"1. Inspect accepted limitations: `{cli_prefix} limitation list`\n"
                        "2. Explore the codebase and design one small milestone contract (criteria A1..An with explicit check_cmd, Boundary Failure-Trace Table, and batched human questions).\n"
                        f"3. Add milestone: `{cli_prefix} milestone add --run-id {shlex.quote(wid)} --code M01 --title \"...\"`\n"
                        f"4. Draft contract: `{cli_prefix} plan draft --run-id {shlex.quote(wid)} --milestone M01 --spec-json @contract.json`\n"
                        "5. Stop after drafting. Do NOT freeze contracts or answer human questions yourself - the orchestrator relays approval from the user."
                    )

            if kind == "run" and str(ses["role"]) == "orchestrator":
                eng = DocketEngine(self.store)
                snap = eng.get_snapshot(run_id=wid)
                run_s = snap["runs"][0]
                cli_prefix = f"{docket_cmd} --caller orchestrator"
                ms_id = ev.get("milestone_id")
                ms_s = next((m for m in run_s["milestones"] if m["milestone_id"] == ms_id), None)
                ms_code = ms_s["code"] if ms_s is not None else "?"
                open_qs = [q for q in run_s["questions"] if q["status"] == "open"]
                q_lines = [
                    f"- `{q['code']}` ({q['kind']}): {q['prompt']}"
                    + (f" | options={q['options']}" if q.get("options") else "")
                    + (f" | default={q['proposed_default']}" if q.get("proposed_default") else "")
                    for q in open_qs
                ]
                if ev_type in {"contract.drafted", "contract.critiqued"} and ms_s is not None:
                    ctrs = ms_s.get("contracts") or []
                    ctr = ctrs[-1] if ctrs else {}
                    crit_lines = [
                        f"- `{c['criterion_id']}` ({c['kind']}): {c['description']}"
                        for c in (ctr.get("criteria") or [])
                    ]
                    title_hdr = (
                        f"# Delegated Plan Ready for User Approval: {wid} / {ms_code}"
                        if ev_type == "contract.drafted"
                        else f"# Delegated Plan Critiqued (Ready for User Approval): {wid} / {ms_code}"
                    )
                    parts = [
                        title_hdr,
                        f"Project: `{proj}` | Run: {run_s['title']}",
                        f"Contract summary: {ctr.get('summary') or ''}",
                    ]
                    if crit_lines:
                        parts.append("Criteria:\n" + "\n".join(crit_lines))
                    if ctr.get("critique_notes"):
                        parts.append(f"Critique notes:\n{ctr['critique_notes']}")
                    if q_lines:
                        parts.append("Open questions for the user:\n" + "\n".join(q_lines))
                    parts.append(
                        "Ask the user in chat for approval (and answers to any open questions), then freeze with their verbatim reply:\n"
                        f"`{cli_prefix} plan freeze --run-id {shlex.quote(wid)} --milestone {shlex.quote(ms_code)} --user-instruction \"<user reply>\"`\n"
                        f"Inspect full draft: `{docket_cmd} status --run-id {shlex.quote(wid)} --json`"
                    )
                    return "\n\n".join(parts)
                if ev_type in {"finding.disputed", "round.holding_for_user", "round.blocked", "milestone.escalated"}:
                    parts = [
                        f"# User Decision Needed ({ev_type}): {wid} / {ms_code}",
                        f"Project: `{proj}` | Run: {run_s['title']}",
                    ]
                    if ms_s and ms_s.get("hold_reason"):
                        parts.append(f"Reason: {ms_s['hold_reason']}")
                    if q_lines:
                        parts.append("Open questions:\n" + "\n".join(q_lines))
                    parts.append(
                        "Ask the user in chat, then answer with their verbatim reply:\n"
                        f"`{cli_prefix} answer --run-id {shlex.quote(wid)} --question <Q#> --choice <choice> --user-instruction \"<user reply>\"`\n"
                        f"Inspect status: `{docket_cmd} status --run-id {shlex.quote(wid)}`"
                    )
                    return "\n\n".join(parts)
                if ev_type == "round.approved":
                    return (
                        f"# Delegated Milestone Approved: {wid} / {ms_code}\n"
                        f"Project: `{proj}` | Run: {run_s['title']}\n"
                        f"Inspect status: `{docket_cmd} status --run-id {shlex.quote(wid)}`"
                    )
                if ev_type == "run.ready_to_finish":
                    with self.store.read_tx() as conn:
                        run_row = conn.execute("SELECT repo_root FROM runs WHERE run_id = ?", (wid,)).fetchone()
                    if run_row is not None and run_row["repo_root"]:
                        return (
                            f"# Delegated Run Ready to Finish: {wid}\n"
                            f"Project: `{proj}` | Run: {run_s['title']}\n"
                            f"All milestones are approved or cancelled.\n"
                            f"Next: `{cli_prefix} run integrate --run-id {shlex.quote(wid)}`, then `{cli_prefix} run finish --run-id {shlex.quote(wid)}`."
                        )
                    return (
                        f"# Delegated Run Ready to Finish: {wid}\n"
                        f"Project: `{proj}` | Run: {run_s['title']}\n"
                        f"All milestones are approved or cancelled. Finish via: `{cli_prefix} run finish --run-id {shlex.quote(wid)}`."
                    )

            if kind == "run" and ev.get("milestone_id"):
                eng = DocketEngine(self.store)
                ms_id = str(ev["milestone_id"])
                role = str(ses["role"])
                cli_prefix = f"{docket_cmd} --caller {shlex.quote(role)}"
                model_id = str(ses["model"] or "") or None
                use_delta = int(ses["generation"] or 1) == 1
                if ev_type == "contract.frozen":
                    return render_builder_prompt(
                        eng,
                        wid,
                        ms_id,
                        delta=False,
                        model_id=model_id,
                        config_dir=self.config_dir,
                        state_dir=self.state_dir,
                        cli_prefix=cli_prefix,
                    )
                if ev_type == "round.changes_requested" or (ev_type == "contract.amended" and role == "builder"):
                    return render_builder_prompt(
                        eng,
                        wid,
                        ms_id,
                        delta=use_delta,
                        model_id=model_id,
                        config_dir=self.config_dir,
                        state_dir=self.state_dir,
                        cli_prefix=cli_prefix,
                    )
                if ev_type == "contract.amended" and role == "planner":
                    ev_payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                    reason_txt = str(ev_payload.get("reason") or "updated")
                    return (
                        f"# Contract Amended (Notification): {wid} / {ms_id}\n"
                        f"Contract `{ev_payload.get('contract_id', '')}` amended ({reason_txt}). "
                        "Milestone is deferred until prerequisites and baseline capture complete.\n"
                        f"Inspect: `{cli_prefix} status --run-id {shlex.quote(wid)}`"
                    )
                if ev_type == "question.answered":
                    if role == "reviewer":
                        return render_reviewer_prompt(
                            eng,
                            wid,
                            ms_id,
                            model_id=model_id,
                            config_dir=self.config_dir,
                            state_dir=self.state_dir,
                            cli_prefix=cli_prefix,
                        )
                    return render_builder_prompt(
                        eng,
                        wid,
                        ms_id,
                        delta=use_delta,
                        model_id=model_id,
                        config_dir=self.config_dir,
                        state_dir=self.state_dir,
                        cli_prefix=cli_prefix,
                    )
                if ev_type == "milestone.handed_off":
                    if role == "reviewer":
                        with self.store.read_tx() as conn:
                            ms_chk = conn.execute(
                                "SELECT status FROM milestones WHERE milestone_id = ?", (ms_id,)
                            ).fetchone()
                        if ms_chk is not None and ms_chk["status"] == "critique":
                            return render_critique_prompt(eng, wid, ms_id, cli_prefix=cli_prefix)
                        return render_reviewer_prompt(
                            eng,
                            wid,
                            ms_id,
                            model_id=model_id,
                            config_dir=self.config_dir,
                            state_dir=self.state_dir,
                            cli_prefix=cli_prefix,
                        )
                    if role == "builder":
                        return render_builder_prompt(
                            eng,
                            wid,
                            ms_id,
                            delta=False,
                            model_id=model_id,
                            config_dir=self.config_dir,
                            state_dir=self.state_dir,
                            cli_prefix=cli_prefix,
                        )
                if ev_type == "round.submitted":
                    return render_reviewer_prompt(
                        eng,
                        wid,
                        ms_id,
                        model_id=model_id,
                        config_dir=self.config_dir,
                        state_dir=self.state_dir,
                        cli_prefix=cli_prefix,
                    )
                if ev_type in {"contract.critique_required", "contract.critique_overridden"}:
                    return render_critique_prompt(eng, wid, ms_id, cli_prefix=cli_prefix)
        except DocketError:
            pass

        next_step = ""
        if kind == "run" and ev_type in {"delivery.unconfirmed", "builder.idle"}:
            p = ev["payload"] or {}
            next_step = (
                f"\nCheck pane {p.get('pane_id') or '?'} ({p.get('agent_name') or p.get('subject_session')}): "
                + (
                    "the prompt was never acknowledged after the retry cap; re-prompt it or relaunch the session."
                    if ev_type == "delivery.unconfirmed"
                    else "the builder picked up its work but has been idle with no submission or question; nudge it or "
                    "ask it to run `submit --blocked --summary \"<question>\"`."
                )
            )
        if kind == "run" and ev_type == "run.ready_to_finish":
            with self.store.read_tx() as conn:
                run_row = conn.execute("SELECT repo_root FROM runs WHERE run_id = ?", (wid,)).fetchone()
            finish = f"`{docket_cmd} run finish --run-id {wid} --json`"
            next_step = (
                f"\nAll milestones are approved or cancelled. Next: `{docket_cmd} run integrate --run-id {wid} --json`, "
                f"then {finish} once integration passes."
                if run_row is not None and run_row["repo_root"]
                else f"\nAll milestones are approved or cancelled. Next: {finish}."
            )
        return (
            f"# Docket Event: {kind} {ev_type}\n"
            f"id={wid} event={ev['event_id']} "
            f"payload={json.dumps(ev['payload'], sort_keys=True)}"
            f"{next_step}"
        )

    def _record_pending_delivery(
        self, ev: dict[str, Any], ses: sqlite3.Row, error_text: str
    ) -> str:
        payload_text = self._build_event_prompt(ev, ses)
        payload_sha = self.store.put_blob(payload_text)
        now = utc_now()
        new_dlv_id = new_id("dlv")
        with self.store.write_tx() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO deliveries (
                    delivery_id, event_id, session_id, generation, payload_blob_sha256,
                    method, status, attempt, error_text, last_nudge_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'launch_pending', 'pending', 1, ?, ?, ?, ?)
                """,
                (
                    new_dlv_id,
                    int(ev["event_id"]),
                    str(ses["session_id"]),
                    int(ses["generation"]),
                    payload_sha,
                    error_text,
                    now,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE event_id = ? AND session_id = ? AND generation = ?",
                (int(ev["event_id"]), str(ses["session_id"]), int(ses["generation"])),
            ).fetchone()
            return str(row["delivery_id"]) if row is not None else new_dlv_id

    def _reap_retired_worker_panes(self) -> list[dict[str, Any]]:
        with self.store.read_tx() as conn:
            retired_rows = conn.execute(
                """
                SELECT pane_id, MIN(session_id) AS session_id FROM sessions
                WHERE role NOT IN ('planner', 'orchestrator', 'creator')
                  AND status IN ('retired', 'closed')
                  AND pane_id IS NOT NULL AND pane_id != ''
                  AND pane_id NOT IN (
                      SELECT pane_id FROM sessions
                      WHERE pane_id IS NOT NULL AND pane_id != ''
                        AND status IN ('pending', 'active', 'idle')
                  )
                  AND pane_id NOT IN (
                      SELECT pane_id FROM sessions
                      WHERE role IN ('planner', 'orchestrator', 'creator')
                        AND pane_id IS NOT NULL AND pane_id != ''
                  )
                GROUP BY pane_id
                """
            ).fetchall()
        live_panes: set[str] = set()
        list_panes_ok: bool | None = None
        reap_blocked: list[dict[str, Any]] = []

        def _ensure_live_panes() -> tuple[bool, set[str]]:
            nonlocal live_panes, list_panes_ok
            if list_panes_ok is None:
                try:
                    live_panes = {str(p.get("pane_id") or "").strip() for p in self.herdr.list_panes()}
                    list_panes_ok = True
                except HerdrError:
                    list_panes_ok = False
            return bool(list_panes_ok), live_panes

        def _pane_still_reapable(conn: sqlite3.Connection, pid: str) -> bool:
            row_r = conn.execute(
                """
                SELECT 1 FROM sessions
                WHERE pane_id = ? AND role NOT IN ('planner', 'orchestrator', 'creator') AND status IN ('retired', 'closed')
                LIMIT 1
                """,
                (pid,),
            ).fetchone()
            if row_r is None:
                return False
            row_keep = conn.execute(
                """
                SELECT 1 FROM sessions
                WHERE pane_id = ? AND (status IN ('pending', 'active', 'idle') OR role IN ('planner', 'orchestrator', 'creator'))
                LIMIT 1
                """,
                (pid,),
            ).fetchone()
            return row_keep is None

        for r in retired_rows:
            pid = str(r["pane_id"] or "").strip()
            sid = str(r["session_id"] or "").strip()
            if not pid:
                continue
            meta_key = f"reap_state:{pid}"
            raw_state = self.store.get_meta(meta_key)
            r_state: dict[str, Any] | None = None
            if raw_state:
                try:
                    parsed = json.loads(raw_state)
                    if isinstance(parsed, dict):
                        r_state = parsed
                except ValueError:
                    r_state = None
            now_wall = time.time()
            if r_state is not None:
                att_so_far = int(r_state.get("attempts", 0))
                if att_so_far >= self.max_nudge_attempts:
                    if now_wall >= float(r_state.get("next_retry_at", 0.0)):
                        ok_l, panes_set = _ensure_live_panes()
                        if ok_l and pid not in panes_set:
                            reconciled = False
                            with self.store.write_tx() as conn:
                                cur_row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (meta_key,)).fetchone()
                                cur_obj: dict[str, Any] = {}
                                if cur_row is not None:
                                    try:
                                        p_obj = json.loads(str(cur_row["value"]))
                                        if isinstance(p_obj, dict):
                                            cur_obj = p_obj
                                    except ValueError:
                                        cur_obj = {}
                                if cur_obj == r_state:
                                    if _pane_still_reapable(conn, pid):
                                        conn.execute(
                                            """
                                            UPDATE sessions SET pane_id = NULL, updated_at = ?
                                            WHERE pane_id = ? AND status IN ('retired', 'closed') AND role NOT IN ('planner', 'orchestrator', 'creator')
                                            """,
                                            (utc_now(), pid),
                                        )
                                    conn.execute("DELETE FROM schema_meta WHERE key = ?", (meta_key,))
                                    reconciled = True
                            if reconciled:
                                continue
                        with self.store.write_tx() as conn:
                            cur_row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (meta_key,)).fetchone()
                            if cur_row is not None:
                                try:
                                    cur_obj = json.loads(str(cur_row["value"]))
                                except ValueError:
                                    cur_obj = {}
                                if cur_obj == r_state:
                                    cur_obj["next_retry_at"] = time.time() + max(self.nudge_backoff_s, 1.0)
                                    conn.execute("UPDATE schema_meta SET value = ? WHERE key = ?", (json.dumps(cur_obj), meta_key))
                    reap_blocked.append(
                        {
                            "pane_id": pid,
                            "session_id": sid,
                            "ready": False,
                            "code": "REAP_FAILED",
                            "error": str(r_state.get("error") or "pane reap exhausted retries"),
                        }
                    )
                    continue
                if float(r_state.get("claim_expires_at", 0.0)) > now_wall:
                    continue
                if now_wall < float(r_state.get("next_retry_at", 0.0)):
                    continue

            reap_claim = new_id("reap")
            claimed_att = 0
            with self.store.write_tx() as conn:
                if not _pane_still_reapable(conn, pid):
                    continue
                cur_row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (meta_key,)).fetchone()
                cur_obj: dict[str, Any] = {}
                if cur_row is not None:
                    try:
                        p_obj = json.loads(str(cur_row["value"]))
                        if isinstance(p_obj, dict):
                            cur_obj = p_obj
                    except ValueError:
                        cur_obj = {}
                now_tx = time.time()
                claimed_att = int(cur_obj.get("attempts", 0))
                if claimed_att >= self.max_nudge_attempts:
                    continue
                if float(cur_obj.get("claim_expires_at", 0.0)) > now_tx:
                    continue
                if now_tx < float(cur_obj.get("next_retry_at", 0.0)):
                    continue
                claimed_state = {
                    "attempts": claimed_att,
                    "next_retry_at": float(cur_obj.get("next_retry_at", 0.0)),
                    "error": str(cur_obj.get("error") or ""),
                    "claim_holder": reap_claim,
                    "claim_expires_at": now_tx + 120.0,
                }
                conn.execute(
                    """
                    INSERT INTO schema_meta (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (meta_key, json.dumps(claimed_state)),
                )

            clear_pane = False
            try:
                self.herdr.close_pane(pid)
                clear_pane = True
            except HerdrError as exc:
                if exc.code in {"pane_not_found", "not_found"}:
                    clear_pane = True
                else:
                    ok_l, panes_set = _ensure_live_panes()
                    if ok_l and pid not in panes_set:
                        clear_pane = True
                    else:
                        prev_att = claimed_att + 1
                        wait_s = max(self.nudge_backoff_s, 1.0) * (2 ** (prev_att - 1))
                        err_msg = f"[{exc.code}] {exc.message}"
                        recorded = False
                        with self.store.write_tx() as conn:
                            cur_row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (meta_key,)).fetchone()
                            cur_holder = ""
                            if cur_row is not None:
                                try:
                                    cur_holder = str(json.loads(str(cur_row["value"])).get("claim_holder") or "")
                                except ValueError:
                                    cur_holder = ""
                            if cur_holder == reap_claim and _pane_still_reapable(conn, pid):
                                conn.execute(
                                    "UPDATE schema_meta SET value = ? WHERE key = ?",
                                    (
                                        json.dumps(
                                            {
                                                "attempts": prev_att,
                                                "next_retry_at": time.time() + wait_s,
                                                "error": err_msg,
                                                "claim_holder": "",
                                                "claim_expires_at": 0.0,
                                            }
                                        ),
                                        meta_key,
                                    ),
                                )
                                recorded = True
                        if recorded and prev_att >= self.max_nudge_attempts:
                            reap_blocked.append(
                                {
                                    "pane_id": pid,
                                    "session_id": sid,
                                    "ready": False,
                                    "code": "REAP_FAILED",
                                    "error": err_msg,
                                }
                            )
            if clear_pane:
                with self.store.write_tx() as conn:
                    cur_row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (meta_key,)).fetchone()
                    cur_holder = ""
                    if cur_row is not None:
                        try:
                            cur_holder = str(json.loads(str(cur_row["value"])).get("claim_holder") or "")
                        except ValueError:
                            cur_holder = ""
                    if cur_holder == reap_claim and _pane_still_reapable(conn, pid):
                        conn.execute(
                            """
                            UPDATE sessions SET pane_id = NULL, updated_at = ?
                            WHERE pane_id = ? AND status IN ('retired', 'closed') AND role NOT IN ('planner', 'orchestrator', 'creator')
                            """,
                            (utc_now(), pid),
                        )
                        conn.execute("DELETE FROM schema_meta WHERE key = ?", (meta_key,))
        return reap_blocked

    _WAITING_RUN_EVENTS: frozenset[str] = frozenset(
        {
            "run.created",
            "contract.drafted",
            "contract.critiqued",
            "contract.critique_required",
            "contract.critique_overridden",
            "contract.frozen",
            "contract.amended",
            "milestone.handed_off",
            "round.submitted",
            "round.approved",
            "round.changes_requested",
            "round.holding_for_user",
            "round.blocked",
            "milestone.escalated",
            "question.answered",
            "run.ready_to_finish",
        }
    )

    def _event_still_waiting_for_recipient(self, conn: sqlite3.Connection, ev: dict[str, Any]) -> bool:
        kind = str(ev["workflow_kind"])
        wid = str(ev["workflow_id"])
        ev_type = str(ev["event_type"])
        t_role = ev.get("target_role")
        payload_obj = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if kind == "run":
            if ev_type not in self._WAITING_RUN_EVENTS or not t_role:
                return False
            r = conn.execute("SELECT status, authority_mode, delegated FROM runs WHERE run_id = ?", (wid,)).fetchone()
            if r is None or r["status"] != "active":
                return False
            is_delegated = int(r["delegated"] or 0) == 1
            if ev_type == "run.created" and not is_delegated:
                return False
            if t_role == "human" and r["authority_mode"] != "planner-proxy":
                return False
            explicit_sid = payload_obj.get("session_id")
            if explicit_sid:
                s_row = conn.execute(
                    "SELECT status FROM sessions WHERE session_id = ?", (str(explicit_sid),)
                ).fetchone()
                if s_row is not None and s_row["status"] in {"retired", "closed"}:
                    return False
            orch_events = {
                "contract.drafted",
                "contract.critiqued",
                "finding.disputed",
                "round.holding_for_user",
                "round.blocked",
                "milestone.escalated",
                "round.approved",
                "run.ready_to_finish",
                "delivery.unconfirmed",
                "builder.idle",
            }
            if is_delegated and (
                ev_type in orch_events
                or (ev_type == "question.answered" and payload_obj.get("milestone_status") == "approved")
            ):
                eff_role = "orchestrator"
            else:
                eff_role = "planner" if t_role == "human" else str(t_role)
            syn_ses = {
                "session_id": str(explicit_sid or ""),
                "role": eff_role,
                "milestone_id": None if eff_role in {"planner", "orchestrator"} else ev.get("milestone_id"),
            }
            return self._event_is_actionable(conn, ev, syn_ses)  # type: ignore[arg-type]
        if kind == "discuss" and ev_type == "discuss.round_cap" and t_role == "planner":
            c_row = conn.execute(
                "SELECT run_id, status, creator_session_id FROM conversations WHERE conversation_id = ?", (wid,)
            ).fetchone()
            if c_row is None or c_row["status"] != "open":
                return False
            if c_row["run_id"]:
                r = conn.execute("SELECT status FROM runs WHERE run_id = ?", (c_row["run_id"],)).fetchone()
                return r is not None and r["status"] == "active"
            if c_row["creator_session_id"]:
                s = conn.execute(
                    "SELECT status FROM sessions WHERE session_id = ?", (c_row["creator_session_id"],)
                ).fetchone()
                return s is not None and s["status"] in {"pending", "active", "idle"}
            return False
        if kind == "spawn" and t_role == "planner":
            run_rows = conn.execute(
                "SELECT DISTINCT run_id FROM spawns WHERE batch_id = ? AND run_id IS NOT NULL AND run_id != ''",
                (wid,),
            ).fetchall()
            if len(run_rows) == 1:
                r = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_rows[0]["run_id"],)).fetchone()
                return r is not None and r["status"] == "active"
            if len(run_rows) > 1:
                return False
            c_rows = conn.execute(
                "SELECT DISTINCT creator_session_id FROM spawns WHERE batch_id = ? AND creator_session_id IS NOT NULL AND creator_session_id != ''",
                (wid,),
            ).fetchall()
            if len(c_rows) == 1:
                s = conn.execute(
                    "SELECT status FROM sessions WHERE session_id = ?", (c_rows[0]["creator_session_id"],)
                ).fetchone()
                return s is not None and s["status"] in {"pending", "active", "idle"}
            return False
        return False

    def step(self, *, after_event_id: int = 0, auto_launch: bool = True) -> dict[str, Any]:
        """Auto-launch missing panes (when configured), deliver events, and nudge idle panes."""
        # The Stop hook re-announces deliveries outside the conductor; it spends attempts against this same cap.
        if self.store.get_meta("delivery_attempt_cap") != str(self.max_nudge_attempts):
            self.store.set_meta("delivery_attempt_cap", str(self.max_nudge_attempts))
        reap_blocked = self._reap_retired_worker_panes()
        launched_out: list[dict[str, Any]] = []
        blocked_out: list[dict[str, Any]] = list(reap_blocked)
        deliveries_out: list[dict[str, Any]] = []
        freshly_delivered_ids: set[str] = set()

        now_mono = time.monotonic()
        skip_runs = {rid for rid, until in self._baseline_retry_after.items() if now_mono < until}
        ref_res = DocketEngine(self.store).refresh_ready_dependent_baselines_for_active_runs(skip_run_ids=skip_runs)
        done_mono = time.monotonic()
        for rid in ref_res["healed_runs"]:
            self._baseline_retry_after.pop(rid, None)
        for b_err in ref_res["errors"]:
            self._baseline_retry_after[b_err["run_id"]] = done_mono + max(self.nudge_backoff_s, 1.0)
            blocked_out.append(
                {
                    "run_id": b_err["run_id"],
                    "ready": False,
                    "code": b_err["code"],
                    "error": b_err["error"],
                }
            )

        cursor = int(after_event_id)
        page_after = int(after_event_id)
        events_seen = 0
        blocked_cursor_before: int | None = None

        while True:
            page = self.store.read_events(after_event_id=page_after, limit=200)
            if not page:
                break
            events_seen += len(page)
            page_after = int(page[-1]["event_id"])
            for ev in page:
                ev_id_i = int(ev["event_id"])
                cursor = max(cursor, ev_id_i)
                held_this_event = False
                with self.store.read_tx() as conn:
                    targets = self._matching_sessions(conn, ev, include_unlaunched=auto_launch)
                    if not targets and self._event_still_waiting_for_recipient(conn, ev):
                        held_this_event = True
                for ses in targets:
                    ses_id = str(ses["session_id"])
                    ses_gen = int(ses["generation"])
                    has_pane = bool(str(ses["pane_id"] or "").strip())
                    with self.store.read_tx() as conn:
                        existing_dlv = conn.execute(
                            """
                            SELECT delivery_id, method, status, attempt, error_text, last_nudge_at, updated_at
                            FROM deliveries
                            WHERE event_id = ? AND session_id = ? AND generation = ?
                            LIMIT 1
                            """,
                            (ev_id_i, ses_id, ses_gen),
                        ).fetchone()
                    if existing_dlv is not None:
                        ex_meth = str(existing_dlv["method"] or "")
                        ex_stat = str(existing_dlv["status"] or "")
                        ex_att = int(existing_dlv["attempt"] or 0)
                        if ex_meth == "launch_pending" and ex_stat == "pending" and not has_pane:
                            ex_last_ref = _parse_iso_ts(existing_dlv["last_nudge_at"]) or _parse_iso_ts(
                                existing_dlv["updated_at"]
                            )
                            will_retry = (
                                ex_att < self.max_nudge_attempts
                                and (
                                    self.nudge_backoff_s <= 0
                                    or ex_last_ref is None
                                    or (time.time() - ex_last_ref) >= self.nudge_backoff_s
                                )
                            )
                            if not will_retry:
                                blocked_out.append(
                                    {
                                        "session_id": ses_id,
                                        "agent_name": ses["agent_name"],
                                        "pane_id": str(ses["pane_id"] or ""),
                                        "harness": ses["harness"],
                                        "model": ses["model"],
                                        "ready": False,
                                        "error": str(existing_dlv["error_text"] or "agent not ready"),
                                    }
                                )
                        continue
                    if ev["workflow_kind"] == "run" and ses["role"] == "builder":
                        routed = self._route_2role_builder(ses)
                        if routed is not None:
                            if routed.get("code") == "PLANNER_PANE_UNBOUND":
                                held_this_event = True
                                if routed.get("first_report"):
                                    blocked_out.append(routed)
                                continue
                            ses = routed["session"]
                            has_pane = True
                    is_user_chat_role = str(ses["role"]) in {"orchestrator", "creator"}
                    needs_launch = (
                        (not is_user_chat_role)
                        and (not has_pane or ses["status"] in {"pending", "idle"})
                        and bool(str(ses["harness"] or "").strip())
                    )
                    if needs_launch and auto_launch:
                        try:
                            launch_res = self.ensure_session_pane(ses)
                        except HerdrError as exc:
                            err_msg = f"[{exc.code}] {exc.message}"
                            pend_id = self._record_pending_delivery(ev, ses, err_msg)
                            freshly_delivered_ids.add(pend_id)
                            blocked_out.append(
                                {
                                    "session_id": ses_id,
                                    "agent_name": ses["agent_name"],
                                    "harness": ses["harness"],
                                    "model": ses["model"],
                                    "ready": False,
                                    "error": err_msg,
                                }
                            )
                            continue
                        if not launch_res.get("ready", True):
                            if launch_res.get("deferred"):
                                held_this_event = True
                                blocked_out.append(launch_res)
                                continue
                            pend_id = self._record_pending_delivery(
                                ev, ses, str(launch_res.get("error") or "agent not ready")
                            )
                            freshly_delivered_ids.add(pend_id)
                            blocked_out.append(launch_res)
                            continue
                        if not has_pane:
                            launched_out.append(launch_res)
                    elif not has_pane:
                        with self.store.read_tx() as conn:
                            already_any = conn.execute(
                                "SELECT 1 FROM deliveries WHERE event_id = ? AND session_id = ? AND generation = ? LIMIT 1",
                                (ev_id_i, ses_id, ses_gen),
                            ).fetchone()
                            if already_any is None and self._event_still_waiting_for_recipient(conn, ev):
                                held_this_event = True
                        continue

                    if is_user_chat_role and has_pane:
                        chat_pane = str(ses["pane_id"] or "").strip()
                        chat_hname = _session_herdr_name(ses)
                        chat_busy = False
                        for probe in dict.fromkeys(t for t in (chat_pane, chat_hname) if t):
                            try:
                                probe_info = self.herdr.get_agent(probe)
                            except HerdrError:
                                continue
                            if probe_info:
                                probe_pane = _agent_field(probe_info, "pane_id")
                                if probe_pane and probe_pane != chat_pane:
                                    continue
                                if _session_is_busy(probe_info) or _agent_status_str(probe_info) == "blocked":
                                    chat_busy = True
                                break
                        if chat_busy:
                            held_this_event = True
                            continue

                    payload_text = self._build_event_prompt(ev, ses)
                    dlv = deliver_to_session(
                        self.store,
                        self.herdr,
                        event_id=ev_id_i,
                        session_id=ses_id,
                        payload_text=payload_text,
                        max_attempts=self.max_nudge_attempts,
                    )
                    deliveries_out.append(dlv)
                    freshly_delivered_ids.add(dlv["delivery_id"])

                if held_this_event and blocked_cursor_before is None:
                    blocked_cursor_before = ev_id_i - 1

            if len(page) < 200:
                break

        persisted_cursor = min(cursor, blocked_cursor_before) if blocked_cursor_before is not None else cursor
        if persisted_cursor > int(after_event_id):
            with self.store.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO schema_meta (key, value) VALUES ('conductor_cursor', ?)
                    ON CONFLICT(key) DO UPDATE SET value = CASE
                        WHEN CAST(excluded.value AS INTEGER) > CAST(value AS INTEGER)
                        THEN excluded.value ELSE value
                    END
                    """,
                    (str(persisted_cursor),),
                )

        # Idle fallback check: nudge deliveries stuck unpicked on idle/recoverable sessions with backoff & cap.
        with self.store.read_tx() as conn:
            stale_rows = conn.execute(
                """
                SELECT d.delivery_id, d.event_id, d.payload_blob_sha256, d.attempt, d.method,
                       d.status AS dlv_status, d.error_text, d.last_nudge_at, d.updated_at, d.session_id,
                       e.workflow_kind, e.workflow_id, e.milestone_id, e.event_type,
                       e.target_role, e.payload_json,
                       s.agent_name, s.herdr_name, s.pane_id, s.role, s.generation,
                       s.status AS ses_status, s.harness, s.model
                FROM deliveries d
                JOIN events e ON e.event_id = d.event_id
                JOIN sessions s ON s.session_id = d.session_id
                WHERE d.status IN ('sent', 'pending', 'failed')
                  AND d.generation = s.generation
                  AND d.attempt < ?
                  AND s.status IN ('pending', 'active', 'idle')
                  AND NOT (
                      d.method IN ('herdr_prompt', 'herdr_prompt+stop', 'herdr_fallback', 'herdr_fallback+stop')
                      AND d.status = 'sent'
                      AND (
                          COALESCE(d.error_text, '') LIKE '[timeout]%'
                          OR COALESCE(d.error_text, '') LIKE '[agent_prompt_stalled]%'
                          OR COALESCE(d.error_text, '') LIKE '[HERDR_TIMEOUT]%'
                      )
                  )
                ORDER BY d.created_at
                """,
                (self.max_nudge_attempts,),
            ).fetchall()

        nudges_out: list[dict[str, Any]] = []
        now_ts = time.time()
        inflight_wait = max(self.nudge_backoff_s, self._INFLIGHT_LEASE_S)
        for row in stale_rows:
            dlv_id = str(row["delivery_id"])
            if dlv_id in freshly_delivered_ids:
                continue
            last_ref = _parse_iso_ts(row["last_nudge_at"]) or _parse_iso_ts(row["updated_at"])
            pane_id_pre = str(row["pane_id"] or "").strip()
            prev_method_pre = str(row["method"] or "")
            is_bound_launch_pending = (
                row["dlv_status"] == "pending"
                and prev_method_pre == "launch_pending"
                and bool(pane_id_pre)
            )
            min_wait = (
                0.0
                if is_bound_launch_pending
                else (
                    inflight_wait
                    if (row["dlv_status"] == "pending" and prev_method_pre in {"herdr_prompt", "herdr_fallback"})
                    else self.nudge_backoff_s
                )
            )
            if min_wait > 0 and last_ref is not None and (now_ts - last_ref) < min_wait:
                continue
            ev_obj = {
                "event_id": int(row["event_id"]),
                "workflow_kind": row["workflow_kind"],
                "workflow_id": row["workflow_id"],
                "milestone_id": row["milestone_id"],
                "event_type": row["event_type"],
                "target_role": row["target_role"],
                "payload": json.loads(row["payload_json"]),
            }
            with self.store.read_tx() as conn:
                if not self._event_is_actionable(conn, ev_obj, row):
                    continue
                ses_full = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (row["session_id"],)
                ).fetchone()
            if ses_full is None:
                continue
            if ses_full["role"] == "builder" and ses_full["workflow_kind"] == "run":
                routed = self._route_2role_builder(ses_full)
                if routed is not None:
                    if routed.get("code") == "PLANNER_PANE_UNBOUND":
                        if routed.get("first_report"):
                            blocked_out.append(routed)
                        continue
                    ses_full = routed["session"]

            agent_name = str(ses_full["agent_name"])
            herdr_name = _session_herdr_name(ses_full)
            pane_id = str(ses_full["pane_id"] or "").strip()
            active_target = herdr_name
            info: dict[str, Any] = {}
            if pane_id:
                for cand in ([herdr_name, pane_id] if pane_id != herdr_name else [herdr_name]):
                    try:
                        cand_info = self.herdr.get_agent(cand)
                    except HerdrError:
                        continue
                    if cand_info:
                        cand_pane = _agent_field(cand_info, "pane_id")
                        if cand == herdr_name and cand_pane and cand_pane != pane_id:
                            continue
                        info = cand_info
                        active_target = cand
                        break
                if info and not _session_is_idle(info):
                    if _agent_status_str(info) == "blocked":
                        blocked_out.append(
                            {
                                "session_id": str(ses_full["session_id"]),
                                "agent_name": agent_name,
                                "pane_id": pane_id,
                                "harness": ses_full["harness"],
                                "model": ses_full["model"],
                                "ready": False,
                                "code": "AGENT_BLOCKED",
                                "error": "agent is blocked waiting for interactive confirmation",
                            }
                        )
                    continue

            needs_relaunch = (not pane_id) or (not info)
            if (
                is_bound_launch_pending
                and needs_relaunch
                and self.nudge_backoff_s > 0
                and last_ref is not None
                and (now_ts - last_ref) < self.nudge_backoff_s
            ):
                continue
            if needs_relaunch and (not auto_launch or not str(ses_full["harness"] or "").strip()):
                continue
            if needs_relaunch:
                raw_lease = self.store.get_meta(f"launch_lease:{ses_full['session_id']}")
                if raw_lease:
                    try:
                        l_obj = json.loads(raw_lease)
                    except ValueError:
                        l_obj = {}
                    if isinstance(l_obj, dict) and float(l_obj.get("expires_at", 0.0)) > time.time():
                        blocked_out.append(
                            {
                                "session_id": str(ses_full["session_id"]),
                                "agent_name": agent_name,
                                "pane_id": pane_id,
                                "harness": ses_full["harness"],
                                "model": ses_full["model"],
                                "ready": False,
                                "deferred": True,
                                "error": "launch already in progress",
                            }
                        )
                        continue

            prev_method = str(row["method"] or "")
            fail_method = "launch_pending"
            if prev_method == "stop_hook":
                payload_text = self._build_event_prompt(ev_obj, ses_full)
                new_payload_sha = self.store.put_blob(payload_text)
            else:
                stored = self.store.get_blob_text(str(row["payload_blob_sha256"]))
                payload_text = self._with_receipt(stored, int(row["event_id"]), ses_full)
                new_payload_sha = (
                    str(row["payload_blob_sha256"]) if payload_text == stored else self.store.put_blob(payload_text)
                )

            new_attempt = int(row["attempt"]) + 1
            claim_iso = utc_now()
            lease_cutoff_iso = datetime.fromtimestamp(
                time.time() - inflight_wait, tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            with self.store.write_tx() as conn:
                c_upd = conn.execute(
                    """
                    UPDATE deliveries
                    SET attempt = ?, status = 'pending', method = 'herdr_fallback',
                        payload_blob_sha256 = ?, last_nudge_at = ?, updated_at = ?
                    WHERE delivery_id = ? AND attempt = ?
                      AND status IN ('sent', 'pending', 'failed')
                      AND NOT (
                          status = 'pending'
                          AND method IN ('herdr_prompt', 'herdr_fallback')
                          AND COALESCE(last_nudge_at, updated_at) > ?
                      )
                    """,
                    (
                        new_attempt,
                        new_payload_sha,
                        claim_iso,
                        claim_iso,
                        dlv_id,
                        int(row["attempt"]),
                        lease_cutoff_iso,
                    ),
                )
            if c_upd.rowcount == 0:
                continue

            def _touch_delivery() -> None:
                t_iso = utc_now()
                with self.store.write_tx() as conn:
                    conn.execute(
                        """
                        UPDATE deliveries SET last_nudge_at = ?, updated_at = ?
                        WHERE delivery_id = ? AND attempt = ? AND status = 'pending'
                        """,
                        (t_iso, t_iso, dlv_id, new_attempt),
                    )

            if needs_relaunch:
                try:
                    l_res = self.ensure_session_pane(ses_full, on_progress=_touch_delivery)
                except HerdrError as exc:
                    err_msg = f"[{exc.code}] {exc.message}"
                    with self.store.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE deliveries SET status = 'pending', method = ?, error_text = ?, updated_at = ?
                            WHERE delivery_id = ? AND attempt = ? AND status != 'picked_up'
                            """,
                            (fail_method, err_msg, utc_now(), dlv_id, new_attempt),
                        )
                    blocked_out.append(
                        {
                            "session_id": str(ses_full["session_id"]),
                            "agent_name": agent_name,
                            "harness": ses_full["harness"],
                            "model": ses_full["model"],
                            "ready": False,
                            "error": err_msg,
                        }
                    )
                    continue
                if not l_res.get("ready", True):
                    err_msg = str(l_res.get("error") or "agent not ready")
                    with self.store.write_tx() as conn:
                        if l_res.get("deferred"):
                            conn.execute(
                                """
                                UPDATE deliveries
                                SET attempt = ?, status = ?, method = ?, last_nudge_at = ?, updated_at = ?
                                WHERE delivery_id = ? AND attempt = ? AND status != 'picked_up'
                                """,
                                (
                                    int(row["attempt"]),
                                    str(row["dlv_status"]),
                                    prev_method,
                                    row["last_nudge_at"],
                                    utc_now(),
                                    dlv_id,
                                    new_attempt,
                                ),
                            )
                        else:
                            conn.execute(
                                """
                                UPDATE deliveries SET status = 'pending', method = ?, error_text = ?, updated_at = ?
                                WHERE delivery_id = ? AND attempt = ? AND status != 'picked_up'
                                """,
                                (fail_method, err_msg, utc_now(), dlv_id, new_attempt),
                            )
                    blocked_out.append(l_res)
                    continue
                with self.store.write_tx() as conn:
                    c_ref = conn.execute(
                        """
                        UPDATE deliveries SET last_nudge_at = ?, updated_at = ?
                        WHERE delivery_id = ? AND attempt = ? AND status = 'pending'
                        """,
                        (utc_now(), utc_now(), dlv_id, new_attempt),
                    )
                if c_ref.rowcount == 0:
                    continue
                pane_id = str(l_res.get("pane_id") or pane_id).strip()
                info = {}
                for cand in ([herdr_name, pane_id] if pane_id and pane_id != herdr_name else [herdr_name]):
                    try:
                        cand_info = self.herdr.get_agent(cand)
                    except HerdrError:
                        continue
                    if cand_info:
                        cand_pane = _agent_field(cand_info, "pane_id")
                        if cand == herdr_name and cand_pane and cand_pane != pane_id:
                            continue
                        info = cand_info
                        active_target = cand
                        break
                if not info or not _session_is_idle(info):
                    now_busy = utc_now()
                    with self.store.write_tx() as conn:
                        conn.execute(
                            """
                            UPDATE deliveries
                            SET status = 'pending', method = 'launch_pending', error_text = ?,
                                last_nudge_at = ?, updated_at = ?
                            WHERE delivery_id = ? AND attempt = ? AND status != 'picked_up'
                            """,
                            ("agent busy after relaunch", now_busy, now_busy, dlv_id, new_attempt),
                        )
                    continue

            send_ts = utc_now()
            with self.store.write_tx() as conn:
                c_send = conn.execute(
                    """
                    UPDATE deliveries SET last_nudge_at = ?, updated_at = ?
                    WHERE delivery_id = ? AND attempt = ? AND status = 'pending'
                    """,
                    (send_ts, send_ts, dlv_id, new_attempt),
                )
            if c_send.rowcount == 0:
                continue

            try:
                self.herdr.prompt_agent(active_target, payload_text, wait_working=True, timeout_ms=2000)
                try:
                    after_info = self.herdr.get_agent(active_target)
                    confirmed = _session_is_busy(after_info)
                except HerdrError:
                    confirmed = False
                new_status = "sent"
                err = None
            except HerdrError as exc:
                confirmed = False
                err = f"[{exc.code}] {exc.message}"
                if exc.code in {"timeout", "agent_prompt_stalled", "HERDR_TIMEOUT"}:
                    new_status = "sent"
                else:
                    new_status = "failed"

            now_iso = utc_now()
            with self.store.write_tx() as conn:
                conn.execute(
                    """
                    UPDATE deliveries
                    SET status = ?, error_text = ?, method = 'herdr_fallback',
                        payload_blob_sha256 = ?, last_nudge_at = ?, updated_at = ?
                    WHERE delivery_id = ? AND attempt = ? AND status != 'picked_up'
                    """,
                    (new_status, err, new_payload_sha, now_iso, now_iso, dlv_id, new_attempt),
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
            "cursor": persisted_cursor,
            "events_seen": events_seen,
            "launched": launched_out,
            "blocked": blocked_out,
            "deliveries": deliveries_out,
            "fallback_nudges": nudges_out,
            "alerts": self._unconfirmed_delivery_alerts() + self._builder_idle_alerts(),
        }

    def _route_2role_builder(self, ses: sqlite3.Row) -> dict[str, Any] | None:
        """Bind a 2-role builder to the run's live planner pane, or report a missing or vanished planner once."""
        run_id = str(ses["workflow_id"])
        with self.store.read_tx() as conn:
            mode = conn.execute("SELECT role_mode FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if mode is None or mode["role_mode"] != "2-role":
                return None
            planner = conn.execute(
                """
                SELECT pane_id, herdr_name, harness_session_ref FROM sessions
                WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'planner'
                  AND status IN ('pending', 'active', 'idle') AND pane_id IS NOT NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
        # A stored pane only counts while Herdr still reports an agent there (checked outside any transaction).
        alive = False
        if planner is not None:
            for target in dict.fromkeys(t for t in (planner["herdr_name"], planner["pane_id"]) if t):
                try:
                    info = self.herdr.get_agent(str(target))
                except HerdrError:
                    continue
                reported = _agent_field(info, "pane_id")
                if info and (not reported or reported == planner["pane_id"]):
                    alive = True
                    break
        marker = f"planner_pane_unbound:{ses['session_id']}:{int(ses['generation'])}"
        with self.store.write_tx() as conn:
            if not alive:
                first = conn.execute(
                    "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)", (marker, utc_now())
                ).rowcount == 1
                return {
                    "session_id": str(ses["session_id"]),
                    "agent_name": ses["agent_name"],
                    "ready": False,
                    "code": "PLANNER_PANE_UNBOUND",
                    "first_report": first,
                    "error": "2-role builder work runs in the planner pane; register it with "
                    f"`docket session register --role planner --run-id {run_id} --pane-id <pane>`.",
                }
            # A repaired binding clears the marker so a later loss is reported again.
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (marker,))
            if (ses["pane_id"], ses["herdr_name"]) == (planner["pane_id"], planner["herdr_name"]):
                return {"session": ses}
            conn.execute(
                """
                UPDATE sessions SET pane_id = ?, herdr_name = ?, harness_session_ref = ?, status = 'active', updated_at = ?
                WHERE session_id = ? AND generation = ?
                """,
                (planner["pane_id"], planner["herdr_name"], planner["harness_session_ref"], utc_now(),
                 ses["session_id"], int(ses["generation"])),
            )
            fresh = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (ses["session_id"],)).fetchone()
        return {"session": fresh}

    def _unconfirmed_delivery_alerts(self) -> list[dict[str, Any]]:
        """One delivery.unconfirmed planner wake per delivery that never got a receipt within the retry budget."""
        now_ts = time.time()
        with self.store.read_tx() as conn:
            rows = conn.execute(
                """
                SELECT d.delivery_id, d.event_id, d.attempt, d.error_text, d.last_nudge_at, d.updated_at,
                       s.session_id, s.agent_name, s.pane_id, e.workflow_kind, e.workflow_id, e.milestone_id,
                       e.event_type, e.target_role, e.payload_json
                FROM deliveries d
                JOIN sessions s ON s.session_id = d.session_id
                JOIN events e ON e.event_id = d.event_id
                WHERE d.status IN ('sent', 'pending', 'failed') AND d.unconfirmed_alerted_at IS NULL
                  AND d.generation = s.generation AND s.status IN ('pending', 'active', 'idle')
                  AND e.workflow_kind = 'run'
                  AND e.event_type NOT IN ('delivery.unconfirmed', 'builder.idle')
                  AND (d.attempt >= ? OR (d.status = 'sent' AND (
                       COALESCE(d.error_text, '') LIKE '[timeout]%'
                       OR COALESCE(d.error_text, '') LIKE '[HERDR_TIMEOUT]%'
                       OR COALESCE(d.error_text, '') LIKE '[agent_prompt_stalled]%')))
                """,
                (self.max_nudge_attempts,),
            ).fetchall()
        alerts: list[dict[str, Any]] = []
        for row in rows:
            last = _parse_iso_ts(row["last_nudge_at"]) or _parse_iso_ts(row["updated_at"]) or now_ts
            # The last attempt gets one backoff to be acknowledged before the planner is woken.
            if now_ts - last < self.nudge_backoff_s:
                continue
            with self.store.write_tx() as conn:
                ses_row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (row["session_id"],)).fetchone()
                ev_obj = {
                    "event_id": int(row["event_id"]),
                    "workflow_kind": row["workflow_kind"],
                    "workflow_id": row["workflow_id"],
                    "milestone_id": row["milestone_id"],
                    "event_type": row["event_type"],
                    "target_role": row["target_role"],
                    "payload": json.loads(row["payload_json"]),
                }
                if ses_row is None or not self._event_is_actionable(conn, ev_obj, ses_row):
                    # The work this delivery asked for is done or moot, so it is closed without a wake.
                    conn.execute(
                        "UPDATE deliveries SET unconfirmed_alerted_at = ? WHERE delivery_id = ?",
                        (f"suppressed {utc_now()}", row["delivery_id"]),
                    )
                    continue
                marked = conn.execute(
                    """
                    UPDATE deliveries SET unconfirmed_alerted_at = ?
                    WHERE delivery_id = ? AND unconfirmed_alerted_at IS NULL AND status IN ('sent', 'pending', 'failed')
                      AND generation = (SELECT generation FROM sessions WHERE session_id = ? AND status IN ('pending', 'active', 'idle'))
                    """,
                    (utc_now(), row["delivery_id"], row["session_id"]),
                ).rowcount
                if not marked:
                    continue
                payload = {
                    "delivery_id": row["delivery_id"],
                    "subject_session": row["session_id"],
                    "agent_name": row["agent_name"],
                    "pane_id": row["pane_id"],
                    "unacknowledged_event": int(row["event_id"]),
                    "unacknowledged_event_type": row["event_type"],
                }
                self.store.emit_event(
                    conn, "run", str(row["workflow_id"]), "delivery.unconfirmed",
                    milestone_id=row["milestone_id"], target_role="planner", payload=payload,
                )
            alerts.append({"event_type": "delivery.unconfirmed", **payload})
        return alerts

    def _builder_idle_alerts(self) -> list[dict[str, Any]]:
        """One builder.idle planner wake when a 3-role builder sits idle after pickup with no submission or question."""
        with self.store.read_tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT s.session_id, s.generation, s.agent_name, s.herdr_name, s.pane_id,
                           m.milestone_id, m.current_round, m.status AS ms_status, r.run_id,
                           (
                               SELECT MAX(e.event_id) FROM events e
                               WHERE e.milestone_id = m.milestone_id AND e.target_role = 'builder'
                                 AND e.event_type IN (
                                     'contract.frozen', 'round.changes_requested', 'contract.amended',
                                     'milestone.handed_off', 'question.answered'
                                 )
                           ) AS work_event
                    FROM sessions s
                    JOIN milestones m ON m.milestone_id = s.milestone_id
                    JOIN runs r ON r.run_id = s.workflow_id
                    WHERE s.workflow_kind = 'run' AND s.role = 'builder' AND s.status IN ('active', 'idle')
                      AND s.pane_id IS NOT NULL AND r.role_mode = '3-role' AND r.status = 'active'
                      AND m.status IN ('building', 'changes_requested')
                ) w
                WHERE EXISTS (
                      SELECT 1 FROM deliveries d
                      WHERE d.session_id = w.session_id AND d.generation = w.generation AND d.status = 'picked_up'
                        AND d.event_id = w.work_event
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM questions q WHERE q.milestone_id = w.milestone_id AND q.status = 'open'
                  )
                """
            ).fetchall()
        alerts: list[dict[str, Any]] = []
        now_ts = time.time()
        for row in rows:
            # A new work event or a rebound pane starts a fresh idle clock and its own alert.
            work = f"{row['session_id']}:{int(row['generation'])}:{int(row['work_event'])}:{row['pane_id']}"
            since_key, alerted_key = f"builder_idle_since:{work}", f"builder_idle_alerted:{work}"
            # Idle must be observed on the builder's own pane: the alias first, then the recorded pane id.
            idle = False
            for target in dict.fromkeys((_session_herdr_name(row), str(row["pane_id"]))):
                try:
                    info = self.herdr.get_agent(target)
                except HerdrError:
                    continue
                reported = _agent_field(info, "pane_id")
                if info and (not reported or reported == row["pane_id"]):
                    idle = _session_is_idle(info)
                    break
            with self.store.write_tx() as conn:
                if not idle:
                    # Busy, blocked, unknown or vanished panes are no evidence of idling and restart the clock.
                    conn.execute("DELETE FROM schema_meta WHERE key = ?", (since_key,))
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)", (since_key, str(now_ts))
                )
                since = float(conn.execute("SELECT value FROM schema_meta WHERE key = ?", (since_key,)).fetchone()[0])
                still = conn.execute(
                    """
                    SELECT 1 FROM milestones m
                    WHERE m.milestone_id = ? AND m.status IN ('building', 'changes_requested') AND m.current_round = ?
                      AND NOT EXISTS (SELECT 1 FROM questions q WHERE q.milestone_id = m.milestone_id AND q.status = 'open')
                    """,
                    (row["milestone_id"], int(row["current_round"])),
                ).fetchone()
                if still is None or now_ts - since < self.idle_alert_s:
                    continue
                if conn.execute(
                    "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)", (alerted_key, utc_now())
                ).rowcount != 1:
                    continue
                payload = {
                    "subject_session": row["session_id"],
                    "agent_name": row["agent_name"],
                    "pane_id": row["pane_id"],
                    "idle_since": datetime.fromtimestamp(since, timezone.utc).isoformat().replace("+00:00", "Z"),
                    "work_round": int(row["current_round"]) + 1,
                }
                self.store.emit_event(
                    conn, "run", str(row["run_id"]), "builder.idle",
                    milestone_id=row["milestone_id"], target_role="planner", payload=payload,
                )
            alerts.append({"event_type": "builder.idle", **payload})
        return alerts

    def _find_planner_attention_events(
        self, *, after_event_id: int, start_max_event_id: int
    ) -> list[dict[str, Any]]:
        """Return active events waiting on the foreground planner session."""
        attn: list[dict[str, Any]] = []
        page_after = int(after_event_id)
        run_attn_events = {
            "delivery.unconfirmed",
            "builder.idle",
            "round.approved",
            "run.ready_to_finish",
            "milestone.escalated",
            "round.holding_for_user",
            "round.blocked",
            "contract.critiqued",
            "contract.critique_passed",
            "contract.critique_issues",
        }
        builder_2role_events = {
            "round.changes_requested",
            "question.answered",
            "milestone.handed_off",
        }
        while True:
            page = self.store.read_events(after_event_id=page_after, limit=200)
            if not page:
                break
            page_after = int(page[-1]["event_id"])
            with self.store.read_tx() as conn:
                for ev in page:
                    ev_id_i = int(ev["event_id"])
                    kind = str(ev["workflow_kind"])
                    wid = str(ev["workflow_id"])
                    ev_type = str(ev["event_type"])
                    t_role = str(ev.get("target_role") or "")
                    matched = False
                    if kind == "run":
                        r_row = conn.execute(
                            "SELECT status, role_mode, authority_mode, delegated FROM runs WHERE run_id = ?",
                            (wid,),
                        ).fetchone()
                        if r_row is None or r_row["status"] != "active":
                            continue
                        is_delegated = int(r_row["delegated"] or 0) == 1
                        if t_role in {"planner", "human"} and (
                            ev_type in run_attn_events or (is_delegated and ev_type == "contract.drafted")
                        ):
                            if ev_type in {"contract.critique_passed", "contract.critique_issues"}:
                                matched = ev_id_i > start_max_event_id
                            else:
                                syn_ses = {
                                    "session_id": "",
                                    "role": "orchestrator" if is_delegated else "planner",
                                    "milestone_id": None,
                                }
                                matched = self._event_is_actionable(conn, ev, syn_ses)  # type: ignore[arg-type]
                        elif (
                            not is_delegated
                            and t_role == "builder"
                            and r_row["role_mode"] == "2-role"
                            and ev_type in builder_2role_events
                            and ev.get("milestone_id")
                        ):
                            ms_id = str(ev["milestone_id"])
                            b_ses = conn.execute(
                                """
                                SELECT * FROM sessions
                                WHERE workflow_kind = 'run' AND workflow_id = ?
                                  AND milestone_id = ? AND role = 'builder'
                                  AND status IN ('pending', 'active', 'idle')
                                ORDER BY generation DESC LIMIT 1
                                """,
                                (wid, ms_id),
                            ).fetchone()
                            if b_ses is not None and self._event_is_actionable(conn, ev, b_ses):
                                b_pane = str(b_ses["pane_id"] or "").strip()
                                if not b_pane:
                                    matched = True
                                else:
                                    shares_planner = (
                                        conn.execute(
                                            """
                                            SELECT 1 FROM sessions
                                            WHERE pane_id = ? AND role = 'planner'
                                              AND workflow_kind = 'run' AND workflow_id = ?
                                              AND status IN ('pending', 'active', 'idle')
                                            LIMIT 1
                                            """,
                                            (b_pane, wid),
                                        ).fetchone()
                                        is not None
                                    )
                                    if shares_planner:
                                        matched = True
                    elif kind == "discuss" and t_role == "planner" and ev_type == "discuss.round_cap":
                        c_row = conn.execute(
                            "SELECT status FROM conversations WHERE conversation_id = ?",
                            (wid,),
                        ).fetchone()
                        matched = c_row is not None and c_row["status"] == "open"
                    elif (
                        kind == "spawn"
                        and t_role == "planner"
                        and ev_type in {"spawn.worker_done", "spawn.batch_done"}
                        and ev_id_i > start_max_event_id
                    ):
                        matched = True
                    if matched:
                        attn.append(
                            {
                                "event_id": ev_id_i,
                                "workflow_kind": kind,
                                "workflow_id": wid,
                                "milestone_id": ev.get("milestone_id"),
                                "event_type": ev_type,
                                "target_role": t_role,
                                "payload": ev.get("payload") if isinstance(ev.get("payload"), dict) else {},
                            }
                        )
            if len(page) < 200:
                break
        return attn

    def run_loop(
        self,
        *,
        after_event_id: int = 0,
        max_steps: int = 1,
        poll_interval: float = 0.2,
        timeout: float | None = None,
        auto_launch: bool = True,
        stop_on_attention: bool | None = None,
    ) -> dict[str, Any]:
        cursor = int(after_event_id)
        start_cursor = cursor
        with self.store.read_tx() as conn:
            start_max_event_id = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        unbounded = int(max_steps) <= 0
        stop_early = unbounded if stop_on_attention is None else bool(stop_on_attention)
        all_launched: list[dict[str, Any]] = []
        all_blocked: list[dict[str, Any]] = []
        seen_blocked: set[tuple[str, str, str, str]] = set()
        all_deliveries: list[dict[str, Any]] = []
        all_nudges: list[dict[str, Any]] = []
        planner_events: list[dict[str, Any]] = []
        stop_reason = "max_steps"
        steps = 0

        def _record_blocked(items: list[dict[str, Any]]) -> None:
            for blk in items:
                sig = (
                    str(blk.get("code") or ""),
                    str(blk.get("pane_id") or ""),
                    str(blk.get("session_id") or ""),
                    str(blk.get("error") or ""),
                )
                if sig not in seen_blocked:
                    seen_blocked.add(sig)
                    all_blocked.append(blk)

        while unbounded or steps < int(max_steps):
            res = self.step(after_event_id=cursor, auto_launch=auto_launch)
            steps += 1
            cursor = int(res["cursor"])
            all_launched.extend(res["launched"])
            _record_blocked(res["blocked"])
            all_deliveries.extend(res["deliveries"])
            all_nudges.extend(res["fallback_nudges"])
            if stop_early:
                attn = self._find_planner_attention_events(
                    after_event_id=start_cursor,
                    start_max_event_id=start_max_event_id,
                )
                if attn:
                    _record_blocked(self._reap_retired_worker_panes())
                    planner_events = attn
                    stop_reason = "planner_turn"
                    break
                hard_blocked = [b for b in res["blocked"] if not b.get("deferred")]
                if hard_blocked:
                    stop_reason = "blocked"
                    break
            if not unbounded and steps >= int(max_steps):
                stop_reason = "max_steps"
                break
            if deadline is not None and time.monotonic() >= deadline:
                stop_reason = "timeout"
                break
            time.sleep(max(0.01, float(poll_interval)))

        return {
            "steps": steps,
            "cursor": cursor,
            "stop_reason": stop_reason,
            "planner_events": planner_events,
            "launched": all_launched,
            "blocked": all_blocked,
            "deliveries": all_deliveries,
            "fallback_nudges": all_nudges,
        }
