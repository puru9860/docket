"""Continuous V2 feedback logging, scorecards, and role-scoped model profiles."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

from .common import atomic_write_bytes, ensure_private_dir, utc_now
from .errors import ValidationError

_TAG_RE = re.compile(r"\[tag:([A-Za-z0-9_.-]+)\]")
_ROLE_HDR_RE = re.compile(r"^##\s*Role:\s*(builder|reviewer)\s*$", re.IGNORECASE)


def resolve_state_dir(state_dir: Path | str | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).resolve()
    env_dir = os.environ.get("DOCKET_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".local" / "state" / "docket").resolve()


def resolve_profiles_config_dir(config_dir: Path | str | None = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).resolve()
    env_dir = os.environ.get("DOCKET_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".config" / "docket").resolve()


def feedback_log_path(state_dir: Path | str | None = None) -> Path:
    return resolve_state_dir(state_dir) / "feedback.jsonl"


def profiles_dir(config_dir: Path | str | None = None) -> Path:
    return resolve_profiles_config_dir(config_dir) / "model-profiles"


def model_slug(model_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (model_id or "").strip()).strip("-")
    return cleaned or "unknown"


def profile_path(model_id: str, config_dir: Path | str | None = None) -> Path:
    return profiles_dir(config_dir) / f"model-{model_slug(model_id)}.md"


def append_feedback(
    record: dict[str, Any],
    *,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Append a single version='v2' event to feedback.jsonl."""
    path = feedback_log_path(state_dir)
    ensure_private_dir(path.parent)
    entry = dict(record)
    entry["version"] = "v2"
    entry.setdefault("at", utc_now())
    line = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return entry


def record_decision_feedback(
    run_id: str,
    milestone_code: str,
    builder_model: str | None,
    reviewer_model: str | None,
    decision_result: dict[str, Any],
    *,
    state_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Log clean V2 model-gap vs plan-gap vs clean_pass feedback from a review verdict."""
    records: list[dict[str, Any]] = []
    b_model = (builder_model or "").strip() or "unknown"
    r_model = (reviewer_model or "").strip() or "unknown"
    verdict = str(decision_result.get("verdict", ""))
    round_num = int(decision_result.get("correction_rounds", 0))

    findings_to_record = (
        []
        if decision_result.get("approved_via_waiver")
        else (decision_result.get("findings") or [])
    )
    for fnd in findings_to_record:
        bucket = fnd.get("bucket")
        status = fnd.get("status")
        if bucket == "in_scope_defect" and status != "queued":
            classification = "model-gap"
            model_name = b_model
            role_name = "builder"
        else:
            classification = "plan-gap"
            model_name = b_model
            role_name = "builder"
        rec = {
            "origin": "review_finding",
            "run": run_id,
            "milestone": milestone_code,
            "round": round_num,
            "verdict": verdict,
            "classification": classification,
            "model": model_name,
            "role": role_name,
            "reviewer_model": r_model,
            "finding_code": fnd.get("code"),
            "bucket": bucket,
            "tag": fnd.get("tag") or fnd.get("criterion_id") or "scope",
            "summary": fnd.get("title") or fnd.get("observation") or "",
        }
        records.append(append_feedback(rec, state_dir=state_dir))

    if verdict == "approve":
        if decision_result.get("approved_via_waiver"):
            cls_outcome = "waived_pass"
        else:
            cls_outcome = "clean_pass" if round_num == 0 else "corrected_pass"
        records.append(
            append_feedback(
                {
                    "origin": "review_outcome",
                    "run": run_id,
                    "milestone": milestone_code,
                    "round": round_num,
                    "verdict": "approve",
                    "classification": cls_outcome,
                    "model": b_model,
                    "role": "builder",
                    "reviewer_model": r_model,
                },
                state_dir=state_dir,
            )
        )
    elif verdict in {"changes_requested", "escalated"} and round_num == 1:
        records.append(
            append_feedback(
                {
                    "origin": "review_outcome",
                    "run": run_id,
                    "milestone": milestone_code,
                    "round": round_num,
                    "verdict": verdict,
                    "classification": "round_rejected",
                    "model": b_model,
                    "role": "builder",
                    "reviewer_model": r_model,
                },
                state_dir=state_dir,
            )
        )
    return records


def load_feedback(*, state_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Read both legacy V1 lines and V2 lines from feedback.jsonl."""
    path = feedback_log_path(state_dir)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def model_scorecards(*, state_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Aggregate V1 + V2 usage and defect metrics per model without plan-gap pollution."""
    records = load_feedback(state_dir=state_dir)
    cards: dict[str, dict[str, Any]] = {}

    def bucket(model_id: str) -> dict[str, Any]:
        return cards.setdefault(
            model_id,
            {
                "model": model_id,
                "v1_records": 0,
                "v2_records": 0,
                "clean_passes": 0,
                "corrected_passes": 0,
                "waived_passes": 0,
                "round_rejections": 0,
                "model_gap_defects": 0,
                "plan_gap_notes": 0,
                "total_tokens": 0,
                "runs": set(),
            },
        )

    usage_snapshots: dict[tuple[str, str], dict[str, Any]] = {}
    for idx, rec in enumerate(records):
        is_v2 = rec.get("version") == "v2"
        run_ref = rec.get("run") or rec.get("run_id")

        if rec.get("origin") == "usage" and isinstance(rec.get("by_model"), dict):
            snap_key_id = str(
                rec.get("session_id")
                or rec.get("harness_session_ref")
                or rec.get("transcript")
                or f"idx_{idx}"
            )
            usage_snapshots[(str(run_ref or ""), snap_key_id)] = rec
            continue

        mid = str(rec.get("model") or "").strip()
        if not mid:
            continue
        c = bucket(mid)
        c["v2_records" if is_v2 else "v1_records"] += 1
        if run_ref:
            c["runs"].add(str(run_ref))
        cls = rec.get("classification")
        if cls == "model-gap":
            c["model_gap_defects"] += 1
        elif cls == "plan-gap":
            c["plan_gap_notes"] += 1
        elif cls == "clean_pass":
            c["clean_passes"] += 1
        elif cls == "corrected_pass":
            c["corrected_passes"] += 1
        elif cls == "waived_pass":
            c["waived_passes"] += 1
        elif cls == "round_rejected":
            c["round_rejections"] += 1

    for rec in usage_snapshots.values():
        is_v2 = rec.get("version") == "v2"
        run_ref = rec.get("run") or rec.get("run_id")
        for mid, usage in (rec.get("by_model") or {}).items():
            if not isinstance(usage, dict):
                continue
            c = bucket(str(mid))
            c["v2_records" if is_v2 else "v1_records"] += 1
            c["total_tokens"] += int(usage.get("total", 0) or 0)
            if run_ref:
                c["runs"].add(str(run_ref))

    out: dict[str, dict[str, Any]] = {}
    for mid in sorted(cards):
        c = dict(cards[mid])
        runs = sorted(c.pop("runs"))
        passes = c["clean_passes"]
        rej = c["round_rejections"]
        defects = c["model_gap_defects"]
        denom = (passes + rej) if rej > 0 else (passes + defects)
        c["run_count"] = len(runs)
        c["first_pass_rate"] = round(passes / denom, 3) if denom else None
        out[mid] = c
    return out


def _parse_profile_sections(text: str) -> tuple[dict[str, str], dict[str, list[str]]]:
    meta: dict[str, str] = {}
    lines = text.splitlines()
    idx = 0
    if lines and lines[0].strip() == "---":
        idx = 1
        while idx < len(lines) and lines[idx].strip() != "---":
            if ":" in lines[idx]:
                k, v = lines[idx].split(":", 1)
                meta[k.strip()] = v.strip()
            idx += 1
        idx += 1

    sections: dict[str, list[str]] = {"builder": [], "reviewer": []}
    current_role = "builder"  # Legacy unsectioned bullets default ONLY to builder.
    for line in lines[idx:]:
        m_role = _ROLE_HDR_RE.match(line.strip())
        if m_role:
            current_role = m_role.group(1).lower()
            continue
        stripped = line.strip()
        if stripped.startswith("- "):
            bullet = stripped[2:].strip()
            if bullet:
                sections[current_role].append(bullet)
    return meta, sections


def _clean_streak_for_tag(
    records: list[dict[str, Any]], model_id: str, role: str, tag: str
) -> int:
    streak = 0
    for rec in records:
        if rec.get("version") != "v2":
            continue
        if rec.get("model") != model_id or rec.get("role", "builder") != role:
            continue
        cls = rec.get("classification")
        if cls == "model-gap" and str(rec.get("tag", "")) == tag:
            streak = 0
        elif cls == "clean_pass":
            streak += 1
    return streak


def load_role_profile(
    model_id: str | None,
    role: str,
    *,
    max_bullets: int = 5,
    decay_clean_runs: int = 10,
    config_dir: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> list[str]:
    """Load up to max_bullets learned rules strictly scoped to (model_id, role), applying decay."""
    if role not in {"builder", "reviewer"} or not (model_id or "").strip():
        return []
    path = profile_path(model_id or "", config_dir=config_dir)
    if not path.is_file():
        return []
    _, sections = _parse_profile_sections(path.read_text(encoding="utf-8", errors="replace"))
    raw_bullets = sections.get(role, [])
    if not raw_bullets:
        return []

    records = load_feedback(state_dir=state_dir)
    kept: list[str] = []
    for bullet in raw_bullets:
        m_tag = _TAG_RE.search(bullet)
        if m_tag:
            tag = m_tag.group(1)
            if _clean_streak_for_tag(records, model_id or "", role, tag) >= decay_clean_runs:
                continue
        kept.append(bullet)
        if len(kept) >= max_bullets:
            break
    return kept


def review_profile_candidates(
    model_id: str,
    role: str = "builder",
    *,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Summarize repeated V2 model-gap defects for human review before adoption."""
    if role not in {"builder", "reviewer"}:
        raise ValidationError("INVALID_ROLE", f"role must be 'builder' or 'reviewer', got {role!r}.")
    counts: dict[tuple[str, str], int] = {}
    for rec in load_feedback(state_dir=state_dir):
        if rec.get("version") != "v2":
            continue
        if rec.get("model") != model_id or rec.get("role", "builder") != role:
            continue
        if rec.get("classification") != "model-gap":
            continue
        tag = str(rec.get("tag") or "general").strip()
        summary = str(rec.get("summary") or "").strip()
        if not summary:
            continue
        key = (tag, summary)
        counts[key] = counts.get(key, 0) + 1
    candidates = [
        {"tag": tag, "count": cnt, "bullet": f"[tag:{tag}] {summary}"}
        for (tag, summary), cnt in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {"model": model_id, "role": role, "candidates": candidates[:10]}


def adopt_profile(
    model_id: str,
    role: str,
    bullets: list[str],
    *,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Write human-reviewed role-scoped profile markdown without altering the other role."""
    if role not in {"builder", "reviewer"}:
        raise ValidationError("INVALID_ROLE", f"role must be 'builder' or 'reviewer', got {role!r}.")
    clean_bullets = [str(b).strip() for b in bullets if str(b).strip()][:5]
    if not clean_bullets:
        raise ValidationError("INVALID_PROFILE", "Provide 1 to 5 non-empty bullets to adopt.")

    path = profile_path(model_id, config_dir=config_dir)
    existing_sections = {"builder": [], "reviewer": []}
    if path.is_file():
        _, parsed = _parse_profile_sections(path.read_text(encoding="utf-8", errors="replace"))
        existing_sections = parsed
    existing_sections[role] = clean_bullets

    parts = [
        "---",
        f"profile: model-{model_slug(model_id)}",
        f"models: {model_id}",
        "version: 2",
        f"reviewed_through: {utc_now()}",
        "---",
        "",
        f"# {model_id}",
        "",
    ]
    for section_role in ("builder", "reviewer"):
        items = existing_sections.get(section_role) or []
        if not items:
            continue
        parts.append(f"## Role: {section_role}")
        for item in items[:5]:
            parts.append(f"- {item}")
        parts.append("")

    atomic_write_bytes(path, ("\n".join(parts).rstrip() + "\n").encode("utf-8"), mode=0o600)
    return {"model": model_id, "role": role, "bullets": clean_bullets, "profile_path": str(path)}
