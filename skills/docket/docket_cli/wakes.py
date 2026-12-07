"""Stop-hook stdin routing, pickup-aware wakes, generation receipts, and docket doctor."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

from .catalog import detect_environment
from .common import atomic_write_bytes, ensure_private_dir, new_id, utc_now
from .errors import AuthError, ConflictError, NotFoundError
from .feedback import resolve_state_dir
from .storage import DocketStore
from .usage import main_transcript

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
_DOCKET_BIN = Path(__file__).resolve().parent.parent / "bin" / "docket"
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")


def hook_roots_dir(state_dir: Path | str | None = None) -> Path:
    return resolve_state_dir(state_dir) / "hook-roots"


def _workflow_is_active(
    conn: sqlite3.Connection, workflow_kind: str, workflow_id: str
) -> bool:
    if workflow_kind == "run":
        row = conn.execute(
            "SELECT status FROM runs WHERE run_id = ?", (workflow_id,)
        ).fetchone()
        return row is not None and row["status"] == "active"
    if workflow_kind == "discuss":
        row = conn.execute(
            "SELECT status FROM conversations WHERE conversation_id = ?", (workflow_id,)
        ).fetchone()
        return row is not None and row["status"] == "open"
    if workflow_kind == "spawn":
        row = conn.execute(
            "SELECT 1 FROM spawns WHERE batch_id = ? AND status IN ('queued', 'running') LIMIT 1",
            (workflow_id,),
        ).fetchone()
        return row is not None
    return False


def _creator_has_pending_spawn_event(conn: sqlite3.Connection, batch_id: str, ses: sqlite3.Row) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM events e
        WHERE e.workflow_kind = 'spawn' AND e.workflow_id = ?
          AND e.event_type IN ('spawn.worker_done', 'spawn.batch_done')
          AND e.event_id > ?
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d
              WHERE d.event_id = e.event_id AND d.session_id = ? AND d.generation = ?
                AND d.status = 'picked_up'
          )
        LIMIT 1
        """,
        (batch_id, int(ses["last_seen_event_id"] or 0), str(ses["session_id"]), int(ses["generation"])),
    ).fetchone()
    return row is not None


def _creator_has_pending_discuss_event(conn: sqlite3.Connection, conv_id: str, ses: sqlite3.Row) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM events e
        WHERE e.workflow_kind = 'discuss' AND e.workflow_id = ?
          AND e.event_type = 'discuss.round_cap'
          AND e.event_id > ?
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d
              WHERE d.event_id = e.event_id AND d.session_id = ? AND d.generation = ?
                AND d.status = 'picked_up'
          )
        LIMIT 1
        """,
        (conv_id, int(ses["last_seen_event_id"] or 0), str(ses["session_id"]), int(ses["generation"])),
    ).fetchone()
    return row is not None


def _session_workflow(
    conn: sqlite3.Connection, ses: sqlite3.Row
) -> tuple[str, str, set[str], bool]:
    kind = str(ses["workflow_kind"])
    wid = str(ses["workflow_id"])
    role = str(ses["role"])
    targets = {role, str(ses["agent_name"])}
    if kind == "spawn":
        if role == "creator":
            targets.add("planner")
            active = _workflow_is_active(conn, kind, wid) or _creator_has_pending_spawn_event(conn, wid, ses)
            return (kind, wid, targets, active)
        sp = conn.execute(
            "SELECT batch_id, status FROM spawns WHERE spawn_id = ?", (wid,)
        ).fetchone()
        if sp is None or sp["status"] != "running":
            return (kind, wid, targets, False)
        wid = str(sp["batch_id"])
    elif kind == "discuss" and role == "creator":
        targets.add("planner")
        active = _workflow_is_active(conn, kind, wid) or _creator_has_pending_discuss_event(conn, wid, ses)
        return (kind, wid, targets, active)
    elif kind == "run" and role == "orchestrator":
        targets.update({"planner", "human"})
    active = _workflow_is_active(conn, kind, wid)
    return (kind, wid, targets, active)


def _read_hook_subscriptions(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(parsed, dict):
        subs = parsed.get("subscriptions")
        if isinstance(subs, list):
            return [item for item in subs if isinstance(item, dict)]
        if parsed.get("session_id") or parsed.get("orchestrator_id"):
            return [parsed]
    return []


def _write_hook_subscriptions(path: Path, subs: list[dict[str, Any]]) -> None:
    if not subs:
        path.unlink(missing_ok=True)
        return
    if len(subs) == 1 and subs[0].get("kind") != "orchestrator":
        payload: Any = subs[0]
    else:
        payload = {"subscriptions": subs}
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(path, encoded, mode=0o600)


def upsert_hook_subscription(
    key: str, record: dict[str, Any], *, state_dir: Path | str | None = None
) -> None:
    """Add or update a single subscription under hook-roots/<key>.json without dropping siblings."""
    clean_key = (key or "").strip()
    if not clean_key or not _SAFE_REF_RE.fullmatch(clean_key):
        return
    roots = ensure_private_dir(hook_roots_dir(state_dir))
    path = roots / f"{clean_key.replace('/', '_')}.json"
    existing = _read_hook_subscriptions(path)
    is_orch = record.get("kind") == "orchestrator"
    updated: list[dict[str, Any]] = []
    replaced = False
    for item in existing:
        if is_orch:
            match = item.get("kind") == "orchestrator" and item.get("orchestrator_id") == record.get("orchestrator_id")
        else:
            match = (
                item.get("kind") != "orchestrator"
                and item.get("session_id") == record.get("session_id")
                and item.get("project_root") == record.get("project_root")
            )
        if match:
            updated.append(record)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        updated.append(record)
    _write_hook_subscriptions(path, updated)


def remove_hook_subscription(
    key: str,
    *,
    session_id: str | None = None,
    orchestrator_id: str | None = None,
    state_dir: Path | str | None = None,
) -> None:
    """Remove a matching subscription from hook-roots/<key>.json, unlinking when empty."""
    clean_key = (key or "").strip()
    if not clean_key or not _SAFE_REF_RE.fullmatch(clean_key):
        return
    roots = hook_roots_dir(state_dir)
    if not roots.is_dir():
        return
    path = roots / f"{clean_key.replace('/', '_')}.json"
    if not path.is_file():
        return
    existing = _read_hook_subscriptions(path)
    kept: list[dict[str, Any]] = []
    for item in existing:
        if orchestrator_id and item.get("kind") == "orchestrator" and item.get("orchestrator_id") == orchestrator_id:
            continue
        if session_id and item.get("kind") != "orchestrator" and item.get("session_id") == session_id:
            continue
        kept.append(item)
    _write_hook_subscriptions(path, kept)


def _prune_stale_hook_root(roots: Path, old_ref: str | None, *, session_id: str | None = None) -> None:
    if old_ref and _SAFE_REF_RE.fullmatch(old_ref):
        safe_old = old_ref.replace("/", "_")
        path = roots / f"{safe_old}.json"
        if session_id is None:
            path.unlink(missing_ok=True)
            return
        existing = _read_hook_subscriptions(path)
        kept = [
            item
            for item in existing
            if not (item.get("kind") != "orchestrator" and item.get("session_id") == session_id)
        ]
        _write_hook_subscriptions(path, kept)


def register_session_hook(
    store: DocketStore,
    *,
    session_id: str | None = None,
    role: str | None = None,
    run_id: str | None = None,
    milestone_ref: str | None = None,
    pane_id: str | None = None,
    harness_session_ref: str | None = None,
    state_dir: Path | str | None = None,
    expected_generation: int | None = None,
    expected_pane_id: str | None = None,
) -> dict[str, Any]:
    """Bind a Docket session (creating a planner session if needed) for Stop-hook routing."""
    clean_ref = (harness_session_ref or "").strip() or None
    now = utc_now()
    old_ref: str | None = None
    with store.write_tx() as conn:
        if session_id:
            ses = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if ses is None:
                raise NotFoundError("SESSION_NOT_FOUND", f"Session {session_id!r} not found.")
            if expected_generation is not None or expected_pane_id is not None:
                if ses["status"] in {"retired", "closed"}:
                    return {"skipped": True, "reason": "session_inactive", "session_id": session_id}
                if expected_generation is not None and int(ses["generation"]) != int(expected_generation):
                    return {"skipped": True, "reason": "session_generation_changed", "session_id": session_id}
                if expected_pane_id is not None and str(ses["pane_id"] or "").strip() != str(expected_pane_id).strip():
                    return {"skipped": True, "reason": "session_binding_changed", "session_id": session_id}
            old_ref = str(ses["harness_session_ref"] or "").strip() or None
            if clean_ref:
                conn.execute(
                    "UPDATE sessions SET harness_session_ref = ?, updated_at = ? WHERE session_id = ?",
                    (clean_ref, now, session_id),
                )
            if pane_id and pane_id.strip():
                clean_pane = pane_id.strip()
                conn.execute(
                    "UPDATE sessions SET pane_id = ?, updated_at = ? WHERE session_id = ?",
                    (clean_pane, now, session_id),
                )
                split_key = f"docket_split_pane:{session_id}:{int(ses['generation'])}"
                conn.execute(
                    "DELETE FROM schema_meta WHERE key = ? AND value != ?",
                    (split_key, clean_pane),
                )
            ses = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            assert ses is not None
        elif role == "planner" and run_id:
            run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run_row is None:
                raise NotFoundError("RUN_NOT_FOUND", f"Run {run_id!r} not found.")
            if run_row["status"] != "active":
                raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is {run_row['status']!r}; no planner can register.")
            ms_id: str | None = None
            if milestone_ref:
                ms = conn.execute(
                    "SELECT milestone_id FROM milestones WHERE run_id = ? AND (milestone_id = ? OR code = ?)",
                    (run_id, milestone_ref, milestone_ref),
                ).fetchone()
                if ms is not None:
                    ms_id = str(ms["milestone_id"])
            ses = conn.execute(
                """
                SELECT * FROM sessions
                WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'planner'
                  AND status IN ('pending', 'active', 'idle')
                ORDER BY created_at DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if ses is None:
                session_id = new_id("ses")
                planner_hname = f"planner-{session_id[-6:].lower()}"
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, milestone_id, role,
                        agent_name, herdr_name, harness, model, pane_id, harness_session_ref,
                        generation, status, created_at, updated_at
                    ) VALUES (?, 'run', ?, ?, 'planner', 'planner', ?, ?, ?, ?, ?, 1, 'active', ?, ?)
                    """,
                    (
                        session_id,
                        run_id,
                        ms_id,
                        planner_hname,
                        run_row["planner_harness"],
                        run_row["planner_model"],
                        (pane_id or "").strip() or None,
                        clean_ref,
                        now,
                        now,
                    ),
                )
            else:
                session_id = str(ses["session_id"])
                planner_hname = f"planner-{session_id[-6:].lower()}"
                old_ref = str(ses["harness_session_ref"] or "").strip() or None
                clean_pane = (pane_id or "").strip() or None
                conn.execute(
                    """
                    UPDATE sessions
                    SET harness_session_ref = COALESCE(?, harness_session_ref),
                        pane_id = COALESCE(?, pane_id),
                        herdr_name = COALESCE(herdr_name, ?),
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (clean_ref, clean_pane, planner_hname, now, session_id),
                )
                if clean_pane:
                    split_key = f"docket_split_pane:{session_id}:{int(ses['generation'])}"
                    conn.execute(
                        "DELETE FROM schema_meta WHERE key = ? AND value != ?",
                        (split_key, clean_pane),
                    )
            ses = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            assert ses is not None
        else:
            raise NotFoundError(
                "SESSION_NOT_FOUND",
                "session register requires --session-id (or --role planner --run-id).",
            )
        kind, wid, _, _ = _session_workflow(conn, ses)
        eff_role = str(ses["role"])
        ses_harness = str(ses["harness"] or "")
        agent_name = str(ses["agent_name"])
        ses_gen = int(ses["generation"])
        effective_ref = str(ses["harness_session_ref"] or "").strip() or None

    assert session_id is not None
    if eff_role in {"planner", "orchestrator"}:
        # Bound once here (file I/O outside the transaction) so authority checks read exactly this file later.
        path = main_transcript(ses_harness, effective_ref) if effective_ref else None
        with store.write_tx() as conn:
            conn.execute(
                "UPDATE sessions SET transcript_path = ? WHERE session_id = ? AND COALESCE(harness_session_ref, '') = ?",
                (str(path) if path else None, session_id, effective_ref or ""),
            )
    record = {
        "project_root": str(store.project_root),
        "session_id": session_id,
        "harness_session_ref": effective_ref,
        "generation": ses_gen,
        "workflow_kind": kind,
        "workflow_id": wid,
        "role": eff_role,
        "agent_name": agent_name,
        "updated_at": now,
    }
    roots = ensure_private_dir(hook_roots_dir(state_dir))
    if old_ref and old_ref != effective_ref:
        _prune_stale_hook_root(roots, old_ref, session_id=session_id)
    encoded = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if _SAFE_REF_RE.fullmatch(session_id):
        atomic_write_bytes(roots / f"{session_id.replace('/', '_')}.json", encoded, mode=0o600)
    if effective_ref and effective_ref != session_id:
        upsert_hook_subscription(effective_ref, record, state_dir=state_dir)

    return record


def _find_project_root(start: Path) -> Path | None:
    cur = start.resolve()
    while True:
        if (cur / ".docket" / "v2" / "state.db").is_file():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _active_session_info(
    project_root: Path,
    session_id: str,
    *,
    expected_generation: int | None = None,
    expected_ref: str | None = None,
) -> dict[str, Any] | None:
    db_file = project_root / ".docket" / "v2" / "state.db"
    if not db_file.is_file():
        return None
    store = DocketStore(project_root)
    with store.read_tx() as conn:
        ses = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if ses is None or ses["status"] in {"retired", "closed"}:
            return None
        if expected_generation is not None and int(ses["generation"]) != int(expected_generation):
            return None
        if expected_ref is not None:
            cur_ref = str(ses["harness_session_ref"] or "").strip()
            if cur_ref and cur_ref != expected_ref:
                return None
        kind, wid, _, active = _session_workflow(conn, ses)
        if not active:
            return None
        return {
            "project_root": str(project_root),
            "session_id": str(ses["session_id"]),
            "workflow_kind": kind,
            "workflow_id": wid,
            "role": str(ses["role"]),
            "agent_name": str(ses["agent_name"]),
        }


def event_is_actionable(
    conn: sqlite3.Connection, ev: dict[str, Any], ses: sqlite3.Row
) -> bool:
    """Return True iff ev is still valid and actionable for ses's workflow/phase/generation."""
    kind = str(ev["workflow_kind"])
    wid = str(ev["workflow_id"])
    ev_type = str(ev["event_type"])
    raw_payload = ev.get("payload")
    if isinstance(raw_payload, dict):
        payload_obj = raw_payload
    else:
        try:
            parsed = json.loads(str(ev.get("payload_json") or "{}"))
            payload_obj = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            payload_obj = {}

    if kind == "run":
        r = conn.execute("SELECT status, repo_root, delegated FROM runs WHERE run_id = ?", (wid,)).fetchone()
        if r is None or r["status"] != "active":
            return False
        is_delegated = int(r["delegated"] or 0) == 1
        ses_role = str(ses["role"])
        is_orch = ses_role == "orchestrator"
        is_delegated_planner = is_delegated and ses_role == "planner"
        explicit_sid = payload_obj.get("session_id")
        if explicit_sid and str(explicit_sid) != str(ses["session_id"]):
            return False
        ms_id = ev.get("milestone_id")
        if ses_role not in {"planner", "orchestrator"} and ses["milestone_id"] and ms_id and str(ses["milestone_id"]) != str(ms_id):
            return False
        if ev_type == "run.created":
            if is_orch:
                return False
            if is_delegated_planner:
                has_ms = conn.execute("SELECT 1 FROM milestones WHERE run_id = ? LIMIT 1", (wid,)).fetchone()
                return has_ms is None
            return True
        if is_delegated_planner and ev_type in {
            "milestone.added",
            "milestone.reassigned",
            "contract.frozen_deferred",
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
        }:
            return False
        if is_orch and ev_type in {
            "milestone.added",
            "milestone.reassigned",
            "contract.frozen_deferred",
            "contract.frozen",
            "contract.amended",
            "round.submitted",
            "round.changes_requested",
            "contract.critique_required",
            "contract.critique_overridden",
            "milestone.handed_off",
        }:
            return False
        if ms_id:
            m = conn.execute(
                """
                SELECT status, baseline_tree, baseline_ref_json, depends_on_json,
                       active_contract_id, current_round, revision
                FROM milestones WHERE milestone_id = ?
                """,
                (ms_id,),
            ).fetchone()
            if m is None or m["status"] == "cancelled":
                return False
            m_st = str(m["status"])
            if m_st == "approved":
                if ses_role not in {"planner", "orchestrator"}:
                    return False
                if is_delegated_planner:
                    return False
                if ev_type == "round.approved":
                    return True
                if ev_type == "question.answered":
                    return payload_obj.get("milestone_status") == "approved"
                return False
            if is_orch and ev_type == "question.answered":
                return False
            if r["repo_root"]:
                has_ready_baseline = m["baseline_tree"] is not None
            else:
                has_ready_baseline = (m["baseline_ref_json"] is not None) or (
                    str(m["depends_on_json"] or "[]") == "[]"
                )
            if ev_type == "contract.drafted":
                if is_orch:
                    if m_st != "planning":
                        return False
                    ev_cid = payload_obj.get("contract_id")
                    if ev_cid and m["active_contract_id"] and str(ev_cid) != str(m["active_contract_id"]):
                        return False
                    return True
                return m_st == "draft"
            if ev_type == "contract.critiqued":
                if m_st != "critique":
                    return False
                ev_cid = payload_obj.get("contract_id")
                if ev_cid and m["active_contract_id"] and str(ev_cid) != str(m["active_contract_id"]):
                    return False
                if m["active_contract_id"]:
                    ctr_row = conn.execute(
                        "SELECT status FROM contracts WHERE contract_id = ?", (m["active_contract_id"],)
                    ).fetchone()
                    if ctr_row is None or ctr_row["status"] != "critiqued":
                        return False
                return is_orch or (ses_role == "planner" and not is_delegated)
            if ev_type == "milestone.escalated":
                return m_st == "escalated"
            if ev_type in {"round.holding_for_user", "round.blocked"}:
                return m_st == "holding_for_user"
            if ev_type == "contract.frozen":
                if payload_obj.get("contract_id") and m["active_contract_id"]:
                    if str(payload_obj["contract_id"]) != str(m["active_contract_id"]):
                        return False
                return m_st in {"building", "changes_requested"} and has_ready_baseline
            if ev_type == "contract.amended":
                if payload_obj.get("contract_id") and m["active_contract_id"]:
                    if str(payload_obj["contract_id"]) != str(m["active_contract_id"]):
                        return False
                if ses_role == "builder":
                    return m_st in {"building", "changes_requested"} and has_ready_baseline
                return m_st in {"building", "changes_requested"}
            if ev_type == "milestone.handed_off":
                if ses_role == "reviewer":
                    return m_st in {"submitted", "critique"}
                if ses_role == "builder":
                    return m_st in {"building", "changes_requested"} and has_ready_baseline
                return False
            if ev_type == "round.changes_requested":
                if m_st != "changes_requested":
                    return False
                if payload_obj.get("round_number") is not None and int(payload_obj["round_number"]) != int(m["current_round"]):
                    return False
            if ev_type == "round.submitted":
                if m_st != "submitted":
                    return False
                if payload_obj.get("round_number") is not None and int(payload_obj["round_number"]) != int(m["current_round"]):
                    return False
                if payload_obj.get("round_id"):
                    cur_rnd = conn.execute(
                        "SELECT round_id FROM rounds WHERE milestone_id = ? AND round_number = ?",
                        (ms_id, int(m["current_round"])),
                    ).fetchone()
                    if cur_rnd is None or str(cur_rnd["round_id"]) != str(payload_obj["round_id"]):
                        return False
            if ev_type in {"contract.critique_required", "contract.critique_overridden"}:
                if m_st != "critique":
                    return False
                ev_cid = payload_obj.get("contract_id")
                if ev_cid and ev_cid != m["active_contract_id"]:
                    return False
                if payload_obj.get("revision") is not None and int(payload_obj["revision"]) != int(m["revision"]):
                    return False
        elif ev_type == "run.ready_to_finish":
            open_ms = conn.execute(
                "SELECT 1 FROM milestones WHERE run_id = ? AND status NOT IN ('approved', 'cancelled') LIMIT 1",
                (wid,),
            ).fetchone()
            if open_ms is not None:
                return False
        return True
    if kind == "discuss":
        c = conn.execute(
            "SELECT status, floor_holder FROM conversations WHERE conversation_id = ?", (wid,)
        ).fetchone()
        if c is None or c["status"] != "open":
            return False
        if ev_type in {"discuss.created", "discuss.message_posted"} and c["floor_holder"] != ses["agent_name"]:
            return False
        if ev_type == "discuss.round_cap":
            if ses["role"] not in {"planner", "creator", "orchestrator"}:
                return False
            ev_creator = payload_obj.get("creator_session_id")
            if ses["role"] == "creator" and ev_creator and str(ev_creator) != str(ses["session_id"]):
                return False
            return True
        return True
    if kind == "spawn":
        if ev.get("target_role") == "planner" or ev_type in {"spawn.worker_done", "spawn.batch_done"}:
            if ses["role"] not in {"planner", "creator", "orchestrator"}:
                return False
            ev_creator = payload_obj.get("creator_session_id")
            if ses["role"] == "creator" and ev_creator and str(ev_creator) != str(ses["session_id"]):
                return False
            return True
        sp = conn.execute(
            "SELECT status, spawn_id FROM spawns WHERE session_id = ?", (ses["session_id"],)
        ).fetchone()
        if sp is not None:
            if sp["status"] != "running":
                return False
            if payload_obj.get("spawn_id") and str(payload_obj["spawn_id"]) != str(sp["spawn_id"]):
                return False
        return True
    return False


def _session_targets_event(
    conn: sqlite3.Connection,
    eff_kind: str,
    eff_id: str,
    t_role: str | None,
    eligible_targets: set[str],
    ses_row: sqlite3.Row,
) -> bool:
    if t_role is None or t_role in eligible_targets:
        return True
    if eff_kind == "run" and t_role == "human" and ses_row["role"] in {"planner", "orchestrator"}:
        r = conn.execute("SELECT authority_mode FROM runs WHERE run_id = ?", (eff_id,)).fetchone()
        return r is not None and r["authority_mode"] == "planner-proxy"
    return False


def _has_unannounced_event(project_root: Path, session_id: str) -> bool:
    """Return True if the session has an eligible active event with no sent/started/picked_up receipt."""
    db_file = project_root / ".docket" / "v2" / "state.db"
    if not db_file.is_file():
        return False
    store = DocketStore(project_root)
    with store.read_tx() as conn:
        ses_row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if ses_row is None or ses_row["status"] in {"retired", "closed"}:
            return False
        eff_kind, eff_id, eligible_targets, is_active = _session_workflow(conn, ses_row)
        if not is_active:
            return False
        ses_gen = int(ses_row["generation"])
        after_cursor = int(ses_row["last_seen_event_id"] or 0)
        is_run_planner = eff_kind == "run" and ses_row["role"] == "planner"
        while True:
            if is_run_planner:
                ev_rows = conn.execute(
                    """
                    SELECT event_id, workflow_kind, workflow_id, milestone_id, event_type,
                           target_role, payload_json
                    FROM events
                    WHERE event_id > ?
                      AND (
                        (workflow_kind = 'run' AND workflow_id = ?)
                        OR (workflow_kind = 'spawn' AND target_role = 'planner'
                            AND workflow_id IN (SELECT DISTINCT batch_id FROM spawns WHERE run_id = ?))
                        OR (workflow_kind = 'discuss' AND target_role = 'planner'
                            AND workflow_id IN (SELECT conversation_id FROM conversations WHERE run_id = ?))
                      )
                    ORDER BY event_id ASC LIMIT 100
                    """,
                    (after_cursor, eff_id, eff_id, eff_id),
                ).fetchall()
            else:
                clauses = ["event_id > ?", "workflow_kind = ?", "workflow_id = ?"]
                params: list[Any] = [after_cursor, eff_kind, eff_id]
                if eff_kind == "run" and ses_row["milestone_id"] and ses_row["role"] not in {"planner", "orchestrator"}:
                    clauses.append("milestone_id = ?")
                    params.append(str(ses_row["milestone_id"]))
                ev_rows = conn.execute(
                    f"""
                    SELECT event_id, workflow_kind, workflow_id, milestone_id, event_type,
                           target_role, payload_json
                    FROM events WHERE {' AND '.join(clauses)} ORDER BY event_id ASC LIMIT 100
                    """,
                    params,
                ).fetchall()
            if not ev_rows:
                break
            after_cursor = int(ev_rows[-1]["event_id"])
            for row in ev_rows:
                t_role = row["target_role"]
                if not _session_targets_event(conn, eff_kind, eff_id, t_role, eligible_targets, ses_row):
                    continue
                if not event_is_actionable(conn, dict(row), ses_row):
                    continue
                dlv = conn.execute(
                    """
                    SELECT status FROM deliveries
                    WHERE event_id = ? AND session_id = ? AND generation = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (int(row["event_id"]), session_id, ses_gen),
                ).fetchone()
                if dlv is None or dlv["status"] not in {"sent", "started", "picked_up"}:
                    return True
            if len(ev_rows) < 100:
                break
    return False


def resolve_hook_target(
    stdin_text: str,
    *,
    cwd: Path | str,
    env: dict[str, str] | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Resolve active (project_root, session_id) from Stop-hook JSON stdin, hook-roots, or cwd."""
    env_map = env if env is not None else os.environ
    payload: dict[str, Any] = {}
    if (stdin_text or "").strip():
        try:
            parsed = json.loads(stdin_text)
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            payload = {}

    stop_active = payload.get("stop_hook_active") is True

    def _finish_hit(hit: dict[str, Any] | None) -> dict[str, Any] | None:
        if hit is None:
            return None
        if stop_active:
            if not _has_unannounced_event(Path(hit["project_root"]), str(hit["session_id"])):
                return None
            return {**hit, "stop_hook_active": True}
        return hit

    payload_refs: list[str] = []
    for k in ("session_id", "thread_id", "conversation_id", "sessionId", "conversationId"):
        val = str(payload.get(k) or "").strip()
        if val and val not in payload_refs:
            payload_refs.append(val)
    env_refs: list[str] = []
    for ek in (
        "DOCKET_SESSION_ID",
        "DOCKET_ORCHESTRATOR_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        val = str(env_map.get(ek) or "").strip()
        if val and val not in env_refs and val not in payload_refs:
            env_refs.append(val)

    # When stdin payload supplies an explicit native session/thread id, do not bleed unrelated pane env refs.
    ordered_refs = payload_refs if payload_refs else env_refs

    roots = hook_roots_dir(state_dir)
    if roots.is_dir():
        active_hits: list[dict[str, Any]] = []
        active_orch_ids: list[str] = []
        seen_hits: set[tuple[str, str]] = set()
        for ref in ordered_refs:
            if not _SAFE_REF_RE.fullmatch(ref):
                continue
            mapping = roots / f"{ref}.json"
            if not mapping.is_file():
                continue
            for rec in _read_hook_subscriptions(mapping):
                if rec.get("kind") == "orchestrator":
                    oid = str(rec.get("orchestrator_id") or "").strip()
                    if oid and oid not in active_orch_ids:
                        from .orchestrator import OrchestratorHub

                        hub = OrchestratorHub(state_dir=state_dir)
                        orch = hub.get_orchestrator(oid)
                        if orch is not None and orch["status"] == "active":
                            active_orch_ids.append(oid)
                            for proj_p, ses_id in hub._orchestrator_project_sessions(oid):
                                hit = _active_session_info(proj_p, ses_id)
                                if hit is not None:
                                    hkey = (hit["project_root"], hit["session_id"])
                                    if hkey not in seen_hits:
                                        seen_hits.add(hkey)
                                        active_hits.append(hit)
                    continue
                p_root = Path(str(rec.get("project_root") or "")).resolve()
                ses_id = str(rec.get("session_id") or "").strip()
                rec_gen = rec.get("generation")
                is_native_alias = ref != ses_id
                if ses_id:
                    hit = _active_session_info(
                        p_root,
                        ses_id,
                        expected_generation=int(rec_gen) if rec_gen is not None else None,
                        expected_ref=ref if is_native_alias else None,
                    )
                    if hit is not None:
                        hkey = (hit["project_root"], hit["session_id"])
                        if hkey not in seen_hits:
                            seen_hits.add(hkey)
                            active_hits.append(hit)

        for hit in active_hits:
            if _has_unannounced_event(Path(hit["project_root"]), str(hit["session_id"])):
                return {**hit, "stop_hook_active": True} if stop_active else hit
        if not stop_active:
            if active_orch_ids:
                oid = active_orch_ids[0]
                return {
                    "project_root": "__orchestrator__",
                    "session_id": oid,
                    "workflow_kind": "orchestrator",
                    "workflow_id": oid,
                    "role": "orchestrator",
                    "agent_name": "orchestrator",
                }
            if active_hits:
                return active_hits[0]

    # Fallback: walk payload.cwd, workspacePaths[0], or cwd for local .docket/v2/state.db.
    start_path = Path(cwd).resolve()
    payload_cwd = payload.get("cwd")
    ws_paths = payload.get("workspacePaths")
    if isinstance(payload_cwd, str) and Path(payload_cwd).is_dir():
        start_path = Path(payload_cwd).resolve()
    elif isinstance(ws_paths, list) and ws_paths and isinstance(ws_paths[0], str):
        ws_candidate = Path(ws_paths[0])
        if ws_candidate.is_dir():
            start_path = ws_candidate.resolve()

    project_root = _find_project_root(start_path)
    if project_root is None:
        return None
    store = DocketStore(project_root)

    with store.read_tx() as conn:
        local_hits: list[dict[str, Any]] = []
        for ref in ordered_refs:
            rows = conn.execute(
                """
                SELECT session_id FROM sessions
                WHERE (session_id = ? OR harness_session_ref = ?)
                  AND status NOT IN ('retired', 'closed')
                ORDER BY updated_at DESC
                """,
                (ref, ref),
            ).fetchall()
            for row in rows:
                hit = _active_session_info(project_root, str(row["session_id"]))
                if hit is not None:
                    local_hits.append(hit)
        if local_hits:
            for hit in local_hits:
                if _has_unannounced_event(project_root, str(hit["session_id"])):
                    return _finish_hit(hit)
            return _finish_hit(local_hits[0])

        env_role = str(env_map.get("DOCKET_ROLE") or "").strip()
        if env_role and not ordered_refs:
            rows = conn.execute(
                """
                SELECT session_id FROM sessions
                WHERE role = ? AND status NOT IN ('retired', 'closed')
                ORDER BY created_at DESC
                """,
                (env_role,),
            ).fetchall()
            active_hits: list[dict[str, Any]] = []
            for r in rows:
                hit = _active_session_info(project_root, str(r["session_id"]))
                if hit is not None:
                    active_hits.append(hit)
            if len(active_hits) == 1:
                return _finish_hit(active_hits[0])

    return None


def watch_for_wake(
    store: DocketStore,
    *,
    after_event_id: int = 0,
    workflow_kind: str | None = None,
    workflow_id: str | None = None,
    target_role: str | None = None,
    session_id: str | None = None,
    skip_sent: bool = False,
    timeout: float = 1.0,
    poll_interval: float = 0.05,
) -> tuple[int, dict[str, Any]]:
    """Wait up to timeout for an active, unpicked matching event; exit 3 on wake, 0 otherwise."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    cursor = int(after_event_id)
    cap = int(store.get_meta("delivery_attempt_cap") or DELIVERY_ATTEMPT_CAP)

    while True:
        with store.read_tx() as conn:
            ses_row: sqlite3.Row | None = None
            eligible_targets: set[str] | None = None
            eff_kind = workflow_kind
            eff_id = workflow_id

            if session_id is not None:
                ses_row = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if ses_row is None or ses_row["status"] in {"retired", "closed"}:
                    return 0, {"wake": False, "exit_code": 0, "reason": "session_inactive"}
                eff_kind, eff_id, eligible_targets, is_active = _session_workflow(conn, ses_row)
                if not is_active:
                    return 0, {"wake": False, "exit_code": 0, "reason": "workflow_inactive"}

            page_cursor = cursor
            if ses_row is not None and page_cursor == 0 and int(ses_row["last_seen_event_id"] or 0) > 0:
                page_cursor = int(ses_row["last_seen_event_id"])

            matched_ev: dict[str, Any] | None = None
            existing_dlv_id: str | None = None
            ses_gen = int(ses_row["generation"]) if ses_row is not None else 1
            is_run_planner = ses_row is not None and eff_kind == "run" and ses_row["role"] == "planner"

            while True:
                if is_run_planner:
                    ev_rows = conn.execute(
                        """
                        SELECT event_id, workflow_kind, workflow_id, milestone_id, event_type,
                               target_role, payload_json, created_at
                        FROM events
                        WHERE event_id > ?
                          AND (
                            (workflow_kind = 'run' AND workflow_id = ?)
                            OR (workflow_kind = 'spawn' AND target_role = 'planner'
                                AND workflow_id IN (SELECT DISTINCT batch_id FROM spawns WHERE run_id = ?))
                            OR (workflow_kind = 'discuss' AND target_role = 'planner'
                                AND workflow_id IN (SELECT conversation_id FROM conversations WHERE run_id = ?))
                          )
                        ORDER BY event_id ASC LIMIT 100
                        """,
                        (page_cursor, eff_id, eff_id, eff_id),
                    ).fetchall()
                else:
                    clauses = ["event_id > ?"]
                    params: list[Any] = [page_cursor]
                    if eff_kind is not None:
                        clauses.append("workflow_kind = ?")
                        params.append(eff_kind)
                    if eff_id is not None:
                        clauses.append("workflow_id = ?")
                        params.append(eff_id)
                    if ses_row is not None and eff_kind == "run" and ses_row["milestone_id"] and ses_row["role"] not in {"planner", "orchestrator"}:
                        clauses.append("milestone_id = ?")
                        params.append(str(ses_row["milestone_id"]))
                    sql = (
                        "SELECT event_id, workflow_kind, workflow_id, milestone_id, event_type, "
                        "target_role, payload_json, created_at FROM events "
                        f"WHERE {' AND '.join(clauses)} ORDER BY event_id ASC LIMIT 100"
                    )
                    ev_rows = conn.execute(sql, params).fetchall()

                if not ev_rows:
                    break
                page_cursor = int(ev_rows[-1]["event_id"])

                for row in ev_rows:
                    ev_id = int(row["event_id"])
                    cursor = max(cursor, ev_id)
                    t_role = row["target_role"]
                    if session_id is not None and ses_row is not None and eligible_targets is not None and eff_kind is not None and eff_id is not None:
                        if not _session_targets_event(conn, eff_kind, eff_id, t_role, eligible_targets, ses_row):
                            continue
                        if not event_is_actionable(conn, dict(row), ses_row):
                            continue
                        dlv = conn.execute(
                            """
                            SELECT delivery_id, status, method, attempt FROM deliveries
                            WHERE event_id = ? AND session_id = ? AND generation = ?
                            ORDER BY created_at DESC LIMIT 1
                            """,
                            (ev_id, session_id, ses_gen),
                        ).fetchone()
                        if dlv is not None:
                            d_st = str(dlv["status"])
                            # An exhausted delivery can never be claimed, so it must not mask newer work.
                            if d_st != "picked_up" and int(dlv["attempt"]) >= cap:
                                continue
                            d_meth = str(dlv["method"] or "")
                            if d_st in {"started", "picked_up"}:
                                continue
                            if d_st == "pending" and d_meth in {"herdr_prompt", "herdr_fallback"}:
                                continue
                            if d_st == "sent":
                                if skip_sent or d_meth in {"stop_hook", "herdr_prompt+stop", "herdr_fallback+stop"}:
                                    continue
                                if d_meth not in {"herdr_prompt", "herdr_fallback"}:
                                    continue
                            existing_dlv_id = str(dlv["delivery_id"])
                    else:
                        if not _workflow_is_active(conn, str(row["workflow_kind"]), str(row["workflow_id"])):
                            continue
                        if target_role is not None and t_role != target_role:
                            continue

                    matched_ev = {
                        "event_id": ev_id,
                        "workflow_kind": row["workflow_kind"],
                        "workflow_id": row["workflow_id"],
                        "milestone_id": row["milestone_id"],
                        "event_type": row["event_type"],
                        "target_role": t_role,
                        "payload": json.loads(row["payload_json"]),
                        "created_at": row["created_at"],
                    }
                    break
                if matched_ev is not None or len(ev_rows) < 100:
                    break

        if matched_ev is not None:
            dlv_id = existing_dlv_id
            claimed_wake = session_id is None
            if session_id is not None:
                now = utc_now()
                if dlv_id is None:
                    banner_tmp = (
                        f"[docket wake] {matched_ev['event_type']} "
                        f"({matched_ev['workflow_kind']}:{matched_ev['workflow_id']} event={matched_ev['event_id']})"
                    )
                    sha = store.put_blob(banner_tmp)
                    new_dlv_id = new_id("dlv")
                    with store.write_tx() as conn:
                        ins_cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO deliveries (
                                delivery_id, event_id, session_id, generation, payload_blob_sha256,
                                method, status, attempt, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, 'stop_hook', 'sent', 1, ?, ?)
                            """,
                            (new_dlv_id, matched_ev["event_id"], session_id, ses_gen, sha, now, now),
                        )
                        if ins_cur.rowcount > 0:
                            dlv_id = new_dlv_id
                            claimed_wake = True
                        else:
                            upd_lost = conn.execute(
                                """
                                UPDATE deliveries
                                SET status = 'sent', method = 'stop_hook', updated_at = ?
                                WHERE event_id = ? AND session_id = ? AND generation = ?
                                  AND (status = 'failed' OR (status = 'pending' AND method = 'launch_pending'))
                                """,
                                (now, matched_ev["event_id"], session_id, ses_gen),
                            )
                            if upd_lost.rowcount > 0:
                                row_d = conn.execute(
                                    "SELECT delivery_id FROM deliveries WHERE event_id = ? AND session_id = ? AND generation = ?",
                                    (matched_ev["event_id"], session_id, ses_gen),
                                ).fetchone()
                                dlv_id = str(row_d["delivery_id"]) if row_d is not None else None
                                claimed_wake = dlv_id is not None
                else:
                    with store.write_tx() as conn:
                        upd_cur = conn.execute(
                            """
                            UPDATE deliveries
                            SET status = 'sent',
                                method = CASE
                                    WHEN status = 'sent' AND method = 'herdr_prompt' THEN 'herdr_prompt+stop'
                                    WHEN status = 'sent' AND method = 'herdr_fallback' THEN 'herdr_fallback+stop'
                                    ELSE 'stop_hook'
                                END,
                                attempt = attempt + 1,
                                last_nudge_at = ?,
                                updated_at = ?
                            WHERE delivery_id = ? AND attempt < ?
                              AND (
                                  status = 'failed'
                                  OR (status = 'pending' AND method = 'launch_pending')
                                  OR (status = 'sent' AND method IN ('herdr_prompt', 'herdr_fallback'))
                              )
                            """,
                            (now, now, dlv_id, cap),
                        )
                        claimed_wake = upd_cur.rowcount > 0
            if not claimed_wake:
                if time.monotonic() >= deadline:
                    return 0, {"wake": False, "exit_code": 0, "cursor": cursor}
                time.sleep(max(0.01, float(poll_interval)))
                continue
            ack_hint = (
                f" | ack: python3 {shlex.quote(str(_DOCKET_BIN))} ack-pickup --delivery {dlv_id} --session {session_id} --generation {ses_gen}"
                if (session_id and dlv_id)
                else ""
            )
            banner = (
                f"[docket wake] {matched_ev['event_type']} "
                f"({matched_ev['workflow_kind']}:{matched_ev['workflow_id']} event={matched_ev['event_id']})"
                f"{ack_hint}"
            )
            return 3, {
                "wake": True,
                "exit_code": 3,
                "event": matched_ev,
                "session_id": session_id,
                "delivery_id": dlv_id,
                "generation": ses_gen if session_id else None,
                "banner": banner,
            }

        if time.monotonic() >= deadline:
            return 0, {"wake": False, "exit_code": 0, "cursor": cursor}
        time.sleep(max(0.01, float(poll_interval)))


# Fallback when no conductor has published its max_nudge_attempts; a Stop-hook re-announce spends one attempt.
DELIVERY_ATTEMPT_CAP = 3


def ack_pickup(
    store: DocketStore,
    *,
    delivery_id: str | None = None,
    session_id: str,
    generation: int,
    event_id: int | None = None,
    caller: str = "builder",
    request_id: str | None = None,
) -> dict[str, Any]:
    """Acknowledge event pickup strictly bound to session_id and generation (by delivery or by event)."""
    if not delivery_id and event_id is None:
        raise NotFoundError("DELIVERY_NOT_FOUND", "ack-pickup needs --delivery or --event.")
    payload: dict[str, Any] = {
        "delivery_id": delivery_id,
        "session_id": session_id,
        "generation": int(generation),
    }
    if event_id is not None:
        payload["event_id"] = int(event_id)

    def op(conn: sqlite3.Connection) -> dict[str, Any]:
        if delivery_id:
            dlv = conn.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        else:
            dlv = conn.execute(
                "SELECT * FROM deliveries WHERE event_id = ? AND session_id = ? AND generation = ?",
                (int(event_id), session_id, int(generation)),
            ).fetchone()
        if dlv is None:
            raise NotFoundError("DELIVERY_NOT_FOUND", f"Delivery {delivery_id or event_id!r} not found.")
        ses = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if ses is None:
            raise NotFoundError("SESSION_NOT_FOUND", f"Session {session_id!r} not found.")
        if ses["status"] in {"retired", "closed"}:
            raise ConflictError(
                "SESSION_INACTIVE",
                f"Session {session_id!r} is {ses['status']!r} and cannot acknowledge deliveries.",
            )
        if store.bound_session is not None and str(store.bound_session["session_id"]) != session_id:
            bs_id = str(store.bound_session["session_id"])
            bs_row = conn.execute(
                "SELECT role, workflow_kind, workflow_id, status, pane_id FROM sessions WHERE session_id = ?",
                (bs_id,),
            ).fetchone()
            allow_alias = False
            if (
                bs_row is not None
                and bs_row["role"] == "planner"
                and bs_row["workflow_kind"] == "run"
                and bs_row["status"] not in {"retired", "closed"}
                and ses["workflow_kind"] == "run"
                and ses["workflow_id"] == bs_row["workflow_id"]
                and ses["role"] == "builder"
            ):
                r_row = conn.execute(
                    "SELECT role_mode FROM runs WHERE run_id = ?", (bs_row["workflow_id"],)
                ).fetchone()
                allow_alias = r_row is not None and r_row["role_mode"] == "2-role"
            if (
                not allow_alias
                and bs_row is not None
                and bs_row["status"] not in {"retired", "closed"}
                and ses["role"] == "creator"
                and ses["workflow_kind"] in {"spawn", "discuss"}
                and bs_row["pane_id"]
                and ses["pane_id"] == bs_row["pane_id"]
            ):
                allow_alias = True
            if not allow_alias:
                raise AuthError(
                    "SCOPE_MISMATCH",
                    f"Bound session {bs_id!r} cannot acknowledge delivery for session {session_id!r}.",
                )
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
            (now, dlv["delivery_id"]),
        )
        conn.execute(
            "UPDATE sessions SET last_seen_event_id = MAX(last_seen_event_id, ?), updated_at = ? WHERE session_id = ?",
            (int(dlv["event_id"]), now, session_id),
        )
        conn.execute(
            "UPDATE sessions SET status = 'active', updated_at = ? WHERE session_id = ? AND status IN ('pending', 'idle')",
            (now, session_id),
        )
        return {
            "delivery_id": str(dlv["delivery_id"]),
            "session_id": session_id,
            "generation": int(generation),
            "status": "picked_up",
        }

    return store.run_idempotent(request_id, "delivery.ack", caller, payload, op)


def _run_hook_wrapper_test(temp_root: Path, wake_sh: Path, agy_sh: Path) -> dict[str, Any]:
    proj = temp_root / "proj"
    proj.mkdir()
    outside = temp_root / "outside"
    outside.mkdir()
    state_dir = temp_root / "state"
    cfg_dir = temp_root / "cfg"
    tstore = DocketStore(proj)
    tstore.init_db()

    now = utc_now()
    run_id = new_id("run")
    ses_id = new_id("ses")
    native_ref = "native-test-thread-1"
    with tstore.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO runs (
                run_id, title, goal, role_mode, authority_mode, status,
                revision, created_at, updated_at
            ) VALUES (?, 'WakeTest', 'Test hooks', '2-role', 'planner-proxy', 'active', 1, ?, ?)
            """,
            (run_id, now, now),
        )
        conn.execute(
            """
            INSERT INTO sessions (
                session_id, workflow_kind, workflow_id, role, agent_name,
                harness_session_ref, generation, status, created_at, updated_at
            ) VALUES (?, 'run', ?, 'builder', 'b-test', ?, 2, 'active', ?, ?)
            """,
            (ses_id, run_id, native_ref, now, now),
        )
        ev_id = tstore.emit_event(conn, "run", run_id, "contract.frozen", target_role="builder")

    register_session_hook(
        tstore, session_id=ses_id, harness_session_ref=native_ref, state_dir=state_dir
    )

    env = dict(os.environ)
    env["DOCKET_STATE_DIR"] = str(state_dir)
    env["DOCKET_CONFIG_DIR"] = str(cfg_dir)
    env["DOCKET_WATCH_TIMEOUT"] = "0.1"
    env.setdefault("PYTHONPYCACHEPREFIX", str(temp_root / "pycache"))
    stdin_payload = json.dumps({"session_id": native_ref})

    # 1. Eligible event wakes wake.sh (exit 2) and agy-wake.sh (decision=continue)
    p_wake1 = subprocess.run(
        ["bash", str(wake_sh)],
        cwd=str(outside),
        env=env,
        input=stdin_payload,
        capture_output=True,
        text=True,
        check=False,
    )
    with tstore.write_tx() as conn:
        tstore.emit_event(conn, "run", run_id, "contract.amended", target_role="builder")
    p_agy = subprocess.run(
        ["bash", str(agy_sh)],
        cwd=str(outside),
        env=env,
        input=json.dumps({"conversation_id": native_ref, "workspacePaths": [str(proj)]}),
        capture_output=True,
        text=True,
        check=False,
    )
    agy_json = json.loads(p_agy.stdout or "{}")

    with tstore.read_tx() as conn:
        dlv = conn.execute(
            "SELECT delivery_id FROM deliveries WHERE event_id = ? AND session_id = ? AND generation = 2",
            (ev_id, ses_id),
        ).fetchone()
    assert dlv is not None
    dlv_id = str(dlv["delivery_id"])

    # 2. Stale generation rejected; valid pickup succeeds
    stale_rejected = False
    try:
        ack_pickup(tstore, delivery_id=dlv_id, session_id=ses_id, generation=1)
    except ConflictError as exc:
        stale_rejected = exc.code == "STALE_GENERATION"
    ack_ok = ack_pickup(tstore, delivery_id=dlv_id, session_id=ses_id, generation=2)

    # 3. Post-pickup Stop exits quietly (0)
    p_after_ack = subprocess.run(
        ["bash", str(wake_sh)],
        cwd=str(outside),
        env=env,
        input=stdin_payload,
        capture_output=True,
        text=True,
        check=False,
    )

    # 4. Finished run stays quiet even on a fresh unpicked event
    with tstore.write_tx() as conn:
        tstore.emit_event(conn, "run", run_id, "round.changes_requested", target_role="builder")
        conn.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (run_id,))

    p_finished = subprocess.run(
        ["bash", str(wake_sh)],
        cwd=str(outside),
        env=env,
        input=stdin_payload,
        capture_output=True,
        text=True,
        check=False,
    )

    passed = (
        p_wake1.returncode == 2
        and "[docket wake]" in p_wake1.stderr
        and p_agy.returncode == 0
        and agy_json.get("decision") == "continue"
        and stale_rejected
        and ack_ok["status"] == "picked_up"
        and p_after_ack.returncode == 0
        and p_finished.returncode == 0
    )
    return {
        "passed": passed,
        "wake_exit_code": p_wake1.returncode,
        "agy_decision": agy_json.get("decision"),
        "stale_generation_rejected": stale_rejected,
        "pickup_status": ack_ok["status"],
        "after_pickup_exit_code": p_after_ack.returncode,
        "finished_run_exit_code": p_finished.returncode,
    }


def run_doctor(
    store: DocketStore,
    *,
    test_wake: bool = False,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Check runtime prerequisites, hook wrappers, environment detection, and optional wake self-test."""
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
            test_wake_result = _run_hook_wrapper_test(Path(tmp), wake_sh, agy_sh)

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
