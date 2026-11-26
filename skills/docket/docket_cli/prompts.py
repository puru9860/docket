"""Compact (~2-4 KB) role-clean initial & delta prompt rendering for Docket V2."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .engine import DocketEngine
from .errors import ConflictError, NotFoundError
from .feedback import load_role_profile

REFERENCES_DIR = Path(__file__).resolve().parent.parent / "references"

_EXTRA_HELP: dict[str, str] = {
    "discuss": (
        "# Docket V2 Discussions (`docket discuss`)\n\n"
        "- Pair (`--mode pair`, 2 participants) or group (`--mode group`, 2-4 participants).\n"
        "- Link to a coding run with `--run-id`, `--milestone`, `--phase plan|build|review`.\n"
        "- Floor control is enforced: only `floor_holder` may `discuss post`; dissent is tracked.\n"
        "- Discussion outcomes never freeze, amend, or approve a coding milestone.\n"
    ),
    "spawn": (
        "# Docket V2 Spawns (`docket spawn`)\n\n"
        "- Launch 1-8 fresh context-isolated workers with `--max-parallel` and `--wake each|all`.\n"
        "- Linked coding-run spawns default to `read_only` and reject `handoff_writer`.\n"
        "- Use `milestone handoff` when replacing a coding builder or reviewer session.\n"
    ),
    "recovery": (
        "# Docket V2 Recovery & Operational Safeguards\n\n"
        "- `docket status --run-id <id>`: shows active revisions, open questions, and recent `request_id`s.\n"
        "- Exact retry with the same `--request-id` and payload returns the recorded response.\n"
        "- Use `milestone reassign` before freeze and `milestone handoff` mid-run (e.g. quota hit).\n"
        "- Use `docket doctor --test-wake` if a harness Stop hook exits without blocking.\n"
    ),
}


def _find_run_and_milestone(
    engine: DocketEngine, run_id: str, milestone_ref: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    snap = engine.get_snapshot(run_id=run_id)
    run = snap["runs"][0]
    for ms in run["milestones"]:
        if milestone_ref in {ms["milestone_id"], ms["code"]}:
            return run, ms
    raise NotFoundError("MILESTONE_NOT_FOUND", f"Milestone {milestone_ref!r} not found in {run_id!r}.")


def _active_contract(ms: dict[str, Any]) -> dict[str, Any]:
    target_id = ms.get("frozen_contract_id") or ms.get("active_contract_id")
    for ctr in ms.get("contracts") or []:
        if ctr["contract_id"] == target_id:
            return ctr
    raise ConflictError("NO_CONTRACT", f"Milestone {ms['code']!r} has no active or frozen contract.")


def _format_boundary_table(rows: list[dict[str, Any]]) -> list[str]:
    out = ["| Entry | Read | Write | Overlapping | Check |", "| --- | --- | --- | --- | --- |"]
    for br in rows:
        out.append(
            f"| {br['entry_point']} | {br['state_read']} | {br['write_side_effect']} | "
            f"{br['overlapping_actor']} | {br['distinguishing_check']} |"
        )
    return out


def _format_limitations(lims: list[dict[str, Any]]) -> list[str]:
    if not lims:
        return ["- None matched."]
    return [
        f"- {l['limitation_id']} ({', '.join(l['paths'])}): {l['statement']}"
        for l in lims
    ]


def render_builder_prompt(
    engine: DocketEngine,
    run_id: str,
    milestone_ref: str,
    *,
    delta: bool = False,
    model_id: str | None = None,
    config_dir: Path | str | None = None,
    state_dir: Path | str | None = None,
    cli_prefix: str = "docket",
) -> str:
    """Render a compact initial (~2-4 KB) or delta (~0.8-1.5 KB) builder prompt."""
    run, ms = _find_run_and_milestone(engine, run_id, milestone_ref)
    ctr = _active_contract(ms)
    code = ms["code"]
    effective_model = model_id or ms.get("builder_model")
    cmd_root = (cli_prefix or "docket").strip()

    if delta:
        rounds = ms.get("rounds") or []
        latest = rounds[-1] if rounds else None
        active_findings: list[dict[str, Any]] = []
        if latest:
            active_findings = [
                f
                for f in latest.get("findings") or []
                if f["bucket"] == "in_scope_defect" and f["status"] in {"open", "carried_regression"}
            ]
        lines = [
            f"# Correction Delta: {code} (rev {ms['revision']}, round {ms['current_round'] + 1})",
            f"Run: `{run_id}` | Milestone: `{code}` | Contract SHA: `{ctr['contract_sha256'][:12]}`",
        ]
        if ctr.get("is_post_freeze_amendment"):
            lines.append(f"[POST-FREEZE AMENDMENT] {ctr.get('amendment_reason') or 'Contract updated'}")
            lines.append("Amended Criteria:")
            for cr in ctr["criteria"][:8]:
                lines.append(f"- {cr['criterion_id']} ({cr['kind']}): {cr['description']} | {cr['boundary_check']}")
            if ctr.get("verify_cmds"):
                lines.append(f"Amended Verify: {'; '.join(ctr['verify_cmds'][:4])}")
        lines.append("")
        lines.append("## Active Findings (fix each once or dispute)")
        if active_findings:
            for f in active_findings:
                lines.append(
                    f"- {f['code']} [{f['status']}] ({f['criterion_id']}): {f['title']} - {f['observation']}"
                )
        else:
            lines.append("- None")
        lines.extend(
            [
                "",
                "## Next Command",
                f"- Submit fix: `{cmd_root} submit --run-id {run_id} --milestone {code} --capture-git --run-verify --summary \"...\"`",
                f"- Dispute under limitation: `{cmd_root} dispute --run-id {run_id} --milestone {code} --finding F# --limitation L#`",
            ]
        )
        return "\n".join(lines).strip() + "\n"

    lines: list[str] = [
        f"# Builder Task: {code} - {ms['title']}",
        f"Run `{run_id}` ({run['role_mode']}) | Goal: {run['goal']}",
    ]
    if ctr.get("is_post_freeze_amendment"):
        lines.append(f"[POST-FREEZE AMENDMENT] {ctr.get('amendment_reason') or 'Scope updated by human'}")
    lines.extend(["", "## 1. Contract", f"Summary: {ctr['summary']}", "Criteria:"])
    for cr in ctr["criteria"]:
        sup = f" [supersedes {cr['supersedes_limitation_id']}]" if cr.get("supersedes_limitation_id") else ""
        chk = cr.get("check_cmd") or cr["boundary_check"]
        lines.append(f"- {cr['criterion_id']} ({cr['kind']}){sup}: {cr['description']} | Check: {chk}")
    lines.append("Boundary Trace:")
    lines.extend(_format_boundary_table(ctr["boundary_rows"]))
    lines.append("Matched Accepted Limitations (do not invent workarounds outside scope):")
    lines.extend(_format_limitations(ms.get("matched_limitations") or []))

    notes = load_role_profile(
        effective_model, "builder", max_bullets=5, config_dir=config_dir, state_dir=state_dir
    )
    if notes:
        lines.extend(["", "## 2. Model Notes (builder)"])
        lines.extend(f"- {n}" for n in notes)

    verify_line = "; ".join(ctr["verify_cmds"]) if ctr["verify_cmds"] else "none registered"
    lines.extend(
        [
            "",
            "## 3. Steps",
            "1. Implement strictly within the frozen criteria and boundary rows.",
            f"2. Run verification (`{verify_line}`).",
            f"3. Submit: `{cmd_root} submit --run-id {run_id} --milestone {code} --capture-git --run-verify --summary \"...\"`",
            f"4. If blocked: `{cmd_root} submit --run-id {run_id} --milestone {code} --blocked --summary \"...\"`; if matching limitation: `{cmd_root} dispute --run-id {run_id} --milestone {code} --finding F# --limitation L#`.",
            "",
            "## 4. Pointers",
            f"- rev={ms['revision']} | contract_sha={ctr['contract_sha256'][:16]} | baseline={ms.get('baseline_tree') or 'pending'}",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def render_reviewer_prompt(
    engine: DocketEngine,
    run_id: str,
    milestone_ref: str,
    *,
    model_id: str | None = None,
    config_dir: Path | str | None = None,
    state_dir: Path | str | None = None,
    cli_prefix: str = "docket",
) -> str:
    """Render a compact (~1.5-2 KB) role-clean Reviewer prompt leading with limitations & buckets."""
    run, ms = _find_run_and_milestone(engine, run_id, milestone_ref)
    ctr = _active_contract(ms)
    code = ms["code"]
    rounds = ms.get("rounds") or []
    latest = rounds[-1] if rounds else None
    effective_model = model_id or ms.get("reviewer_model")
    cmd_root = (cli_prefix or "docket").strip()

    lines: list[str] = [
        f"# Review: {code} - {ms['title']}",
        f"Run `{run_id}` | rev={ms['revision']} | round={latest['round_number'] if latest else 0}",
    ]
    if ctr.get("is_post_freeze_amendment"):
        lines.append(f"[POST-FREEZE AMENDMENT] {ctr.get('amendment_reason') or 'Frozen contract amended'}")

    lines.extend(
        [
            "",
            "## 1. Verdict Discipline",
            "Matched Accepted Limitations (cannot block unless criterion explicitly supersedes `Lx`):",
            *_format_limitations(ms.get("matched_limitations") or []),
            "Buckets (consolidate ALL reachable findings in one verdict):",
            "- `in_scope_defect` [requires A#]: breaks a frozen criterion in the candidate diff.",
            "- `holding_question`: missing user decision or out-of-scope ambiguity (`verdict=holding_for_user`).",
            "- `queued_note`: unrelated or baseline-reproduced non-fix observation (non-blocking).",
            "",
            "## 2. Frozen Contract & Evidence",
            f"Summary: {ctr['summary']}",
        ]
    )
    for cr in ctr["criteria"]:
        sup = f" [supersedes {cr['supersedes_limitation_id']}]" if cr.get("supersedes_limitation_id") else ""
        chk = cr.get("check_cmd") or cr["boundary_check"]
        lines.append(f"- {cr['criterion_id']} ({cr['kind']}){sup}: {cr['description']} | {chk}")
    lines.extend(_format_boundary_table(ctr["boundary_rows"]))
    ev_sha_arg = ""
    if latest:
        raw_paths = list(latest.get("changed_paths") or [])
        if len(raw_paths) > 25:
            paths = ", ".join(raw_paths[:25]) + f", (+ {len(raw_paths) - 25} more via diff)"
        else:
            paths = ", ".join(raw_paths) or "(none recorded)"
        ev_sha_arg = f" --evidence-sha256 {latest['evidence_sha256']} --expected-revision {ms['revision']}"
        lines.extend(
            [
                f"Evidence SHA: `{latest['evidence_sha256']}` | verify={latest['verify_status']} | changed: {paths}",
                f"Inspect: `{cmd_root} diff --run-id {run_id} --milestone {code} --round {latest['round_number']}` | `{cmd_root} evidence --run-id {run_id} --milestone {code} --round {latest['round_number']}` | `{cmd_root} checkout --run-id {run_id} --milestone {code} --round {latest['round_number']}`",
                f"Baseline Probe: `{cmd_root} probe-baseline --run-id {run_id} --milestone {code} --cmd \"...\"`",
            ]
        )

    lines.extend(
        [
            "",
            "## 3. Independent Check",
            "Verify evidence and run 1 fresh probe on the highest-risk unproven assumption; record it in `--probe-note`.",
            f"Command: `{cmd_root} decide --run-id {run_id} --milestone {code} --verdict approve|changes_requested|holding_for_user --probe-note \"...\" --summary \"...\"{ev_sha_arg}`",
            "Optional findings item: `[{\"code\":\"F1\",\"bucket\":\"in_scope_defect\",\"criterion_id\":\"A1\",\"title\":\"...\",\"observation\":\"...\",\"paths\":[\"...\"],\"baseline_reproduced\":false}]`",
        ]
    )

    notes = load_role_profile(
        effective_model, "reviewer", max_bullets=5, config_dir=config_dir, state_dir=state_dir
    )
    if notes:
        lines.extend(["", "## 4. Model Notes (reviewer)"])
        lines.extend(f"- {n}" for n in notes)

    return "\n".join(lines).strip() + "\n"


def render_critique_prompt(
    engine: DocketEngine,
    run_id: str,
    milestone_ref: str,
    *,
    cli_prefix: str = "docket",
) -> str:
    """Render a 1-turn pre-code critique prompt listing triggered boundary rows and limitations."""
    _, ms = _find_run_and_milestone(engine, run_id, milestone_ref)
    ctr = _active_contract(ms)
    code = ms["code"]
    cmd_root = (cli_prefix or "docket").strip()
    lines = [
        f"# Pre-Code Critique: {code} - {ms['title']}",
        f"Run `{run_id}` | Contract v{ctr['version']} | Triggers: {len(ctr['critique_triggers'])}",
        "",
        "## Criteria",
    ]
    for cr in ctr["criteria"]:
        lines.append(f"- {cr['criterion_id']} ({cr['kind']}): {cr['description']} | {cr['boundary_check']}")
    lines.extend(["", "## Triggered Boundary Conditions"])
    for tr in ctr.get("critique_triggers") or []:
        lines.append(f"- Row {tr['row']} `{tr['key']}` ({tr['reason']})")
    lines.extend(["", "## Boundary Trace", *_format_boundary_table(ctr["boundary_rows"])])
    lines.extend(["", "## Matched Accepted Limitations", *_format_limitations(ms.get("matched_limitations") or [])])
    lines.extend(
        [
            "",
            "## Output",
            f"Record missing writers/races, key oracle probes, and open questions via `{cmd_root} plan critique --run-id {run_id} --milestone {code} --expected-revision {ms['revision']} --notes \"...\"`.",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def get_help_text(topic: str) -> str:
    clean = (topic or "").strip().lower()
    if clean in {"planner", "builder", "reviewer"}:
        path = REFERENCES_DIR / f"{clean}.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    if clean in _EXTRA_HELP:
        return _EXTRA_HELP[clean]
    available = ["planner", "builder", "reviewer", *sorted(_EXTRA_HELP)]
    raise NotFoundError(
        "HELP_TOPIC_NOT_FOUND",
        f"Unknown help topic {topic!r}. Available: {', '.join(available)}.",
    )
