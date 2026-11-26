"""Typed coding-run engine and consistent read queries for Docket V2."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Any

from .auth import authorize
from .common import canonical_json, cleanup_run_workdirs, ensure_private_dir, new_id, normalize_herdr_name, sha256_bytes, sha256_json, utc_now
from .errors import ConflictError, NotFoundError, ValidationError
from .evidence import capture_tree, diff_trees, export_checkout, inspect_repo
from .gates import probe_baseline, run_fix_fail_before_gate, run_verify_commands
from .storage import DocketStore

TRIGGER_KEYS: tuple[str, ...] = (
    "shared_durable_state",
    "retry_across_commit_and_io",
    "unproven_native_integration",
    "unclear_boundaries",
)

VERIFY_STATUSES: frozenset[str] = frozenset({"not_run", "passed", "failed", "skipped"})
VERIFY_STATUS_RANK: dict[str, int] = {"not_run": 0, "skipped": 1, "failed": 2, "passed": 3}


def _normalize_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _paths_intersect(a: str, b: str) -> bool:
    pa = _normalize_path(a)
    pb = _normalize_path(b)
    if not pa or not pb:
        return False
    if pa == pb or pb.startswith(pa + "/") or pa.startswith(pb + "/"):
        return True
    return fnmatch.fnmatch(pb, pa) or fnmatch.fnmatch(pa, pb)


def match_limitations(
    limitations: list[dict[str, Any]],
    paths: list[str],
) -> list[dict[str, Any]]:
    """Return active accepted limitations whose paths intersect paths."""
    if not paths:
        return []
    matched: list[dict[str, Any]] = []
    for lim in limitations:
        if lim.get("status") != "active":
            continue
        lim_paths = lim.get("paths") or []
        if any(_paths_intersect(lp, tp) for lp in lim_paths for tp in paths):
            matched.append(lim)
    return matched


def evaluate_critique_triggers(
    boundary_rows: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Inspect Boundary Failure-Trace rows and report triggered critique conditions."""
    triggers: list[dict[str, Any]] = []
    for seq, row in enumerate(boundary_rows, start=1):
        facts = row.get("trigger_facts") or {}
        for key in TRIGGER_KEYS:
            fact = facts.get(key) if isinstance(facts, dict) else None
            if isinstance(fact, dict):
                answer = str(fact.get("answer", "")).strip().lower()
                citation = str(fact.get("citation", "")).strip()
            else:
                answer = ""
                citation = ""
            if answer == "no" and citation:
                continue
            reason = "yes" if answer == "yes" else "uncited"
            triggers.append({"row": seq, "key": key, "reason": reason})
    return (bool(triggers), triggers)


class DocketEngine:
    """Typed command & snapshot API over DocketStore."""

    def __init__(
        self,
        store: DocketStore,
        *,
        feedback_state_dir: Path | str | None = None,
    ) -> None:
        self.store = store
        self.feedback_state_dir = (
            Path(feedback_state_dir).resolve() if feedback_state_dir is not None else None
        )

    # ------------------------------------------------------------------
    # Internal helpers (executed inside write_tx / read_tx)
    # ------------------------------------------------------------------

    def _get_run(self, conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFoundError("RUN_NOT_FOUND", f"Run {run_id!r} not found.")
        return row

    def _get_milestone(
        self, conn: sqlite3.Connection, run_id: str, milestone_ref: str
    ) -> sqlite3.Row:
        self._get_run(conn, run_id)
        row = conn.execute(
            "SELECT * FROM milestones WHERE run_id = ? AND (milestone_id = ? OR code = ?)",
            (run_id, milestone_ref, milestone_ref),
        ).fetchone()
        if row is None:
            raise NotFoundError(
                "MILESTONE_NOT_FOUND",
                f"Milestone {milestone_ref!r} not found in run {run_id!r}.",
            )
        return row

    def _check_revision(
        self, row: sqlite3.Row, expected_revision: int | None, label: str
    ) -> None:
        if expected_revision is not None and int(row["revision"]) != int(expected_revision):
            raise ConflictError(
                "REVISION_CONFLICT",
                f"{label} revision mismatch: expected {expected_revision}, actual {row['revision']}.",
                details={"expected": expected_revision, "actual": int(row["revision"])},
            )

    def _next_question_code(self, conn: sqlite3.Connection, run_id: str) -> str:
        rows = conn.execute(
            "SELECT code FROM questions WHERE run_id = ?", (run_id,)
        ).fetchall()
        max_num = 0
        for row in rows:
            code = str(row["code"])
            if code.startswith("Q") and code[1:].isdigit():
                max_num = max(max_num, int(code[1:]))
        return f"Q{max_num + 1}"

    def _next_limitation_id(self, conn: sqlite3.Connection) -> str:
        rows = conn.execute("SELECT limitation_id FROM accepted_limitations").fetchall()
        max_num = 0
        for row in rows:
            lid = str(row["limitation_id"])
            if lid.startswith("L") and lid[1:].isdigit():
                max_num = max(max_num, int(lid[1:]))
        return f"L{max_num + 1}"

    def _next_finding_code(self, conn: sqlite3.Connection, round_id: str) -> str:
        rows = conn.execute(
            "SELECT code FROM findings WHERE round_id = ?", (round_id,)
        ).fetchall()
        max_num = 0
        for row in rows:
            code = str(row["code"])
            if code.startswith("F") and code[1:].isdigit():
                max_num = max(max_num, int(code[1:]))
        return f"F{max_num + 1}"

    def _validate_contract_inputs(
        self,
        conn: sqlite3.Connection,
        *,
        summary: str,
        criteria: list[dict[str, Any]],
        boundary_rows: list[dict[str, Any]],
        checklist: list[str] | None,
        verify_cmds: list[str] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str], bool, list[dict[str, Any]], str]:
        if not (summary or "").strip():
            raise ValidationError("INVALID_CONTRACT", "Contract summary must be non-empty.")
        if not criteria:
            raise ValidationError("INVALID_CONTRACT", "Contract must include at least one criterion.")
        if not boundary_rows:
            raise ValidationError(
                "INVALID_CONTRACT",
                "Contract must include at least one Boundary Failure-Trace row.",
            )

        seen_ids: set[str] = set()
        norm_criteria: list[dict[str, Any]] = []
        for idx, crit in enumerate(criteria, start=1):
            cid = str(crit.get("criterion_id") or crit.get("id") or "").strip()
            if not cid:
                raise ValidationError("INVALID_CRITERION", f"Criterion #{idx} is missing an id.")
            if cid in seen_ids:
                raise ValidationError("DUPLICATE_CRITERION", f"Duplicate criterion_id {cid!r}.")
            seen_ids.add(cid)
            kind = str(crit.get("kind", "")).strip()
            if kind not in {"feature", "fix"}:
                raise ValidationError(
                    "INVALID_CRITERION",
                    f"Criterion {cid!r} has invalid kind {kind!r}; expected 'feature' or 'fix'.",
                )
            desc = str(crit.get("description", "")).strip()
            check = str(crit.get("boundary_check", "")).strip()
            if not desc or not check:
                raise ValidationError(
                    "INVALID_CRITERION",
                    f"Criterion {cid!r} requires non-empty description and boundary_check.",
                )
            sup_lim = crit.get("supersedes_limitation_id")
            sup_lim_str = str(sup_lim).strip() if sup_lim else None
            if sup_lim_str:
                lim_row = conn.execute(
                    "SELECT status FROM accepted_limitations WHERE limitation_id = ?",
                    (sup_lim_str,),
                ).fetchone()
                if lim_row is None or lim_row["status"] != "active":
                    raise ValidationError(
                        "INVALID_LIMITATION",
                        f"Criterion {cid!r} cannot supersede missing or retired limitation {sup_lim_str!r}.",
                    )
            norm_criteria.append(
                {
                    "criterion_id": cid,
                    "kind": kind,
                    "description": desc,
                    "boundary_check": check,
                    "supersedes_limitation_id": sup_lim_str,
                }
            )

        norm_rows: list[dict[str, Any]] = []
        req_fields = (
            "entry_point",
            "state_read",
            "write_side_effect",
            "overlapping_actor",
            "distinguishing_check",
        )
        for idx, row in enumerate(boundary_rows, start=1):
            norm_row: dict[str, Any] = {}
            for field in req_fields:
                val = str(row.get(field, "")).strip()
                if not val:
                    raise ValidationError(
                        "INVALID_BOUNDARY_ROW",
                        f"Boundary row #{idx} requires non-empty {field!r}.",
                    )
                norm_row[field] = val
            paths = [_normalize_path(str(p)) for p in (row.get("paths") or []) if _normalize_path(str(p))]
            norm_row["paths"] = paths
            norm_row["trigger_facts"] = dict(row.get("trigger_facts") or {})
            norm_rows.append(norm_row)

        norm_checklist = [str(item).strip() for item in (checklist or []) if str(item).strip()]
        norm_verify = [str(cmd).strip() for cmd in (verify_cmds or []) if str(cmd).strip()]
        critique_required, critique_triggers = evaluate_critique_triggers(norm_rows)
        contract_sha = sha256_json(
            {
                "summary": summary.strip(),
                "checklist": norm_checklist,
                "verify_cmds": norm_verify,
                "criteria": norm_criteria,
                "boundary_rows": norm_rows,
            }
        )
        return (
            norm_criteria,
            norm_rows,
            norm_checklist,
            norm_verify,
            critique_required,
            critique_triggers,
            contract_sha,
        )

    def _insert_contract_tree(
        self,
        conn: sqlite3.Connection,
        *,
        milestone_id: str,
        version: int,
        status: str,
        summary: str,
        checklist: list[str],
        verify_cmds: list[str],
        critique_required: bool,
        critique_triggers: list[dict[str, Any]],
        contract_sha: str,
        criteria: list[dict[str, Any]],
        boundary_rows: list[dict[str, Any]],
        frozen_by: str | None = None,
        frozen_instruction: str | None = None,
        frozen_at: str | None = None,
        is_post_freeze_amendment: bool = False,
        amendment_reason: str | None = None,
    ) -> str:
        contract_id = new_id("ctr")
        now = utc_now()
        conn.execute(
            """
            INSERT INTO contracts (
                contract_id, milestone_id, version, status, summary, checklist_json,
                verify_cmds_json, critique_required, critique_triggers_json,
                critique_override, critique_notes, contract_sha256, frozen_by,
                frozen_instruction, frozen_at, is_post_freeze_amendment,
                amendment_reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contract_id,
                milestone_id,
                version,
                status,
                summary.strip(),
                canonical_json(checklist),
                canonical_json(verify_cmds),
                1 if critique_required else 0,
                canonical_json(critique_triggers),
                contract_sha,
                frozen_by,
                frozen_instruction,
                frozen_at,
                1 if is_post_freeze_amendment else 0,
                amendment_reason,
                now,
            ),
        )
        for crit in criteria:
            conn.execute(
                """
                INSERT INTO criteria (
                    criterion_pk, contract_id, criterion_id, kind, description,
                    boundary_check, supersedes_limitation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("crt"),
                    contract_id,
                    crit["criterion_id"],
                    crit["kind"],
                    crit["description"],
                    crit["boundary_check"],
                    crit["supersedes_limitation_id"],
                ),
            )
        for seq, brow in enumerate(boundary_rows, start=1):
            conn.execute(
                """
                INSERT INTO boundary_rows (
                    row_id, contract_id, seq, entry_point, state_read,
                    write_side_effect, overlapping_actor, distinguishing_check,
                    paths_json, trigger_facts_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("brow"),
                    contract_id,
                    seq,
                    brow["entry_point"],
                    brow["state_read"],
                    brow["write_side_effect"],
                    brow["overlapping_actor"],
                    brow["distinguishing_check"],
                    canonical_json(brow["paths"]),
                    canonical_json(brow["trigger_facts"]),
                ),
            )
        return contract_id

    def _insert_plan_questions(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str,
        milestone_id: str,
        questions: list[dict[str, Any]] | None,
    ) -> list[str]:
        codes: list[str] = []
        now = utc_now()
        for item in questions or []:
            prompt = str(item.get("prompt", "")).strip()
            if not prompt:
                raise ValidationError("INVALID_QUESTION", "Question prompt must be non-empty.")
            code = self._next_question_code(conn, run_id)
            options = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
            proposed = item.get("proposed_default")
            conn.execute(
                """
                INSERT INTO questions (
                    question_id, run_id, milestone_id, code, kind, finding_id,
                    limitation_id, prompt, proposed_default, options_json,
                    status, created_at
                ) VALUES (?, ?, ?, ?, 'plan_decision', NULL, NULL, ?, ?, ?, 'open', ?)
                """,
                (
                    new_id("q"),
                    run_id,
                    milestone_id,
                    code,
                    prompt,
                    str(proposed).strip() if proposed is not None else None,
                    canonical_json(options),
                    now,
                ),
            )
            codes.append(code)
        return codes

    def _ensure_initial_sessions(
        self, conn: sqlite3.Connection, run_row: sqlite3.Row, ms_row: sqlite3.Row
    ) -> None:
        now = utc_now()
        run_id = str(run_row["run_id"])
        milestone_id = str(ms_row["milestone_id"])
        defaults = {
            "builder": (
                ms_row["builder_harness"] or run_row["planner_harness"],
                ms_row["builder_model"] or run_row["planner_model"],
                normalize_herdr_name(f"{ms_row['code']}-builder"),
            ),
            "reviewer": (
                ms_row["reviewer_harness"] or run_row["reviewer_harness"],
                ms_row["reviewer_model"] or run_row["reviewer_model"],
                normalize_herdr_name(f"{ms_row['code']}-reviewer"),
            ),
        }
        for role, (harness, model, agent_name) in defaults.items():
            existing = conn.execute(
                """
                SELECT 1 FROM sessions
                WHERE workflow_kind = 'run' AND milestone_id = ? AND role = ?
                  AND status IN ('pending', 'active', 'idle')
                """,
                (milestone_id, role),
            ).fetchone()
            if existing is not None:
                continue
            max_gen = int(
                conn.execute(
                    """
                    SELECT COALESCE(MAX(generation), 0) FROM sessions
                    WHERE workflow_kind = 'run' AND milestone_id = ? AND role = ?
                    """,
                    (milestone_id, role),
                ).fetchone()[0]
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, milestone_id, role,
                    agent_name, harness, model, generation, status, created_at, updated_at
                ) VALUES (?, 'run', ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    new_id("ses"),
                    run_id,
                    milestone_id,
                    role,
                    agent_name,
                    harness,
                    model,
                    max_gen + 1,
                    now,
                    now,
                ),
            )

    def _close_run_sessions(
        self, conn: sqlite3.Connection, run_id: str, reason: str
    ) -> None:
        now = utc_now()
        conn.execute(
            """
            UPDATE sessions
            SET status = 'closed', retired_reason = ?, updated_at = ?, closed_at = ?
            WHERE workflow_kind = 'run' AND workflow_id = ?
              AND status IN ('pending', 'active', 'idle')
            """,
            (reason, now, now, run_id),
        )

    def _maybe_emit_ready_to_finish(
        self, conn: sqlite3.Connection, run_id: str
    ) -> bool:
        pending = conn.execute(
            """
            SELECT 1 FROM milestones
            WHERE run_id = ? AND status NOT IN ('approved', 'cancelled')
            LIMIT 1
            """,
            (run_id,),
        ).fetchone()
        if pending is None:
            self.store.emit_event(
                conn, "run", run_id, "run.ready_to_finish", target_role="planner"
            )
            return True
        return False

    # ------------------------------------------------------------------
    # Typed Mutating Commands
    # ------------------------------------------------------------------

    def create_run(
        self,
        caller: str,
        *,
        title: str,
        goal: str,
        role_mode: str = "2-role",
        authority_mode: str = "planner-proxy",
        repo_root: str | None = None,
        planner_harness: str | None = None,
        planner_model: str | None = None,
        reviewer_harness: str | None = None,
        reviewer_model: str | None = None,
        config: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, "run.create", authority_mode=authority_mode, role_mode=role_mode)
        if not (title or "").strip() or not (goal or "").strip():
            raise ValidationError("INVALID_RUN", "Run title and goal must be non-empty.")

        payload = {
            "title": title.strip(),
            "goal": goal.strip(),
            "role_mode": role_mode,
            "authority_mode": authority_mode,
            "repo_root": repo_root,
            "planner_harness": planner_harness,
            "planner_model": planner_model,
            "reviewer_harness": reviewer_harness,
            "reviewer_model": reviewer_model,
            "config": config or {},
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_id = new_id("run")
            now = utc_now()
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, title, goal, role_mode, authority_mode, status, repo_root,
                    planner_harness, planner_model, reviewer_harness, reviewer_model,
                    revision, config_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    run_id,
                    title.strip(),
                    goal.strip(),
                    role_mode,
                    authority_mode,
                    repo_root,
                    planner_harness,
                    planner_model,
                    reviewer_harness,
                    reviewer_model,
                    canonical_json(config or {}),
                    now,
                    now,
                ),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "run.created",
                target_role="planner",
                payload={"role_mode": role_mode, "authority_mode": authority_mode},
            )
            return {
                "run_id": run_id,
                "status": "active",
                "role_mode": role_mode,
                "authority_mode": authority_mode,
                "revision": 1,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "run.create", caller, payload, op)

    def add_milestone(
        self,
        caller: str,
        run_id: str,
        *,
        code: str,
        title: str,
        depends_on: list[str] | None = None,
        builder_harness: str | None = None,
        builder_model: str | None = None,
        reviewer_harness: str | None = None,
        reviewer_model: str | None = None,
        max_correction_rounds: int = 2,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        clean_code = (code or "").strip()
        clean_title = (title or "").strip()
        if not clean_code or not clean_title:
            raise ValidationError("INVALID_MILESTONE", "Milestone code and title must be non-empty.")
        if int(max_correction_rounds) < 0:
            raise ValidationError("INVALID_MILESTONE", "max_correction_rounds must be >= 0.")
        deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]

        payload = {
            "run_id": run_id,
            "code": clean_code,
            "title": clean_title,
            "depends_on": deps,
            "builder_harness": builder_harness,
            "builder_model": builder_model,
            "reviewer_harness": reviewer_harness,
            "reviewer_model": reviewer_model,
            "max_correction_rounds": int(max_correction_rounds),
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            authorize(
                caller,
                "milestone.add",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            if run_row["status"] != "active":
                raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is {run_row['status']!r}.")
            dup = conn.execute(
                "SELECT 1 FROM milestones WHERE run_id = ? AND code = ?",
                (run_id, clean_code),
            ).fetchone()
            if dup is not None:
                raise ConflictError(
                    "MILESTONE_EXISTS",
                    f"Milestone {clean_code!r} already exists in run {run_id!r}.",
                )
            for dep in deps:
                if dep == clean_code:
                    raise ValidationError("INVALID_DEPENDENCY", "Milestone cannot depend on itself.")
                dep_row = conn.execute(
                    "SELECT 1 FROM milestones WHERE run_id = ? AND code = ?",
                    (run_id, dep),
                ).fetchone()
                if dep_row is None:
                    raise ValidationError(
                        "MISSING_DEPENDENCY",
                        f"Dependency milestone {dep!r} does not exist in run {run_id!r}.",
                    )

            seq = (
                int(
                    conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM milestones WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()[0]
                )
                + 1
            )
            milestone_id = f"{run_id}:{clean_code}"
            now = utc_now()
            eff_builder_harness = builder_harness or (
                run_row["planner_harness"] if run_row["role_mode"] == "2-role" else None
            )
            eff_builder_model = builder_model or (
                run_row["planner_model"] if run_row["role_mode"] == "2-role" else None
            )
            eff_reviewer_harness = reviewer_harness or run_row["reviewer_harness"]
            eff_reviewer_model = reviewer_model or run_row["reviewer_model"]

            conn.execute(
                """
                INSERT INTO milestones (
                    milestone_id, run_id, code, seq, title, status,
                    builder_harness, builder_model, reviewer_harness, reviewer_model,
                    depends_on_json, max_correction_rounds, revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'planning', ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    milestone_id,
                    run_id,
                    clean_code,
                    seq,
                    clean_title,
                    eff_builder_harness,
                    eff_builder_model,
                    eff_reviewer_harness,
                    eff_reviewer_model,
                    canonical_json(deps),
                    int(max_correction_rounds),
                    now,
                    now,
                ),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "milestone.added",
                milestone_id=milestone_id,
                target_role="planner",
                payload={"code": clean_code, "seq": seq},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "code": clean_code,
                "seq": seq,
                "status": "planning",
                "revision": 1,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "milestone.add", caller, payload, op)

    def draft_contract(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        summary: str,
        criteria: list[dict[str, Any]],
        boundary_rows: list[dict[str, Any]],
        checklist: list[str] | None = None,
        verify_cmds: list[str] | None = None,
        questions: list[dict[str, Any]] | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "summary": summary,
            "criteria": criteria,
            "boundary_rows": boundary_rows,
            "checklist": checklist or [],
            "verify_cmds": verify_cmds or [],
            "questions": questions or [],
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "contract.draft",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"planning", "critique"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot draft contract while milestone is {ms_row['status']!r}.",
                )

            (
                norm_criteria,
                norm_rows,
                norm_checklist,
                norm_verify,
                critique_required,
                critique_triggers,
                contract_sha,
            ) = self._validate_contract_inputs(
                conn,
                summary=summary,
                criteria=criteria,
                boundary_rows=boundary_rows,
                checklist=checklist,
                verify_cmds=verify_cmds,
            )

            milestone_id = str(ms_row["milestone_id"])
            if ms_row["active_contract_id"]:
                conn.execute(
                    "UPDATE contracts SET status = 'superseded' WHERE contract_id = ? AND status != 'frozen'",
                    (ms_row["active_contract_id"],),
                )

            next_version = (
                int(
                    conn.execute(
                        "SELECT COALESCE(MAX(version), 0) FROM contracts WHERE milestone_id = ?",
                        (milestone_id,),
                    ).fetchone()[0]
                )
                + 1
            )
            contract_status = "critique_pending" if critique_required else "draft"
            ms_status = "critique" if critique_required else "planning"
            contract_id = self._insert_contract_tree(
                conn,
                milestone_id=milestone_id,
                version=next_version,
                status=contract_status,
                summary=summary,
                checklist=norm_checklist,
                verify_cmds=norm_verify,
                critique_required=critique_required,
                critique_triggers=critique_triggers,
                contract_sha=contract_sha,
                criteria=norm_criteria,
                boundary_rows=norm_rows,
            )
            q_codes = self._insert_plan_questions(
                conn, run_id=run_id, milestone_id=milestone_id, questions=questions
            )
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                """
                UPDATE milestones
                SET active_contract_id = ?, status = ?, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (contract_id, ms_status, new_rev, utc_now(), milestone_id),
            )
            event_type = "contract.critique_required" if critique_required else "contract.drafted"
            target_role = "reviewer" if critique_required else "human"
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                event_type,
                milestone_id=milestone_id,
                target_role=target_role,
                payload={"contract_id": contract_id, "critique_triggers": critique_triggers},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": contract_id,
                "version": next_version,
                "contract_sha256": contract_sha,
                "milestone_status": ms_status,
                "critique_required": critique_required,
                "critique_triggers": critique_triggers,
                "question_codes": q_codes,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "contract.draft", caller, payload, op)

    def record_critique(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        notes: str,
        questions: list[dict[str, Any]] | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (notes or "").strip():
            raise ValidationError("INVALID_CRITIQUE", "Critique notes must be non-empty.")

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "notes": notes.strip(),
            "questions": questions or [],
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "contract.critique",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if not ms_row["active_contract_id"]:
                raise ConflictError("NO_CONTRACT", "Milestone has no active draft contract.")
            ctr = conn.execute(
                "SELECT * FROM contracts WHERE contract_id = ?",
                (ms_row["active_contract_id"],),
            ).fetchone()
            assert ctr is not None
            if ctr["status"] != "critique_pending":
                raise ConflictError(
                    "CRITIQUE_NOT_PENDING",
                    f"Contract status is {ctr['status']!r}, expected 'critique_pending'.",
                )
            milestone_id = str(ms_row["milestone_id"])
            conn.execute(
                "UPDATE contracts SET status = 'critiqued', critique_notes = ? WHERE contract_id = ?",
                (notes.strip(), ctr["contract_id"]),
            )
            q_codes = self._insert_plan_questions(
                conn, run_id=run_id, milestone_id=milestone_id, questions=questions
            )
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                "UPDATE milestones SET revision = ?, updated_at = ? WHERE milestone_id = ?",
                (new_rev, utc_now(), milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "contract.critiqued",
                milestone_id=milestone_id,
                target_role="human",
                payload={"contract_id": ctr["contract_id"], "question_codes": q_codes},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": ctr["contract_id"],
                "contract_status": "critiqued",
                "question_codes": q_codes,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "contract.critique", caller, payload, op)

    def override_critique(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        mode: str,
        user_instruction: str | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if mode not in {"skip", "force"}:
            raise ValidationError("INVALID_OVERRIDE", f"mode must be 'skip' or 'force', got {mode!r}.")

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "mode": mode,
            "user_instruction": user_instruction,
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "milestone.override_critique",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
                user_instruction=user_instruction,
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"planning", "critique"} or not ms_row["active_contract_id"]:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot override critique while milestone is {ms_row['status']!r}.",
                )
            ctr_id = str(ms_row["active_contract_id"])
            milestone_id = str(ms_row["milestone_id"])
            if mode == "skip":
                conn.execute(
                    "UPDATE contracts SET critique_override = 'skip' WHERE contract_id = ?",
                    (ctr_id,),
                )
                ms_status = "planning"
            else:
                conn.execute(
                    """
                    UPDATE contracts
                    SET critique_override = 'force', critique_required = 1, status = 'critique_pending'
                    WHERE contract_id = ?
                    """,
                    (ctr_id,),
                )
                ms_status = "critique"

            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                "UPDATE milestones SET status = ?, revision = ?, updated_at = ? WHERE milestone_id = ?",
                (ms_status, new_rev, utc_now(), milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "contract.critique_overridden",
                milestone_id=milestone_id,
                target_role="reviewer" if mode == "force" else "human",
                payload={"mode": mode},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": ctr_id,
                "mode": mode,
                "milestone_status": ms_status,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(
            request_id, "milestone.override_critique", caller, payload, op
        )

    def freeze_contract(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        user_instruction: str | None = None,
        answers: dict[str, Any] | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        request_payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "user_instruction": user_instruction,
            "answers": answers or {},
            "expected_revision": expected_revision,
        }
        cached = self.store.lookup_operation(request_id, "contract.freeze", caller, request_payload)
        if cached is not None:
            return cached

        baseline_capture: dict[str, Any] | None = None
        with self.store.read_tx() as conn:
            run_row_r = self._get_run(conn, run_id)
            self._get_milestone(conn, run_id, milestone_ref)
            repo_root = run_row_r["repo_root"]
        if repo_root:
            baseline_capture = capture_tree(self.store, repo_root, scope=run_id)

        payload = request_payload

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "contract.freeze",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
                user_instruction=user_instruction,
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"planning", "critique"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Milestone {ms_row['code']!r} is {ms_row['status']!r}, cannot freeze.",
                )
            if not ms_row["active_contract_id"]:
                raise ConflictError("NO_CONTRACT", "Draft a contract before freezing.")
            ctr = conn.execute(
                "SELECT * FROM contracts WHERE contract_id = ?",
                (ms_row["active_contract_id"],),
            ).fetchone()
            assert ctr is not None
            if (
                int(ctr["critique_required"]) == 1
                and ctr["critique_override"] != "skip"
                and ctr["status"] != "critiqued"
            ):
                raise ConflictError(
                    "CRITIQUE_REQUIRED",
                    "Pre-code critique is required before freezing this contract.",
                    details={"triggers": json.loads(ctr["critique_triggers_json"])},
                )

            milestone_id = str(ms_row["milestone_id"])
            now = utc_now()
            for q_code, val in (answers or {}).items():
                q_row = conn.execute(
                    "SELECT * FROM questions WHERE run_id = ? AND milestone_id = ? AND code = ?",
                    (run_id, milestone_id, q_code),
                ).fetchone()
                if q_row is None:
                    raise NotFoundError("QUESTION_NOT_FOUND", f"Question {q_code!r} not found.")
                if q_row["status"] != "open":
                    raise ConflictError("QUESTION_CLOSED", f"Question {q_code!r} is already closed.")
                if isinstance(val, dict):
                    choice = str(val.get("choice", "")).strip()
                    note = str(val.get("note", "")).strip()
                else:
                    choice = str(val).strip()
                    note = ""
                if not choice:
                    raise ValidationError("INVALID_ANSWER", f"Answer for {q_code!r} must be non-empty.")
                opts = json.loads(q_row["options_json"])
                if opts and choice not in opts:
                    raise ValidationError(
                        "INVALID_ANSWER_CHOICE",
                        f"Answer {choice!r} not in allowed options {opts!r}.",
                    )
                conn.execute(
                    """
                    UPDATE questions
                    SET status = 'answered', answer_choice = ?, answer_note = ?,
                        answered_by = ?, answered_at = ?
                    WHERE question_id = ?
                    """,
                    (choice, note, caller, now, q_row["question_id"]),
                )

            open_qs = conn.execute(
                """
                SELECT code, prompt FROM questions
                WHERE run_id = ? AND milestone_id = ? AND kind = 'plan_decision' AND status = 'open'
                ORDER BY code
                """,
                (run_id, milestone_id),
            ).fetchall()
            if open_qs:
                raise ConflictError(
                    "OPEN_QUESTIONS",
                    "All open plan_decision questions must be answered before freezing.",
                    details={"open_questions": [row["code"] for row in open_qs]},
                )

            conn.execute(
                """
                UPDATE contracts
                SET status = 'frozen', frozen_by = ?, frozen_instruction = ?, frozen_at = ?
                WHERE contract_id = ?
                """,
                (caller, (user_instruction or caller).strip(), now, ctr["contract_id"]),
            )
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                """
                UPDATE milestones
                SET frozen_contract_id = ?, baseline_tree = COALESCE(?, baseline_tree),
                    baseline_ref_json = COALESCE(?, baseline_ref_json),
                    status = 'building', revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (
                    ctr["contract_id"],
                    baseline_capture["tree_sha"] if baseline_capture else None,
                    canonical_json(baseline_capture) if baseline_capture else None,
                    new_rev,
                    now,
                    milestone_id,
                ),
            )
            self._ensure_initial_sessions(conn, run_row, ms_row)
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "contract.frozen",
                milestone_id=milestone_id,
                target_role="builder",
                payload={"contract_id": ctr["contract_id"], "contract_sha256": ctr["contract_sha256"]},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": ctr["contract_id"],
                "contract_sha256": ctr["contract_sha256"],
                "baseline_tree": baseline_capture["tree_sha"] if baseline_capture else ms_row["baseline_tree"],
                "milestone_status": "building",
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "contract.freeze", caller, payload, op)

    def amend_contract(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        summary: str,
        criteria: list[dict[str, Any]],
        boundary_rows: list[dict[str, Any]],
        reason: str,
        checklist: list[str] | None = None,
        verify_cmds: list[str] | None = None,
        user_instruction: str | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (reason or "").strip():
            raise ValidationError("INVALID_AMENDMENT", "Amendment reason must be non-empty.")

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "summary": summary,
            "criteria": criteria,
            "boundary_rows": boundary_rows,
            "reason": reason.strip(),
            "checklist": checklist or [],
            "verify_cmds": verify_cmds or [],
            "user_instruction": user_instruction,
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "contract.amend",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
                user_instruction=user_instruction,
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"building", "changes_requested", "holding_for_user", "escalated"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot amend frozen contract while milestone is {ms_row['status']!r}.",
                )
            if not ms_row["frozen_contract_id"]:
                raise ConflictError("NOT_FROZEN", "Milestone has no frozen contract to amend.")

            (
                norm_criteria,
                norm_rows,
                norm_checklist,
                norm_verify,
                critique_required,
                critique_triggers,
                contract_sha,
            ) = self._validate_contract_inputs(
                conn,
                summary=summary,
                criteria=criteria,
                boundary_rows=boundary_rows,
                checklist=checklist,
                verify_cmds=verify_cmds,
            )
            milestone_id = str(ms_row["milestone_id"])
            conn.execute(
                "UPDATE contracts SET status = 'superseded' WHERE contract_id = ?",
                (ms_row["frozen_contract_id"],),
            )
            next_version = (
                int(
                    conn.execute(
                        "SELECT COALESCE(MAX(version), 0) FROM contracts WHERE milestone_id = ?",
                        (milestone_id,),
                    ).fetchone()[0]
                )
                + 1
            )
            now = utc_now()
            new_ctr_id = self._insert_contract_tree(
                conn,
                milestone_id=milestone_id,
                version=next_version,
                status="frozen",
                summary=summary,
                checklist=norm_checklist,
                verify_cmds=norm_verify,
                critique_required=critique_required,
                critique_triggers=critique_triggers,
                contract_sha=contract_sha,
                criteria=norm_criteria,
                boundary_rows=norm_rows,
                frozen_by=caller,
                frozen_instruction=(user_instruction or caller).strip(),
                frozen_at=now,
                is_post_freeze_amendment=True,
                amendment_reason=reason.strip(),
            )
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                """
                UPDATE milestones
                SET active_contract_id = ?, frozen_contract_id = ?, status = 'building',
                    hold_reason = NULL, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (new_ctr_id, new_ctr_id, new_rev, now, milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "contract.amended",
                milestone_id=milestone_id,
                target_role="builder",
                payload={"contract_id": new_ctr_id, "reason": reason.strip()},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": new_ctr_id,
                "version": next_version,
                "contract_sha256": contract_sha,
                "is_post_freeze_amendment": True,
                "milestone_status": "building",
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "contract.amend", caller, payload, op)

    def submit_round(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        summary: str,
        blocked: bool = False,
        candidate_tree: str | None = None,
        diff_text: str | None = None,
        changed_paths: list[str] | None = None,
        verify_status: str = "not_run",
        verify_log_text: str | None = None,
        fix_gate: dict[str, Any] | None = None,
        capture_git: bool = False,
        run_verify: bool = False,
        fix_check_cmds: dict[str, str] | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (summary or "").strip():
            raise ValidationError("INVALID_SUBMISSION", "Submission summary must be non-empty.")
        if verify_status not in VERIFY_STATUSES:
            raise ValidationError("INVALID_VERIFY_STATUS", f"Invalid verify_status {verify_status!r}.")

        raw_norm_paths = [
            _normalize_path(str(p)) for p in (changed_paths or []) if _normalize_path(str(p))
        ]
        request_payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "summary": summary.strip(),
            "blocked": bool(blocked),
            "candidate_tree": candidate_tree,
            "diff_sha256": sha256_bytes(diff_text.encode("utf-8")) if diff_text is not None else None,
            "changed_paths": raw_norm_paths,
            "verify_status": verify_status,
            "verify_log_sha256": (
                sha256_bytes(verify_log_text.encode("utf-8")) if verify_log_text is not None else None
            ),
            "fix_gate": fix_gate,
            "capture_git": bool(capture_git),
            "run_verify": bool(run_verify),
            "fix_check_cmds": dict(sorted((fix_check_cmds or {}).items())),
            "expected_revision": expected_revision,
        }
        cached = self.store.lookup_operation(request_id, "round.submit", caller, request_payload)
        if cached is not None:
            return cached

        observed_revision: int | None = None
        observed_contract_id: str | None = None

        if not blocked:
            with self.store.read_tx() as conn:
                run_row_r = self._get_run(conn, run_id)
                ms_row_r = self._get_milestone(conn, run_id, milestone_ref)
                authorize(
                    caller,
                    "round.submit",
                    authority_mode=run_row_r["authority_mode"],
                    role_mode=run_row_r["role_mode"],
                )
                self._check_revision(ms_row_r, expected_revision, "Milestone")
                if ms_row_r["status"] not in {"building", "changes_requested"}:
                    raise ConflictError(
                        "INVALID_MILESTONE_STATE",
                        f"Cannot submit while milestone is {ms_row_r['status']!r}.",
                    )
                if not ms_row_r["frozen_contract_id"]:
                    raise ConflictError("NOT_FROZEN", "Milestone must be frozen before submitting.")
                observed_revision = int(ms_row_r["revision"])
                observed_contract_id = str(ms_row_r["frozen_contract_id"])
                ctr_row_r = conn.execute(
                    "SELECT * FROM contracts WHERE contract_id = ?",
                    (observed_contract_id,),
                ).fetchone()
                crit_rows_r = conn.execute(
                    "SELECT criterion_id, kind, boundary_check FROM criteria WHERE contract_id = ?",
                    (observed_contract_id,),
                ).fetchall()
                repo_root_r = run_row_r["repo_root"]
                baseline_tree_r = ms_row_r["baseline_tree"]

            fix_criteria = {
                str(r["criterion_id"]): str(r["boundary_check"])
                for r in crit_rows_r
                if r["kind"] == "fix"
            }
            if fix_check_cmds:
                for cid in fix_check_cmds:
                    if cid not in fix_criteria:
                        raise ValidationError(
                            "INVALID_FIX_CRITERION",
                            f"fix_check_cmds references {cid!r}, which is not a frozen 'fix' criterion.",
                        )

            need_git_ops = bool(capture_git or run_verify or fix_check_cmds or (repo_root_r and fix_criteria))
            repo_info_r: dict[str, str] | None = (
                inspect_repo(repo_root_r) if (repo_root_r and need_git_ops) else None
            )

            if capture_git:
                if not repo_info_r or not baseline_tree_r:
                    raise ConflictError(
                        "BASELINE_MISSING",
                        "capture_git requires run.repo_root and a captured milestone baseline_tree.",
                    )
                cap = capture_tree(self.store, repo_info_r["path"], scope=run_id)
                candidate_tree = str(cap["tree_sha"])
                diff_res = diff_trees(
                    self.store, repo_info_r, baseline_tree_r, candidate_tree, scope=run_id
                )
                diff_text = diff_res["diff_text"]
                changed_paths = diff_res["changed_paths"]

            if run_verify:
                assert ctr_row_r is not None
                v_cmds = json.loads(ctr_row_r["verify_cmds_json"])
                if candidate_tree and repo_info_r:
                    work_dir = (
                        ensure_private_dir(self.store.data_root / "work" / run_id)
                        / f"ver-{new_id()}"
                    )
                    try:
                        export_checkout(
                            self.store,
                            repo_info_r,
                            candidate_tree,
                            work_dir,
                            symlink_deps=True,
                            scope=run_id,
                        )
                        v_res = run_verify_commands(v_cmds, work_dir)
                    finally:
                        shutil.rmtree(work_dir, ignore_errors=True)
                else:
                    cwd_v = Path(repo_info_r["path"]) if repo_info_r else self.store.project_root
                    v_res = run_verify_commands(v_cmds, cwd_v)
                verify_status = str(v_res["status"])
                verify_log_text = str(v_res["log_text"])
                if verify_status == "failed":
                    raise ValidationError(
                        "VERIFY_GATE_FAILED",
                        "Submit verify gate failed; fix verification failures before submitting.",
                        details={"results": v_res["results"], "log_excerpt": verify_log_text[-1000:]},
                    )

            effective_fix_checks: dict[str, str] = {}
            if repo_root_r and fix_criteria:
                effective_fix_checks.update(fix_criteria)
            if fix_check_cmds:
                effective_fix_checks.update(fix_check_cmds)

            if effective_fix_checks:
                if not repo_info_r or not baseline_tree_r or not candidate_tree:
                    raise ValidationError(
                        "FIX_EVIDENCE_REQUIRED",
                        "Fix criteria require Git capture (--capture-git or candidate_tree) against baseline_tree.",
                    )
                fg = run_fix_fail_before_gate(
                    self.store,
                    repo_info_r,
                    baseline_tree_r,
                    candidate_tree,
                    effective_fix_checks,
                    scope=run_id,
                )
                fix_gate = fg
                if fg["overall"] != "passed":
                    raise ValidationError(
                        "FIX_GATE_FAILED",
                        f"Fix fail-before gate did not pass (overall={fg['overall']!r}).",
                        details=fg,
                    )

        # Write blobs strictly BEFORE opening SQLite write transaction.
        diff_sha = self.store.put_blob(diff_text) if diff_text is not None else None
        log_sha = self.store.put_blob(verify_log_text) if verify_log_text is not None else None
        norm_paths = [_normalize_path(str(p)) for p in (changed_paths or []) if _normalize_path(str(p))]

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "round.submit",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"building", "changes_requested"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot submit while milestone is {ms_row['status']!r}.",
                )
            if not ms_row["frozen_contract_id"]:
                raise ConflictError("NOT_FROZEN", "Milestone must be frozen before submitting.")
            if observed_revision is not None and (
                int(ms_row["revision"]) != observed_revision
                or str(ms_row["frozen_contract_id"]) != observed_contract_id
            ):
                raise ConflictError(
                    "CONCURRENT_CONTRACT_CHANGE",
                    "Milestone revision or frozen contract changed while capture/verification ran; re-verify and resubmit.",
                    details={
                        "observed_revision": observed_revision,
                        "current_revision": int(ms_row["revision"]),
                        "observed_contract_id": observed_contract_id,
                        "current_contract_id": str(ms_row["frozen_contract_id"]),
                    },
                )

            deps = json.loads(ms_row["depends_on_json"])
            for dep in deps:
                dep_row = conn.execute(
                    "SELECT status FROM milestones WHERE run_id = ? AND code = ?",
                    (run_id, dep),
                ).fetchone()
                if dep_row is None or dep_row["status"] != "approved":
                    raise ConflictError(
                        "DEPENDENCY_NOT_APPROVED",
                        f"Milestone {ms_row['code']!r} cannot submit until dependency {dep!r} is approved.",
                        details={"dependency": dep, "status": dep_row["status"] if dep_row else "missing"},
                    )

            milestone_id = str(ms_row["milestone_id"])
            contract_id = str(ms_row["frozen_contract_id"])
            round_num = int(ms_row["current_round"]) + 1
            round_kind = "blocked" if blocked else ("correction" if int(ms_row["correction_rounds"]) > 0 else "initial")
            evidence_sha = sha256_json(
                {
                    "milestone_id": milestone_id,
                    "contract_id": contract_id,
                    "round_number": round_num,
                    "blocked": bool(blocked),
                    "summary": summary.strip(),
                    "candidate_tree": candidate_tree,
                    "diff_blob_sha256": diff_sha,
                    "changed_paths": norm_paths,
                    "verify_status": verify_status,
                    "verify_log_blob_sha256": log_sha,
                    "fix_gate": fix_gate,
                }
            )
            round_id = new_id("rnd")
            now = utc_now()
            round_status = "blocked" if blocked else "submitted"
            conn.execute(
                """
                INSERT INTO rounds (
                    round_id, milestone_id, contract_id, round_number, kind, status,
                    submitted_by, summary, candidate_tree, diff_blob_sha256,
                    changed_paths_json, verify_status, verify_log_blob_sha256,
                    fix_gate_json, evidence_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    round_id,
                    milestone_id,
                    contract_id,
                    round_num,
                    round_kind,
                    round_status,
                    caller,
                    summary.strip(),
                    candidate_tree,
                    diff_sha,
                    canonical_json(norm_paths),
                    verify_status,
                    log_sha,
                    canonical_json(fix_gate) if fix_gate is not None else None,
                    evidence_sha,
                    now,
                ),
            )

            new_rev = int(ms_row["revision"]) + 1
            question_code: str | None = None
            if blocked:
                ms_status = "holding_for_user"
                hold_reason = "blocked_submission"
                question_code = self._next_question_code(conn, run_id)
                conn.execute(
                    """
                    INSERT INTO questions (
                        question_id, run_id, milestone_id, code, kind, finding_id,
                        limitation_id, prompt, proposed_default, options_json,
                        status, created_at
                    ) VALUES (?, ?, ?, ?, 'blocked_escalation', NULL, NULL, ?, 'resume', ?, 'open', ?)
                    """,
                    (
                        new_id("q"),
                        run_id,
                        milestone_id,
                        question_code,
                        f"Builder reported blocker in {ms_row['code']} round {round_num}: {summary.strip()}",
                        canonical_json(["resume", "cancel"]),
                        now,
                    ),
                )
                event_type = "round.blocked"
                target_role = "human"
            else:
                ms_status = "submitted"
                hold_reason = None
                event_type = "round.submitted"
                target_role = "reviewer"

            conn.execute(
                """
                UPDATE milestones
                SET current_round = ?, status = ?, hold_reason = ?, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (round_num, ms_status, hold_reason, new_rev, now, milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                event_type,
                milestone_id=milestone_id,
                target_role=target_role,
                payload={
                    "round_id": round_id,
                    "round_number": round_num,
                    "evidence_sha256": evidence_sha,
                    "question_code": question_code,
                },
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "round_id": round_id,
                "round_number": round_num,
                "round_kind": round_kind,
                "evidence_sha256": evidence_sha,
                "milestone_status": ms_status,
                "question_code": question_code,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "round.submit", caller, request_payload, op)

    def decide_round(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        verdict: str,
        summary: str,
        probe_note: str | None = None,
        findings: list[dict[str, Any]] | None = None,
        evidence_sha256: str | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if verdict not in {"approve", "changes_requested", "holding_for_user"}:
            raise ValidationError(
                "INVALID_VERDICT",
                f"verdict must be approve, changes_requested, or holding_for_user; got {verdict!r}.",
            )
        if not (summary or "").strip():
            raise ValidationError("INVALID_VERDICT", "Verdict summary must be non-empty.")
        if verdict in {"approve", "changes_requested"} and not (probe_note or "").strip():
            raise ValidationError(
                "PROBE_NOTE_REQUIRED",
                "Verdicts 'approve' and 'changes_requested' require a non-empty probe_note.",
            )

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "verdict": verdict,
            "summary": summary.strip(),
            "probe_note": (probe_note or "").strip() or None,
            "findings": findings or [],
            "evidence_sha256": evidence_sha256,
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "round.decide",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] != "submitted":
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot decide milestone while status is {ms_row['status']!r}; expected 'submitted'.",
                )
            milestone_id = str(ms_row["milestone_id"])
            rnd = conn.execute(
                "SELECT * FROM rounds WHERE milestone_id = ? AND round_number = ?",
                (milestone_id, int(ms_row["current_round"])),
            ).fetchone()
            if rnd is None or rnd["status"] != "submitted":
                raise ConflictError("ROUND_NOT_SUBMITTED", "Latest round is not in 'submitted' state.")
            if evidence_sha256 is not None and evidence_sha256 != rnd["evidence_sha256"]:
                raise ConflictError(
                    "EVIDENCE_MISMATCH",
                    f"Stale evidence_sha256 {evidence_sha256!r}; latest round has {rnd['evidence_sha256']!r}.",
                )

            criteria_rows = conn.execute(
                "SELECT * FROM criteria WHERE contract_id = ?", (rnd["contract_id"],)
            ).fetchall()
            criteria_map = {row["criterion_id"]: row for row in criteria_rows}
            lim_rows = conn.execute(
                "SELECT * FROM accepted_limitations WHERE status = 'active'"
            ).fetchall()
            active_lims = [
                {
                    "limitation_id": r["limitation_id"],
                    "paths": json.loads(r["paths_json"]),
                    "failure_signature": r["failure_signature"],
                    "statement": r["statement"],
                }
                for r in lim_rows
            ]

            round_id = str(rnd["round_id"])
            now = utc_now()
            created_findings: list[dict[str, Any]] = []
            blocking_defects = 0
            holding_questions: list[str] = []
            demoted_findings: list[str] = []

            for raw_f in findings or []:
                bucket = str(raw_f.get("bucket", "")).strip()
                if bucket not in {"in_scope_defect", "holding_question", "queued_note"}:
                    raise ValidationError("INVALID_FINDING", f"Invalid finding bucket {bucket!r}.")
                f_code = str(raw_f.get("code") or "").strip() or self._next_finding_code(conn, round_id)
                title = str(raw_f.get("title", "")).strip()
                obs = str(raw_f.get("observation", "")).strip()
                if not title or not obs:
                    raise ValidationError("INVALID_FINDING", f"Finding {f_code!r} needs title and observation.")
                f_paths = [_normalize_path(str(p)) for p in (raw_f.get("paths") or []) if _normalize_path(str(p))]
                baseline_repro = bool(raw_f.get("baseline_reproduced", False))
                crit_id = str(raw_f.get("criterion_id") or "").strip() or None
                lim_id = str(raw_f.get("limitation_id") or "").strip() or None
                res_note: str | None = None

                if bucket == "in_scope_defect":
                    if not crit_id or crit_id not in criteria_map:
                        raise ValidationError(
                            "INVALID_CRITERION",
                            f"in_scope_defect {f_code!r} must cite a valid frozen criterion_id.",
                        )
                    crit = criteria_map[crit_id]
                    superseded_id = crit["supersedes_limitation_id"]

                    # Enforce active Accepted Limitations bar
                    matched_lim_ids: list[str] = []
                    if lim_id:
                        if any(l["limitation_id"] == lim_id for l in active_lims):
                            matched_lim_ids.append(lim_id)
                    text_blob = f"{title} {obs}".lower()
                    for lim in active_lims:
                        sig = (lim["failure_signature"] or "").strip().lower()
                        if not sig or sig not in text_blob:
                            continue
                        if not f_paths or any(
                            _paths_intersect(lp, fp) for lp in lim["paths"] for fp in f_paths
                        ):
                            matched_lim_ids.append(lim["limitation_id"])
                    for barred_id in matched_lim_ids:
                        if superseded_id != barred_id:
                            raise ValidationError(
                                "LIMITATION_BARRED",
                                f"Finding {f_code!r} matches active limitation {barred_id!r} which criterion {crit_id!r} does not supersede.",
                                details={"finding_code": f_code, "limitation_id": barred_id},
                            )

                    # Baseline anti-laundering rule
                    if baseline_repro and crit["kind"] != "fix":
                        bucket = "queued_note"
                        f_status = "queued"
                        res_note = "Demoted from in_scope_defect: baseline_reproduced on non-fix criterion."
                        demoted_findings.append(f_code)
                    else:
                        f_status = "open"
                        blocking_defects += 1
                elif bucket == "holding_question":
                    f_status = "open"
                else:
                    f_status = "queued"

                finding_id = new_id("fnd")
                conn.execute(
                    """
                    INSERT INTO findings (
                        finding_id, round_id, milestone_id, code, bucket, criterion_id,
                        title, observation, paths_json, baseline_reproduced, limitation_id,
                        status, resolution_note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        finding_id,
                        round_id,
                        milestone_id,
                        f_code,
                        bucket,
                        crit_id,
                        title,
                        obs,
                        canonical_json(f_paths),
                        1 if baseline_repro else 0,
                        lim_id,
                        f_status,
                        res_note,
                        now,
                        now,
                    ),
                )
                if bucket == "holding_question":
                    q_code = self._next_question_code(conn, run_id)
                    opts = [str(o).strip() for o in (raw_f.get("options") or []) if str(o).strip()]
                    conn.execute(
                        """
                        INSERT INTO questions (
                            question_id, run_id, milestone_id, code, kind, finding_id,
                            limitation_id, prompt, proposed_default, options_json,
                            status, created_at
                        ) VALUES (?, ?, ?, ?, 'holding_question', ?, NULL, ?, ?, ?, 'open', ?)
                        """,
                        (
                            new_id("q"),
                            run_id,
                            milestone_id,
                            q_code,
                            finding_id,
                            f"{title}: {obs}",
                            str(raw_f.get("proposed_default")).strip()
                            if raw_f.get("proposed_default")
                            else None,
                            canonical_json(opts),
                            now,
                        ),
                    )
                    holding_questions.append(q_code)
                created_findings.append(
                    {"code": f_code, "bucket": bucket, "status": f_status}
                )

            correction_rounds = int(ms_row["correction_rounds"])
            max_rounds = int(ms_row["max_correction_rounds"])
            final_verdict = verdict
            escalation_q: str | None = None

            if verdict == "approve":
                if blocking_defects > 0 or holding_questions:
                    raise ValidationError(
                        "VERDICT_CONFLICT",
                        "Cannot approve when blocking defects or holding questions remain.",
                    )
                fix_ids = {cid for cid, cr in criteria_map.items() if cr["kind"] == "fix"}
                fg_raw = rnd["fix_gate_json"]
                fg_obj = json.loads(fg_raw) if fg_raw else None
                if fix_ids and run_row["repo_root"]:
                    passed_checks = {
                        str(chk.get("criterion_id"))
                        for chk in ((fg_obj or {}).get("checks") or [])
                        if chk.get("status") == "passed"
                    }
                    missing = sorted(fix_ids - passed_checks)
                    if not isinstance(fg_obj, dict) or fg_obj.get("overall") != "passed" or missing:
                        raise ConflictError(
                            "FIX_EVIDENCE_MISSING",
                            "Cannot approve a Git-backed fix milestone without passing fail-before/pass-after evidence for every frozen fix criterion.",
                            details={"missing_fix_criteria": missing, "fix_gate": fg_obj},
                        )
                elif isinstance(fg_obj, dict) and fg_obj.get("overall") not in {"passed", "skipped", None}:
                    raise ConflictError(
                        "FIX_EVIDENCE_MISSING",
                        f"Cannot approve round with non-passing fix gate (overall={fg_obj.get('overall')!r}).",
                        details={"fix_gate": fg_obj},
                    )
                round_status = "approved"
                ms_status = "approved"
                hold_reason = None
                event_type = "round.approved"
                target_role = "planner"
            elif verdict == "holding_for_user":
                if not holding_questions:
                    raise ValidationError(
                        "VERDICT_CONFLICT",
                        "Verdict 'holding_for_user' requires at least one holding_question finding.",
                    )
                round_status = "holding_for_user"
                ms_status = "holding_for_user"
                hold_reason = "holding_question"
                event_type = "round.holding_for_user"
                target_role = "human"
            else:
                if blocking_defects == 0:
                    raise ValidationError(
                        "NO_BLOCKING_DEFECTS",
                        "Verdict 'changes_requested' requires at least one non-demoted in_scope_defect.",
                        details={"demoted_findings": demoted_findings},
                    )
                correction_rounds += 1
                if correction_rounds > max_rounds:
                    final_verdict = "escalated"
                    round_status = "escalated"
                    ms_status = "escalated"
                    hold_reason = "round_cap_exceeded"
                    escalation_q = self._next_question_code(conn, run_id)
                    conn.execute(
                        """
                        INSERT INTO questions (
                            question_id, run_id, milestone_id, code, kind, finding_id,
                            limitation_id, prompt, proposed_default, options_json,
                            status, created_at
                        ) VALUES (?, ?, ?, ?, 'round_cap_escalation', NULL, NULL, ?, 'grant_round', ?, 'open', ?)
                        """,
                        (
                            new_id("q"),
                            run_id,
                            milestone_id,
                            escalation_q,
                            f"Correction round cap ({max_rounds}) exceeded on {ms_row['code']}: {summary.strip()}",
                            canonical_json(["grant_round", "accept_as_is", "cancel"]),
                            now,
                        ),
                    )
                    event_type = "milestone.escalated"
                    target_role = "human"
                else:
                    round_status = "changes_requested"
                    ms_status = "changes_requested"
                    hold_reason = None
                    event_type = "round.changes_requested"
                    target_role = "builder"

            conn.execute(
                """
                UPDATE rounds
                SET status = ?, verdict = ?, verdict_by = ?, verdict_summary = ?,
                    probe_note = ?, decided_at = ?
                WHERE round_id = ?
                """,
                (
                    round_status,
                    final_verdict,
                    caller,
                    summary.strip(),
                    (probe_note or "").strip() or None,
                    now,
                    round_id,
                ),
            )
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                """
                UPDATE milestones
                SET status = ?, correction_rounds = ?, hold_reason = ?, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (ms_status, correction_rounds, hold_reason, new_rev, now, milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                event_type,
                milestone_id=milestone_id,
                target_role=target_role,
                payload={
                    "round_id": round_id,
                    "verdict": final_verdict,
                    "correction_rounds": correction_rounds,
                    "question_codes": holding_questions + ([escalation_q] if escalation_q else []),
                },
            )
            run_ready = self._maybe_emit_ready_to_finish(conn, run_id) if ms_status == "approved" else False
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "round_id": round_id,
                "verdict": final_verdict,
                "milestone_status": ms_status,
                "correction_rounds": correction_rounds,
                "findings": created_findings,
                "demoted_findings": demoted_findings,
                "question_codes": holding_questions + ([escalation_q] if escalation_q else []),
                "run_ready_to_finish": run_ready,
                "revision": new_rev,
                "event_id": event_id,
            }

        result = self.store.run_idempotent(request_id, "round.decide", caller, payload, op)
        if self.feedback_state_dir is not None:
            from .feedback import record_decision_feedback

            with self.store.read_tx() as conn:
                ms_info = self._get_milestone(conn, run_id, milestone_ref)
                b_model = ms_info["builder_model"]
                r_model = ms_info["reviewer_model"]
                m_code = str(ms_info["code"])
            record_decision_feedback(
                run_id,
                m_code,
                b_model,
                r_model,
                result,
                state_dir=self.feedback_state_dir,
            )
        return result

    def dispute_finding(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        finding_code: str,
        *,
        limitation_id: str,
        note: str = "",
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "finding_code": finding_code,
            "limitation_id": limitation_id,
            "note": note.strip(),
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "finding.dispute",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"changes_requested", "building"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot dispute finding while milestone is {ms_row['status']!r}.",
                )
            milestone_id = str(ms_row["milestone_id"])
            rnd = conn.execute(
                "SELECT * FROM rounds WHERE milestone_id = ? AND round_number = ?",
                (milestone_id, int(ms_row["current_round"])),
            ).fetchone()
            if rnd is None:
                raise NotFoundError("ROUND_NOT_FOUND", "No round found to dispute.")
            fnd = conn.execute(
                "SELECT * FROM findings WHERE round_id = ? AND code = ?",
                (rnd["round_id"], finding_code),
            ).fetchone()
            if fnd is None:
                raise NotFoundError("FINDING_NOT_FOUND", f"Finding {finding_code!r} not found.")
            if fnd["bucket"] != "in_scope_defect" or fnd["status"] not in {"open", "carried_regression"}:
                raise ConflictError(
                    "FINDING_NOT_DISPUTABLE",
                    f"Finding {finding_code!r} has status {fnd['status']!r} and cannot be disputed.",
                )
            lim = conn.execute(
                "SELECT * FROM accepted_limitations WHERE limitation_id = ?",
                (limitation_id,),
            ).fetchone()
            if lim is None or lim["status"] != "active":
                raise ValidationError(
                    "INVALID_LIMITATION",
                    f"Limitation {limitation_id!r} does not exist or is retired.",
                )

            now = utc_now()
            conn.execute(
                """
                UPDATE findings
                SET status = 'disputed', limitation_id = ?, resolution_note = ?, updated_at = ?
                WHERE finding_id = ?
                """,
                (limitation_id, note.strip() or f"Disputed under {limitation_id}", now, fnd["finding_id"]),
            )
            q_code = self._next_question_code(conn, run_id)
            conn.execute(
                """
                INSERT INTO questions (
                    question_id, run_id, milestone_id, code, kind, finding_id,
                    limitation_id, prompt, proposed_default, options_json,
                    status, created_at
                ) VALUES (?, ?, ?, ?, 'dispute_limitation', ?, ?, ?, 'covered', ?, 'open', ?)
                """,
                (
                    new_id("q"),
                    run_id,
                    milestone_id,
                    q_code,
                    fnd["finding_id"],
                    limitation_id,
                    f"Builder disputes {finding_code} ({fnd['title']}) under {limitation_id} ({lim['statement']}): {note.strip()}",
                    canonical_json(["covered", "not_covered", "retire_limitation"]),
                    now,
                ),
            )
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                """
                UPDATE milestones
                SET status = 'holding_for_user', hold_reason = 'dispute_limitation',
                    revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (new_rev, now, milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "finding.disputed",
                milestone_id=milestone_id,
                target_role="human",
                payload={
                    "finding_code": finding_code,
                    "limitation_id": limitation_id,
                    "question_code": q_code,
                },
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "finding_code": finding_code,
                "limitation_id": limitation_id,
                "question_code": q_code,
                "milestone_status": "holding_for_user",
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "finding.dispute", caller, payload, op)

    def answer_question(
        self,
        caller: str,
        run_id: str,
        question_code: str,
        *,
        choice: str,
        note: str = "",
        user_instruction: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (choice or "").strip():
            raise ValidationError("INVALID_ANSWER", "Answer choice must be non-empty.")

        payload = {
            "run_id": run_id,
            "question_code": question_code,
            "choice": choice.strip(),
            "note": note.strip(),
            "user_instruction": user_instruction,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            authorize(
                caller,
                "question.answer",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
                user_instruction=user_instruction,
            )
            q_row = conn.execute(
                "SELECT * FROM questions WHERE run_id = ? AND code = ?",
                (run_id, question_code),
            ).fetchone()
            if q_row is None:
                raise NotFoundError("QUESTION_NOT_FOUND", f"Question {question_code!r} not found.")
            if q_row["status"] != "open":
                raise ConflictError("QUESTION_CLOSED", f"Question {question_code!r} is {q_row['status']!r}.")

            clean_choice = choice.strip()
            opts = json.loads(q_row["options_json"])
            if opts and clean_choice not in opts:
                raise ValidationError(
                    "INVALID_ANSWER_CHOICE",
                    f"Choice {clean_choice!r} not in allowed options {opts!r}.",
                )

            now = utc_now()
            conn.execute(
                """
                UPDATE questions
                SET status = 'answered', answer_choice = ?, answer_note = ?,
                    answered_by = ?, answered_at = ?
                WHERE question_id = ?
                """,
                (clean_choice, note.strip(), caller, now, q_row["question_id"]),
            )

            milestone_id = q_row["milestone_id"]
            ms_status: str | None = None
            new_rev: int | None = None
            retired_limitation: str | None = None
            run_ready = False

            if milestone_id is not None:
                ms_row = conn.execute(
                    "SELECT * FROM milestones WHERE milestone_id = ?", (milestone_id,)
                ).fetchone()
                assert ms_row is not None
                ms_status = str(ms_row["status"])
                new_rev = int(ms_row["revision"]) + 1
                max_corr = int(ms_row["max_correction_rounds"])
                hold_reason = ms_row["hold_reason"]

                other_open = conn.execute(
                    "SELECT 1 FROM questions WHERE run_id = ? AND milestone_id = ? AND status = 'open' LIMIT 1",
                    (run_id, milestone_id),
                ).fetchone()
                rnd = conn.execute(
                    "SELECT * FROM rounds WHERE milestone_id = ? AND round_number = ?",
                    (milestone_id, int(ms_row["current_round"])),
                ).fetchone()

                q_kind = q_row["kind"]
                if q_kind == "dispute_limitation":
                    fnd = conn.execute(
                        "SELECT * FROM findings WHERE finding_id = ?", (q_row["finding_id"],)
                    ).fetchone()
                    assert fnd is not None and rnd is not None
                    if clean_choice == "covered":
                        conn.execute(
                            """
                            UPDATE findings
                            SET status = 'dropped_covered', resolution_note = ?, updated_at = ?
                            WHERE finding_id = ?
                            """,
                            (note.strip() or "Covered by accepted limitation", now, fnd["finding_id"]),
                        )
                        remaining_defects = conn.execute(
                            """
                            SELECT 1 FROM findings
                            WHERE round_id = ? AND bucket = 'in_scope_defect'
                              AND status IN ('open', 'carried_regression', 'disputed')
                            LIMIT 1
                            """,
                            (rnd["round_id"],),
                        ).fetchone()
                        if remaining_defects is None and other_open is None:
                            conn.execute(
                                """
                                UPDATE rounds SET status = 'approved', verdict = 'approve', decided_at = ?
                                WHERE round_id = ?
                                """,
                                (now, rnd["round_id"]),
                            )
                            ms_status = "approved"
                            hold_reason = None
                        elif other_open is None:
                            conn.execute(
                                "UPDATE rounds SET status = 'changes_requested' WHERE round_id = ?",
                                (rnd["round_id"],),
                            )
                            ms_status = "changes_requested"
                            hold_reason = None
                    elif clean_choice in {"not_covered", "retire_limitation"}:
                        if clean_choice == "retire_limitation" and q_row["limitation_id"]:
                            retired_limitation = str(q_row["limitation_id"])
                            conn.execute(
                                """
                                UPDATE accepted_limitations
                                SET status = 'retired', retired_by = ?, retired_reason = ?,
                                    retired_at = ?, revision = revision + 1
                                WHERE limitation_id = ?
                                """,
                                (
                                    caller,
                                    note.strip() or "Retired during finding dispute",
                                    now,
                                    retired_limitation,
                                ),
                            )
                        conn.execute(
                            """
                            UPDATE findings
                            SET status = 'open', limitation_id = NULL, resolution_note = ?, updated_at = ?
                            WHERE finding_id = ?
                            """,
                            (note.strip() or f"Dispute resolved: {clean_choice}", now, fnd["finding_id"]),
                        )
                        if other_open is None:
                            conn.execute(
                                "UPDATE rounds SET status = 'changes_requested' WHERE round_id = ?",
                                (rnd["round_id"],),
                            )
                            ms_status = "changes_requested"
                            hold_reason = None

                elif q_kind == "holding_question":
                    if q_row["finding_id"]:
                        conn.execute(
                            """
                            UPDATE findings SET status = 'resolved', resolution_note = ?, updated_at = ?
                            WHERE finding_id = ?
                            """,
                            (f"{clean_choice}: {note.strip()}".strip(": "), now, q_row["finding_id"]),
                        )
                    if other_open is None:
                        open_defects = (
                            conn.execute(
                                """
                                SELECT 1 FROM findings
                                WHERE round_id = ? AND bucket = 'in_scope_defect'
                                  AND status IN ('open', 'carried_regression', 'disputed')
                                LIMIT 1
                                """,
                                (rnd["round_id"],),
                            ).fetchone()
                            if rnd is not None
                            else None
                        )
                        if clean_choice == "approve" and rnd is not None and open_defects is None:
                            conn.execute(
                                """
                                UPDATE rounds SET status = 'approved', verdict = 'approve', decided_at = ?
                                WHERE round_id = ?
                                """,
                                (now, rnd["round_id"]),
                            )
                            ms_status = "approved"
                        else:
                            ms_status = "building"
                        hold_reason = None

                elif q_kind == "blocked_escalation":
                    if clean_choice == "resume":
                        ms_status = "building"
                        hold_reason = None
                    elif clean_choice == "cancel":
                        ms_status = "cancelled"
                        hold_reason = "cancelled_by_human"
                        if rnd is not None:
                            conn.execute(
                                "UPDATE rounds SET status = 'cancelled', decided_at = ? WHERE round_id = ?",
                                (now, rnd["round_id"]),
                            )

                elif q_kind == "round_cap_escalation":
                    if clean_choice == "grant_round":
                        max_corr += 1
                        ms_status = "changes_requested"
                        hold_reason = None
                        if rnd is not None:
                            conn.execute(
                                "UPDATE rounds SET status = 'changes_requested' WHERE round_id = ?",
                                (rnd["round_id"],),
                            )
                    elif clean_choice == "accept_as_is":
                        ms_status = "approved"
                        hold_reason = None
                        if rnd is not None:
                            conn.execute(
                                """
                                UPDATE rounds SET status = 'approved', verdict = 'approve', decided_at = ?
                                WHERE round_id = ?
                                """,
                                (now, rnd["round_id"]),
                            )
                    elif clean_choice == "cancel":
                        ms_status = "cancelled"
                        hold_reason = "cancelled_by_human"
                        if rnd is not None:
                            conn.execute(
                                "UPDATE rounds SET status = 'cancelled', decided_at = ? WHERE round_id = ?",
                                (now, rnd["round_id"]),
                            )

                conn.execute(
                    """
                    UPDATE milestones
                    SET status = ?, max_correction_rounds = ?, hold_reason = ?,
                        revision = ?, updated_at = ?
                    WHERE milestone_id = ?
                    """,
                    (ms_status, max_corr, hold_reason, new_rev, now, milestone_id),
                )
                if ms_status == "approved":
                    run_ready = self._maybe_emit_ready_to_finish(conn, run_id)

            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "question.answered",
                milestone_id=milestone_id,
                target_role="builder" if ms_status in {"building", "changes_requested"} else "planner",
                payload={
                    "question_code": question_code,
                    "choice": clean_choice,
                    "milestone_status": ms_status,
                    "retired_limitation": retired_limitation,
                },
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "question_code": question_code,
                "choice": clean_choice,
                "milestone_status": ms_status,
                "retired_limitation": retired_limitation,
                "run_ready_to_finish": run_ready,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "question.answer", caller, payload, op)

    def add_limitation(
        self,
        caller: str,
        *,
        statement: str,
        paths: list[str],
        rationale: str,
        failure_signature: str = "",
        user_instruction: str | None = None,
        authority_mode: str = "planner-proxy",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(
            caller,
            "limitation.add",
            authority_mode=authority_mode,
            user_instruction=user_instruction,
        )
        clean_stmt = (statement or "").strip()
        clean_rat = (rationale or "").strip()
        norm_paths = [_normalize_path(str(p)) for p in paths if _normalize_path(str(p))]
        if not clean_stmt or not clean_rat or not norm_paths:
            raise ValidationError(
                "INVALID_LIMITATION",
                "Limitation requires non-empty statement, rationale, and at least one path.",
            )

        payload = {
            "statement": clean_stmt,
            "paths": norm_paths,
            "rationale": clean_rat,
            "failure_signature": failure_signature.strip(),
            "user_instruction": user_instruction,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            lim_id = self._next_limitation_id(conn)
            now = utc_now()
            conn.execute(
                """
                INSERT INTO accepted_limitations (
                    limitation_id, statement, paths_json, failure_signature, rationale,
                    accepted_by, accepted_instruction, accepted_at, status, revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 1)
                """,
                (
                    lim_id,
                    clean_stmt,
                    canonical_json(norm_paths),
                    failure_signature.strip(),
                    clean_rat,
                    caller,
                    (user_instruction or caller).strip(),
                    now,
                ),
            )
            event_id = self.store.emit_event(
                conn,
                "limitation",
                lim_id,
                "limitation.added",
                payload={"limitation_id": lim_id, "paths": norm_paths},
            )
            return {
                "limitation_id": lim_id,
                "status": "active",
                "paths": norm_paths,
                "failure_signature": failure_signature.strip(),
                "revision": 1,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "limitation.add", caller, payload, op)

    def retire_limitation(
        self,
        caller: str,
        limitation_id: str,
        *,
        reason: str,
        user_instruction: str | None = None,
        authority_mode: str = "planner-proxy",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(
            caller,
            "limitation.retire",
            authority_mode=authority_mode,
            user_instruction=user_instruction,
        )
        if not (reason or "").strip():
            raise ValidationError("INVALID_LIMITATION", "Retirement reason must be non-empty.")

        payload = {
            "limitation_id": limitation_id,
            "reason": reason.strip(),
            "user_instruction": user_instruction,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM accepted_limitations WHERE limitation_id = ?",
                (limitation_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("LIMITATION_NOT_FOUND", f"Limitation {limitation_id!r} not found.")
            if row["status"] != "active":
                raise ConflictError("LIMITATION_ALREADY_RETIRED", f"Limitation {limitation_id!r} is already retired.")
            now = utc_now()
            new_rev = int(row["revision"]) + 1
            conn.execute(
                """
                UPDATE accepted_limitations
                SET status = 'retired', retired_by = ?, retired_reason = ?,
                    retired_at = ?, revision = ?
                WHERE limitation_id = ?
                """,
                (caller, reason.strip(), now, new_rev, limitation_id),
            )
            event_id = self.store.emit_event(
                conn,
                "limitation",
                limitation_id,
                "limitation.retired",
                payload={"limitation_id": limitation_id, "reason": reason.strip()},
            )
            return {
                "limitation_id": limitation_id,
                "status": "retired",
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "limitation.retire", caller, payload, op)

    def reassign_milestone(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        builder_harness: str | None = None,
        builder_model: str | None = None,
        reviewer_harness: str | None = None,
        reviewer_model: str | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not any([builder_harness, builder_model, reviewer_harness, reviewer_model]):
            raise ValidationError("INVALID_REASSIGN", "Specify at least one harness or model to reassign.")

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "builder_harness": builder_harness,
            "builder_model": builder_model,
            "reviewer_harness": reviewer_harness,
            "reviewer_model": reviewer_model,
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "milestone.reassign",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] in {"approved", "cancelled"}:
                raise ConflictError(
                    "MILESTONE_TERMINAL",
                    f"Cannot reassign terminal milestone ({ms_row['status']!r}).",
                )
            if (builder_harness or builder_model) and (
                ms_row["frozen_contract_id"] is not None
                or ms_row["status"] not in {"planning", "critique"}
            ):
                raise ConflictError(
                    "USE_HANDOFF",
                    "Builder cannot be reassigned after freeze; use `milestone handoff` instead.",
                )

            new_bh = builder_harness or ms_row["builder_harness"]
            new_bm = builder_model or ms_row["builder_model"]
            new_rh = reviewer_harness or ms_row["reviewer_harness"]
            new_rm = reviewer_model or ms_row["reviewer_model"]
            new_rev = int(ms_row["revision"]) + 1
            milestone_id = str(ms_row["milestone_id"])
            conn.execute(
                """
                UPDATE milestones
                SET builder_harness = ?, builder_model = ?, reviewer_harness = ?,
                    reviewer_model = ?, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (new_bh, new_bm, new_rh, new_rm, new_rev, utc_now(), milestone_id),
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "milestone.reassigned",
                milestone_id=milestone_id,
                target_role="planner",
                payload={
                    "builder_harness": new_bh,
                    "builder_model": new_bm,
                    "reviewer_harness": new_rh,
                    "reviewer_model": new_rm,
                },
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "builder_harness": new_bh,
                "builder_model": new_bm,
                "reviewer_harness": new_rh,
                "reviewer_model": new_rm,
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "milestone.reassign", caller, payload, op)

    def handoff_milestone(
        self,
        caller: str,
        run_id: str,
        milestone_ref: str,
        *,
        role: str,
        harness: str,
        model: str,
        reason: str,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if role not in {"builder", "reviewer"}:
            raise ValidationError("INVALID_HANDOFF", f"role must be 'builder' or 'reviewer', got {role!r}.")
        if not (harness or "").strip() or not (model or "").strip() or not (reason or "").strip():
            raise ValidationError("INVALID_HANDOFF", "harness, model, and reason must be non-empty.")

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "role": role,
            "harness": harness.strip(),
            "model": model.strip(),
            "reason": reason.strip(),
            "expected_revision": expected_revision,
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "milestone.handoff",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] in {"approved", "cancelled"}:
                raise ConflictError(
                    "MILESTONE_TERMINAL",
                    f"Cannot hand off terminal milestone ({ms_row['status']!r}).",
                )

            milestone_id = str(ms_row["milestone_id"])
            now = utc_now()
            conn.execute(
                """
                UPDATE sessions
                SET status = 'retired', retired_reason = ?, updated_at = ?, closed_at = ?
                WHERE workflow_kind = 'run' AND milestone_id = ? AND role = ?
                  AND status IN ('pending', 'active', 'idle')
                """,
                (reason.strip(), now, now, milestone_id, role),
            )
            max_gen = int(
                conn.execute(
                    """
                    SELECT COALESCE(MAX(generation), 0) FROM sessions
                    WHERE workflow_kind = 'run' AND milestone_id = ? AND role = ?
                    """,
                    (milestone_id, role),
                ).fetchone()[0]
            )
            new_session_id = new_id("ses")
            new_gen = max_gen + 1
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, milestone_id, role,
                    agent_name, harness, model, generation, status, created_at, updated_at
                ) VALUES (?, 'run', ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    new_session_id,
                    run_id,
                    milestone_id,
                    role,
                    normalize_herdr_name(f"{ms_row['code']}-{role}-g{new_gen}"),
                    harness.strip(),
                    model.strip(),
                    new_gen,
                    now,
                    now,
                ),
            )

            new_rev = int(ms_row["revision"]) + 1
            if role == "builder":
                conn.execute(
                    """
                    UPDATE milestones
                    SET builder_harness = ?, builder_model = ?, revision = ?, updated_at = ?
                    WHERE milestone_id = ?
                    """,
                    (harness.strip(), model.strip(), new_rev, now, milestone_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE milestones
                    SET reviewer_harness = ?, reviewer_model = ?, revision = ?, updated_at = ?
                    WHERE milestone_id = ?
                    """,
                    (harness.strip(), model.strip(), new_rev, now, milestone_id),
                )

            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "milestone.handed_off",
                milestone_id=milestone_id,
                target_role=role,
                payload={
                    "role": role,
                    "session_id": new_session_id,
                    "generation": new_gen,
                    "harness": harness.strip(),
                    "model": model.strip(),
                    "reason": reason.strip(),
                },
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "role": role,
                "session_id": new_session_id,
                "generation": new_gen,
                "harness": harness.strip(),
                "model": model.strip(),
                "frozen_contract_id": ms_row["frozen_contract_id"],
                "revision": new_rev,
                "event_id": event_id,
            }

        return self.store.run_idempotent(request_id, "milestone.handoff", caller, payload, op)

    def finish_run(
        self,
        caller: str,
        run_id: str,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload = {"run_id": run_id}

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            authorize(
                caller,
                "run.finish",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            if run_row["status"] != "active":
                raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is {run_row['status']!r}.")
            unready = conn.execute(
                """
                SELECT code, status FROM milestones
                WHERE run_id = ? AND status NOT IN ('approved', 'cancelled')
                ORDER BY seq
                """,
                (run_id,),
            ).fetchall()
            if unready:
                raise ConflictError(
                    "MILESTONES_INCOMPLETE",
                    "All milestones must be approved or cancelled before finishing run.",
                    details={"pending": [{"code": r["code"], "status": r["status"]} for r in unready]},
                )

            queued_rows = conn.execute(
                """
                SELECT f.code, f.title, f.observation, m.code AS milestone_code
                FROM findings f
                JOIN milestones m ON m.milestone_id = f.milestone_id
                WHERE m.run_id = ? AND f.status = 'queued'
                ORDER BY m.seq, f.created_at
                """,
                (run_id,),
            ).fetchall()
            queued = [
                {
                    "milestone": r["milestone_code"],
                    "code": r["code"],
                    "title": r["title"],
                    "observation": r["observation"],
                }
                for r in queued_rows
            ]

            now = utc_now()
            new_rev = int(run_row["revision"]) + 1
            conn.execute(
                """
                UPDATE runs SET status = 'completed', revision = ?, updated_at = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (new_rev, now, now, run_id),
            )
            self._close_run_sessions(conn, run_id, "run.finished")
            event_id = self.store.emit_event(conn, "run", run_id, "run.finished", payload={"queued": len(queued)})
            return {
                "run_id": run_id,
                "status": "completed",
                "queued_findings": queued,
                "revision": new_rev,
                "event_id": event_id,
            }

        res = self.store.run_idempotent(request_id, "run.finish", caller, payload, op)
        res["cleanup"] = cleanup_run_workdirs(self.store.data_root, run_id)
        return res

    def cancel_run(
        self,
        caller: str,
        run_id: str,
        *,
        reason: str = "",
        user_instruction: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload = {"run_id": run_id, "reason": reason.strip(), "user_instruction": user_instruction}

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            authorize(
                caller,
                "run.cancel",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
                user_instruction=user_instruction,
            )
            if run_row["status"] != "active":
                raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is already {run_row['status']!r}.")
            now = utc_now()
            new_rev = int(run_row["revision"]) + 1
            conn.execute(
                """
                UPDATE runs SET status = 'cancelled', revision = ?, updated_at = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (new_rev, now, now, run_id),
            )
            conn.execute(
                """
                UPDATE milestones
                SET status = 'cancelled', hold_reason = ?, revision = revision + 1, updated_at = ?
                WHERE run_id = ? AND status NOT IN ('approved', 'cancelled')
                """,
                (reason.strip() or "run.cancelled", now, run_id),
            )
            conn.execute(
                "UPDATE questions SET status = 'cancelled' WHERE run_id = ? AND status = 'open'",
                (run_id,),
            )
            self._close_run_sessions(conn, run_id, reason.strip() or "run.cancelled")
            event_id = self.store.emit_event(
                conn, "run", run_id, "run.cancelled", payload={"reason": reason.strip()}
            )
            return {
                "run_id": run_id,
                "status": "cancelled",
                "revision": new_rev,
                "event_id": event_id,
            }

        res = self.store.run_idempotent(request_id, "run.cancel", caller, payload, op)
        res["cleanup"] = cleanup_run_workdirs(self.store.data_root, run_id)
        return res

    # ------------------------------------------------------------------
    # Consistent Snapshot & Read API
    # ------------------------------------------------------------------

    def list_limitations(self, *, include_retired: bool = False) -> list[dict[str, Any]]:
        with self.store.read_tx() as conn:
            sql = "SELECT * FROM accepted_limitations"
            if not include_retired:
                sql += " WHERE status = 'active'"
            sql += " ORDER BY limitation_id"
            rows = conn.execute(sql).fetchall()
        return [
            {
                "limitation_id": r["limitation_id"],
                "statement": r["statement"],
                "paths": json.loads(r["paths_json"]),
                "failure_signature": r["failure_signature"],
                "rationale": r["rationale"],
                "accepted_by": r["accepted_by"],
                "accepted_at": r["accepted_at"],
                "status": r["status"],
                "retired_by": r["retired_by"],
                "retired_reason": r["retired_reason"],
                "retired_at": r["retired_at"],
                "revision": int(r["revision"]),
            }
            for r in rows
        ]

    def get_events(
        self,
        *,
        after_event_id: int = 0,
        workflow_kind: str | None = None,
        workflow_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self.store.read_events(
            after_event_id=after_event_id,
            workflow_kind=workflow_kind,
            workflow_id=workflow_id,
            limit=limit,
        )

    def get_snapshot(self, *, run_id: str | None = None) -> dict[str, Any]:
        """Return a single-snapshot view of runs, limitations, discuss/spawn, and request_ids."""
        with self.store.read_tx() as conn:
            cursor = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])

            lim_rows = conn.execute(
                "SELECT * FROM accepted_limitations ORDER BY limitation_id"
            ).fetchall()
            all_limitations = [
                {
                    "limitation_id": r["limitation_id"],
                    "statement": r["statement"],
                    "paths": json.loads(r["paths_json"]),
                    "failure_signature": r["failure_signature"],
                    "rationale": r["rationale"],
                    "status": r["status"],
                    "revision": int(r["revision"]),
                }
                for r in lim_rows
            ]
            active_limitations = [l for l in all_limitations if l["status"] == "active"]

            if run_id is not None:
                self._get_run(conn, run_id)
                run_rows = conn.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                ).fetchall()
            else:
                run_rows = conn.execute("SELECT * FROM runs ORDER BY created_at").fetchall()

            runs_out: list[dict[str, Any]] = []
            for r in run_rows:
                rid = str(r["run_id"])
                ms_rows = conn.execute(
                    "SELECT * FROM milestones WHERE run_id = ? ORDER BY seq", (rid,)
                ).fetchall()
                milestones_out: list[dict[str, Any]] = []
                for m in ms_rows:
                    mid = str(m["milestone_id"])
                    contracts_rows = conn.execute(
                        "SELECT * FROM contracts WHERE milestone_id = ? ORDER BY version",
                        (mid,),
                    ).fetchall()
                    contracts_out: list[dict[str, Any]] = []
                    all_boundary_paths: list[str] = []
                    for c in contracts_rows:
                        crit_rows = conn.execute(
                            "SELECT * FROM criteria WHERE contract_id = ? ORDER BY criterion_id",
                            (c["contract_id"],),
                        ).fetchall()
                        brow_rows = conn.execute(
                            "SELECT * FROM boundary_rows WHERE contract_id = ? ORDER BY seq",
                            (c["contract_id"],),
                        ).fetchall()
                        b_list = []
                        for br in brow_rows:
                            paths = json.loads(br["paths_json"])
                            if c["contract_id"] in {m["active_contract_id"], m["frozen_contract_id"]}:
                                all_boundary_paths.extend(paths)
                            b_list.append(
                                {
                                    "seq": int(br["seq"]),
                                    "entry_point": br["entry_point"],
                                    "state_read": br["state_read"],
                                    "write_side_effect": br["write_side_effect"],
                                    "overlapping_actor": br["overlapping_actor"],
                                    "distinguishing_check": br["distinguishing_check"],
                                    "paths": paths,
                                    "trigger_facts": json.loads(br["trigger_facts_json"]),
                                }
                            )
                        contracts_out.append(
                            {
                                "contract_id": c["contract_id"],
                                "version": int(c["version"]),
                                "status": c["status"],
                                "summary": c["summary"],
                                "checklist": json.loads(c["checklist_json"]),
                                "verify_cmds": json.loads(c["verify_cmds_json"]),
                                "critique_required": bool(c["critique_required"]),
                                "critique_triggers": json.loads(c["critique_triggers_json"]),
                                "critique_override": c["critique_override"],
                                "critique_notes": c["critique_notes"],
                                "contract_sha256": c["contract_sha256"],
                                "is_post_freeze_amendment": bool(c["is_post_freeze_amendment"]),
                                "amendment_reason": c["amendment_reason"],
                                "criteria": [
                                    {
                                        "criterion_id": cr["criterion_id"],
                                        "kind": cr["kind"],
                                        "description": cr["description"],
                                        "boundary_check": cr["boundary_check"],
                                        "supersedes_limitation_id": cr["supersedes_limitation_id"],
                                    }
                                    for cr in crit_rows
                                ],
                                "boundary_rows": b_list,
                            }
                        )

                    rnd_rows = conn.execute(
                        "SELECT * FROM rounds WHERE milestone_id = ? ORDER BY round_number",
                        (mid,),
                    ).fetchall()
                    rounds_out: list[dict[str, Any]] = []
                    for rnd in rnd_rows:
                        fnd_rows = conn.execute(
                            "SELECT * FROM findings WHERE round_id = ? ORDER BY code",
                            (rnd["round_id"],),
                        ).fetchall()
                        c_paths = json.loads(rnd["changed_paths_json"])
                        all_boundary_paths.extend(c_paths)
                        rounds_out.append(
                            {
                                "round_id": rnd["round_id"],
                                "round_number": int(rnd["round_number"]),
                                "kind": rnd["kind"],
                                "status": rnd["status"],
                                "summary": rnd["summary"],
                                "candidate_tree": rnd["candidate_tree"],
                                "diff_blob_sha256": rnd["diff_blob_sha256"],
                                "changed_paths": c_paths,
                                "verify_status": rnd["verify_status"],
                                "evidence_sha256": rnd["evidence_sha256"],
                                "verdict": rnd["verdict"],
                                "verdict_summary": rnd["verdict_summary"],
                                "probe_note": rnd["probe_note"],
                                "findings": [
                                    {
                                        "code": f["code"],
                                        "bucket": f["bucket"],
                                        "criterion_id": f["criterion_id"],
                                        "title": f["title"],
                                        "observation": f["observation"],
                                        "paths": json.loads(f["paths_json"]),
                                        "baseline_reproduced": bool(f["baseline_reproduced"]),
                                        "limitation_id": f["limitation_id"],
                                        "status": f["status"],
                                        "resolution_note": f["resolution_note"],
                                    }
                                    for f in fnd_rows
                                ],
                            }
                        )

                    ses_rows = conn.execute(
                        "SELECT * FROM sessions WHERE milestone_id = ? ORDER BY role, generation",
                        (mid,),
                    ).fetchall()
                    matched_lims = match_limitations(active_limitations, all_boundary_paths)
                    milestones_out.append(
                        {
                            "milestone_id": mid,
                            "code": m["code"],
                            "seq": int(m["seq"]),
                            "title": m["title"],
                            "status": m["status"],
                            "builder_harness": m["builder_harness"],
                            "builder_model": m["builder_model"],
                            "reviewer_harness": m["reviewer_harness"],
                            "reviewer_model": m["reviewer_model"],
                            "depends_on": json.loads(m["depends_on_json"]),
                            "active_contract_id": m["active_contract_id"],
                            "frozen_contract_id": m["frozen_contract_id"],
                            "baseline_tree": m["baseline_tree"],
                            "current_round": int(m["current_round"]),
                            "correction_rounds": int(m["correction_rounds"]),
                            "max_correction_rounds": int(m["max_correction_rounds"]),
                            "hold_reason": m["hold_reason"],
                            "revision": int(m["revision"]),
                            "matched_limitations": matched_lims,
                            "contracts": contracts_out,
                            "rounds": rounds_out,
                            "sessions": [
                                {
                                    "session_id": s["session_id"],
                                    "role": s["role"],
                                    "agent_name": s["agent_name"],
                                    "harness": s["harness"],
                                    "model": s["model"],
                                    "generation": int(s["generation"]),
                                    "status": s["status"],
                                    "retired_reason": s["retired_reason"],
                                }
                                for s in ses_rows
                            ],
                        }
                    )

                q_rows = conn.execute(
                    "SELECT * FROM questions WHERE run_id = ? ORDER BY code", (rid,)
                ).fetchall()
                runs_out.append(
                    {
                        "run_id": rid,
                        "title": r["title"],
                        "goal": r["goal"],
                        "role_mode": r["role_mode"],
                        "authority_mode": r["authority_mode"],
                        "status": r["status"],
                        "revision": int(r["revision"]),
                        "milestones": milestones_out,
                        "questions": [
                            {
                                "code": q["code"],
                                "milestone_id": q["milestone_id"],
                                "kind": q["kind"],
                                "limitation_id": q["limitation_id"],
                                "prompt": q["prompt"],
                                "proposed_default": q["proposed_default"],
                                "options": json.loads(q["options_json"]),
                                "status": q["status"],
                                "answer_choice": q["answer_choice"],
                            }
                            for q in q_rows
                        ],
                    }
                )

            conv_sql = "SELECT * FROM conversations"
            conv_params: tuple[Any, ...] = ()
            if run_id is not None:
                conv_sql += " WHERE run_id = ?"
                conv_params = (run_id,)
            conv_sql += " ORDER BY conversation_id"
            conv_rows = conn.execute(conv_sql, conv_params).fetchall()

            spawn_sql = "SELECT * FROM spawns"
            spawn_params: tuple[Any, ...] = ()
            if run_id is not None:
                spawn_sql += " WHERE run_id = ?"
                spawn_params = (run_id,)
            spawn_sql += " ORDER BY batch_id, spawn_id"
            spawn_rows = conn.execute(spawn_sql, spawn_params).fetchall()

            op_rows = conn.execute(
                "SELECT request_id, command, caller, created_at FROM operations ORDER BY rowid DESC LIMIT 20"
            ).fetchall()

        return {
            "cursor": cursor,
            "runs": runs_out,
            "active_limitations": active_limitations,
            "conversations": [
                {
                    "conversation_id": c["conversation_id"],
                    "run_id": c["run_id"],
                    "milestone_id": c["milestone_id"],
                    "phase": c["phase"],
                    "mode": c["mode"],
                    "topic": c["topic"],
                    "floor_holder": c["floor_holder"],
                    "round_number": int(c["round_number"]),
                    "status": c["status"],
                }
                for c in conv_rows
            ],
            "spawns": [
                {
                    "spawn_id": s["spawn_id"],
                    "batch_id": s["batch_id"],
                    "run_id": s["run_id"],
                    "milestone_id": s["milestone_id"],
                    "phase": s["phase"],
                    "worker_name": s["worker_name"],
                    "write_policy": s["write_policy"],
                    "wake_mode": s["wake_mode"],
                    "status": s["status"],
                    "result_summary": s["result_summary"],
                }
                for s in spawn_rows
            ],
            "recent_operations": [
                {
                    "request_id": o["request_id"],
                    "command": o["command"],
                    "caller": o["caller"],
                    "created_at": o["created_at"],
                }
                for o in op_rows
            ],
        }

    # ------------------------------------------------------------------
    # Git Evidence & Baseline Helpers
    # ------------------------------------------------------------------

    def export_milestone_checkout(
        self,
        run_id: str,
        milestone_ref: str,
        *,
        which: str = "candidate",
        round_number: int | None = None,
        dest_dir: Path | str | None = None,
        symlink_deps: bool = True,
    ) -> dict[str, Any]:
        """Materialize an isolated baseline or candidate tree outside the user checkout."""
        if which not in {"baseline", "candidate"}:
            raise ValidationError("INVALID_WHICH", f"which must be 'baseline' or 'candidate', got {which!r}.")
        with self.store.read_tx() as conn:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            repo_root = run_row["repo_root"]
            milestone_id = str(ms_row["milestone_id"])
            code = str(ms_row["code"])
            rnd_num = int(round_number) if round_number is not None else int(ms_row["current_round"])
            if which == "baseline":
                tree_sha = ms_row["baseline_tree"]
            else:
                rnd = conn.execute(
                    "SELECT candidate_tree FROM rounds WHERE milestone_id = ? AND round_number = ?",
                    (milestone_id, rnd_num),
                ).fetchone()
                if rnd is None:
                    raise NotFoundError("ROUND_NOT_FOUND", f"Round {rnd_num} not found for {code!r}.")
                tree_sha = rnd["candidate_tree"]

        if not repo_root:
            raise ConflictError("REPO_ROOT_REQUIRED", "Run has no repo_root configured.")
        if not tree_sha:
            raise ConflictError("TREE_MISSING", f"No {which} tree recorded for {code!r}.")
        repo_info = inspect_repo(repo_root)
        target = (
            Path(dest_dir).resolve()
            if dest_dir is not None
            else (self.store.data_root / "checkouts" / run_id / f"{code}-r{rnd_num}-{which}")
        )
        exported = export_checkout(
            self.store, repo_info, tree_sha, target, symlink_deps=symlink_deps, scope=run_id
        )
        return {
            "run_id": run_id,
            "milestone_id": milestone_id,
            "which": which,
            "round_number": rnd_num if which == "candidate" else None,
            "tree_sha": tree_sha,
            "checkout_path": str(exported),
        }

    def get_round_diff(
        self,
        run_id: str,
        milestone_ref: str,
        *,
        round_number: int | None = None,
    ) -> dict[str, Any]:
        """Return captured diff_text and changed_paths for a milestone round."""
        with self.store.read_tx() as conn:
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            milestone_id = str(ms_row["milestone_id"])
            rnd_num = int(round_number) if round_number is not None else int(ms_row["current_round"])
            rnd = conn.execute(
                "SELECT * FROM rounds WHERE milestone_id = ? AND round_number = ?",
                (milestone_id, rnd_num),
            ).fetchone()
            if rnd is None:
                raise NotFoundError("ROUND_NOT_FOUND", f"Round {rnd_num} not found for {ms_row['code']!r}.")
        diff_text = (
            self.store.get_blob_text(rnd["diff_blob_sha256"])
            if rnd["diff_blob_sha256"]
            else ""
        )
        return {
            "run_id": run_id,
            "milestone_id": milestone_id,
            "round_number": rnd_num,
            "baseline_tree": ms_row["baseline_tree"],
            "candidate_tree": rnd["candidate_tree"],
            "changed_paths": json.loads(rnd["changed_paths_json"]),
            "diff_text": diff_text,
        }

    def probe_milestone_baseline(
        self,
        run_id: str,
        milestone_ref: str,
        *,
        cmd: str,
        timeout: int = 60,
    ) -> dict[str, Any]:
        """Run a diagnostic probe command on an isolated checkout of milestone's baseline_tree."""
        if not (cmd or "").strip():
            raise ValidationError("INVALID_PROBE", "Probe command must be non-empty.")
        with self.store.read_tx() as conn:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            repo_root = run_row["repo_root"]
            baseline_tree = ms_row["baseline_tree"]
        if not repo_root or not baseline_tree:
            raise ConflictError("BASELINE_MISSING", "Milestone requires repo_root and baseline_tree.")
        repo_info = inspect_repo(repo_root)
        res = probe_baseline(
            self.store, repo_info, baseline_tree, cmd.strip(), timeout=timeout, scope=run_id
        )
        res.update({"run_id": run_id, "milestone_id": str(ms_row["milestone_id"]), "baseline_tree": baseline_tree})
        return res
