"""Typed coding-run engine and consistent read queries for Docket V2."""

from __future__ import annotations

import copy
import fnmatch
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .auth import authorize
from .common import canonical_json, cleanup_run_workdirs, new_id, normalize_herdr_name, sha256_bytes, sha256_json, utc_now
from .errors import AuthError, ConflictError, DocketError, NotFoundError, ValidationError
from .evidence import (
    assert_no_tracked_abs_paths,
    capture_tree,
    diff_trees,
    export_checkout,
    inspect_repo,
    resolve_and_materialize_tree,
)
from .gates import (
    BASELINE_VERIFY_FORMAT,
    DEFAULT_FIX_TIMEOUT,
    coerce_verify_entries,
    compute_baseline_verify,
    fix_check,
    isolated_export,
    normalize_check_spec,
    normalize_verify_entry,
    probe_baseline,
    valid_baseline_result,
    run_fix_fail_before_gate,
    run_verify_commands,
)
from .storage import DocketStore
from .usage import verify_human_instruction

# Under planner-proxy these answers need the human's own words in the planner transcript.
HUMAN_ONLY_QUESTION_KINDS: frozenset[str] = frozenset({"round_cap_escalation", "holding_question", "plan_decision"})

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


def _boundary_covers(pattern: str, path: str) -> bool:
    if "*" not in pattern and "?" not in pattern:
        return path == pattern or path.startswith(pattern + "/")
    rx = "".join(
        "(?:.*/)?" if tok == "**/" else ".*" if tok == "**" else "[^/]*" if tok == "*" else "[^/]" if tok == "?" else re.escape(tok)
        for tok in re.findall(r"\*\*/|\*\*|\*|\?|[^*?]+", pattern)
    )
    return re.fullmatch(rx, path, re.DOTALL) is not None


def normalize_non_goals(value: Any) -> list[str]:
    """None means omitted; anything else must be a list of non-empty strings."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(g, str) and g.strip() for g in value):
        raise ValidationError("INVALID_NON_GOALS", "non_goals must be a list of non-empty strings.")
    return [g.strip() for g in value]


def scope_report(boundary_paths: list[str], changed_paths: list[str]) -> dict[str, Any]:
    """Advisory: changed paths not covered by any declared boundary path (never a gate)."""
    declared = sorted({p for p in map(_normalize_path, boundary_paths) if p})
    if not declared:
        return {"status": "no_boundary_paths", "boundary_paths": [], "outside_boundary_paths": None}
    outside = [p for p in changed_paths if not any(_boundary_covers(b, _normalize_path(p)) for b in declared)]
    return {"status": "outside" if outside else "within", "boundary_paths": declared, "outside_boundary_paths": outside}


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
        verify_cmds: list[Any] | None,
        expects_edits: bool = True,
        non_goals: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[dict[str, Any]], bool, list[dict[str, Any]], str, list[str]]:
        if not (summary or "").strip():
            raise ValidationError("INVALID_CONTRACT", "Contract summary must be non-empty.")
        if not isinstance(expects_edits, bool):
            raise ValidationError("INVALID_CONTRACT", "expects_edits must be a JSON boolean.")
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
            check_cmd, check_spec = normalize_check_spec(crit, cid, kind)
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
                    "check_cmd": check_cmd,
                    "check_spec": check_spec,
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
        norm_verify = [
            normalize_verify_entry(raw, idx)
            for idx, raw in enumerate(verify_cmds or [], start=1)
            if not (isinstance(raw, str) and not raw.strip())
        ]
        norm_non_goals = normalize_non_goals(non_goals)
        critique_required, critique_triggers = evaluate_critique_triggers(norm_rows)
        # non_goals join the hash only when present so pre-E contract hashes keep their meaning.
        contract_sha = sha256_json(
            {
                "summary": summary.strip(),
                "expects_edits": expects_edits,
                "checklist": norm_checklist,
                "verify_cmds": norm_verify,
                "criteria": norm_criteria,
                "boundary_rows": norm_rows,
                **({"non_goals": norm_non_goals} if norm_non_goals else {}),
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
            norm_non_goals,
        )

    def _preflight_command_paths(
        self, run_id: str, criteria: list[dict[str, Any]], verify_cmds: list[Any] | None
    ) -> None:
        # Git inventory is slow I/O, so the guard runs before write_tx as a point-in-time check; submit rechecks.
        with self.store.read_tx() as conn:
            repo_root = self._get_run(conn, run_id)["repo_root"]
        if not repo_root:
            return
        cmds = [str(c.get("check_cmd") or "") for c in criteria if isinstance(c, dict)]
        cmds += [str(v.get("cmd") or "") if isinstance(v, dict) else str(v) for v in (verify_cmds or [])]
        assert_no_tracked_abs_paths(repo_root, [c for c in cmds if c.strip()])

    def _insert_contract_tree(
        self,
        conn: sqlite3.Connection,
        *,
        milestone_id: str,
        version: int,
        status: str,
        summary: str,
        checklist: list[str],
        verify_cmds: list[dict[str, Any]],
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
        expects_edits: bool = True,
        non_goals: list[str] | None = None,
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
                amendment_reason, expects_edits, non_goals_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                1 if expects_edits else 0,
                canonical_json(non_goals or []),
                now,
            ),
        )
        for crit in criteria:
            conn.execute(
                """
                INSERT INTO criteria (
                    criterion_pk, contract_id, criterion_id, kind, description,
                    boundary_check, check_cmd, check_spec_json, supersedes_limitation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("crt"),
                    contract_id,
                    crit["criterion_id"],
                    crit["kind"],
                    crit["description"],
                    crit["boundary_check"],
                    crit.get("check_cmd"),
                    canonical_json(crit["check_spec"]) if crit.get("check_spec") is not None else None,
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

    def _reconcile_plan_questions(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str,
        milestone_id: str,
        questions: list[dict[str, Any]] | None,
    ) -> list[str]:
        """Upsert planner-drafted questions by stable key; open drafted questions whose key was dropped are superseded."""
        wanted: dict[str, dict[str, Any]] = {}
        for item in questions or []:
            prompt = str(item.get("prompt", "")).strip()
            if not prompt:
                raise ValidationError("INVALID_QUESTION", "Question prompt must be non-empty.")
            raw_key = str(item.get("key") or "").strip().lower()
            key = raw_key or "p:" + sha256_json(" ".join(prompt.lower().split()))[:16]
            if key in wanted:
                raise ValidationError("DUPLICATE_QUESTION_KEY", f"Two plan questions share the key {key!r}.")
            wanted[key] = {**item, "prompt": prompt}
        existing = {
            str(r["question_key"]): r
            for r in conn.execute(
                """
                SELECT * FROM questions
                WHERE milestone_id = ? AND kind = 'plan_decision' AND origin = 'draft'
                  AND question_key IS NOT NULL AND status IN ('open', 'answered')
                """,
                (milestone_id,),
            ).fetchall()
        }
        now = utc_now()
        codes: list[str] = []
        for key, item in wanted.items():
            options = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
            proposed = item.get("proposed_default")
            proposed_s = str(proposed).strip() if proposed is not None else None
            row = existing.get(key)
            if row is None:
                code = self._insert_plan_questions(conn, run_id=run_id, milestone_id=milestone_id, questions=[item])[0]
                conn.execute(
                    "UPDATE questions SET question_key = ?, origin = 'draft' WHERE run_id = ? AND code = ?",
                    (key, run_id, code),
                )
                codes.append(code)
                continue
            # An answer stays valid unless the redraft removed the option that was chosen.
            old_options = json.loads(row["options_json"] or "[]")
            reopen = row["status"] == "answered" and bool(options or old_options) and row["answer_choice"] not in options
            conn.execute(
                """
                UPDATE questions
                SET prompt = ?, options_json = ?, proposed_default = ?,
                    status = CASE WHEN ? THEN 'open' ELSE status END,
                    answer_choice = CASE WHEN ? THEN NULL ELSE answer_choice END,
                    answer_note = CASE WHEN ? THEN NULL ELSE answer_note END,
                    answered_by = CASE WHEN ? THEN NULL ELSE answered_by END,
                    answered_at = CASE WHEN ? THEN NULL ELSE answered_at END
                WHERE question_id = ?
                """,
                (item["prompt"], canonical_json(options), proposed_s, reopen, reopen, reopen, reopen, reopen,
                 row["question_id"]),
            )
            codes.append(str(row["code"]))
        for key, row in existing.items():
            if key not in wanted and row["status"] == "open":
                conn.execute(
                    "UPDATE questions SET status = 'cancelled', answer_note = ? WHERE question_id = ?",
                    (f"superseded by redraft at {now}", row["question_id"]),
                )
        return codes

    @staticmethod
    def _make_herdr_name(agent_name: str, session_id: str) -> str:
        return normalize_herdr_name(f"{agent_name}-{session_id[-6:]}")

    @staticmethod
    def _auto_ack_deliveries(
        conn: sqlite3.Connection,
        workflow_kind: str,
        workflow_id: str,
        *,
        milestone_id: str | None = None,
        role_or_agent: str | None = None,
    ) -> None:
        now = utc_now()
        clauses = ["workflow_kind = ?", "workflow_id = ?", "status IN ('pending', 'active', 'idle')"]
        params: list[Any] = [workflow_kind, workflow_id]
        if milestone_id is not None:
            clauses.append("milestone_id = ?")
            params.append(milestone_id)
        if role_or_agent is not None:
            clauses.append("(role = ? OR agent_name = ?)")
            params.extend([role_or_agent, role_or_agent])
        ses_rows = conn.execute(
            f"SELECT session_id, generation FROM sessions WHERE {' AND '.join(clauses)}",
            params,
        ).fetchall()
        for s in ses_rows:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'picked_up', updated_at = ?
                WHERE session_id = ? AND generation = ? AND status IN ('sent', 'started', 'failed')
                """,
                (now, s["session_id"], int(s["generation"])),
            )

    def _deps_all_approved(
        self, conn: sqlite3.Connection, run_id: str, depends_on_json: str
    ) -> bool:
        for dep in json.loads(depends_on_json or "[]"):
            dr = conn.execute(
                "SELECT status FROM milestones WHERE run_id = ? AND code = ?",
                (run_id, dep),
            ).fetchone()
            if dr is None or dr["status"] not in {"approved", "cancelled"}:
                return False
        return True

    @staticmethod
    def _contract_doc(conn: sqlite3.Connection, contract_id: str) -> dict[str, Any] | None:
        """Rebuild a stored contract in the normalized shape _validate_contract_inputs produces."""
        ctr = conn.execute(
            "SELECT summary, checklist_json, verify_cmds_json, expects_edits, non_goals_json FROM contracts WHERE contract_id = ?",
            (contract_id,),
        ).fetchone()
        if ctr is None:
            return None
        return {
            "summary": ctr["summary"],
            "expects_edits": bool(ctr["expects_edits"]),
            "checklist": json.loads(ctr["checklist_json"]),
            "non_goals": json.loads(ctr["non_goals_json"] or "[]"),
            "verify_cmds": coerce_verify_entries(json.loads(ctr["verify_cmds_json"])),
            "criteria": sorted(
                (
                    {
                        "criterion_id": r["criterion_id"],
                        "kind": r["kind"],
                        "description": r["description"],
                        "boundary_check": r["boundary_check"],
                        "check_cmd": r["check_cmd"],
                        "check_spec": json.loads(r["check_spec_json"]) if r["check_spec_json"] else None,
                        "supersedes_limitation_id": r["supersedes_limitation_id"],
                    }
                    for r in conn.execute("SELECT * FROM criteria WHERE contract_id = ?", (contract_id,)).fetchall()
                ),
                key=lambda c: c["criterion_id"],
            ),
            "boundary_rows": [
                {
                    "entry_point": r["entry_point"],
                    "state_read": r["state_read"],
                    "write_side_effect": r["write_side_effect"],
                    "overlapping_actor": r["overlapping_actor"],
                    "distinguishing_check": r["distinguishing_check"],
                    "paths": json.loads(r["paths_json"]),
                    "trigger_facts": json.loads(r["trigger_facts_json"]),
                }
                for r in conn.execute(
                    "SELECT * FROM boundary_rows WHERE contract_id = ? ORDER BY seq", (contract_id,)
                ).fetchall()
            ],
        }

    @classmethod
    def _timeout_only_change(cls, conn: sqlite3.Connection, frozen_id: str, new: dict[str, Any]) -> bool:
        """True when `new` differs from the frozen contract only in timeout_s values within frozen caps."""
        frozen = cls._contract_doc(conn, frozen_id)
        if frozen is None:
            return False
        pairs = [(a, b) for a, b in zip(frozen["verify_cmds"], new["verify_cmds"])]
        old_specs = {c["criterion_id"]: c["check_spec"] for c in frozen["criteria"]}
        pairs += [(old_specs.get(c["criterion_id"]) or {}, c["check_spec"] or {}) for c in new["criteria"]]

        def strip(doc: dict[str, Any]) -> str:
            copy_doc = json.loads(json.dumps(doc))
            for entry in copy_doc["verify_cmds"]:
                entry.pop("timeout_s", None)
            for crit in copy_doc["criteria"]:
                if crit.get("check_spec"):
                    crit["check_spec"].pop("timeout_s", None)
            copy_doc["criteria"].sort(key=lambda c: c["criterion_id"])
            return canonical_json(copy_doc)

        if strip(frozen) != strip(new) or all(old.get("timeout_s") == cur.get("timeout_s") for old, cur in pairs):
            return False
        return all(
            old.get("timeout_s") == cur.get("timeout_s")
            or (old.get("max_timeout_s") is not None and int(cur.get("timeout_s") or 0) <= int(old["max_timeout_s"]))
            for old, cur in pairs
        )

    @staticmethod
    def _planner_binding(conn: sqlite3.Connection, run_id: str) -> tuple[Any, ...] | None:
        run_row = conn.execute("SELECT delegated FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        target_role = "orchestrator" if (run_row is not None and int(run_row["delegated"] or 0) == 1) else "planner"
        row = conn.execute(
            """
            SELECT session_id, generation, harness, harness_session_ref, transcript_path FROM sessions
            WHERE workflow_kind = 'run' AND workflow_id = ? AND role = ?
              AND status IN ('pending', 'active', 'idle')
            ORDER BY created_at DESC LIMIT 1
            """,
            (run_id, target_role),
        ).fetchone()
        return tuple(row) if row is not None else None

    @staticmethod
    def _require_human_input(binding: tuple[Any, ...] | None, instruction: str | None, after: str) -> None:
        """Fail closed unless the planner's bound transcript shows the human typing this instruction after `after`."""
        hint = (
            "Re-ask the user, then pass their reply verbatim (at least 12 non-space characters) as "
            "--user-instruction, or have them answer with --caller human."
        )
        if len("".join((instruction or "").split())) < 12:
            raise AuthError("HUMAN_INPUT_UNVERIFIED", f"The user instruction is too short to verify. {hint}")
        if binding is not None and str(binding[2] or "").strip().lower() != "claude":
            raise AuthError(
                "HUMAN_INPUT_UNVERIFIED",
                f"Only Claude planner transcripts separate the user's typed input from harness output; with a "
                f"{binding[2]} planner the user must answer human-only questions with --caller human.",
            )
        if binding is None or not binding[3] or not binding[4]:
            raise AuthError(
                "HUMAN_INPUT_UNVERIFIED",
                f"The planner session has no bound transcript to verify the user's reply against. {hint}",
            )
        if not verify_human_instruction(str(binding[2] or ""), str(binding[4]), str(instruction), after):
            raise AuthError(
                "HUMAN_INPUT_UNVERIFIED",
                f"The user instruction was not found in a message the user sent after the question was asked. {hint}",
            )

    def _baseline_source(
        self, conn: sqlite3.Connection, run_id: str, depends_on_json: str
    ) -> dict[str, Any] | None:
        """Pick the approved prerequisite tree a dependent baseline pins to (one dependency) or measures drift against."""
        rows = [
            conn.execute(
                "SELECT milestone_id, code, seq, status, baseline_tree FROM milestones WHERE run_id = ? AND code = ?",
                (run_id, dep),
            ).fetchone()
            for dep in json.loads(depends_on_json or "[]")
        ]
        rows = sorted((r for r in rows if r is not None), key=lambda r: int(r["seq"]))
        if not rows or rows[-1]["status"] not in {"approved", "cancelled"}:
            return None
        top = rows[-1]
        # Approved: the approved (latest) round. Cancelled: the latest round that captured a tree.
        last = conn.execute(
            """
            SELECT candidate_tree FROM rounds
            WHERE milestone_id = ? AND (? OR candidate_tree IS NOT NULL)
            ORDER BY round_number DESC LIMIT 1
            """,
            (top["milestone_id"], top["status"] == "approved"),
        ).fetchone()
        tree = str(last["candidate_tree"]) if last is not None and last["candidate_tree"] else None
        ref = "round"
        if tree is None and top["status"] == "cancelled" and top["baseline_tree"]:
            tree, ref = str(top["baseline_tree"]), "baseline"
        if top["status"] == "approved" and tree is None:
            raise ConflictError(
                "APPROVED_TREE_MISSING",
                f"Approved prerequisite {top['code']!r} has no captured candidate tree to pin the baseline to.",
            )
        # A cancelled prerequisite never pins; drift is measured against its last submitted tree, else its baseline.
        return {
            "from": str(top["code"]),
            "from_status": str(top["status"]),
            "ref": ref,
            "tree": tree,
            "pin": len(rows) == 1 and top["status"] == "approved",
        }

    def _baseline_record(
        self, repo_root: str, run_id: str, cap: dict[str, Any], source: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Turn a live capture into the baseline record; tree_sha is the baseline (pinned tree when pinned)."""
        if source is None:
            return cap
        live = str(cap["tree_sha"])
        if source["tree"] is None:
            drift = None
        elif source["tree"] == live:
            drift = []
        else:
            drift = diff_trees(self.store, inspect_repo(repo_root), source["tree"], live, scope=run_id)["changed_paths"]
        rec = {
            **cap,
            "live_tree": live,
            "drift_from": source["from"],
            "drift_from_status": source["from_status"],
            "drift_ref": source["ref"],
            "drift_paths": drift,
        }
        if source["pin"]:
            rec.update({"tree_sha": source["tree"], "pinned_from": source["from"]})
        return rec

    def _ensure_role_session(
        self, conn: sqlite3.Connection, run_row: sqlite3.Row, ms_row: sqlite3.Row, role: str
    ) -> str | None:
        now = utc_now()
        run_id = str(run_row["run_id"])
        milestone_id = str(ms_row["milestone_id"])
        existing = conn.execute(
            """
            SELECT session_id FROM sessions
            WHERE workflow_kind = 'run' AND milestone_id = ? AND role = ?
              AND status IN ('pending', 'active', 'idle')
            ORDER BY generation DESC LIMIT 1
            """,
            (milestone_id, role),
        ).fetchone()
        if existing is not None:
            return str(existing["session_id"])

        if role == "builder":
            harness = ms_row["builder_harness"] or run_row["planner_harness"]
            model = ms_row["builder_model"] or run_row["planner_model"]
        else:
            harness = ms_row["reviewer_harness"] or run_row["reviewer_harness"]
            model = ms_row["reviewer_model"] or run_row["reviewer_model"]

        max_gen = int(
            conn.execute(
                """
                SELECT COALESCE(MAX(generation), 0) FROM sessions
                WHERE workflow_kind = 'run' AND milestone_id = ? AND role = ?
                """,
                (milestone_id, role),
            ).fetchone()[0]
        )
        ses_id = new_id("ses")
        agent_name = normalize_herdr_name(f"{ms_row['code']}-{role}")
        herdr_name = self._make_herdr_name(agent_name, ses_id)
        pane_id: str | None = None
        harness_ref: str | None = None
        init_status = "pending"
        if role == "builder" and run_row["role_mode"] == "2-role":
            planner_ses = conn.execute(
                """
                SELECT pane_id, herdr_name, harness_session_ref, harness, model FROM sessions
                WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'planner'
                  AND status IN ('pending', 'active', 'idle')
                ORDER BY created_at DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if planner_ses is not None and planner_ses["pane_id"]:
                pane_id = planner_ses["pane_id"]
                if planner_ses["herdr_name"]:
                    herdr_name = str(planner_ses["herdr_name"])
                harness_ref = planner_ses["harness_session_ref"]
                harness = harness or planner_ses["harness"]
                model = model or planner_ses["model"]
                init_status = "active"

        conn.execute(
            """
            INSERT INTO sessions (
                session_id, workflow_kind, workflow_id, milestone_id, role,
                agent_name, herdr_name, harness, model, pane_id, harness_session_ref,
                generation, status, created_at, updated_at
            ) VALUES (?, 'run', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ses_id,
                run_id,
                milestone_id,
                role,
                agent_name,
                herdr_name,
                harness,
                model,
                pane_id,
                harness_ref,
                max_gen + 1,
                init_status,
                now,
                now,
            ),
        )
        return ses_id

    def _ensure_initial_sessions(
        self, conn: sqlite3.Connection, run_row: sqlite3.Row, ms_row: sqlite3.Row
    ) -> None:
        self._ensure_role_session(conn, run_row, ms_row, "builder")
        self._ensure_role_session(conn, run_row, ms_row, "reviewer")

    def _cancel_stale_round_questions(
        self, conn: sqlite3.Connection, milestone_id: str, reason: str
    ) -> None:
        # A cancelled dispute must not strand its finding as disputed; it is open again until disposed.
        conn.execute(
            """
            UPDATE findings SET status = 'open', updated_at = ?
            WHERE status = 'disputed' AND finding_id IN (
                SELECT finding_id FROM questions
                WHERE milestone_id = ? AND status = 'open' AND kind = 'dispute_limitation' AND finding_id IS NOT NULL
            )
            """,
            (utc_now(), milestone_id),
        )
        conn.execute(
            """
            UPDATE questions
            SET status = 'cancelled', answer_note = COALESCE(answer_note, ?)
            WHERE milestone_id = ? AND status = 'open'
              AND kind IN ('holding_question', 'dispute_limitation', 'blocked_escalation', 'round_cap_escalation')
            """,
            (reason, milestone_id),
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

    def _retire_limitation_in_tx(
        self,
        conn: sqlite3.Connection,
        caller: str,
        limitation_id: str,
        *,
        reason: str,
        user_instruction: str | None = None,
        now: str | None = None,
    ) -> tuple[int, int]:
        meta_row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'authority_mode'"
        ).fetchone()
        proj_mode = str(meta_row["value"]) if meta_row is not None else "planner-proxy"
        authorize(
            caller,
            "limitation.retire",
            authority_mode=proj_mode,
            user_instruction=user_instruction,
        )
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValidationError("INVALID_LIMITATION", "Retirement reason must be non-empty.")
        row = conn.execute(
            "SELECT * FROM accepted_limitations WHERE limitation_id = ?",
            (limitation_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError("LIMITATION_NOT_FOUND", f"Limitation {limitation_id!r} not found.")
        if row["status"] != "active":
            raise ConflictError("LIMITATION_ALREADY_RETIRED", f"Limitation {limitation_id!r} is already retired.")
        ts = now or utc_now()
        new_rev = int(row["revision"]) + 1
        conn.execute(
            """
            UPDATE accepted_limitations
            SET status = 'retired', retired_by = ?, retired_reason = ?,
                retired_at = ?, revision = ?
            WHERE limitation_id = ?
            """,
            (caller, clean_reason, ts, new_rev, limitation_id),
        )
        event_id = self.store.emit_event(
            conn,
            "limitation",
            limitation_id,
            "limitation.retired",
            payload={"limitation_id": limitation_id, "reason": clean_reason},
        )
        return new_rev, event_id

    def _apply_changes_requested_or_escalate(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        ms_row: sqlite3.Row,
        rnd: sqlite3.Row | None,
        corr_rounds: int,
        max_corr: int,
        now: str,
        *,
        count_round: bool = True,
    ) -> tuple[str, str | None, int]:
        if count_round and corr_rounds >= max_corr:
            if rnd is not None:
                conn.execute(
                    "UPDATE rounds SET status = 'escalated', verdict = 'escalated' WHERE round_id = ?",
                    (rnd["round_id"],),
                )
            esc_code = self._next_question_code(conn, run_id)
            esc_id = new_id("qst")
            conn.execute(
                """
                INSERT INTO questions (
                    question_id, run_id, milestone_id, finding_id, round_id,
                    source_revision, code, kind, prompt, options_json,
                    status, created_at
                ) VALUES (?, ?, ?, NULL, ?, ?, ?, 'round_cap_escalation', ?, ?, 'open', ?)
                """,
                (
                    esc_id,
                    run_id,
                    ms_row["milestone_id"],
                    rnd["round_id"] if rnd is not None else None,
                    int(ms_row["revision"]),
                    esc_code,
                    f"Milestone {ms_row['code']} hit correction_rounds={corr_rounds}/{max_corr}. Grant 1 extra round, accept as-is, or cancel?",
                    canonical_json(["grant_round", "accept_as_is", "cancel"]),
                    now,
                ),
            )
            return "escalated", "correction_round_cap", corr_rounds
        if rnd is not None:
            conn.execute(
                "UPDATE rounds SET status = 'changes_requested', verdict = 'changes_requested' WHERE round_id = ?",
                (rnd["round_id"],),
            )
        if not count_round:
            return "changes_requested", None, corr_rounds
        return "changes_requested", None, corr_rounds + 1

    def refresh_ready_dependent_baselines_for_active_runs(
        self, *, skip_run_ids: set[str] | None = None
    ) -> dict[str, Any]:
        """Heal unblocked building dependents lacking baseline/release across active runs, isolating errors per run."""
        with self.store.read_tx() as conn:
            run_rows = conn.execute(
                """
                SELECT DISTINCT r.run_id
                FROM runs r
                JOIN milestones m ON m.run_id = r.run_id
                WHERE r.status = 'active' AND m.status = 'building'
                  AND (m.baseline_tree IS NULL OR (m.depends_on_json != '[]' AND m.baseline_ref_json IS NULL))
                """
            ).fetchall()
        healed_runs: list[str] = []
        errors: list[dict[str, str]] = []
        skipped = skip_run_ids or set()
        for rr in run_rows:
            rid = str(rr["run_id"])
            if rid in skipped:
                continue
            try:
                self._refresh_ready_dependent_baselines(rid)
                healed_runs.append(rid)
            except Exception as exc:
                code = exc.code if isinstance(exc, DocketError) else type(exc).__name__
                msg = exc.message if isinstance(exc, DocketError) else str(exc)
                errors.append({"run_id": rid, "code": code, "error": msg})
        return {"healed_runs": healed_runs, "errors": errors}

    def _heal_deferred_freeze_result(self, run_id: str, res: dict[str, Any]) -> dict[str, Any]:
        """Refresh a deferred freeze response if its exact contract revision is still active and unblocked."""
        if not res.get("ready_to_build"):
            self._refresh_ready_dependent_baselines(run_id, only_milestone_id=res["milestone_id"])
            with self.store.read_tx() as conn:
                ms_chk = conn.execute(
                    "SELECT status, baseline_tree, baseline_ref_json, revision, active_contract_id FROM milestones WHERE milestone_id = ?",
                    (res["milestone_id"],),
                ).fetchone()
            if (
                ms_chk is not None
                and ms_chk["active_contract_id"] == res.get("contract_id")
                and ms_chk["status"] == "building"
                and (ms_chk["baseline_tree"] or ms_chk["baseline_ref_json"])
            ):
                updated = dict(res)
                updated["baseline_tree"] = ms_chk["baseline_tree"]
                updated["revision"] = int(ms_chk["revision"])
                updated["ready_to_build"] = True
                self.store.update_operation_result(updated["request_id"], "contract.freeze", updated)
                return updated
        return res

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
        delegated: bool = False,
        orchestrator_id: str | None = None,
        orchestrator_pane_id: str | None = None,
        orchestrator_harness: str | None = None,
        orchestrator_session_ref: str | None = None,
        orchestrator_transcript_path: str | None = None,
        config: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        authorize(caller, "run.create", authority_mode=authority_mode, role_mode=role_mode)
        if not (title or "").strip() or not (goal or "").strip():
            raise ValidationError("INVALID_RUN", "Run title and goal must be non-empty.")
        clean_ph = (planner_harness or "").strip() or None
        if delegated and not clean_ph:
            raise ValidationError(
                "INVALID_RUN",
                "Delegated runs require --planner-harness (e.g. claude or codex) so Docket can launch the planner pane.",
            )
        clean_orch_id = (orchestrator_id or "").strip() or None
        clean_orch_pane = (orchestrator_pane_id or "").strip() or None
        clean_orch_harness = (orchestrator_harness or "").strip() or None
        clean_orch_ref = (orchestrator_session_ref or "").strip() or None
        clean_orch_transcript = (orchestrator_transcript_path or "").strip() or None

        payload = {
            "title": title.strip(),
            "goal": goal.strip(),
            "role_mode": role_mode,
            "authority_mode": authority_mode,
            "repo_root": repo_root,
            "planner_harness": clean_ph,
            "planner_model": planner_model,
            "reviewer_harness": reviewer_harness,
            "reviewer_model": reviewer_model,
            "delegated": bool(delegated),
            "orchestrator_id": clean_orch_id,
            "orchestrator_pane_id": clean_orch_pane,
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
                    delegated, orchestrator_id, orchestrator_pane_id,
                    revision, config_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    run_id,
                    title.strip(),
                    goal.strip(),
                    role_mode,
                    authority_mode,
                    repo_root,
                    clean_ph,
                    planner_model,
                    reviewer_harness,
                    reviewer_model,
                    1 if delegated else 0,
                    clean_orch_id,
                    clean_orch_pane,
                    canonical_json(config or {}),
                    now,
                    now,
                ),
            )
            planner_sid: str | None = None
            orch_sid: str | None = None
            if delegated:
                planner_sid = new_id("ses")
                planner_hname = self._make_herdr_name("planner", planner_sid)
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, workflow_kind, workflow_id, milestone_id, role,
                        agent_name, herdr_name, harness, model, pane_id,
                        generation, status, created_at, updated_at
                    ) VALUES (?, 'run', ?, NULL, 'planner', 'planner', ?, ?, ?, NULL, 1, 'pending', ?, ?)
                    """,
                    (
                        planner_sid,
                        run_id,
                        planner_hname,
                        clean_ph,
                        planner_model,
                        now,
                        now,
                    ),
                )
                if clean_orch_pane or clean_orch_ref or clean_orch_id:
                    orch_sid = new_id("ses")
                    orch_hname = self._make_herdr_name("orchestrator", orch_sid)
                    conn.execute(
                        """
                        INSERT INTO sessions (
                            session_id, workflow_kind, workflow_id, milestone_id, role,
                            agent_name, herdr_name, harness, model, pane_id,
                            harness_session_ref, transcript_path,
                            generation, status, created_at, updated_at
                        ) VALUES (?, 'run', ?, NULL, 'orchestrator', 'orchestrator', ?, ?, NULL, ?, ?, ?, 1, 'active', ?, ?)
                        """,
                        (
                            orch_sid,
                            run_id,
                            orch_hname,
                            clean_orch_harness,
                            clean_orch_pane,
                            clean_orch_ref,
                            clean_orch_transcript,
                            now,
                            now,
                        ),
                    )
            ev_payload: dict[str, Any] = {"role_mode": role_mode, "authority_mode": authority_mode}
            if delegated:
                ev_payload["delegated"] = True
                if planner_sid:
                    ev_payload["session_id"] = planner_sid
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "run.created",
                target_role="planner",
                payload=ev_payload,
            )
            out: dict[str, Any] = {
                "run_id": run_id,
                "status": "active",
                "role_mode": role_mode,
                "authority_mode": authority_mode,
                "revision": 1,
                "event_id": event_id,
            }
            if delegated:
                out["delegated"] = True
                out["planner_session_id"] = planner_sid
                out["orchestrator_session_id"] = orch_sid
                out["orchestrator_id"] = clean_orch_id
            return out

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
        explicit_deps = (
            None if depends_on is None else [str(d).strip() for d in depends_on if str(d).strip()]
        )

        payload = {
            "run_id": run_id,
            "code": clean_code,
            "title": clean_title,
            "depends_on": explicit_deps or [],
            **({"independent": True} if explicit_deps == [] else {}),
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
            deps = list(explicit_deps or [])
            if explicit_deps is None and run_row["repo_root"]:
                # Milestones share one worktree, so by default each builds on the previous live milestone.
                prev = conn.execute(
                    "SELECT code FROM milestones WHERE run_id = ? AND status != 'cancelled' ORDER BY seq DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                deps = [str(prev["code"])] if prev is not None else []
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
                "depends_on": deps,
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
        verify_cmds: list[Any] | None = None,
        questions: list[dict[str, Any]] | None = None,
        expects_edits: bool = True,
        non_goals: list[str] | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        normalize_non_goals(non_goals)
        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "summary": summary,
            "criteria": criteria,
            "boundary_rows": boundary_rows,
            "checklist": checklist or [],
            "verify_cmds": verify_cmds or [],
            **({} if expects_edits is True else {"expects_edits": expects_edits}),
            # Validated above, so only [] is falsey here and it means the same as omitting the key.
            **({"non_goals": non_goals} if non_goals else {}),
            "questions": questions or [],
            "expected_revision": expected_revision,
        }
        cached = self.store.lookup_operation(request_id, "contract.draft", caller, payload)
        if cached is not None:
            return cached
        self._preflight_command_paths(run_id, criteria, verify_cmds)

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
                norm_non_goals,
            ) = self._validate_contract_inputs(
                conn,
                summary=summary,
                criteria=criteria,
                boundary_rows=boundary_rows,
                checklist=checklist,
                verify_cmds=verify_cmds,
                expects_edits=expects_edits,
                non_goals=non_goals,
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
            # Carry the last recorded critique when what it judged (rows, criteria, verify) is unchanged.
            carried_notes: str | None = None
            scope: dict[str, Any] | None = None
            prev = conn.execute(
                """
                SELECT contract_id, version, critique_notes FROM contracts
                WHERE milestone_id = ? AND critique_notes IS NOT NULL ORDER BY version DESC LIMIT 1
                """,
                (milestone_id,),
            ).fetchone()
            old_doc = self._contract_doc(conn, str(prev["contract_id"])) if prev is not None else None
            if old_doc is not None:
                new_criteria = sorted(norm_criteria, key=lambda c: c["criterion_id"])
                old_rows, new_rows = old_doc["boundary_rows"], norm_rows
                changed_rows = [
                    n for n in range(1, max(len(old_rows), len(new_rows)) + 1)
                    if n > len(old_rows) or n > len(new_rows) or old_rows[n - 1] != new_rows[n - 1]
                ]
                criteria_changed = canonical_json(old_doc["criteria"]) != canonical_json(new_criteria)
                verify_changed = canonical_json(old_doc["verify_cmds"]) != canonical_json(norm_verify)
                if not (changed_rows or criteria_changed or verify_changed):
                    carried_notes = str(prev["critique_notes"])
                    scope = {"carried_from": str(prev["contract_id"])}
                elif critique_required:
                    scope = {
                        "previous_contract": str(prev["contract_id"]),
                        "changed_rows": changed_rows,
                        "criteria_changed": criteria_changed,
                        "verify_changed": verify_changed,
                    }
            critique_pending = critique_required and carried_notes is None
            contract_status = "critique_pending" if critique_pending else ("critiqued" if carried_notes else "draft")
            ms_status = "critique" if critique_pending else "planning"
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
                expects_edits=expects_edits,
                non_goals=norm_non_goals,
            )
            conn.execute(
                "UPDATE contracts SET critique_notes = ?, critique_scope_json = ? WHERE contract_id = ?",
                (carried_notes, canonical_json(scope) if scope is not None else None, contract_id),
            )
            q_codes = self._reconcile_plan_questions(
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
            crit_sid: str | None = None
            if critique_pending:
                crit_sid = self._ensure_role_session(conn, run_row, ms_row, "reviewer")
            event_type = "contract.critique_required" if critique_pending else "contract.drafted"
            target_role = "reviewer" if critique_pending else "human"
            ev_payload: dict[str, Any] = {
                "contract_id": contract_id,
                "revision": new_rev,
                "critique_triggers": critique_triggers,
            }
            if critique_pending and crit_sid:
                ev_payload["session_id"] = crit_sid
            self._auto_ack_deliveries(conn, "run", run_id, milestone_id=None, role_or_agent="planner")
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                event_type,
                milestone_id=milestone_id,
                target_role=target_role,
                payload=ev_payload,
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": contract_id,
                "version": next_version,
                "contract_sha256": contract_sha,
                "milestone_status": ms_status,
                "critique_required": critique_pending,
                "critique_carried": carried_notes is not None,
                "critique_scope": scope,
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
            self._auto_ack_deliveries(conn, "run", run_id, milestone_id=milestone_id, role_or_agent="reviewer")
            q_codes = self._insert_plan_questions(
                conn, run_id=run_id, milestone_id=milestone_id, questions=questions
            )
            for q_code in q_codes:
                conn.execute("UPDATE questions SET origin = 'critique' WHERE run_id = ? AND code = ?", (run_id, q_code))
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
            crit_sid: str | None = None
            if mode == "force":
                crit_sid = self._ensure_role_session(conn, run_row, ms_row, "reviewer")
            ov_payload: dict[str, Any] = {"mode": mode, "contract_id": ctr_id, "revision": new_rev}
            if mode == "force" and crit_sid:
                ov_payload["session_id"] = crit_sid
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "contract.critique_overridden",
                milestone_id=milestone_id,
                target_role="reviewer" if mode == "force" else "human",
                payload=ov_payload,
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
            return self._heal_deferred_freeze_result(run_id, dict(cached))

        baseline_capture: dict[str, Any] | None = None
        observed_revision: int
        observed_contract_id: str
        with self.store.read_tx() as conn:
            run_row_r = self._get_run(conn, run_id)
            ms_row_r = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "contract.freeze",
                authority_mode=run_row_r["authority_mode"],
                role_mode=run_row_r["role_mode"],
                user_instruction=user_instruction,
            )
            self._check_revision(ms_row_r, expected_revision, "Milestone")
            if ms_row_r["status"] not in {"planning", "critique"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Milestone {ms_row_r['code']!r} is {ms_row_r['status']!r}, cannot freeze.",
                )
            if not ms_row_r["active_contract_id"]:
                raise ConflictError("NO_CONTRACT", "Draft a contract before freezing.")
            observed_revision = int(ms_row_r["revision"])
            observed_contract_id = str(ms_row_r["active_contract_id"])
            ctr_r = conn.execute(
                "SELECT * FROM contracts WHERE contract_id = ?",
                (observed_contract_id,),
            ).fetchone()
            assert ctr_r is not None
            if (
                int(ctr_r["critique_required"]) == 1
                and ctr_r["critique_override"] != "skip"
                and ctr_r["status"] != "critiqued"
            ):
                raise ConflictError(
                    "CRITIQUE_REQUIRED",
                    "Pre-code critique is required before freezing this contract.",
                    details={"triggers": json.loads(ctr_r["critique_triggers_json"])},
                )
            deps_ready = self._deps_all_approved(conn, run_id, ms_row_r["depends_on_json"])
            repo_root = run_row_r["repo_root"]
            source = (
                self._baseline_source(conn, run_id, ms_row_r["depends_on_json"]) if repo_root and deps_ready else None
            )
            human_after: str | None = None
            if answers and caller in {"planner", "orchestrator"} and run_row_r["authority_mode"] == "planner-proxy":
                created = [
                    conn.execute(
                        "SELECT created_at FROM questions WHERE run_id = ? AND milestone_id = ? AND code = ? AND status = 'open'",
                        (run_id, ms_row_r["milestone_id"], q_code),
                    ).fetchone()
                    for q_code in answers
                ]
                human_after = max((str(r["created_at"]) for r in created if r is not None), default=None)
            freeze_binding = self._planner_binding(conn, run_id) if human_after else None
        if human_after:
            self._require_human_input(freeze_binding, user_instruction, human_after)
        if repo_root and deps_ready:
            baseline_capture = self._baseline_record(
                repo_root, run_id, capture_tree(self.store, repo_root, scope=run_id), source
            )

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
            if (
                int(ms_row["revision"]) != observed_revision
                or str(ms_row["active_contract_id"]) != observed_contract_id
            ):
                raise ConflictError(
                    "CONCURRENT_CONTRACT_CHANGE",
                    "Milestone revision or active draft changed during freeze preflight; review and retry freeze.",
                    details={
                        "observed_revision": observed_revision,
                        "current_revision": int(ms_row["revision"]),
                        "observed_contract_id": observed_contract_id,
                        "current_contract_id": str(ms_row["active_contract_id"]),
                    },
                )
            ctr = conn.execute(
                "SELECT * FROM contracts WHERE contract_id = ?",
                (ms_row["active_contract_id"],),
            ).fetchone()
            assert ctr is not None
            sup_rows = conn.execute(
                """
                SELECT criterion_id, supersedes_limitation_id FROM criteria
                WHERE contract_id = ? AND supersedes_limitation_id IS NOT NULL
                """,
                (ctr["contract_id"],),
            ).fetchall()
            for sr in sup_rows:
                lim = conn.execute(
                    "SELECT status FROM accepted_limitations WHERE limitation_id = ?",
                    (sr["supersedes_limitation_id"],),
                ).fetchone()
                if lim is None or lim["status"] != "active":
                    raise ValidationError(
                        "INVALID_LIMITATION",
                        f"Criterion {sr['criterion_id']!r} references missing or retired limitation {sr['supersedes_limitation_id']!r}.",
                    )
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
            if human_after and self._planner_binding(conn, run_id) != freeze_binding:
                raise AuthError(
                    "HUMAN_INPUT_UNVERIFIED",
                    "The planner session changed after the user's reply was verified; re-run the freeze.",
                )
            self._auto_ack_deliveries(conn, "run", run_id, milestone_id=None, role_or_agent="orchestrator")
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
            deps_all_approved = self._deps_all_approved(conn, run_id, ms_row["depends_on_json"])
            has_baseline = baseline_capture is not None or ms_row["baseline_tree"] is not None
            ready_to_build = deps_all_approved and (not run_row["repo_root"] or has_baseline)
            baseline_ref_val = (
                canonical_json(baseline_capture)
                if baseline_capture is not None
                else (
                    canonical_json({"deferred_released": False, "released_at_freeze": True})
                    if (not run_row["repo_root"] and ready_to_build)
                    else None
                )
            )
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
                    baseline_ref_val,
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
                "contract.frozen" if ready_to_build else "contract.frozen_deferred",
                milestone_id=milestone_id,
                target_role="builder" if ready_to_build else "planner",
                payload={"contract_id": ctr["contract_id"], "contract_sha256": ctr["contract_sha256"]},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": ctr["contract_id"],
                "contract_sha256": ctr["contract_sha256"],
                "baseline_tree": baseline_capture["tree_sha"] if baseline_capture else ms_row["baseline_tree"],
                "ready_to_build": ready_to_build,
                "milestone_status": "building",
                "revision": new_rev,
                "event_id": event_id,
            }

        res, _ = self.store.run_idempotent_ex(request_id, "contract.freeze", caller, payload, op)
        return self._heal_deferred_freeze_result(run_id, res)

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
        verify_cmds: list[Any] | None = None,
        user_instruction: str | None = None,
        expects_edits: bool = True,
        non_goals: list[str] | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (reason or "").strip():
            raise ValidationError("INVALID_AMENDMENT", "Amendment reason must be non-empty.")
        normalize_non_goals(non_goals)

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "summary": summary,
            "criteria": criteria,
            "boundary_rows": boundary_rows,
            "reason": reason.strip(),
            "checklist": checklist or [],
            "verify_cmds": verify_cmds or [],
            **({} if expects_edits is True else {"expects_edits": expects_edits}),
            # Validated above, so only [] is falsey here and it means the same as omitting the key.
            **({"non_goals": non_goals} if non_goals else {}),
            "user_instruction": user_instruction,
            "expected_revision": expected_revision,
        }
        cached = self.store.lookup_operation(request_id, "contract.amend", caller, payload)
        if cached is not None:
            return cached
        self._preflight_command_paths(run_id, criteria, verify_cmds)

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            (
                norm_criteria,
                norm_rows,
                norm_checklist,
                norm_verify,
                critique_required,
                critique_triggers,
                contract_sha,
                norm_non_goals,
            ) = self._validate_contract_inputs(
                conn,
                summary=summary,
                criteria=criteria,
                boundary_rows=boundary_rows,
                checklist=checklist,
                verify_cmds=verify_cmds,
                expects_edits=expects_edits,
                non_goals=non_goals,
            )
            timeout_only = bool(ms_row["frozen_contract_id"]) and self._timeout_only_change(
                    conn,
                    str(ms_row["frozen_contract_id"]),
                    {
                        "summary": summary.strip(),
                        "expects_edits": expects_edits,
                        "checklist": norm_checklist,
                        "non_goals": norm_non_goals,
                        "verify_cmds": norm_verify,
                        "criteria": norm_criteria,
                        "boundary_rows": norm_rows,
                    },
                )
            # Held or escalated milestones keep their pending human decisions, so only active work is mechanical.
            mechanical = timeout_only and ms_row["status"] in {"building", "changes_requested"}
            authorize(
                caller,
                "contract.amend",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
                user_instruction=user_instruction,
                mechanical=mechanical,
            )
            self._check_revision(ms_row, expected_revision, "Milestone")
            if ms_row["status"] not in {"building", "changes_requested", "holding_for_user", "escalated"}:
                raise ConflictError(
                    "INVALID_MILESTONE_STATE",
                    f"Cannot amend frozen contract while milestone is {ms_row['status']!r}.",
                )
            if not ms_row["frozen_contract_id"]:
                raise ConflictError("NOT_FROZEN", "Milestone has no frozen contract to amend.")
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
                expects_edits=expects_edits,
                non_goals=norm_non_goals,
                frozen_by=caller,
                frozen_instruction=(user_instruction or caller).strip(),
                frozen_at=now,
                is_post_freeze_amendment=True,
                amendment_reason=(
                    f"[mechanical timeout] {reason.strip()}"
                    if mechanical and not (user_instruction or "").strip()
                    else reason.strip()
                ),
            )
            new_rev = int(ms_row["revision"]) + 1
            # A timeout-only edit changes no scope, so the milestone keeps its state, hold and open questions.
            new_status = str(ms_row["status"]) if timeout_only else "building"
            if not timeout_only:
                self._cancel_stale_round_questions(conn, milestone_id, "superseded by contract amendment")
            conn.execute(
                """
                UPDATE milestones
                SET active_contract_id = ?, frozen_contract_id = ?, status = ?,
                    hold_reason = CASE WHEN ? THEN hold_reason ELSE NULL END, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (new_ctr_id, new_ctr_id, new_status, timeout_only, new_rev, now, milestone_id),
            )
            can_build = self._deps_all_approved(conn, run_id, ms_row["depends_on_json"]) and (
                not run_row["repo_root"] or ms_row["baseline_tree"] is not None
            )
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                "contract.amended",
                milestone_id=milestone_id,
                target_role="builder" if can_build else "planner",
                payload={"contract_id": new_ctr_id, "reason": reason.strip()},
            )
            return {
                "run_id": run_id,
                "milestone_id": milestone_id,
                "contract_id": new_ctr_id,
                "version": next_version,
                "contract_sha256": contract_sha,
                "is_post_freeze_amendment": True,
                "milestone_status": new_status,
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
        empty_delta_note: str | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not (summary or "").strip():
            raise ValidationError("INVALID_SUBMISSION", "Submission summary must be non-empty.")
        delta_note = (empty_delta_note or "").strip() or None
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
            **({"empty_delta_note": delta_note} if delta_note is not None else {}),
            "expected_revision": expected_revision,
        }
        cached = self.store.lookup_operation(request_id, "round.submit", caller, request_payload)
        if cached is not None:
            return cached

        observed_revision: int | None = None
        observed_contract_id: str | None = None
        diff_bytes: bytes | None = None
        verify_results: list[dict[str, Any]] | None = None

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
                deps_r = json.loads(ms_row_r["depends_on_json"])
                for dep in deps_r:
                    dep_row = conn.execute(
                        "SELECT status FROM milestones WHERE run_id = ? AND code = ?",
                        (run_id, dep),
                    ).fetchone()
                    if dep_row is None or dep_row["status"] not in {"approved", "cancelled"}:
                        raise ConflictError(
                            "DEPENDENCY_NOT_APPROVED",
                            f"Milestone {ms_row_r['code']!r} cannot submit until dependency {dep!r} is approved.",
                            details={"dependency": dep, "status": dep_row["status"] if dep_row else "missing"},
                        )
                observed_revision = int(ms_row_r["revision"])
                observed_contract_id = str(ms_row_r["frozen_contract_id"])
                ctr_row_r = conn.execute(
                    "SELECT * FROM contracts WHERE contract_id = ?",
                    (observed_contract_id,),
                ).fetchone()
                crit_rows_r = conn.execute(
                    "SELECT criterion_id, kind, check_cmd, check_spec_json FROM criteria WHERE contract_id = ?",
                    (observed_contract_id,),
                ).fetchall()
                repo_root_r = run_row_r["repo_root"]
                baseline_tree_r = ms_row_r["baseline_tree"]
                milestone_id_r = str(ms_row_r["milestone_id"])
                baseline_verify_ref_r = ms_row_r["baseline_verify_json"]

            fix_criteria: dict[str, dict[str, Any]] = {}
            for r in crit_rows_r:
                if r["kind"] != "fix":
                    continue
                cid = str(r["criterion_id"])
                cmd = str(r["check_cmd"] or "").strip()
                spec = json.loads(r["check_spec_json"]) if r["check_spec_json"] else None
                if repo_root_r and not cmd:
                    raise ValidationError(
                        "CHECK_CMD_REQUIRED",
                        f"Frozen fix criterion {cid!r} has no check_cmd; boundary_check prose is never executed. Amend the contract.",
                    )
                if repo_root_r and not (spec and (spec.get("fail_signature") or spec.get("targets"))):
                    raise ValidationError(
                        "INTENDED_FAILURE_REQUIRED",
                        f"Frozen fix criterion {cid!r} declares no fail_signature or pytest targets. Amend the contract.",
                    )
                fix_criteria[cid] = fix_check(cmd, spec)
            if fix_check_cmds:
                for cid, supplied_cmd in fix_check_cmds.items():
                    if cid not in fix_criteria:
                        raise ValidationError(
                            "INVALID_FIX_CRITERION",
                            f"fix_check_cmds references {cid!r}, which is not a frozen 'fix' criterion.",
                        )
                    if str(supplied_cmd).strip() != fix_criteria[cid]["cmd"]:
                        raise ValidationError(
                            "FIX_CMD_OVERRIDE_FORBIDDEN",
                            f"Cannot override frozen fix check command for {cid!r}; amend the contract instead.",
                        )

            assert ctr_row_r is not None
            v_cmds_r = coerce_verify_entries(json.loads(ctr_row_r["verify_cmds_json"]))
            if repo_root_r:
                assert_no_tracked_abs_paths(
                    repo_root_r, [e["cmd"] for e in v_cmds_r] + [c["cmd"] for c in fix_criteria.values() if c["cmd"]]
                )
            if repo_root_r and not baseline_tree_r:
                raise ConflictError(
                    "BASELINE_MISSING",
                    "Git-backed submission requires a captured milestone baseline_tree; wait for dependent baseline capture before editing.",
                )

            if repo_root_r:
                if verify_status == "passed" and not run_verify:
                    raise ValidationError(
                        "VERIFY_REQUIRED",
                        "Git-backed runs require --run-verify instead of self-attested verify_status='passed'.",
                    )
                if not capture_git and not (candidate_tree or "").strip():
                    if fix_criteria:
                        raise ValidationError(
                            "FIX_EVIDENCE_REQUIRED",
                            "Fix criteria require Git capture (--capture-git or candidate_tree) against baseline_tree.",
                        )
                    raise ValidationError(
                        "GIT_CAPTURE_REQUIRED",
                        "Git-backed runs require --capture-git (or a valid captured candidate_tree).",
                    )
                if v_cmds_r and not run_verify:
                    raise ValidationError(
                        "VERIFY_REQUIRED",
                        "Frozen contract includes verify_cmds; pass --run-verify instead of self-attested status.",
                    )

            need_git_ops = bool(repo_root_r)
            repo_info_r: dict[str, str] | None = (
                inspect_repo(repo_root_r) if (repo_root_r and need_git_ops) else None
            )

            if capture_git:
                if not repo_info_r:
                    raise ConflictError("BASELINE_MISSING", "capture_git requires run.repo_root.")
                if not baseline_tree_r:
                    raise ConflictError(
                        "BASELINE_MISSING",
                        "capture_git requires a captured milestone baseline_tree.",
                    )
                cap = capture_tree(self.store, repo_info_r["path"], scope=run_id)
                candidate_tree = str(cap["tree_sha"])
                diff_res = diff_trees(
                    self.store, repo_info_r, baseline_tree_r, candidate_tree, scope=run_id
                )
                diff_bytes = diff_res["diff_bytes"]
                diff_text = diff_res["diff_text"]
                changed_paths = diff_res["changed_paths"]
            elif repo_info_r:
                if not baseline_tree_r:
                    raise ConflictError(
                        "BASELINE_MISSING",
                        "Git-backed submission requires a captured milestone baseline_tree.",
                    )
                candidate_tree = resolve_and_materialize_tree(
                    self.store, repo_info_r, str(candidate_tree or ""), scope=run_id
                )
                diff_res = diff_trees(
                    self.store, repo_info_r, baseline_tree_r, candidate_tree, scope=run_id
                )
                diff_bytes = diff_res["diff_bytes"]
                diff_text = diff_res["diff_text"]
                changed_paths = diff_res["changed_paths"]

            if repo_info_r and not changed_paths and int(ctr_row_r["expects_edits"]) and not delta_note:
                raise ValidationError(
                    "EMPTY_DELTA_NOTE_REQUIRED",
                    "The captured tree has no changes against the baseline but the contract expects edits; "
                    "pass --empty-delta-note explaining why.",
                )

            if run_verify:
                if repo_info_r:
                    if not candidate_tree:
                        raise ValidationError(
                            "GIT_CAPTURE_REQUIRED",
                            "Git-backed verification requires --capture-git or candidate_tree.",
                        )
                    baseline_verify = (
                        self._baseline_verify_results(
                            repo_info_r,
                            run_id,
                            milestone_id_r,
                            str(observed_contract_id),
                            str(baseline_tree_r),
                            v_cmds_r,
                            baseline_verify_ref_r,
                        )
                        if any(e.get("compare") == "pytest" for e in v_cmds_r)
                        else None
                    )
                    with isolated_export(self.store, repo_info_r, candidate_tree, "verify", scope=run_id) as work_dir:
                        v_res = run_verify_commands(v_cmds_r, work_dir, baseline=baseline_verify)
                else:
                    v_res = run_verify_commands(v_cmds_r, self.store.project_root)
                verify_status = str(v_res["status"])
                verify_log_text = str(v_res["log_text"])
                verify_results = v_res["results"]
                if verify_status == "failed":
                    raise ValidationError(
                        "VERIFY_GATE_FAILED",
                        "Submit verify gate failed; fix verification failures before submitting.",
                        details={"results": v_res["results"], "log_excerpt": verify_log_text[-1000:]},
                    )

            effective_fix_checks: dict[str, dict[str, Any]] = {}
            if repo_root_r and fix_criteria:
                effective_fix_checks.update(fix_criteria)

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
        diff_sha = (
            self.store.put_blob(diff_bytes)
            if diff_bytes is not None
            else (self.store.put_blob(diff_text) if diff_text is not None else None)
        )
        log_sha = self.store.put_blob(verify_log_text) if verify_log_text is not None else None
        results_sha = self.store.put_blob(canonical_json(verify_results)) if verify_results is not None else None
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
                if dep_row is None or dep_row["status"] not in {"approved", "cancelled"}:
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
                    "verify_results_sha256": results_sha,
                    "empty_delta_note": delta_note,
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
                    verify_results_sha256, empty_delta_note, fix_gate_json, evidence_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    results_sha,
                    delta_note,
                    canonical_json(fix_gate) if fix_gate is not None else None,
                    evidence_sha,
                    now,
                ),
            )

            self._cancel_stale_round_questions(conn, milestone_id, "superseded by new submission")
            new_rev = int(ms_row["revision"]) + 1
            question_code: str | None = None
            if blocked:
                ms_status = "holding_for_user"
                hold_reason = "blocked_submission"
                question_code = self._next_question_code(conn, run_id)
                conn.execute(
                    """
                    INSERT INTO questions (
                        question_id, run_id, milestone_id, round_id, source_revision, code, kind,
                        finding_id, limitation_id, prompt, proposed_default, options_json,
                        status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'blocked_escalation', NULL, NULL, ?, 'resume', ?, 'open', ?)
                    """,
                    (
                        new_id("q"),
                        run_id,
                        milestone_id,
                        round_id,
                        new_rev,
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

            self._auto_ack_deliveries(conn, "run", run_id, milestone_id=milestone_id, role_or_agent="builder")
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

    def _baseline_verify_results(
        self,
        repo_info: dict[str, str],
        run_id: str,
        milestone_id: str,
        contract_id: str,
        baseline_tree: str,
        entries: list[dict[str, Any]],
        ref_json: str | None,
    ) -> list[dict[str, Any] | None]:
        """Return the baseline verify result for this frozen contract, computing it once if needed."""
        # Any malformed reference or record falls through to recomputation, which republishes the reference.
        try:
            ref = json.loads(ref_json) if ref_json else None
            data = (
                json.loads(self.store.get_blob_text(str(ref["blob_sha256"])))
                if isinstance(ref, dict) and ref.get("contract_id") == contract_id and ref.get("baseline_tree") == baseline_tree
                else None
            )
        except (DocketError, ValueError, KeyError):
            data = None
        cached = data.get("entries") if isinstance(data, dict) else None
        if (
            isinstance(cached, list)
            and data.get("format") == BASELINE_VERIFY_FORMAT
            and data.get("contract_id") == contract_id
            and data.get("baseline_tree") == baseline_tree
            and len(cached) == len(entries)
            and all(
                (c is None and e.get("compare") != "pytest")
                or (e.get("compare") == "pytest" and valid_baseline_result(c, e["cmd"]))
                for c, e in zip(cached, entries)
            )
        ):
            return cached
        with isolated_export(self.store, repo_info, baseline_tree, "vbase", scope=run_id) as work_dir:
            results = compute_baseline_verify(entries, work_dir)
        # The nonce keeps a recomputed blob's digest distinct from a corrupt file left at the old digest.
        blob_sha = self.store.put_blob(
            canonical_json(
                {
                    "format": BASELINE_VERIFY_FORMAT,
                    "contract_id": contract_id,
                    "baseline_tree": baseline_tree,
                    "computed_at": utc_now(),
                    "nonce": new_id("bv"),
                    "entries": results,
                }
            )
        )
        with self.store.write_tx() as conn:
            conn.execute(
                "UPDATE milestones SET baseline_verify_json = ? WHERE milestone_id = ? AND frozen_contract_id = ?",
                (
                    canonical_json({"contract_id": contract_id, "baseline_tree": baseline_tree, "blob_sha256": blob_sha}),
                    milestone_id,
                    contract_id,
                ),
            )
        return results

    def _assert_can_approve_round(
        self,
        conn: sqlite3.Connection,
        run_row: sqlite3.Row,
        ms_row: sqlite3.Row,
        rnd: sqlite3.Row | None,
        criteria_map: dict[str, sqlite3.Row],
        *,
        allow_override: bool = False,
        ignore_question_id: str | None = None,
    ) -> None:
        if rnd is None:
            raise ConflictError("ROUND_NOT_FOUND", "No round found to approve.")
        if not allow_override:
            open_def = conn.execute(
                """
                SELECT 1 FROM findings
                WHERE round_id = ? AND bucket = 'in_scope_defect'
                  AND status IN ('open', 'carried_regression', 'disputed')
                LIMIT 1
                """,
                (rnd["round_id"],),
            ).fetchone()
            if open_def is not None:
                raise ValidationError(
                    "VERDICT_CONFLICT",
                    "Cannot approve while blocking defects remain open on this round.",
                )
            if ignore_question_id is not None:
                open_q = conn.execute(
                    """
                    SELECT 1 FROM questions
                    WHERE run_id = ? AND milestone_id = ? AND status = 'open' AND question_id != ?
                    LIMIT 1
                    """,
                    (run_row["run_id"], ms_row["milestone_id"], ignore_question_id),
                ).fetchone()
            else:
                open_q = conn.execute(
                    """
                    SELECT 1 FROM questions
                    WHERE run_id = ? AND milestone_id = ? AND status = 'open'
                    LIMIT 1
                    """,
                    (run_row["run_id"], ms_row["milestone_id"]),
                ).fetchone()
            if open_q is not None:
                raise ValidationError(
                    "OPEN_QUESTIONS",
                    "Cannot approve milestone while open questions remain.",
                )
        fix_ids = {cid for cid, cr in criteria_map.items() if cr["kind"] == "fix"}
        fg_raw = rnd["fix_gate_json"]
        fg_obj = json.loads(fg_raw) if fg_raw else None
        if not allow_override and fix_ids and run_row["repo_root"]:
            legacy = sorted(cid for cid in fix_ids if not str(criteria_map[cid]["check_cmd"] or "").strip())
            if legacy:
                raise ValidationError(
                    "CHECK_CMD_REQUIRED",
                    f"Fix criteria {legacy} have no check_cmd; approval needs engine-run evidence or a human waiver.",
                )
            passed_checks: set[str] = set()
            for chk in ((fg_obj or {}).get("checks") or []):
                cid = str(chk.get("criterion_id"))
                if chk.get("status") != "passed" or cid not in fix_ids:
                    continue
                crit = criteria_map[cid]
                frozen = fix_check(
                    str(crit["check_cmd"]).strip(),
                    json.loads(crit["check_spec_json"]) if crit["check_spec_json"] else None,
                )
                frozen_cmd = frozen.pop("cmd")
                # canonical_json keeps the comparison type-sensitive (JSON true never equals 1).
                if chk.get("command") == frozen_cmd and canonical_json(chk.get("spec")) == canonical_json(frozen):
                    passed_checks.add(cid)
            missing = sorted(fix_ids - passed_checks)
            if not isinstance(fg_obj, dict) or fg_obj.get("overall") != "passed" or missing:
                raise ConflictError(
                    "FIX_EVIDENCE_MISSING",
                    "Cannot approve a Git-backed fix milestone without passing fail-before/pass-after evidence for every frozen fix criterion.",
                    details={"missing_fix_criteria": missing, "fix_gate": fg_obj},
                )
        elif not allow_override and isinstance(fg_obj, dict) and fg_obj.get("overall") not in {"passed", "skipped", None}:
            raise ConflictError(
                "FIX_EVIDENCE_MISSING",
                f"Cannot approve round with non-passing fix gate (overall={fg_obj.get('overall')!r}).",
                details={"fix_gate": fg_obj},
            )

        if allow_override:
            return

        if run_row["repo_root"]:
            if not rnd["candidate_tree"]:
                raise ConflictError(
                    "EVIDENCE_MISSING",
                    "Cannot approve a Git-backed round without a captured candidate_tree.",
                )
            ctr_row = conn.execute(
                "SELECT verify_cmds_json FROM contracts WHERE contract_id = ?",
                (rnd["contract_id"],),
            ).fetchone()
            v_cmds = coerce_verify_entries(json.loads(ctr_row["verify_cmds_json"])) if ctr_row else []
            if v_cmds and rnd["verify_status"] != "passed":
                raise ConflictError(
                    "VERIFY_EVIDENCE_MISSING",
                    f"Cannot approve Git-backed round without verify_status='passed' (got {rnd['verify_status']!r}).",
                )

    def _refresh_ready_dependent_baselines(
        self, run_id: str, *, only_milestone_id: str | None = None
    ) -> None:
        """Capture baseline (or release deferred non-Git dependent) once dependencies approve."""
        with self.store.read_tx() as conn:
            run_row = self._get_run(conn, run_id)
            repo_root = run_row["repo_root"]
            extra_filter = "AND milestone_id = ?" if only_milestone_id else ""
            params: list[Any] = [run_id] + ([only_milestone_id] if only_milestone_id else [])
            if repo_root:
                waiting = conn.execute(
                    f"""
                    SELECT milestone_id, code, depends_on_json, active_contract_id
                    FROM milestones
                    WHERE run_id = ? AND status = 'building' AND baseline_tree IS NULL {extra_filter}
                    ORDER BY seq
                    """,
                    params,
                ).fetchall()
            else:
                waiting = conn.execute(
                    f"""
                    SELECT milestone_id, code, depends_on_json, active_contract_id
                    FROM milestones
                    WHERE run_id = ? AND status = 'building'
                      AND depends_on_json != '[]' AND baseline_ref_json IS NULL {extra_filter}
                    ORDER BY seq
                    """,
                    params,
                ).fetchall()
            ready_targets = [
                ms for ms in waiting if self._deps_all_approved(conn, run_id, ms["depends_on_json"])
            ]
            sources = {
                str(ms["milestone_id"]): self._baseline_source(conn, run_id, ms["depends_on_json"])
                for ms in ready_targets
                if repo_root
            }
        if not ready_targets:
            return
        cap: dict[str, Any] | None = capture_tree(self.store, repo_root, scope=run_id) if repo_root else None
        records = {
            mid: self._baseline_record(repo_root, run_id, cap, src) for mid, src in sources.items() if cap is not None
        }
        now = utc_now()
        with self.store.write_tx() as conn:
            for ms in ready_targets:
                rec = records.get(str(ms["milestone_id"]))
                if rec is not None:
                    cur = conn.execute(
                        """
                        UPDATE milestones
                        SET baseline_tree = COALESCE(baseline_tree, ?),
                            baseline_ref_json = COALESCE(baseline_ref_json, ?),
                            revision = revision + 1, updated_at = ?
                        WHERE milestone_id = ? AND status = 'building' AND baseline_tree IS NULL
                        """,
                        (rec["tree_sha"], canonical_json(rec), now, ms["milestone_id"]),
                    )
                else:
                    cur = conn.execute(
                        """
                        UPDATE milestones
                        SET baseline_ref_json = COALESCE(baseline_ref_json, ?),
                            revision = revision + 1, updated_at = ?
                        WHERE milestone_id = ? AND status = 'building' AND baseline_ref_json IS NULL
                        """,
                        (json.dumps({"deferred_released": True}), now, ms["milestone_id"]),
                    )
                if cur.rowcount:
                    live_ms = conn.execute(
                        "SELECT active_contract_id FROM milestones WHERE milestone_id = ?",
                        (ms["milestone_id"],),
                    ).fetchone()
                    live_cid = (
                        live_ms["active_contract_id"] if live_ms is not None else ms["active_contract_id"]
                    )
                    self.store.emit_event(
                        conn,
                        "run",
                        run_id,
                        "contract.frozen",
                        milestone_id=str(ms["milestone_id"]),
                        target_role="builder",
                        payload={
                            "contract_id": live_cid,
                            "baseline_tree": rec["tree_sha"] if rec is not None else None,
                        },
                    )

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
        expected_round: int | None = None,
        resolved_keys: list[str] | None = None,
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

        norm_findings_in: list[dict[str, Any]] = []
        for idx, raw_f in enumerate(findings or []):
            item = dict(raw_f)
            if "baseline_reproduced" in item and not isinstance(item["baseline_reproduced"], bool):
                raise ValidationError(
                    "INVALID_FINDING",
                    f"Finding #{idx + 1} baseline_reproduced must be a JSON boolean, got {type(item['baseline_reproduced']).__name__}.",
                )
            norm_findings_in.append(item)

        payload = {
            "run_id": run_id,
            "milestone_ref": milestone_ref,
            "verdict": verdict,
            "summary": summary.strip(),
            "probe_note": (probe_note or "").strip() or None,
            "findings": norm_findings_in,
            "evidence_sha256": evidence_sha256,
            "expected_revision": expected_revision,
        }
        if expected_round is not None:
            payload["expected_round"] = int(expected_round)
        if resolved_keys is not None:
            payload["resolved_keys"] = list(resolved_keys)
        cached = self.store.lookup_operation(request_id, "round.decide", caller, payload)
        if cached is not None:
            if cached.get("milestone_status") == "approved":
                self._refresh_ready_dependent_baselines(run_id)
            return cached

        # Checked after the replay lookup so exact retries of pre-C verdicts still return their recorded result.
        for idx, item in enumerate(norm_findings_in, start=1):
            if "carries" not in item:
                continue
            if not (isinstance(item["carries"], str) and item["carries"].strip()):
                raise ValidationError("INVALID_FINDING", f"Finding #{idx} carries must be a finding key such as K1.")
            if str(item.get("bucket", "")).strip() != "in_scope_defect":
                raise ValidationError(
                    "DISPOSITION_REQUIRED",
                    f"Finding #{idx} carries {item['carries']!r} but only an in_scope_defect can carry an open defect.",
                )
        if resolved_keys is not None and not all(isinstance(k, str) and k.strip() for k in resolved_keys):
            raise ValidationError("DISPOSITION_REQUIRED", "resolved_keys must be finding keys such as K1.")

        # Mechanical baseline probes run strictly OUTSIDE SQLite write_tx(); keep payload immutable.
        effective_findings = copy.deepcopy(norm_findings_in)
        if any(str(f.get("probe_cmd") or "").strip() for f in effective_findings):
            if expected_revision is None:
                raise ValidationError(
                    "PROBE_PIN_REQUIRED",
                    "Findings with probe_cmd require --expected-revision so the probe stays bound to the reviewed round.",
                )
            probe_specs: dict[int, dict[str, Any]] = {}
            for idx, item in enumerate(effective_findings):
                pcmd = str(item.get("probe_cmd") or "").strip()
                if pcmd:
                    probe_fields = {"probe_signature": "fail_signature", "probe_timeout_s": "timeout_s"}
                    _, pspec = normalize_check_spec(
                        {"check_cmd": pcmd, **{dst: item[src] for src, dst in probe_fields.items() if src in item}},
                        f"finding #{idx + 1} probe",
                        "feature",
                    )
                    probe_specs[idx] = {"cmd": pcmd, **(pspec or {})}
            with self.store.read_tx() as conn:
                run_row_r = self._get_run(conn, run_id)
                ms_row_r = self._get_milestone(conn, run_id, milestone_ref)
                authorize(
                    caller,
                    "round.decide",
                    authority_mode=run_row_r["authority_mode"],
                    role_mode=run_row_r["role_mode"],
                )
                self._check_revision(ms_row_r, expected_revision, "Milestone")
                repo_root_r = run_row_r["repo_root"]
                baseline_r = ms_row_r["baseline_tree"]
            if repo_root_r and baseline_r:
                repo_info_r = inspect_repo(repo_root_r)
                for idx, pspec in probe_specs.items():
                    pres = probe_baseline(
                        self.store,
                        repo_info_r,
                        baseline_r,
                        pspec["cmd"],
                        timeout=int(pspec["timeout_s"]),
                        signature=pspec.get("fail_signature"),
                        scope=run_id,
                    )
                    effective_findings[idx]["baseline_reproduced"] = bool(pres["baseline_reproduced"])

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            authorize(
                caller,
                "round.decide",
                authority_mode=run_row["authority_mode"],
                role_mode=run_row["role_mode"],
            )
            if (
                self.store.bound_session is not None
                and evidence_sha256 is None
                and expected_revision is None
                and expected_round is None
            ):
                raise ValidationError(
                    "DECIDE_PIN_REQUIRED",
                    "Bound session verdicts must specify --evidence-sha256, --expected-revision, or --round.",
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
            if expected_round is not None and int(rnd["round_number"]) != int(expected_round):
                raise ConflictError(
                    "ROUND_MISMATCH",
                    f"Expected round {int(expected_round)}, but latest submitted round is {int(rnd['round_number'])}.",
                )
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

            # A key's latest occurrence decides whether it is still open; blocked rounds carry no findings.
            latest_status: dict[str, str] = {}
            max_key = 0
            for kr in conn.execute(
                """
                SELECT f.finding_key, f.status, f.bucket
                FROM findings f JOIN rounds r ON r.round_id = f.round_id
                WHERE f.milestone_id = ? AND r.round_number < ? AND f.finding_key IS NOT NULL
                ORDER BY r.round_number, f.created_at
                """,
                (milestone_id, int(rnd["round_number"])),
            ).fetchall():
                key = str(kr["finding_key"])
                latest_status[key] = str(kr["status"]) if kr["bucket"] == "in_scope_defect" else "not_blocking"
                if key[1:].isdigit():
                    max_key = max(max_key, int(key[1:]))
            open_keys = {k for k, st in latest_status.items() if st in {"open", "carried_regression"}}
            carries = [str(f["carries"]).strip() for f in effective_findings if f.get("carries")]
            resolved = [str(k).strip() for k in (resolved_keys or [])]
            if verdict == "approve" and carries:
                raise ValidationError("VERDICT_CONFLICT", f"Cannot approve while carrying open defects {carries}.")
            disposed = carries + resolved
            problems: list[str] = []
            if len(set(disposed)) != len(disposed):
                problems.append(f"keys disposed more than once: {sorted({k for k in disposed if disposed.count(k) > 1})}")
            if set(disposed) - open_keys:
                problems.append(f"keys that are not open: {sorted(set(disposed) - open_keys)}")
            if open_keys - set(disposed):
                problems.append(f"open keys neither carried nor resolved: {sorted(open_keys - set(disposed))}")
            if problems:
                raise ValidationError(
                    "DISPOSITION_REQUIRED",
                    "Dispose every open defect from the last reviewed round: carry it with \"carries\": \"K#\" "
                    "on a finding or list it in --resolved. " + "; ".join(problems),
                    details={"open_keys": sorted(open_keys)},
                )
            for key in resolved:
                conn.execute(
                    """
                    UPDATE findings SET status = 'resolved', resolution_note = ?, updated_at = ?
                    WHERE milestone_id = ? AND finding_key = ? AND status IN ('open', 'carried_regression')
                    """,
                    (f"Resolved in round {int(rnd['round_number'])}", utc_now(), milestone_id, key),
                )

            round_id = str(rnd["round_id"])
            now = utc_now()
            new_rev = int(ms_row["revision"]) + 1
            created_findings: list[dict[str, Any]] = []
            blocking_defects = 0
            holding_questions: list[str] = []
            demoted_findings: list[str] = []

            for raw_f in effective_findings:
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

                    if baseline_repro and crit["kind"] != "fix":
                        bucket = "queued_note"
                        f_status = "queued"
                        res_note = "Demoted from in_scope_defect: baseline_reproduced on non-fix criterion."
                        demoted_findings.append(f_code)
                    else:
                        # Checked on the effective blocker, after bucket normalization and baseline demotion.
                        missing = [
                            k for k in ("scenario", "impact") if not (isinstance(raw_f.get(k), str) and raw_f[k].strip())
                        ]
                        if missing:
                            raise ValidationError(
                                "BLOCKER_EVIDENCE_REQUIRED",
                                f"Blocking finding {f_code!r} needs a reachable failure scenario and its impact; missing {missing}.",
                            )
                        f_status = "carried_regression" if raw_f.get("carries") else "open"
                        blocking_defects += 1
                elif bucket == "holding_question":
                    f_status = "open"
                else:
                    f_status = "queued"

                finding_id = new_id("fnd")
                if raw_f.get("carries"):
                    f_key = str(raw_f["carries"]).strip()
                else:
                    max_key += 1
                    f_key = f"K{max_key}"
                conn.execute(
                    """
                    INSERT INTO findings (
                        finding_id, round_id, milestone_id, code, bucket, criterion_id,
                        title, observation, paths_json, baseline_reproduced, limitation_id,
                        status, resolution_note, created_at, updated_at, finding_key, scenario, impact
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        f_key,
                        str(raw_f.get("scenario") or "").strip() or None,
                        str(raw_f.get("impact") or "").strip() or None,
                    ),
                )
                if bucket == "holding_question":
                    q_code = self._next_question_code(conn, run_id)
                    opts = [str(o).strip() for o in (raw_f.get("options") or []) if str(o).strip()]
                    conn.execute(
                        """
                        INSERT INTO questions (
                            question_id, run_id, milestone_id, round_id, source_revision, code, kind,
                            finding_id, limitation_id, prompt, proposed_default, options_json,
                            status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'holding_question', ?, NULL, ?, ?, ?, 'open', ?)
                        """,
                        (
                            new_id("q"),
                            run_id,
                            milestone_id,
                            round_id,
                            new_rev,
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
                    {
                        "key": f_key,
                        "code": f_code,
                        "bucket": bucket,
                        "status": f_status,
                        "criterion_id": crit_id,
                        "title": title,
                        "observation": obs,
                        "tag": str(raw_f.get("tag") or crit_id or "scope"),
                    }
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
                self._assert_can_approve_round(conn, run_row, ms_row, rnd, criteria_map, allow_override=False)
                conn.execute(
                    """
                    UPDATE findings
                    SET status = 'resolved', resolution_note = COALESCE(resolution_note, 'Resolved by approved round'),
                        updated_at = ?
                    WHERE milestone_id = ? AND bucket = 'in_scope_defect' AND finding_key IS NULL
                      AND status IN ('open', 'carried_regression')
                    """,
                    (now, milestone_id),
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
                if holding_questions:
                    raise ValidationError(
                        "VERDICT_CONFLICT",
                        "Cannot return 'changes_requested' while holding_question findings are open; use verdict='holding_for_user'.",
                    )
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
                            question_id, run_id, milestone_id, round_id, source_revision, code, kind,
                            finding_id, limitation_id, prompt, proposed_default, options_json,
                            status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'round_cap_escalation', NULL, NULL, ?, 'grant_round', ?, 'open', ?)
                        """,
                        (
                            new_id("q"),
                            run_id,
                            milestone_id,
                            round_id,
                            new_rev,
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
            conn.execute(
                """
                UPDATE milestones
                SET status = ?, correction_rounds = ?, hold_reason = ?, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (ms_status, correction_rounds, hold_reason, new_rev, now, milestone_id),
            )
            self._auto_ack_deliveries(conn, "run", run_id, milestone_id=milestone_id, role_or_agent="reviewer")
            event_id = self.store.emit_event(
                conn,
                "run",
                run_id,
                event_type,
                milestone_id=milestone_id,
                target_role=target_role,
                payload={
                    "round_id": round_id,
                    "round_number": int(rnd["round_number"]),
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

        result, replayed = self.store.run_idempotent_ex(request_id, "round.decide", caller, payload, op)
        if result.get("milestone_status") == "approved":
            self._refresh_ready_dependent_baselines(run_id)
        if not replayed and self.feedback_state_dir is not None:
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
            new_rev = int(ms_row["revision"]) + 1
            conn.execute(
                """
                INSERT INTO questions (
                    question_id, run_id, milestone_id, round_id, source_revision, code, kind,
                    finding_id, limitation_id, prompt, proposed_default, options_json,
                    status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'dispute_limitation', ?, ?, ?, 'covered', ?, 'open', ?)
                """,
                (
                    new_id("q"),
                    run_id,
                    milestone_id,
                    rnd["round_id"],
                    new_rev,
                    q_code,
                    fnd["finding_id"],
                    limitation_id,
                    f"Builder disputes {finding_code} ({fnd['title']}) under {limitation_id} ({lim['statement']}): {note.strip()}",
                    canonical_json(["covered", "not_covered", "retire_limitation"]),
                    now,
                ),
            )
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
        verified: tuple[Any, ...] | None = None
        if self.store.lookup_operation(request_id, "question.answer", caller, payload) is None:
            with self.store.read_tx() as conn:
                run_r = self._get_run(conn, run_id)
                q_r = conn.execute(
                    "SELECT question_id, kind, status, created_at FROM questions WHERE run_id = ? AND code = ?",
                    (run_id, question_code),
                ).fetchone()
                needs_human = (
                    caller in {"planner", "orchestrator"}
                    and run_r["authority_mode"] == "planner-proxy"
                    and q_r is not None
                    and q_r["status"] == "open"
                    and q_r["kind"] in HUMAN_ONLY_QUESTION_KINDS
                )
                binding = self._planner_binding(conn, run_id) if needs_human else None
            if needs_human:
                self._require_human_input(binding, user_instruction, str(q_r["created_at"]))
                verified = (str(q_r["question_id"]), binding)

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
            if (
                caller in {"planner", "orchestrator"}
                and run_row["authority_mode"] == "planner-proxy"
                and q_row["kind"] in HUMAN_ONLY_QUESTION_KINDS
                and verified != (str(q_row["question_id"]), self._planner_binding(conn, run_id))
            ):
                raise AuthError(
                    "HUMAN_INPUT_UNVERIFIED",
                    "The question or planner session changed after the user's reply was verified; re-run the answer.",
                )

            clean_choice = choice.strip()
            opts = json.loads(q_row["options_json"])
            if opts and clean_choice not in opts:
                raise ValidationError(
                    "INVALID_ANSWER_CHOICE",
                    f"Choice {clean_choice!r} not in allowed options {opts!r}.",
                )

            now = utc_now()
            self._auto_ack_deliveries(conn, "run", run_id, milestone_id=None, role_or_agent="orchestrator")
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
            approved_via_waiver = False
            waived_findings: list[dict[str, Any]] = []

            if milestone_id is not None:
                ms_row = conn.execute(
                    "SELECT * FROM milestones WHERE milestone_id = ?", (milestone_id,)
                ).fetchone()
                assert ms_row is not None
                ms_status = str(ms_row["status"])
                new_rev = int(ms_row["revision"]) + 1
                max_corr = int(ms_row["max_correction_rounds"])
                corr_rounds = int(ms_row["correction_rounds"])
                hold_reason = ms_row["hold_reason"]
                q_kind = str(q_row["kind"])

                expected_state_map = {
                    "holding_question": "holding_for_user",
                    "dispute_limitation": "holding_for_user",
                    "blocked_escalation": "holding_for_user",
                    "round_cap_escalation": "escalated",
                }
                if q_kind in expected_state_map and ms_status != expected_state_map[q_kind]:
                    raise ConflictError(
                        "QUESTION_STALE",
                        f"Question {question_code!r} ({q_kind}) is stale while milestone is {ms_status!r}.",
                    )

                other_open = conn.execute(
                    "SELECT 1 FROM questions WHERE run_id = ? AND milestone_id = ? AND status = 'open' AND question_id != ? LIMIT 1",
                    (run_id, milestone_id, q_row["question_id"]),
                ).fetchone()
                if q_row["round_id"] is not None:
                    rnd = conn.execute(
                        "SELECT * FROM rounds WHERE round_id = ?",
                        (q_row["round_id"],),
                    ).fetchone()
                    if rnd is None or int(rnd["round_number"]) != int(ms_row["current_round"]):
                        raise ConflictError(
                            "QUESTION_STALE",
                            f"Question {question_code!r} belongs to an earlier round and is superseded.",
                        )
                else:
                    rnd = conn.execute(
                        "SELECT * FROM rounds WHERE milestone_id = ? AND round_number = ?",
                        (milestone_id, int(ms_row["current_round"])),
                    ).fetchone()

                criteria_map: dict[str, sqlite3.Row] = {}
                if rnd is not None:
                    criteria_rows = conn.execute(
                        "SELECT * FROM criteria WHERE contract_id = ?", (rnd["contract_id"],)
                    ).fetchall()
                    criteria_map = {row["criterion_id"]: row for row in criteria_rows}

                if q_kind == "dispute_limitation":
                    fnd = conn.execute(
                        "SELECT * FROM findings WHERE finding_id = ?", (q_row["finding_id"],)
                    ).fetchone()
                    assert fnd is not None and rnd is not None
                    if clean_choice == "covered":
                        if q_row["limitation_id"]:
                            lim_chk = conn.execute(
                                "SELECT status FROM accepted_limitations WHERE limitation_id = ?",
                                (q_row["limitation_id"],),
                            ).fetchone()
                            if lim_chk is None or lim_chk["status"] != "active":
                                raise ConflictError(
                                    "LIMITATION_NOT_ACTIVE",
                                    f"Limitation {q_row['limitation_id']!r} is retired or missing.",
                                )
                            crit_row = criteria_map.get(fnd["criterion_id"]) if fnd["criterion_id"] else None
                            if crit_row is not None and crit_row["supersedes_limitation_id"] == q_row["limitation_id"]:
                                raise ConflictError(
                                    "LIMITATION_SUPERSEDED",
                                    f"Criterion {fnd['criterion_id']!r} explicitly supersedes {q_row['limitation_id']!r}.",
                                )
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
                            self._assert_can_approve_round(
                                conn,
                                run_row,
                                ms_row,
                                rnd,
                                criteria_map,
                                allow_override=False,
                                ignore_question_id=str(q_row["question_id"]),
                            )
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
                            ms_status, hold_reason, corr_rounds = self._apply_changes_requested_or_escalate(
                                conn,
                                run_id,
                                ms_row,
                                rnd,
                                corr_rounds,
                                max_corr,
                                now,
                                count_round=(rnd is None or rnd["verdict"] not in {"changes_requested", "escalated"}),
                            )
                    elif clean_choice in {"not_covered", "retire_limitation"}:
                        if clean_choice == "retire_limitation" and q_row["limitation_id"]:
                            retired_limitation = str(q_row["limitation_id"])
                            self._retire_limitation_in_tx(
                                conn,
                                caller,
                                retired_limitation,
                                reason=note.strip() or "Retired during finding dispute",
                                user_instruction=user_instruction,
                                now=now,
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
                            ms_status, hold_reason, corr_rounds = self._apply_changes_requested_or_escalate(
                                conn,
                                run_id,
                                ms_row,
                                rnd,
                                corr_rounds,
                                max_corr,
                                now,
                                count_round=(rnd is None or rnd["verdict"] not in {"changes_requested", "escalated"}),
                            )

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
                        if rnd is not None:
                            non_approve_answer = conn.execute(
                                """
                                SELECT 1 FROM questions
                                WHERE run_id = ? AND milestone_id = ? AND kind = 'holding_question'
                                  AND status = 'answered' AND answer_choice != 'approve'
                                  AND round_id = ?
                                LIMIT 1
                                """,
                                (run_id, milestone_id, rnd["round_id"]),
                            ).fetchone()
                        else:
                            non_approve_answer = conn.execute(
                                """
                                SELECT 1 FROM questions
                                WHERE run_id = ? AND milestone_id = ? AND kind = 'holding_question'
                                  AND status = 'answered' AND answer_choice != 'approve'
                                  AND round_id IS NULL
                                LIMIT 1
                                """,
                                (run_id, milestone_id),
                            ).fetchone()
                        if (
                            clean_choice == "approve"
                            and non_approve_answer is None
                            and rnd is not None
                            and open_defects is None
                        ):
                            self._assert_can_approve_round(
                                conn,
                                run_row,
                                ms_row,
                                rnd,
                                criteria_map,
                                allow_override=False,
                                ignore_question_id=str(q_row["question_id"]),
                            )
                            conn.execute(
                                """
                                UPDATE rounds SET status = 'approved', verdict = 'approve', decided_at = ?
                                WHERE round_id = ?
                                """,
                                (now, rnd["round_id"]),
                            )
                            ms_status = "approved"
                            hold_reason = None
                        else:
                            ms_status, hold_reason, corr_rounds = self._apply_changes_requested_or_escalate(
                                conn, run_id, ms_row, rnd, corr_rounds, max_corr, now
                            )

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
                                "UPDATE rounds SET status = 'changes_requested', verdict = 'changes_requested' WHERE round_id = ?",
                                (rnd["round_id"],),
                            )
                    elif clean_choice == "accept_as_is":
                        self._assert_can_approve_round(
                            conn,
                            run_row,
                            ms_row,
                            rnd,
                            criteria_map,
                            allow_override=True,
                            ignore_question_id=str(q_row["question_id"]),
                        )
                        ms_status = "approved"
                        hold_reason = None
                        approved_via_waiver = True
                        if rnd is not None:
                            w_rows = conn.execute(
                                """
                                SELECT code, bucket, criterion_id, title, observation
                                FROM findings
                                WHERE round_id = ? AND bucket = 'in_scope_defect'
                                  AND status IN ('open', 'carried_regression', 'disputed')
                                ORDER BY code
                                """,
                                (rnd["round_id"],),
                            ).fetchall()
                            waived_findings = [
                                {
                                    "code": str(r["code"]),
                                    "bucket": str(r["bucket"]),
                                    "status": "waived",
                                    "criterion_id": r["criterion_id"],
                                    "title": str(r["title"]),
                                    "observation": str(r["observation"]),
                                    "tag": str(r["criterion_id"] or "scope"),
                                }
                                for r in w_rows
                            ]
                            waive_note = f"waived via accept_as_is: {note.strip()}".strip(": ")
                            conn.execute(
                                """
                                UPDATE findings
                                SET status = 'waived', resolution_note = ?, updated_at = ?
                                WHERE round_id = ? AND bucket = 'in_scope_defect'
                                  AND status IN ('open', 'carried_regression', 'disputed')
                                """,
                                (
                                    waive_note,
                                    now,
                                    rnd["round_id"],
                                ),
                            )
                            conn.execute(
                                """
                                UPDATE rounds
                                SET status = 'approved', verdict = 'approve',
                                    verdict_by = ?, verdict_summary = ?, decided_at = ?
                                WHERE round_id = ?
                                """,
                                (caller, waive_note, now, rnd["round_id"]),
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
                    SET status = ?, max_correction_rounds = ?, correction_rounds = ?,
                        hold_reason = ?, revision = ?, updated_at = ?
                    WHERE milestone_id = ?
                    """,
                    (ms_status, max_corr, corr_rounds, hold_reason, new_rev, now, milestone_id),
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
                "correction_rounds": corr_rounds if milestone_id is not None else 0,
                "approved_via_waiver": approved_via_waiver,
                "waived_findings": waived_findings,
                "run_ready_to_finish": run_ready,
                "revision": new_rev,
                "event_id": event_id,
            }

        res, replayed = self.store.run_idempotent_ex(request_id, "question.answer", caller, payload, op)
        if res.get("milestone_status") in {"approved", "cancelled"}:
            self._refresh_ready_dependent_baselines(run_id)
        if (
            not replayed
            and res.get("milestone_status") == "approved"
            and self.feedback_state_dir is not None
            and res.get("milestone_id") is not None
        ):
            from .feedback import record_decision_feedback

            with self.store.read_tx() as conn:
                ms_info = conn.execute(
                    "SELECT code, builder_model, reviewer_model FROM milestones WHERE milestone_id = ?",
                    (res["milestone_id"],),
                ).fetchone()
            if ms_info is not None:
                record_decision_feedback(
                    run_id,
                    str(ms_info["code"]),
                    ms_info["builder_model"],
                    ms_info["reviewer_model"],
                    {
                        "verdict": "approve",
                        "correction_rounds": int(res.get("correction_rounds", 0)),
                        "approved_via_waiver": bool(res.get("approved_via_waiver")),
                        "findings": list(res.get("waived_findings") or []),
                    },
                    state_dir=self.feedback_state_dir,
                )
        return res

    def add_limitation(
        self,
        caller: str,
        *,
        statement: str,
        paths: list[str],
        rationale: str,
        failure_signature: str = "",
        user_instruction: str | None = None,
        authority_mode: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        proj_mode = self.store.project_authority_mode()
        if authority_mode is not None and authority_mode != proj_mode:
            raise ValidationError(
                "AUTHORITY_MODE_CONFLICT",
                f"Limitation authority_mode must match project mode {proj_mode!r}, got {authority_mode!r}.",
            )
        authorize(
            caller,
            "limitation.add",
            authority_mode=proj_mode,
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
        authority_mode: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        proj_mode = self.store.project_authority_mode()
        if authority_mode is not None and authority_mode != proj_mode:
            raise ValidationError(
                "AUTHORITY_MODE_CONFLICT",
                f"Limitation authority_mode must match project mode {proj_mode!r}, got {authority_mode!r}.",
            )
        authorize(
            caller,
            "limitation.retire",
            authority_mode=proj_mode,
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
            new_rev, event_id = self._retire_limitation_in_tx(
                conn,
                caller,
                limitation_id,
                reason=reason,
                user_instruction=user_instruction,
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
            if (reviewer_harness or reviewer_model) and (
                ms_row["frozen_contract_id"] is not None
                or ms_row["status"] not in {"planning", "critique"}
            ):
                raise ConflictError(
                    "USE_HANDOFF",
                    "Reviewer cannot be reassigned after freeze; use `milestone handoff` instead.",
                )

            new_bh = builder_harness or ms_row["builder_harness"]
            new_bm = builder_model or ms_row["builder_model"]
            new_rh = reviewer_harness or ms_row["reviewer_harness"]
            new_rm = reviewer_model or ms_row["reviewer_model"]
            new_rev = int(ms_row["revision"]) + 1
            milestone_id = str(ms_row["milestone_id"])
            now = utc_now()
            conn.execute(
                """
                UPDATE milestones
                SET builder_harness = ?, builder_model = ?, reviewer_harness = ?,
                    reviewer_model = ?, revision = ?, updated_at = ?
                WHERE milestone_id = ?
                """,
                (new_bh, new_bm, new_rh, new_rm, new_rev, now, milestone_id),
            )
            if builder_harness or builder_model:
                conn.execute(
                    """
                    UPDATE sessions
                    SET harness = ?, model = ?, updated_at = ?
                    WHERE workflow_kind = 'run' AND milestone_id = ? AND role = 'builder'
                      AND (pane_id IS NULL OR pane_id = '') AND status IN ('pending', 'active', 'idle')
                    """,
                    (new_bh, new_bm, now, milestone_id),
                )
            if reviewer_harness or reviewer_model:
                conn.execute(
                    """
                    UPDATE sessions
                    SET harness = ?, model = ?, updated_at = ?
                    WHERE workflow_kind = 'run' AND milestone_id = ? AND role = 'reviewer'
                      AND (pane_id IS NULL OR pane_id = '') AND status IN ('pending', 'active', 'idle')
                    """,
                    (new_rh, new_rm, now, milestone_id),
                )
                cur_ret_rev = conn.execute(
                    """
                    UPDATE sessions
                    SET status = 'retired', retired_reason = 'milestone reassigned pre-freeze',
                        updated_at = ?, closed_at = ?
                    WHERE workflow_kind = 'run' AND milestone_id = ? AND role = 'reviewer'
                      AND pane_id IS NOT NULL AND pane_id != '' AND status IN ('pending', 'active', 'idle')
                    """,
                    (now, now, milestone_id),
                )
                if cur_ret_rev.rowcount > 0 and ms_row["status"] == "critique":
                    max_r_gen = int(
                        conn.execute(
                            """
                            SELECT COALESCE(MAX(generation), 0) FROM sessions
                            WHERE workflow_kind = 'run' AND milestone_id = ? AND role = 'reviewer'
                            """,
                            (milestone_id,),
                        ).fetchone()[0]
                    )
                    new_r_sid = new_id("ses")
                    new_r_gen = max_r_gen + 1
                    r_logical = normalize_herdr_name(f"{ms_row['code']}-reviewer-g{new_r_gen}")
                    r_hname = self._make_herdr_name(r_logical, new_r_sid)
                    max_prior_ev = int(
                        conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0]
                    )
                    conn.execute(
                        """
                        INSERT INTO sessions (
                            session_id, workflow_kind, workflow_id, milestone_id, role,
                            agent_name, herdr_name, harness, model, generation, last_seen_event_id,
                            status, created_at, updated_at
                        ) VALUES (?, 'run', ?, ?, 'reviewer', ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            new_r_sid,
                            run_id,
                            milestone_id,
                            r_logical,
                            r_hname,
                            new_rh,
                            new_rm,
                            new_r_gen,
                            max_prior_ev,
                            now,
                            now,
                        ),
                    )
                    self.store.emit_event(
                        conn,
                        "run",
                        run_id,
                        "contract.critique_required",
                        milestone_id=milestone_id,
                        target_role="reviewer",
                        payload={"contract_id": ms_row["active_contract_id"], "session_id": new_r_sid},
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
            logical_name = normalize_herdr_name(f"{ms_row['code']}-{role}-g{new_gen}")
            herdr_name = self._make_herdr_name(logical_name, new_session_id)
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, workflow_kind, workflow_id, milestone_id, role,
                    agent_name, herdr_name, harness, model, generation, status, created_at, updated_at
                ) VALUES (?, 'run', ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    new_session_id,
                    run_id,
                    milestone_id,
                    role,
                    logical_name,
                    herdr_name,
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
                    "milestone_status": ms_row["status"],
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

    def _integration_plan(self, conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
        """Collect the checks a final-tree integration runs and the approved inputs it is bound to."""
        ms_rows = conn.execute(
            "SELECT milestone_id, code, status, baseline_tree, frozen_contract_id FROM milestones WHERE run_id = ? ORDER BY seq",
            (run_id,),
        ).fetchall()
        initial = next((str(r["baseline_tree"]) for r in ms_rows if r["status"] != "cancelled" and r["baseline_tree"]), None)
        inputs: list[list[Any]] = []
        entries: dict[str, dict[str, Any]] = {}

        def add(entry: dict[str, Any], source: str) -> None:
            key = canonical_json(entry)
            entries.setdefault(key, {"entry": entry, "sources": []})["sources"].append(source)

        for ms in ms_rows:
            if ms["status"] != "approved":
                continue
            rnd = conn.execute(
                "SELECT round_id, candidate_tree FROM rounds WHERE milestone_id = ? ORDER BY round_number DESC LIMIT 1",
                (ms["milestone_id"],),
            ).fetchone()
            inputs.append([ms["code"], ms["frozen_contract_id"], rnd["round_id"] if rnd else None, rnd["candidate_tree"] if rnd else None])
            for cr in conn.execute(
                "SELECT criterion_id, kind, check_cmd, check_spec_json FROM criteria WHERE contract_id = ? ORDER BY criterion_id",
                (ms["frozen_contract_id"],),
            ).fetchall():
                if not str(cr["check_cmd"] or "").strip():
                    continue
                spec = json.loads(cr["check_spec_json"]) if cr["check_spec_json"] else {}
                # Integration checks the final assertion: feature checks exit 0; pytest-mode fix checks need
                # their targets passing with no new failures against the initial baseline.
                entry = {"cmd": str(cr["check_cmd"]).strip(), "timeout_s": int(spec.get("timeout_s") or DEFAULT_FIX_TIMEOUT)}
                if cr["kind"] == "fix" and spec.get("compare") == "pytest":
                    entry.update({"compare": "pytest", "targets": list(spec.get("targets") or [])})
                add(entry, f"{ms['code']}:{cr['criterion_id']}")
            ctr = conn.execute(
                "SELECT verify_cmds_json FROM contracts WHERE contract_id = ?", (ms["frozen_contract_id"],)
            ).fetchone()
            for idx, v in enumerate(coerce_verify_entries(json.loads(ctr["verify_cmds_json"]) if ctr else []), start=1):
                add(v, f"{ms['code']}:verify#{idx}")
        return {
            "initial_baseline": initial,
            "inputs": inputs,
            "input_hash": sha256_json({"initial_baseline": initial, "inputs": inputs}),
            "entries": list(entries.values()),
        }

    def integrate_run(self, caller: str, run_id: str, *, request_id: str | None = None) -> dict[str, Any]:
        """Re-run every approved milestone's frozen checks and verify set on the current tree against the initial baseline."""
        payload = {"run_id": run_id}
        cached = self.store.lookup_operation(request_id, "run.integrate", caller, payload)
        if cached is not None:
            return cached
        with self.store.read_tx() as conn:
            run_row = self._get_run(conn, run_id)
            authorize(caller, "run.integrate", authority_mode=run_row["authority_mode"], role_mode=run_row["role_mode"])
            if run_row["status"] != "active":
                raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is {run_row['status']!r}.")
            if not run_row["repo_root"]:
                raise ValidationError("INTEGRATION_NOT_APPLICABLE", "Integration checks need a Git-backed run.")
            plan = self._integration_plan(conn, run_id)
        repo_root = str(run_row["repo_root"])
        initial = plan["initial_baseline"]
        if not initial:
            raise ConflictError("INITIAL_BASELINE_MISSING", "No milestone in this run has a captured baseline tree.")
        repo_info = inspect_repo(repo_root)
        tree = str(capture_tree(self.store, repo_root, scope=run_id)["tree_sha"])
        entries = [e["entry"] for e in plan["entries"]]
        try:
            with isolated_export(self.store, repo_info, initial, "intbase", scope=run_id) as base_dir:
                baseline = compute_baseline_verify(entries, base_dir)
        except DocketError as exc:
            raise ConflictError(
                "INITIAL_BASELINE_MISSING",
                f"Initial baseline {initial} could not be exported: {exc.message}",
                details={"initial_baseline": initial},
            ) from exc
        with isolated_export(self.store, repo_info, tree, "integrate", scope=run_id) as work_dir:
            res = run_verify_commands(entries, work_dir, baseline=baseline)
        for result, item in zip(res["results"], plan["entries"]):
            result["sources"] = item["sources"]
        record = {
            "tree": tree,
            "initial_baseline": initial,
            "input_hash": plan["input_hash"],
            "status": "failed" if res["status"] == "failed" else "passed",
            "results_sha256": self.store.put_blob(canonical_json(res["results"])),
            "log_sha256": self.store.put_blob(res["log_text"]),
            "at": utc_now(),
        }

        def op(conn: sqlite3.Connection) -> dict[str, Any]:
            run_row = self._get_run(conn, run_id)
            authorize(caller, "run.integrate", authority_mode=run_row["authority_mode"], role_mode=run_row["role_mode"])
            if run_row["status"] != "active":
                raise ConflictError("RUN_NOT_ACTIVE", f"Run {run_id!r} is {run_row['status']!r}.")
            conn.execute(
                "UPDATE runs SET integration_json = ?, updated_at = ? WHERE run_id = ?",
                (canonical_json(record), utc_now(), run_id),
            )
            return {"run_id": run_id, **record, "results": res["results"]}

        return self.store.run_idempotent(request_id, "run.integrate", caller, payload, op)

    def finish_run(
        self,
        caller: str,
        run_id: str,
        *,
        integration_override: bool = False,
        user_instruction: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"run_id": run_id}
        if integration_override:
            payload.update({"integration_override": True, "user_instruction": user_instruction})
        current_tree: str | None = None
        if self.store.lookup_operation(request_id, "run.finish", caller, payload) is None:
            with self.store.read_tx() as conn:
                run_row_r = self._get_run(conn, run_id)
            if run_row_r["repo_root"] and run_row_r["status"] == "active" and not integration_override:
                current_tree = str(capture_tree(self.store, run_row_r["repo_root"], scope=run_id)["tree_sha"])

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
            integration = json.loads(run_row["integration_json"]) if run_row["integration_json"] else None
            if integration_override and not run_row["repo_root"]:
                raise ValidationError(
                    "INTEGRATION_NOT_APPLICABLE",
                    "--integration-override applies only to Git-backed runs; finish this run without it.",
                )
            if integration_override:
                authorize(
                    caller,
                    "run.finish_override",
                    authority_mode=run_row["authority_mode"],
                    role_mode=run_row["role_mode"],
                    user_instruction=user_instruction,
                )
                if not (user_instruction or "").strip():
                    raise ValidationError("USER_INSTRUCTION_REQUIRED", "An integration override needs the human instruction.")
                integration = {
                    "override": {"by": caller, "instruction": user_instruction.strip(), "at": utc_now()},
                    "previous": integration,
                }
                conn.execute("UPDATE runs SET integration_json = ? WHERE run_id = ?", (canonical_json(integration), run_id))
            elif run_row["repo_root"]:
                plan = self._integration_plan(conn, run_id)
                if (
                    not integration
                    or integration.get("status") != "passed"
                    or integration.get("tree") != current_tree
                    or integration.get("input_hash") != plan["input_hash"]
                ):
                    raise ConflictError(
                        "INTEGRATION_REQUIRED",
                        f"Run `docket run integrate --run-id {run_id}` and get a passing result for the current tree "
                        "and approved milestones before finishing.",
                        details={"integration": integration, "current_tree": current_tree, "input_hash": plan["input_hash"]},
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

            amend_rows = conn.execute(
                """
                SELECT m.code AS milestone_code, c.version, c.amendment_reason, c.contract_sha256
                FROM contracts c
                JOIN milestones m ON m.milestone_id = c.milestone_id
                WHERE m.run_id = ? AND c.is_post_freeze_amendment = 1
                ORDER BY m.seq, c.version
                """,
                (run_id,),
            ).fetchall()
            amendments = [
                {
                    "milestone": a["milestone_code"],
                    "version": int(a["version"]),
                    "reason": a["amendment_reason"],
                    "contract_sha256": a["contract_sha256"],
                }
                for a in amend_rows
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
                "integration": integration,
                "queued_findings": queued,
                "amendments": amendments,
                "revision": new_rev,
                "event_id": event_id,
            }

        res, replayed = self.store.run_idempotent_ex(request_id, "run.finish", caller, payload, op)
        prev_c = res.get("cleanup") if isinstance(res.get("cleanup"), dict) else None
        if not replayed or prev_c is None or bool(prev_c.get("errors")):
            c_res = cleanup_run_workdirs(
                self.store.data_root,
                run_id,
                load_managed_records=lambda: self.store.get_managed_checkouts(run_id),
                load_pending_checkouts=lambda: self.store.get_pending_checkouts(run_id),
                clear_pending_checkout=lambda name: self.store.clear_pending_checkout(run_id, name),
            )
            removed_names = list(c_res.pop("removed_managed_names", []))
            if removed_names:
                self.store.clear_managed_checkouts(run_id, removed_names)
            if prev_c is not None:
                c_res["removed_checkout"] = bool(prev_c.get("removed_checkout") or c_res["removed_checkout"])
                c_res["removed_work"] = bool(prev_c.get("removed_work") or c_res["removed_work"])
            res["cleanup"] = c_res
            self.store.update_operation_result(res["request_id"], "run.finish", res)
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
            cancel_note = reason.strip() or "run.cancelled"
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
                (cancel_note, now, run_id),
            )
            conn.execute(
                """
                UPDATE rounds SET status = 'cancelled', decided_at = ?
                WHERE status IN ('submitted', 'blocked')
                  AND milestone_id IN (SELECT milestone_id FROM milestones WHERE run_id = ?)
                """,
                (now, run_id),
            )
            conn.execute(
                "UPDATE questions SET status = 'cancelled', answer_note = ? WHERE run_id = ? AND status = 'open'",
                (cancel_note, run_id),
            )
            conn.execute(
                """
                UPDATE conversations
                SET status = 'cancelled', conclusion_summary = COALESCE(conclusion_summary, ?),
                    revision = revision + 1, updated_at = ?, closed_at = ?
                WHERE run_id = ? AND status = 'open'
                """,
                (cancel_note, now, now, run_id),
            )
            conn.execute(
                """
                UPDATE spawns
                SET status = 'cancelled', error_text = COALESCE(error_text, ?),
                    revision = revision + 1, updated_at = ?, finished_at = ?
                WHERE run_id = ? AND status IN ('queued', 'running')
                """,
                (cancel_note, now, now, run_id),
            )
            conn.execute(
                """
                UPDATE sessions
                SET status = 'closed', retired_reason = ?, updated_at = ?, closed_at = ?
                WHERE status IN ('pending', 'active', 'idle')
                  AND (
                    (workflow_kind = 'run' AND workflow_id = ?)
                    OR (workflow_kind = 'discuss' AND workflow_id IN (
                        SELECT conversation_id FROM conversations WHERE run_id = ?
                    ))
                    OR (workflow_kind = 'spawn' AND workflow_id IN (
                        SELECT spawn_id FROM spawns WHERE run_id = ?
                    ))
                  )
                """,
                (cancel_note, now, now, run_id, run_id, run_id),
            )
            event_id = self.store.emit_event(
                conn, "run", run_id, "run.cancelled", payload={"reason": reason.strip()}
            )
            return {
                "run_id": run_id,
                "status": "cancelled",
                "revision": new_rev,
                "event_id": event_id,
            }

        res, replayed = self.store.run_idempotent_ex(request_id, "run.cancel", caller, payload, op)
        prev_c = res.get("cleanup") if isinstance(res.get("cleanup"), dict) else None
        if not replayed or prev_c is None or bool(prev_c.get("errors")):
            c_res = cleanup_run_workdirs(
                self.store.data_root,
                run_id,
                load_managed_records=lambda: self.store.get_managed_checkouts(run_id),
                load_pending_checkouts=lambda: self.store.get_pending_checkouts(run_id),
                clear_pending_checkout=lambda name: self.store.clear_pending_checkout(run_id, name),
            )
            removed_names = list(c_res.pop("removed_managed_names", []))
            if removed_names:
                self.store.clear_managed_checkouts(run_id, removed_names)
            if prev_c is not None:
                c_res["removed_checkout"] = bool(prev_c.get("removed_checkout") or c_res["removed_checkout"])
                c_res["removed_work"] = bool(prev_c.get("removed_work") or c_res["removed_work"])
            res["cleanup"] = c_res
            self.store.update_operation_result(res["request_id"], "run.cancel", res)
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
                    contract_paths: dict[str, list[str]] = {}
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
                            contract_paths.setdefault(str(c["contract_id"]), []).extend(paths)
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
                                "non_goals": json.loads(c["non_goals_json"] or "[]"),
                                "verify_cmds": coerce_verify_entries(json.loads(c["verify_cmds_json"])),
                                "critique_required": bool(c["critique_required"]),
                                "critique_triggers": json.loads(c["critique_triggers_json"]),
                                "critique_override": c["critique_override"],
                                "critique_notes": c["critique_notes"],
                                "critique_scope": json.loads(c["critique_scope_json"]) if c["critique_scope_json"] else None,
                                "contract_sha256": c["contract_sha256"],
                                "is_post_freeze_amendment": bool(c["is_post_freeze_amendment"]),
                                "expects_edits": bool(c["expects_edits"]),
                                "amendment_reason": c["amendment_reason"],
                                "criteria": [
                                    {
                                        "criterion_id": cr["criterion_id"],
                                        "kind": cr["kind"],
                                        "description": cr["description"],
                                        "boundary_check": cr["boundary_check"],
                                        "check_cmd": cr["check_cmd"],
                                        "check_spec": json.loads(cr["check_spec_json"]) if cr["check_spec_json"] else None,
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
                                "contract_id": rnd["contract_id"],
                                "scope_report": scope_report(contract_paths.get(str(rnd["contract_id"]), []), c_paths),
                                "kind": rnd["kind"],
                                "status": rnd["status"],
                                "summary": rnd["summary"],
                                "candidate_tree": rnd["candidate_tree"],
                                "diff_blob_sha256": rnd["diff_blob_sha256"],
                                "changed_paths": c_paths,
                                "verify_status": rnd["verify_status"],
                                "verify_results_sha256": rnd["verify_results_sha256"],
                                "empty_delta_note": rnd["empty_delta_note"],
                                "verify_results": self._read_verify_results(rnd["verify_results_sha256"]),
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
                                        "key": f["finding_key"],
                                        "scenario": f["scenario"],
                                        "impact": f["impact"],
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
                            "baseline_provenance": {
                                k: v
                                for k, v in (json.loads(m["baseline_ref_json"]) if m["baseline_ref_json"] else {}).items()
                                if k
                                in {"pinned_from", "drift_from", "drift_from_status", "drift_ref", "live_tree", "drift_paths"}
                            },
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
                        "delegated": bool(r["delegated"]),
                        "orchestrator_id": r["orchestrator_id"],
                        "orchestrator_pane_id": r["orchestrator_pane_id"],
                        "status": r["status"],
                        "revision": int(r["revision"]),
                        "integration": json.loads(r["integration_json"]) if r["integration_json"] else None,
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
            Path(dest_dir)
            if dest_dir is not None
            else (self.store.data_root / "checkouts" / run_id / f"{code}-r{rnd_num}-{which}")
        )
        exported = export_checkout(
            self.store,
            repo_info,
            tree_sha,
            target,
            symlink_deps=symlink_deps,
            allow_managed_replace=(dest_dir is None),
            scope=run_id,
        )
        return {
            "run_id": run_id,
            "milestone_id": milestone_id,
            "which": which,
            "round_number": rnd_num if which == "candidate" else None,
            "tree_sha": tree_sha,
            "checkout_path": str(exported),
        }

    def get_round_evidence(
        self,
        run_id: str,
        milestone_ref: str,
        *,
        round_number: int | None = None,
    ) -> dict[str, Any]:
        """Return verify log, fix-gate results, and evidence metadata for a milestone round."""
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
            findings = [
                {
                    "key": f["finding_key"],
                    "code": f["code"],
                    "bucket": f["bucket"],
                    "criterion_id": f["criterion_id"],
                    "status": f["status"],
                    "title": f["title"],
                    "scenario": f["scenario"],
                    "impact": f["impact"],
                }
                for f in conn.execute(
                    "SELECT * FROM findings WHERE round_id = ? ORDER BY created_at", (rnd["round_id"],)
                ).fetchall()
            ]
            boundary_paths = [
                p
                for r in conn.execute("SELECT paths_json FROM boundary_rows WHERE contract_id = ?", (rnd["contract_id"],))
                for p in json.loads(r["paths_json"])
            ]
        verify_log = (
            self.store.get_blob_text(rnd["verify_log_blob_sha256"])
            if rnd["verify_log_blob_sha256"]
            else ""
        )
        fix_gate = json.loads(rnd["fix_gate_json"]) if rnd["fix_gate_json"] else None
        verify_results = self._read_verify_results(rnd["verify_results_sha256"])
        return {
            "run_id": run_id,
            "milestone_id": milestone_id,
            "round_number": rnd_num,
            "status": rnd["status"],
            "evidence_sha256": rnd["evidence_sha256"],
            "candidate_tree": rnd["candidate_tree"],
            "changed_paths": json.loads(rnd["changed_paths_json"]),
            "verify_status": rnd["verify_status"],
            "verify_log": verify_log,
            "verify_results": verify_results,
            "empty_delta_note": rnd["empty_delta_note"],
            "scope_report": scope_report(boundary_paths, json.loads(rnd["changed_paths_json"])),
            "findings": findings,
            "fix_gate": fix_gate,
            "diff_blob_sha256": rnd["diff_blob_sha256"],
        }

    def _read_verify_results(self, digest: str | None) -> list[dict[str, Any]] | None:
        if not digest:
            return None
        try:
            return json.loads(self.store.get_blob_text(digest))
        except (DocketError, ValueError):
            return None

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
            self.store.get_blob(rnd["diff_blob_sha256"]).decode("utf-8", errors="replace")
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
        timeout: int = DEFAULT_FIX_TIMEOUT,
        signature: str | None = None,
    ) -> dict[str, Any]:
        """Run a diagnostic probe command on an isolated checkout of milestone's baseline_tree."""
        if not (cmd or "").strip():
            raise ValidationError("INVALID_PROBE", "Probe command must be non-empty.")
        normalize_check_spec(
            {"check_cmd": cmd, "timeout_s": timeout, **({"fail_signature": signature} if signature is not None else {})},
            "probe-baseline",
            "feature",
        )
        with self.store.read_tx() as conn:
            run_row = self._get_run(conn, run_id)
            ms_row = self._get_milestone(conn, run_id, milestone_ref)
            repo_root = run_row["repo_root"]
            baseline_tree = ms_row["baseline_tree"]
        if not repo_root or not baseline_tree:
            raise ConflictError("BASELINE_MISSING", "Milestone requires repo_root and baseline_tree.")
        repo_info = inspect_repo(repo_root)
        res = probe_baseline(
            self.store, repo_info, baseline_tree, cmd.strip(), timeout=timeout, signature=signature, scope=run_id
        )
        res.update({"run_id": run_id, "milestone_id": str(ms_row["milestone_id"]), "baseline_tree": baseline_tree})
        return res
