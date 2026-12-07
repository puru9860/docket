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


def _format_non_goals(ctr: dict[str, Any]) -> list[str]:
    goals = ctr.get("non_goals") or []
    return ["Non-goals (out of scope for this milestone):", *(f"- {g}" for g in goals)] if goals else []


def _format_scope(report: dict[str, Any] | None) -> list[str]:
    if not report:
        return []
    if report["status"] == "within":
        return ["Scope (advisory): every changed path is within the boundary paths."]
    if report["status"] == "no_boundary_paths":
        return ["Scope (advisory): the contract declares no boundary paths."]
    outside = report["outside_boundary_paths"]
    shown = ", ".join(outside[:25]) + (f", (+ {len(outside) - 25} more)" if len(outside) > 25 else "")
    return [
        f"Scope (advisory, never blocks by itself): changed outside the boundary paths: {shown}",
        "Check each extra path and any non-goal touch for justification; a finding still needs a reachable scenario and impact.",
    ]


def _short_cmd(cmd: str) -> str:
    first = cmd.strip().splitlines()[0] if cmd.strip() else ""
    more = len(cmd.strip().splitlines()) > 1 or len(first) > 120
    return (first[:117] + "...") if more else first


def _format_check(cr: dict[str, Any]) -> str:
    text = f"Check: {cr['boundary_check']}"
    if cr.get("check_cmd"):
        spec = cr.get("check_spec") or {}
        extras = [f"timeout {spec.get('timeout_s', 60)}s"]
        if spec.get("max_timeout_s"):
            extras.append(f"max_timeout {spec['max_timeout_s']}s")
        if spec.get("fail_signature"):
            extras.append(f"signature /{spec['fail_signature']}/")
        if spec.get("targets"):
            extras.append(f"pytest targets {spec['targets']}")
        text += f" | Cmd: `{_short_cmd(cr['check_cmd'])}` ({', '.join(extras)}; full command in docket status --json)"
    return text


def _format_verify(entries: list[dict[str, Any]]) -> str:
    parts = []
    for e in entries:
        tag = f"compare=pytest, targets {e['targets']}, " if e.get("compare") == "pytest" else ""
        cap = f", max_timeout {e['max_timeout_s']}s" if e.get("max_timeout_s") else ""
        parts.append(f"`{_short_cmd(e['cmd'])}` ({tag}timeout {e.get('timeout_s', 120)}s{cap})")
    return "; ".join(parts) if parts else "none registered"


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


def _format_baseline(ms: dict[str, Any]) -> list[str]:
    prov = ms.get("baseline_provenance") or {}
    if not prov.get("drift_from"):
        return []
    source = f"pinned to {prov['pinned_from']}'s approved tree" if prov.get("pinned_from") else "live worktree capture"
    if prov.get("drift_from_status", "approved") == "approved":
        ref = f"{prov['drift_from']}'s approved tree"
    elif prov.get("drift_ref") == "baseline":
        ref = f"cancelled {prov['drift_from']}'s frozen baseline"
    else:
        ref = f"{prov['drift_from']}'s last submitted tree"
    if prov.get("drift_paths") is None:
        return [f"Baseline: {source}; {prov['drift_from']} was cancelled without a recorded tree, so drift is unknown"]
    drift = list(prov["drift_paths"])
    shown = ", ".join(drift[:10]) + (f" (+{len(drift) - 10} more)" if len(drift) > 10 else "")
    detail = f"{len(drift)} paths differ from {ref}: {shown}" if drift else "no drift"
    return [f"Baseline: {source}; live worktree at freeze: {detail}"]


def _open_defects(rounds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Blocking findings still open: each key's latest occurrence, plus keyless (legacy) ones of the last reviewed round."""
    latest: dict[str, dict[str, Any]] = {}
    keyless: list[dict[str, Any]] = []
    for rnd in rounds:
        found = rnd.get("findings") or []
        if found:
            keyless = []
        for f in found:
            if f.get("key"):
                latest[f["key"]] = f
            else:
                keyless.append(f)
    return [
        f
        for f in [*latest.values(), *keyless]
        if f["bucket"] == "in_scope_defect" and f["status"] in {"open", "carried_regression"}
    ]


def _format_defect(f: dict[str, Any]) -> str:
    ident = f"{f['key']}/{f['code']}" if f.get("key") else f["code"]
    evidence = f" | scenario: {f['scenario']} | impact: {f['impact']}" if f.get("scenario") else ""
    return f"- {ident} [{f['status']}] ({f['criterion_id']}): {f['title']} - {f['observation']}{evidence}"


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
        active_findings = _open_defects(ms.get("rounds") or [])
        lines = [
            f"# Correction Delta: {code} (rev {ms['revision']}, round {ms['current_round'] + 1})",
            f"Run: `{run_id}` | Milestone: `{code}` | Contract SHA: `{ctr['contract_sha256'][:12]}`",
        ]
        if ctr.get("is_post_freeze_amendment"):
            lines.append(f"[POST-FREEZE AMENDMENT] {ctr.get('amendment_reason') or 'Contract updated'}")
            lines.append("Amended Criteria:")
            for cr in ctr["criteria"][:8]:
                lines.append(f"- {cr['criterion_id']} ({cr['kind']}): {cr['description']} | {_format_check(cr)}")
            if ctr.get("verify_cmds"):
                lines.append(f"Amended Verify: {_format_verify(ctr['verify_cmds'][:4])}")
            lines.append("Amended Non-goals: " + ("; ".join(ctr.get("non_goals") or []) or "(none)"))
        else:
            checks = [cr for cr in ctr["criteria"] if cr.get("check_cmd")]
            if checks:
                lines.append("Frozen Checks:")
                for cr in checks:
                    lines.append(f"- {cr['criterion_id']} ({cr['kind']}): {_format_check(cr)}")
            lines.append(f"Frozen Verify: {_format_verify(ctr['verify_cmds'])}")
        lines.append("")
        lines.append("## Active Findings (fix each once or dispute)")
        if active_findings:
            for f in active_findings:
                lines.append(_format_defect(f))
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
    lines.extend(["", "## 1. Contract", f"Summary: {ctr['summary']}"])
    lines.extend(_format_non_goals(ctr))
    lines.append("Criteria:")
    for cr in ctr["criteria"]:
        sup = f" [supersedes {cr['supersedes_limitation_id']}]" if cr.get("supersedes_limitation_id") else ""
        lines.append(f"- {cr['criterion_id']} ({cr['kind']}){sup}: {cr['description']} | {_format_check(cr)}")
    lines.extend(_format_baseline(ms))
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

    verify_line = _format_verify(ctr["verify_cmds"])
    lines.extend(
        [
            "",
            "## 3. Steps",
            "1. Implement strictly within the frozen criteria and boundary rows.",
            f"2. Run verification (`{verify_line}`).",
            f"3. Submit: `{cmd_root} submit --run-id {run_id} --milestone {code} --capture-git --run-verify --summary \"...\"`",
            f"4. Need a decision or blocked? Never ask in this pane: `{cmd_root} submit --run-id {run_id} --milestone {code} --blocked --summary \"<question>\"` opens a blocked escalation for the planner; if matching limitation: `{cmd_root} dispute --run-id {run_id} --milestone {code} --finding F# --limitation L#`.",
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
            *_format_non_goals(ctr),
        ]
    )
    for cr in ctr["criteria"]:
        sup = f" [supersedes {cr['supersedes_limitation_id']}]" if cr.get("supersedes_limitation_id") else ""
        lines.append(f"- {cr['criterion_id']} ({cr['kind']}){sup}: {cr['description']} | {_format_check(cr)}")
    lines.extend(_format_boundary_table(ctr["boundary_rows"]))
    lines.extend(_format_baseline(ms))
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
        lines.extend(_format_scope(latest.get("scope_report")))
        if latest.get("empty_delta_note"):
            lines.append(f"Empty delta (no changes vs baseline), builder's explanation: {latest['empty_delta_note']}")

    lines.extend(
        [
            "",
            "## 3. Independent Check",
            "Verify evidence and run 1 fresh probe on the highest-risk unproven assumption; record it in `--probe-note`.",
            f"Command: `{cmd_root} decide --run-id {run_id} --milestone {code} --verdict approve|changes_requested|holding_for_user --probe-note \"...\" --summary \"...\"{ev_sha_arg}`",
            "Optional findings item: `[{\"bucket\":\"in_scope_defect\",\"criterion_id\":\"A1\",\"title\":\"...\",\"observation\":\"...\",\"scenario\":\"reachable failure scenario\",\"impact\":\"...\",\"paths\":[\"...\"],\"baseline_reproduced\":false}]`",
        ]
    )
    prior = [r for r in rounds if latest is None or r["round_number"] < latest["round_number"]]
    open_defects = [f for f in _open_defects(prior) if f.get("key")]
    if open_defects:
        lines.append(
            "Open defects from the last reviewed round (dispose each: add \"carries\": \"K#\" to an in_scope_defect "
            "that is still present, or pass `--resolved K#`; approval must resolve all of them):"
        )
        lines.extend(_format_defect(f) for f in open_defects)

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
        lines.append(f"- {cr['criterion_id']} ({cr['kind']}): {cr['description']} | {_format_check(cr)}")
    lines.extend(["", "## Triggered Boundary Conditions"])
    for tr in ctr.get("critique_triggers") or []:
        lines.append(f"- Row {tr['row']} `{tr['key']}` ({tr['reason']})")
    lines.extend(["", "## Boundary Trace", *_format_boundary_table(ctr["boundary_rows"])])
    scope = ctr.get("critique_scope") or {}
    if scope.get("previous_contract"):
        prev = next((c for c in ms.get("contracts") or [] if c["contract_id"] == scope["previous_contract"]), None)
        lines.extend(
            [
                "",
                "## Re-critique Scope",
                f"Changed boundary rows (this draft's numbering; numbers past the end were removed): {scope.get('changed_rows') or 'none'}"
                f" | criteria changed: {'yes' if scope.get('criteria_changed') else 'no'}"
                f" | verify changed: {'yes' if scope.get('verify_changed') else 'no'}",
                "Critique only what changed; the prior critique below still covers the rest.",
                f"Prior critique (v{prev['version'] if prev else '?'}): {(prev or {}).get('critique_notes') or 'none'}",
            ]
        )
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
    if clean in {"orchestrator", "planner", "builder", "reviewer"}:
        path = REFERENCES_DIR / f"{clean}.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    if clean in _EXTRA_HELP:
        return _EXTRA_HELP[clean]
    available = ["orchestrator", "planner", "builder", "reviewer", *sorted(_EXTRA_HELP)]
    raise NotFoundError(
        "HELP_TOPIC_NOT_FOUND",
        f"Unknown help topic {topic!r}. Available: {', '.join(available)}.",
    )
