"""Unified peer discussion (discuss) and subagent (spawn) workflows for Docket V2."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .auth import authorize
from .common import canonical_json, new_id, normalize_herdr_name, utc_now
from .errors import ConflictError, NotFoundError, ValidationError
from .storage import DocketStore

MESSAGE_KINDS: frozenset[str] = frozenset(
    {
        "position",
        "question",
        "proposal",
        "critique",
        "dissent",
        "synthesis",
        "answer",
        "note",
        "comment",
    }
)
RUN_PHASES: frozenset[str] = frozenset({"plan", "build", "review"})
WRITE_POLICIES: frozenset[str] = frozenset({"read_only", "isolated_output", "handoff_writer"})
WAKE_MODES: frozenset[str] = frozenset({"each", "all"})


class CollabEngine:
    """First-class discuss and spawn engine sharing DocketStore with coding runs."""

    def __init__(self, store: DocketStore) -> None:
        self.store = store

    def _validate_run_link(
        self,
        conn: sqlite3.Connection,
        run_id: str | None,
        milestone_ref: str | None,
        phase: str | None,
    ) -> tuple[str | None, str | None, str | None]:
        if milestone_ref is not None and run_id is None:
            raise ValidationError("INVALID_LINK", "milestone_ref requires run_id.")
        if phase is not None and phase not in RUN_PHASES:
            raise ValidationError(
                "INVALID_PHASE",
                f"phase must be one of {sorted(RUN_PHASES)}, got {phase!r}.",
            )
        if phase is not None and run_id is None:
            raise ValidationError("INVALID_LINK", "phase requires run_id.")
        if run_id is None:
            return (None, None, None)

        run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run_row is None:
            raise NotFoundError("RUN_NOT_FOUND", f"Run {run_id!r} not found.")
        if run_row["status"] != "active":
            raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is {run_row['status']!r}.")
        ms_id: str | None = None
        if milestone_ref is not None:
            ms_row = conn.execute(
                "SELECT milestone_id FROM milestones WHERE run_id = ? AND (milestone_id = ? OR code = ?)",
                (run_id, milestone_ref, milestone_ref),
            ).fetchone()
            if ms_row is None:
                raise NotFoundError(
                    "MILESTONE_NOT_FOUND",
                    f"Milestone {milestone_ref!r} not found in run {run_id!r}.",
                )
            ms_id = str(ms_row["milestone_id"])
        return (run_id, ms_id, phase)

    def _next_prefixed_code(
        self, conn: sqlite3.Connection, table: str, column: str, prefix: str, width: int = 2
    ) -> str:
        rows = conn.execute(f"SELECT {column} FROM {table}").fetchall()
        max_num = 0
        for r in rows:
            val = str(r[column])
            if val.startswith(prefix) and val[len(prefix) :].isdigit():
                max_num = max(max_num, int(val[len(prefix) :]))
        return f"{prefix}{max_num + 1:0{width}d}"

    # ------------------------------------------------------------------
    # Discussions
    # ------------------------------------------------------------------

    def create_discussion(
        self,
        caller: str,
        *,
        topic: str,
        mode: str,
        participants: list[dict[str, Any]],
        brief: str = "",
        max_rounds: int = 4,
        run_id: str | None = None,
        milestone_ref: str | None = None,
        phase: str | None = None,
        creator_pane_id: str | None = None,
        creator_harness: str | None = None,
        creator_session_ref: str | None = None,
        creator_session_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, "discuss.create")
        clean_topic = (topic or "").strip()
        if not clean_topic:
            raise ValidationError("INVALID_DISCUSSION", "Discussion topic must be non-empty.")
        if mode not in {"pair", "group"}:
            raise ValidationError("INVALID_DISCUSSION", f"mode must be 'pair' or 'group', got {mode!r}.")
        if int(max_rounds) < 1:
            raise ValidationError("INVALID_DISCUSSION", "max_rounds must be >= 1.")

        norm_parts: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for p in participants:
            name = str(p.get("name", "")).strip()
            if not name:
                raise ValidationError("INVALID_PARTICIPANT", "Each participant requires a non-empty name.")
            if name in seen_names:
                raise ValidationError("DUPLICATE_PARTICIPANT", f"Duplicate participant name {name!r}.")
            seen_names.add(name)
            norm_parts.append(
                {
                    "name": name,
                    "harness": p.get("harness"),
                    "model": p.get("model"),
                    "role_note": p.get("role_note", ""),
                }
            )
        if mode == "pair" and len(norm_parts) != 2:
            raise ValidationError("INVALID_PARTICIPANTS", "Pair discussion requires exactly 2 participants.")
        if mode == "group" and not (2 <= len(norm_parts) <= 4):
            raise ValidationError("INVALID_PARTICIPANTS", "Group discussion requires 2 to 4 participants.")

        clean_creator_pane = (creator_pane_id or "").strip() or None
        clean_creator_harness = (creator_harness or "").strip() or None
        clean_creator_ref = (creator_session_ref or "").strip() or None
        clean_creator_sid = (creator_session_id or "").strip() or None
        brief_sha = self.store.put_blob(brief) if brief else None
        payload = {
            "topic": clean_topic,
            "mode": mode,
            "participants": norm_parts,
            "brief_blob_sha256": brief_sha,
            "max_rounds": int(max_rounds),
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "phase": phase,
            "creator_pane_id": clean_creator_pane,
            "creator_session_id": clean_creator_sid,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            r_id, m_id, linked_phase = self._validate_run_link(conn, run_id, milestone_ref, phase)
            conv_id = self._next_prefixed_code(conn, "conversations", "conversation_id", "D")
            first_floor = norm_parts[0]["name"]
            now = utc_now()
            creator_sid: str | None = clean_creator_sid or (
                str(self.store.bound_session["session_id"])
                if self.store.bound_session is not None
                else None
            )
            if creator_sid is None and r_id is None and (clean_creator_pane or clean_creator_ref):
                creator_sid = new_id("ses")
                creator_hname = normalize_herdr_name(f"creator-{creator_sid[-6:]}")
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, milestone_id, role,
                        agent_name, herdr_name, harness, model, pane_id, harness_session_ref,
                        generation, status, created_at, updated_at
                    ) VALUES (?, 'discuss', ?, ?, 'creator', 'creator', ?, ?, NULL, ?, ?, 1, 'active', ?, ?)
                    """,
                    (
                        creator_sid,
                        conv_id,
                        m_id,
                        creator_hname,
                        clean_creator_harness,
                        clean_creator_pane,
                        clean_creator_ref,
                        now,
                        now,
                    ),
                )
            conn.execute(
                """
                INSERT INTO conversations (
                    conversation_id, run_id, milestone_id, phase, mode, topic,
                    brief_blob_sha256, participants_json, floor_holder,
                    round_number, max_rounds, status, dissent_json, creator_session_id,
                    creator_pane_id, revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 'open', '[]', ?, ?, 1, ?, ?)
                """,
                (
                    conv_id,
                    r_id,
                    m_id,
                    linked_phase,
                    mode,
                    clean_topic,
                    brief_sha,
                    canonical_json(norm_parts),
                    first_floor,
                    int(max_rounds),
                    creator_sid,
                    clean_creator_pane,
                    now,
                    now,
                ),
            )
            for p in norm_parts:
                ses_id = new_id("ses")
                herdr_name = normalize_herdr_name(f"{p['name']}-{ses_id[-6:]}")
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, milestone_id, role,
                        agent_name, herdr_name, harness, model, generation, status, created_at, updated_at
                    ) VALUES (?, 'discuss', ?, ?, 'participant', ?, ?, ?, ?, 1, 'pending', ?, ?)
                    """,
                    (
                        ses_id,
                        conv_id,
                        m_id,
                        p["name"],
                        herdr_name,
                        p["harness"],
                        p["model"],
                        now,
                        now,
                    ),
                )
            event_id = self.store.emit_event(
                conn,
                "discuss",
                conv_id,
                "discuss.created",
                milestone_id=m_id,
                target_role=first_floor,
                payload={"mode": mode, "floor_holder": first_floor, "topic": clean_topic},
            )
            out: dict[str, Any] = {
                "conversation_id": conv_id,
                "mode": mode,
                "status": "open",
                "floor_holder": first_floor,
                "round_number": 1,
                "run_id": r_id,
                "milestone_id": m_id,
                "phase": linked_phase,
                "revision": 1,
                "event_id": event_id,
            }
            if creator_sid:
                out["creator_session_id"] = creator_sid
            return out

        return self.store.run_idempotent(request_id, "discuss.create", caller, payload, op)

    def post_message(
        self,
        caller: str,
        conversation_id: str,
        *,
        sender: str,
        kind: str,
        body: str,
        next_floor: str | None = None,
        reply_to_seq: int | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, "discuss.post")
        if kind not in MESSAGE_KINDS:
            raise ValidationError("INVALID_MESSAGE_KIND", f"Invalid message kind {kind!r}.")
        if not (body or "").strip():
            raise ValidationError("INVALID_MESSAGE", "Message body must be non-empty.")

        body_sha = self.store.put_blob(body)
        preview = " ".join(body.strip().split())[:160]
        payload = {
            "conversation_id": conversation_id,
            "sender": sender,
            "kind": kind,
            "body_blob_sha256": body_sha,
            "next_floor": next_floor,
            "reply_to_seq": reply_to_seq,
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conv = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            if conv is None:
                raise NotFoundError("DISCUSSION_NOT_FOUND", f"Discussion {conversation_id!r} not found.")
            if expected_revision is not None and int(conv["revision"]) != int(expected_revision):
                raise ConflictError("REVISION_CONFLICT", "Conversation revision mismatch.")
            if conv["status"] != "open":
                raise ConflictError("DISCUSSION_CLOSED", f"Discussion {conversation_id!r} is {conv['status']!r}.")

            cur_round = int(conv["round_number"])
            max_rounds = int(conv["max_rounds"])
            if cur_round > max_rounds:
                raise ConflictError(
                    "ROUND_CAP_REACHED",
                    f"Discussion {conversation_id!r} has reached max_rounds={max_rounds}; conclude or amend.",
                )
            if reply_to_seq is not None:
                ref_row = conn.execute(
                    "SELECT 1 FROM messages WHERE conversation_id = ? AND seq = ?",
                    (conversation_id, int(reply_to_seq)),
                ).fetchone()
                if ref_row is None:
                    raise ValidationError(
                        "INVALID_REPLY_SEQ",
                        f"reply_to_seq={reply_to_seq} does not exist in conversation {conversation_id!r}.",
                    )

            parts = json.loads(conv["participants_json"])
            names = [p["name"] for p in parts]
            if sender not in names:
                raise ValidationError("INVALID_SENDER", f"{sender!r} is not a participant in {conversation_id!r}.")
            if conv["floor_holder"] != sender:
                raise ConflictError(
                    "NOT_YOUR_TURN",
                    f"Current floor holder is {conv['floor_holder']!r}, not {sender!r}.",
                    details={"floor_holder": conv["floor_holder"], "sender": sender},
                )

            if next_floor is not None:
                if next_floor not in names:
                    raise ValidationError("INVALID_FLOOR", f"next_floor {next_floor!r} is not a participant.")
                chosen_next = next_floor
                wrapped = names.index(chosen_next) <= names.index(sender) and len(names) > 1
            else:
                idx = names.index(sender)
                nxt_idx = (idx + 1) % len(names)
                chosen_next = names[nxt_idx]
                wrapped = nxt_idx == 0

            seq = (
                int(
                    conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE conversation_id = ?",
                        (conversation_id,),
                    ).fetchone()[0]
                )
                + 1
            )
            cur_round = int(conv["round_number"])
            new_round = cur_round + (1 if wrapped else 0)
            cap_reached = new_round > max_rounds
            now = utc_now()
            msg_id = new_id("msg")
            conn.execute(
                """
                INSERT INTO messages (
                    message_id, conversation_id, seq, round_number, sender, kind,
                    body_blob_sha256, body_preview, reply_to_seq, next_floor, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    conversation_id,
                    seq,
                    cur_round,
                    sender,
                    kind,
                    body_sha,
                    preview,
                    reply_to_seq,
                    chosen_next,
                    now,
                ),
            )

            dissent = json.loads(conv["dissent_json"])
            if kind == "dissent":
                dissent.append({"seq": seq, "sender": sender, "round": cur_round, "summary": preview})

            new_rev = int(conv["revision"]) + 1
            conn.execute(
                """
                UPDATE conversations
                SET floor_holder = ?, round_number = ?, dissent_json = ?,
                    revision = ?, updated_at = ?
                WHERE conversation_id = ?
                """,
                (chosen_next, new_round, canonical_json(dissent), new_rev, now, conversation_id),
            )
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'picked_up', updated_at = ?
                WHERE status IN ('sent', 'started')
                  AND session_id IN (
                      SELECT session_id FROM sessions
                      WHERE workflow_kind = 'discuss' AND workflow_id = ? AND agent_name = ?
                  )
                """,
                (now, conversation_id, sender),
            )
            if cap_reached:
                cap_payload: dict[str, Any] = {"seq": seq, "round_number": cur_round, "max_rounds": max_rounds}
                if conv["creator_session_id"]:
                    cap_payload["creator_session_id"] = str(conv["creator_session_id"])
                event_id = self.store.emit_event(
                    conn,
                    "discuss",
                    conversation_id,
                    "discuss.round_cap",
                    milestone_id=conv["milestone_id"],
                    target_role="planner",
                    payload=cap_payload,
                )
            else:
                event_id = self.store.emit_event(
                    conn,
                    "discuss",
                    conversation_id,
                    "discuss.message_posted",
                    milestone_id=conv["milestone_id"],
                    target_role=chosen_next,
                    payload={"seq": seq, "sender": sender, "kind": kind, "floor_holder": chosen_next},
                )
            return {
                "conversation_id": conversation_id,
                "message_id": msg_id,
                "seq": seq,
                "round_number": cur_round,
                "next_round_number": new_round,
                "floor_holder": chosen_next,
                "round_cap_reached": cap_reached,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "discuss.post", caller, payload, op)

    def conclude_discussion(
        self,
        caller: str,
        conversation_id: str,
        *,
        summary: str,
        dissent: list[dict[str, Any]] | None = None,
        cancel: bool = False,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, "discuss.conclude")
        if not (summary or "").strip():
            raise ValidationError("INVALID_CONCLUSION", "Conclusion summary must be non-empty.")

        payload = {
            "conversation_id": conversation_id,
            "summary": summary.strip(),
            "dissent": dissent,
            "cancel": bool(cancel),
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            conv = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            if conv is None:
                raise NotFoundError("DISCUSSION_NOT_FOUND", f"Discussion {conversation_id!r} not found.")
            if expected_revision is not None and int(conv["revision"]) != int(expected_revision):
                raise ConflictError("REVISION_CONFLICT", "Conversation revision mismatch.")
            if conv["status"] != "open":
                raise ConflictError("DISCUSSION_CLOSED", f"Discussion {conversation_id!r} is already {conv['status']!r}.")

            existing_dissent = json.loads(conv["dissent_json"])
            merged_dissent = existing_dissent + (list(dissent) if dissent else [])
            new_status = "cancelled" if cancel else "concluded"
            new_rev = int(conv["revision"]) + 1
            now = utc_now()
            conn.execute(
                """
                UPDATE conversations
                SET status = ?, floor_holder = NULL, conclusion_summary = ?,
                    dissent_json = ?, revision = ?, updated_at = ?, closed_at = ?
                WHERE conversation_id = ?
                """,
                (new_status, summary.strip(), canonical_json(merged_dissent), new_rev, now, now, conversation_id),
            )
            conn.execute(
                """
                UPDATE sessions SET status = 'closed', updated_at = ?, closed_at = ?
                WHERE workflow_kind = 'discuss' AND workflow_id = ?
                  AND status IN ('pending', 'active', 'idle')
                """,
                (now, now, conversation_id),
            )
            event_id = self.store.emit_event(
                conn,
                "discuss",
                conversation_id,
                "discuss.concluded",
                milestone_id=conv["milestone_id"],
                payload={"status": new_status, "summary": summary.strip()},
            )
            return {
                "conversation_id": conversation_id,
                "status": new_status,
                "conclusion_summary": summary.strip(),
                "dissent": merged_dissent,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "discuss.conclude", caller, payload, op)

    def get_discussion(self, conversation_id: str) -> dict[str, Any]:
        with self.store.read_tx() as conn:
            conv = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            if conv is None:
                raise NotFoundError("DISCUSSION_NOT_FOUND", f"Discussion {conversation_id!r} not found.")
            msg_rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY seq",
                (conversation_id,),
            ).fetchall()

        brief = (
            self.store.get_blob_text(conv["brief_blob_sha256"])
            if conv["brief_blob_sha256"]
            else ""
        )
        messages = [
            {
                "message_id": m["message_id"],
                "seq": int(m["seq"]),
                "round_number": int(m["round_number"]),
                "sender": m["sender"],
                "kind": m["kind"],
                "body": self.store.get_blob_text(m["body_blob_sha256"]),
                "reply_to_seq": m["reply_to_seq"],
                "next_floor": m["next_floor"],
                "created_at": m["created_at"],
            }
            for m in msg_rows
        ]
        return {
            "conversation_id": conv["conversation_id"],
            "run_id": conv["run_id"],
            "milestone_id": conv["milestone_id"],
            "phase": conv["phase"],
            "mode": conv["mode"],
            "topic": conv["topic"],
            "brief": brief,
            "participants": json.loads(conv["participants_json"]),
            "floor_holder": conv["floor_holder"],
            "round_number": int(conv["round_number"]),
            "max_rounds": int(conv["max_rounds"]),
            "status": conv["status"],
            "conclusion_summary": conv["conclusion_summary"],
            "dissent": json.loads(conv["dissent_json"]),
            "revision": int(conv["revision"]),
            "messages": messages,
        }

    # ------------------------------------------------------------------
    # Spawns
    # ------------------------------------------------------------------

    def create_spawn_batch(
        self,
        caller: str,
        *,
        workers: list[dict[str, Any]],
        wake_mode: str = "all",
        max_parallel: int = 4,
        run_id: str | None = None,
        milestone_ref: str | None = None,
        phase: str | None = None,
        creator_pane_id: str | None = None,
        creator_harness: str | None = None,
        creator_session_ref: str | None = None,
        creator_session_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, "spawn.create")
        if not (1 <= len(workers) <= 8):
            raise ValidationError("INVALID_SPAWN_BATCH", "A spawn batch must contain 1 to 8 workers.")
        if wake_mode not in WAKE_MODES:
            raise ValidationError("INVALID_WAKE_MODE", f"wake_mode must be 'each' or 'all', got {wake_mode!r}.")
        if not (1 <= int(max_parallel) <= 8):
            raise ValidationError("INVALID_MAX_PARALLEL", "max_parallel must be between 1 and 8.")

        seen_names: set[str] = set()
        prepared: list[dict[str, Any]] = []
        for idx, w in enumerate(workers, start=1):
            name = str(w.get("worker_name") or w.get("name") or f"worker-{idx}").strip()
            if name in seen_names:
                raise ValidationError("DUPLICATE_WORKER", f"Duplicate worker_name {name!r}.")
            seen_names.add(name)
            brief = str(w.get("brief", "")).strip()
            if not brief:
                raise ValidationError("INVALID_SPAWN", f"Worker {name!r} requires a non-empty brief.")
            default_policy = "read_only" if run_id is not None else "isolated_output"
            policy = str(w.get("write_policy") or default_policy).strip()
            if policy not in WRITE_POLICIES:
                raise ValidationError("INVALID_WRITE_POLICY", f"Invalid write_policy {policy!r}.")
            if run_id is not None and policy == "handoff_writer":
                raise ValidationError(
                    "EMBEDDED_WRITER_FORBIDDEN",
                    "Embedded run spawns cannot use write_policy='handoff_writer'; use milestone handoff instead.",
                )
            brief_sha = self.store.put_blob(brief)
            prepared.append(
                {
                    "worker_name": name,
                    "harness": w.get("harness"),
                    "model": w.get("model"),
                    "write_policy": policy,
                    "output_path": w.get("output_path"),
                    "brief_blob_sha256": brief_sha,
                }
            )

        clean_creator_pane = (creator_pane_id or "").strip() or None
        clean_creator_harness = (creator_harness or "").strip() or None
        clean_creator_ref = (creator_session_ref or "").strip() or None
        clean_creator_sid = (creator_session_id or "").strip() or None
        payload = {
            "workers": prepared,
            "wake_mode": wake_mode,
            "max_parallel": int(max_parallel),
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "phase": phase,
            "creator_pane_id": clean_creator_pane,
            "creator_session_id": clean_creator_sid,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            r_id, m_id, linked_phase = self._validate_run_link(conn, run_id, milestone_ref, phase)
            batch_id = self._next_prefixed_code(conn, "spawns", "batch_id", "SB")
            existing_spawns = conn.execute("SELECT spawn_id FROM spawns").fetchall()
            max_spawn_num = 0
            for row in existing_spawns:
                sid = str(row["spawn_id"])
                if sid.startswith("S") and sid[1:].isdigit():
                    max_spawn_num = max(max_spawn_num, int(sid[1:]))

            now = utc_now()
            creator_sid: str | None = clean_creator_sid or (
                str(self.store.bound_session["session_id"])
                if self.store.bound_session is not None
                else None
            )
            if creator_sid is None and r_id is None and (clean_creator_pane or clean_creator_ref):
                creator_sid = new_id("ses")
                creator_hname = normalize_herdr_name(f"creator-{creator_sid[-6:]}")
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, milestone_id, role,
                        agent_name, herdr_name, harness, model, pane_id, harness_session_ref,
                        generation, status, created_at, updated_at
                    ) VALUES (?, 'spawn', ?, ?, 'creator', 'creator', ?, ?, NULL, ?, ?, 1, 'active', ?, ?)
                    """,
                    (
                        creator_sid,
                        batch_id,
                        m_id,
                        creator_hname,
                        clean_creator_harness,
                        clean_creator_pane,
                        clean_creator_ref,
                        now,
                        now,
                    ),
                )
            created_spawns: list[dict[str, Any]] = []
            for idx, item in enumerate(prepared):
                max_spawn_num += 1
                spawn_id = f"S{max_spawn_num:02d}"
                is_running = idx < int(max_parallel)
                spawn_status = "running" if is_running else "queued"
                ses_status = "active" if is_running else "pending"
                ses_id = new_id("ses")
                herdr_name = normalize_herdr_name(f"{item['worker_name']}-{ses_id[-6:]}")
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, milestone_id, role,
                        agent_name, herdr_name, harness, model, generation, status, created_at, updated_at
                    ) VALUES (?, 'spawn', ?, ?, 'spawn_worker', ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        ses_id,
                        spawn_id,
                        m_id,
                        item["worker_name"],
                        herdr_name,
                        item["harness"],
                        item["model"],
                        ses_status,
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO spawns (
                        spawn_id, batch_id, seq, run_id, milestone_id, phase, worker_name,
                        harness, model, write_policy, wake_mode, max_parallel,
                        brief_blob_sha256, output_path, status, session_id,
                        creator_session_id, creator_pane_id, revision,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        spawn_id,
                        batch_id,
                        max_spawn_num,
                        r_id,
                        m_id,
                        linked_phase,
                        item["worker_name"],
                        item["harness"],
                        item["model"],
                        item["write_policy"],
                        wake_mode,
                        int(max_parallel),
                        item["brief_blob_sha256"],
                        item["output_path"],
                        spawn_status,
                        ses_id,
                        creator_sid,
                        clean_creator_pane,
                        now,
                        now,
                    ),
                )
                created_spawns.append(
                    {
                        "spawn_id": spawn_id,
                        "worker_name": item["worker_name"],
                        "status": spawn_status,
                        "write_policy": item["write_policy"],
                        "session_id": ses_id,
                    }
                )

            event_id = self.store.emit_event(
                conn,
                "spawn",
                batch_id,
                "spawn.created",
                milestone_id=m_id,
                target_role="spawn_worker",
                payload={"batch_id": batch_id, "count": len(created_spawns), "wake_mode": wake_mode},
            )
            out: dict[str, Any] = {
                "batch_id": batch_id,
                "wake_mode": wake_mode,
                "max_parallel": int(max_parallel),
                "run_id": r_id,
                "milestone_id": m_id,
                "phase": linked_phase,
                "spawns": created_spawns,
                "event_id": event_id,
            }
            if creator_sid:
                out["creator_session_id"] = creator_sid
            return out

        return self.store.run_idempotent(request_id, "spawn.create", caller, payload, op)

    def _finish_spawn(
        self,
        caller: str,
        command: str,
        spawn_id: str,
        *,
        status: str,
        summary: str | None = None,
        result_text: str = "",
        error_text: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, command)
        result_sha = self.store.put_blob(result_text) if result_text else None
        payload = {
            "spawn_id": spawn_id,
            "status": status,
            "summary": summary,
            "result_blob_sha256": result_sha,
            "error_text": error_text,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            sp = conn.execute("SELECT * FROM spawns WHERE spawn_id = ?", (spawn_id,)).fetchone()
            if sp is None:
                raise NotFoundError("SPAWN_NOT_FOUND", f"Spawn {spawn_id!r} not found.")
            if sp["status"] != "running":
                raise ConflictError(
                    "SPAWN_NOT_RUNNING",
                    f"Spawn {spawn_id!r} is {sp['status']!r}, expected 'running'.",
                )

            now = utc_now()
            new_rev = int(sp["revision"]) + 1
            conn.execute(
                """
                UPDATE spawns
                SET status = ?, result_blob_sha256 = ?, result_summary = ?, error_text = ?,
                    revision = ?, updated_at = ?, finished_at = ?
                WHERE spawn_id = ?
                """,
                (status, result_sha, summary, error_text, new_rev, now, now, spawn_id),
            )
            conn.execute(
                "UPDATE sessions SET status = 'closed', updated_at = ?, closed_at = ? WHERE session_id = ?",
                (now, now, sp["session_id"]),
            )
            conn.execute(
                "UPDATE deliveries SET status = 'picked_up', updated_at = ? WHERE session_id = ? AND status IN ('sent', 'started')",
                (now, sp["session_id"]),
            )

            batch_id = str(sp["batch_id"])
            promoted_id: str | None = None
            nxt = conn.execute(
                "SELECT * FROM spawns WHERE batch_id = ? AND status = 'queued' ORDER BY seq, created_at, rowid LIMIT 1",
                (batch_id,),
            ).fetchone()
            if nxt is not None:
                promoted_id = str(nxt["spawn_id"])
                conn.execute(
                    "UPDATE spawns SET status = 'running', revision = revision + 1, updated_at = ? WHERE spawn_id = ?",
                    (now, promoted_id),
                )
                conn.execute(
                    "UPDATE sessions SET status = 'active', updated_at = ? WHERE session_id = ?",
                    (now, nxt["session_id"]),
                )
                self.store.emit_event(
                    conn,
                    "spawn",
                    batch_id,
                    "spawn.started",
                    milestone_id=nxt["milestone_id"],
                    target_role=nxt["worker_name"],
                    payload={"spawn_id": promoted_id},
                )

            remaining = int(
                conn.execute(
                    "SELECT COUNT(*) FROM spawns WHERE batch_id = ? AND status IN ('queued', 'running')",
                    (batch_id,),
                ).fetchone()[0]
            )
            event_id: int | None = None
            creator_sid = str(sp["creator_session_id"] or "").strip() or None
            if sp["wake_mode"] == "each":
                ev_p: dict[str, Any] = {"spawn_id": spawn_id, "status": status, "remaining": remaining}
                if creator_sid:
                    ev_p["creator_session_id"] = creator_sid
                event_id = self.store.emit_event(
                    conn,
                    "spawn",
                    batch_id,
                    "spawn.worker_done",
                    milestone_id=sp["milestone_id"],
                    target_role="planner",
                    payload=ev_p,
                )
            elif remaining == 0:
                ev_p = {"batch_id": batch_id}
                if creator_sid:
                    ev_p["creator_session_id"] = creator_sid
                event_id = self.store.emit_event(
                    conn,
                    "spawn",
                    batch_id,
                    "spawn.batch_done",
                    milestone_id=sp["milestone_id"],
                    target_role="planner",
                    payload=ev_p,
                )

            return {
                "spawn_id": spawn_id,
                "batch_id": batch_id,
                "status": status,
                "promoted_spawn_id": promoted_id,
                "batch_complete": remaining == 0,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, command, caller, payload, op)

    def complete_spawn(
        self,
        caller: str,
        spawn_id: str,
        *,
        summary: str,
        result_text: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (summary or "").strip():
            raise ValidationError("INVALID_SPAWN_RESULT", "summary must be non-empty.")
        return self._finish_spawn(
            caller,
            "spawn.complete",
            spawn_id,
            status="completed",
            summary=summary.strip(),
            result_text=result_text,
            request_id=request_id,
        )

    def fail_spawn(
        self,
        caller: str,
        spawn_id: str,
        *,
        error_text: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (error_text or "").strip():
            raise ValidationError("INVALID_SPAWN_FAILURE", "error_text must be non-empty.")
        return self._finish_spawn(
            caller,
            "spawn.fail",
            spawn_id,
            status="failed",
            error_text=error_text.strip(),
            request_id=request_id,
        )

    def get_spawn_batch(self, batch_id: str) -> dict[str, Any]:
        with self.store.read_tx() as conn:
            rows = conn.execute(
                "SELECT * FROM spawns WHERE batch_id = ? ORDER BY seq, created_at, rowid", (batch_id,)
            ).fetchall()
        if not rows:
            raise NotFoundError("SPAWN_BATCH_NOT_FOUND", f"Spawn batch {batch_id!r} not found.")
        workers = [
            {
                "spawn_id": r["spawn_id"],
                "worker_name": r["worker_name"],
                "harness": r["harness"],
                "model": r["model"],
                "write_policy": r["write_policy"],
                "output_path": r["output_path"],
                "status": r["status"],
                "brief": self.store.get_blob_text(r["brief_blob_sha256"]),
                "result_summary": r["result_summary"],
                "result_text": (
                    self.store.get_blob_text(r["result_blob_sha256"])
                    if r["result_blob_sha256"]
                    else None
                ),
                "error_text": r["error_text"],
                "revision": int(r["revision"]),
            }
            for r in rows
        ]
        head = rows[0]
        return {
            "batch_id": batch_id,
            "run_id": head["run_id"],
            "milestone_id": head["milestone_id"],
            "phase": head["phase"],
            "wake_mode": head["wake_mode"],
            "max_parallel": int(head["max_parallel"]),
            "creator_session_id": head["creator_session_id"],
            "creator_pane_id": head["creator_pane_id"],
            "workers": workers,
        }
