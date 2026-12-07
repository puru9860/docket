"""Thin CLI entry point for Docket V2."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
from typing import Any, Sequence

from .auth import resolve_and_authorize_bound_session

from .catalog import (
    detect_environment,
    load_catalog,
    remove_entry,
    render_catalog_summary,
    resolve_config_dir,
    set_harness,
    set_model,
)
from .collab import CollabEngine
from .common import SCHEMA_VERSION, VERSION
from .conductor import Conductor
from .engine import DocketEngine
from .errors import DocketError, ValidationError
from .feedback import (
    adopt_profile,
    append_feedback,
    load_role_profile,
    model_scorecards,
    resolve_state_dir,
    review_profile_candidates,
)
from .herdr import HerdrClient
from .orchestrator import OrchestratorHub, _detect_env_session_ref
from .prompts import (
    get_help_text,
    render_builder_prompt,
    render_critique_prompt,
    render_reviewer_prompt,
)
from .storage import DocketStore
from .usage import collect_run_usage, parse_transcript_usage, record_usage_feedback, sync_skill
from .wakes import ack_pickup, register_session_hook, resolve_hook_target, run_doctor, watch_for_wake


def _load_json_input(raw: str | None, *, default: Any = None) -> Any:
    if raw is None:
        return default
    text = raw.strip()
    if text.startswith("@"):
        path = Path(text[1:])
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValidationError("INVALID_INPUT_FILE", f"Failed reading {path}: {exc}") from exc
    elif (text.startswith("/") or text.endswith(".json")) and Path(text).is_file():
        text = Path(text).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError("INVALID_JSON", f"Invalid JSON input: {exc}") from exc


def _read_text_or_file(text: str | None, file_path: str | None) -> str | None:
    if file_path is not None:
        try:
            return Path(file_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValidationError("INVALID_INPUT_FILE", f"Failed reading {file_path}: {exc}") from exc
    return text


def _print_output(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
        return
    if isinstance(data, list):
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    for key, value in data.items():
        if isinstance(value, (dict, list)):
            print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        else:
            print(f"{key}: {value}")


def _spec_non_goals(spec: dict[str, Any]) -> Any:
    if "non_goals" in spec and spec["non_goals"] is None:
        raise ValidationError("INVALID_NON_GOALS", "non_goals must be a list of non-empty strings; omit it or pass [].")
    return spec.get("non_goals")


def _short(text: str, limit: int = 100) -> str:
    lines = (text or "").strip().splitlines()
    first = lines[0] if lines else ""
    return first[:limit] + (" ..." if len(first) > limit or len(lines) > 1 else "")


def _label(text: str) -> str:
    return text if text.isprintable() else json.dumps(text, ensure_ascii=False)


def _cmd(name: str, project: Path, **opts: Any) -> str:
    # The --opt=value form keeps values that start with "-" from parsing as options.
    parts = [f"--{k.replace('_', '-')}={shlex.quote(str(v))}" for k, v in opts.items() if v is not None]
    return " ".join(["docket", name, f"--project={shlex.quote(str(project))}", *parts])


def _listing(items: list[str], limit: int = 25) -> str:
    return ", ".join(items[:limit]) + (f", (+ {len(items) - limit} more)" if len(items) > limit else "") if items else "(none)"


def render_status_text(snap: dict[str, Any], project: Path, run_id: str | None) -> str:
    lines = [f"cursor: {snap['cursor']}"]
    for run in snap["runs"]:
        integ = (run.get("integration") or {}).get("status") or "none"
        lines.append(f"run {run['run_id']} [{run['role_mode']}] {run['status']} rev {run['revision']} | integration: {integ} | {_short(run['title'], 80)}")
        codes = {m["milestone_id"]: _label(m["code"]) for m in run["milestones"]}
        for ms in run["milestones"]:
            row = (f"  {_label(ms['code'])} {ms['status']} rev {ms['revision']} | round {ms['current_round']}, "
                   f"corrections {ms['correction_rounds']}/{ms['max_correction_rounds']}")
            if ms.get("hold_reason"):
                row += f" | hold: {_short(ms['hold_reason'], 80)}"
            if ms["rounds"]:
                row += f" | evidence: {_cmd('evidence', project, run_id=run['run_id'], milestone=ms['code'])}"
            lines.append(row)
        for q in run["questions"]:
            if q["status"] == "open":
                where = codes.get(q["milestone_id"], "run")
                lines.append(f"  open {q['code']} ({q['kind']}, {where}): {_short(q['prompt'])}")
    lims = [lim["limitation_id"] for lim in snap["active_limitations"]]
    lines.append(f"active limitations: {_listing(lims)}")
    for key in ("conversations", "spawns"):
        counts: dict[str, int] = {}
        for item in snap[key]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        lines.append(f"{key}: " + (", ".join(f"{n} {st}" for st, n in sorted(counts.items())) or "none"))
    lines.append("recent request_ids:")
    lines.extend(f"  {op['request_id']} {op['command']} ({op['caller']})" for op in snap["recent_operations"][:5])
    lines.append(f"details: {_cmd('status', project, run_id=run_id)} --json")
    return "\n".join(lines)


def render_evidence_text(ev: dict[str, Any], project: Path, milestone: str) -> str:
    ref = {"run_id": ev["run_id"], "milestone": milestone, "round": ev["round_number"]}
    lines = [
        f"round {ev['round_number']} of {_label(milestone)}: {ev['status']}",
        f"evidence_sha256: {ev['evidence_sha256']}",
        f"candidate_tree: {ev['candidate_tree']}",
        f"changed ({len(ev['changed_paths'])}): {_listing(ev['changed_paths'])}",
        f"verify: {ev['verify_status']}",
    ]
    for res in ev.get("verify_results") or []:
        mark = "passed" if res.get("passed") else "failed"
        lines.append(f"  - [{mark}] exit={res.get('exit_code')} {res.get('duration_ms')}ms `{_short(res['command'])}`")
        if not res.get("passed") and res.get("compare") == "pytest":
            for key in ("reasons", "new_failures", "missing_tests", "new_collection_errors", "unmet_targets"):
                if res.get(key):
                    lines.append(f"      {key}: {_listing(res[key], 10)}")
    log_lines = (ev.get("verify_log") or "").splitlines()
    if ev["verify_status"] == "failed" and log_lines:
        lines.append(f"verify log (last {min(20, len(log_lines))} of {len(log_lines)} lines):")
        lines.extend(f"  {line}" for line in log_lines[-20:])
    if ev.get("empty_delta_note"):
        lines.append(f"empty delta note: {ev['empty_delta_note']}")
    gate = ev.get("fix_gate")
    if isinstance(gate, dict):
        # Self-attested submits store a caller-supplied fix_gate, so no field is guaranteed.
        lines.append(f"fix gate: {gate.get('overall')}")
        checks = gate.get("checks")
        for chk in checks if isinstance(checks, list) else []:
            if not isinstance(chk, dict):
                lines.append(f"  - unrecognized check: {_short(json.dumps(chk, ensure_ascii=False))}")
                continue
            reasons = chk.get("reasons")
            why = f" ({', '.join(map(str, reasons))})" if isinstance(reasons, list) and reasons else ""
            lines.append(f"  - {chk.get('criterion_id')} {chk.get('status')}{why} baseline exit {chk.get('baseline_exit')}, "
                         f"candidate exit {chk.get('candidate_exit')}")
    if ev["findings"]:
        lines.append("findings:")
        for f in ev["findings"]:
            ident = f"{f['key']}/{f['code']}" if f.get("key") else f["code"]
            crit = f" ({f['criterion_id']})" if f.get("criterion_id") else ""
            lines.append(f"  - {ident} [{f['status']}] {f['bucket']}{crit}: {_short(f['title'])}")
    scope = ev["scope_report"]
    if scope["status"] == "no_boundary_paths":
        lines.append("scope (advisory): no boundary paths declared")
    else:
        lines.append(f"scope (advisory): outside boundary paths: {_listing(scope['outside_boundary_paths'])}")
    lines.append(f"diff: {_cmd('diff', project, **ref)}")
    lines.append(f"full evidence: {_cmd('evidence', project, **ref)} --json")
    return "\n".join(lines)


def render_orchestrator_status_text(data: dict[str, Any]) -> str:
    orchs = data.get("orchestrators") or []
    if not orchs:
        return "orchestrators: none (attach via `docket orchestrator attach` or launch via `docket orchestrator start`)"
    lines: list[str] = []
    for orch in orchs:
        pane = orch.get("pane_id") or "unbound"
        cond = orch.get("conductor_pane_id") or "none"
        lines.append(
            f"orchestrator {orch['orchestrator_id']} ({orch['name']}) [{orch['status']}] "
            f"pane={pane} harness={orch.get('harness') or '?'} conductor={cond}"
        )
        dels = orch.get("delegations") or []
        if not dels:
            lines.append("  delegations: (none)")
            continue
        for d in dels:
            kind = d["workflow_kind"]
            wid = d["workflow_id"]
            proj = d["project_root"]
            live = d.get("live_status") or d["status"]
            if kind == "run":
                ms_str = ", ".join(
                    f"{m['code']}:{m['status']}" for m in (d.get("milestones") or [])
                ) or "no milestones"
                qs = d.get("open_questions") or []
                q_str = f" | open questions: {', '.join(q['code'] for q in qs)}" if qs else ""
                lines.append(f"  [run] {wid} ({live}) {d.get('title') or d['title']} @ {proj} | {ms_str}{q_str}")
            elif kind == "spawn":
                ws = d.get("workers") or []
                w_str = ", ".join(f"{w['worker_name']}:{w['status']}" for w in ws) or "none"
                lines.append(f"  [spawn] {wid} ({live}) @ {proj} | {w_str}")
            else:
                lines.append(
                    f"  [discuss] {wid} ({live}) {d.get('topic') or d['title']} @ {proj} | "
                    f"round {d.get('round', '?')}/{d.get('max_rounds', '?')} floor={d.get('floor_holder') or '-'}"
                )
    return "\n".join(lines)


def make_common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--project",
        default=argparse.SUPPRESS,
        help="Project root containing .docket/v2 (default: current directory)",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    common.add_argument(
        "--caller",
        default=argparse.SUPPRESS,
        help="Acting caller role (default: DOCKET_CALLER or 'planner')",
    )
    common.add_argument(
        "--request-id",
        default=argparse.SUPPRESS,
        help="Caller idempotency request_id",
    )
    common.add_argument(
        "--user-instruction",
        default=argparse.SUPPRESS,
        help="Recorded human instruction for protected commands under planner-proxy",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    common = make_common_parser()
    parser = argparse.ArgumentParser(
        prog="docket",
        description="Docket V2 clean-slate CLI",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("version", parents=[common], help="Show Docket V2 version")
    p_init = sub.add_parser("init", parents=[common], help="Initialize .docket/v2 SQLite WAL store")
    p_init.add_argument(
        "--authority-mode",
        default="planner-proxy",
        choices=["planner-proxy", "direct-ui", "os-isolated"],
    )
    sub.add_parser("db-info", parents=[common], help="Inspect .docket/v2 store metadata")

    p_status = sub.add_parser("status", parents=[common], help="Show workflow snapshot")
    p_status.add_argument("--run-id", help="Optional run_id filter")

    p_events = sub.add_parser("events", parents=[common], help="Read outbox events")
    p_events.add_argument("--after", type=int, default=0, help="Return events after this event_id")
    p_events.add_argument("--workflow-kind", help="Filter by workflow_kind")
    p_events.add_argument("--workflow-id", help="Filter by workflow_id")
    p_events.add_argument("--limit", type=int, default=100)

    # run
    p_run = sub.add_parser("run", parents=[common], help="Manage coding runs")
    run_sub = p_run.add_subparsers(dest="subcmd", required=True)
    p_rc = run_sub.add_parser("create", parents=[common])
    p_rc.add_argument("--title", required=True)
    p_rc.add_argument("--goal", required=True)
    p_rc.add_argument("--role-mode", default="2-role", choices=["2-role", "3-role"])
    p_rc.add_argument(
        "--authority-mode",
        default="planner-proxy",
        choices=["planner-proxy", "direct-ui", "os-isolated"],
    )
    p_rc.add_argument("--repo-root")
    p_rc.add_argument("--planner-harness")
    p_rc.add_argument("--planner-model")
    p_rc.add_argument("--reviewer-harness")
    p_rc.add_argument("--reviewer-model")
    p_rc.add_argument(
        "--planner-pane-id",
        default=None,
        help="Herdr pane of the planner (default: HERDR_PANE_ID unless --delegate is used)",
    )
    p_rc.add_argument(
        "--delegate",
        action="store_true",
        help="Launch the run planner (and 2-role builder) in its own visible Herdr pane; keep caller pane unbound as orchestrator",
    )
    p_rc.add_argument(
        "--local",
        action="store_true",
        help="Force local planner binding even when invoked from an active orchestrator pane",
    )
    p_rc.add_argument(
        "--orchestrator",
        dest="orchestrator_id",
        help="Orchestrator ID supervising a delegated run (auto-detected if omitted)",
    )
    p_rc.add_argument(
        "--orchestrator-pane-id",
        default=None,
        help="Herdr pane of the supervising orchestrator for a delegated run (default: HERDR_PANE_ID)",
    )

    p_rf = run_sub.add_parser("finish", parents=[common])
    p_rf.add_argument("--run-id", required=True)
    p_rf.add_argument(
        "--integration-override",
        action="store_true",
        help="Finish without a passing integration check (protected; needs the human instruction)",
    )

    p_ri = run_sub.add_parser("integrate", parents=[common], help="Re-run all approved checks on the final tree")
    p_ri.add_argument("--run-id", required=True)

    p_rx = run_sub.add_parser("cancel", parents=[common])
    p_rx.add_argument("--run-id", required=True)
    p_rx.add_argument("--reason", default="")

    # milestone
    p_ms = sub.add_parser("milestone", parents=[common], help="Manage milestones")
    ms_sub = p_ms.add_subparsers(dest="subcmd", required=True)
    p_ma = ms_sub.add_parser("add", parents=[common])
    p_ma.add_argument("--run-id", required=True)
    p_ma.add_argument("--code", required=True)
    p_ma.add_argument("--title", required=True)
    p_ma.add_argument("--depends-on", action="append", default=None)
    p_ma.add_argument(
        "--independent", action="store_true", help="Opt out of the default dependency on the previous milestone"
    )
    p_ma.add_argument("--builder-harness")
    p_ma.add_argument("--builder-model")
    p_ma.add_argument("--reviewer-harness")
    p_ma.add_argument("--reviewer-model")
    p_ma.add_argument("--max-correction-rounds", type=int, default=2)

    p_mr = ms_sub.add_parser("reassign", parents=[common])
    p_mr.add_argument("--run-id", required=True)
    p_mr.add_argument("--milestone", required=True)
    p_mr.add_argument("--builder-harness")
    p_mr.add_argument("--builder-model")
    p_mr.add_argument("--reviewer-harness")
    p_mr.add_argument("--reviewer-model")
    p_mr.add_argument("--expected-revision", type=int)

    p_mh = ms_sub.add_parser("handoff", parents=[common])
    p_mh.add_argument("--run-id", required=True)
    p_mh.add_argument("--milestone", required=True)
    p_mh.add_argument("--role", required=True, choices=["builder", "reviewer"])
    p_mh.add_argument("--harness", required=True)
    p_mh.add_argument("--model", required=True)
    p_mh.add_argument("--reason", required=True)
    p_mh.add_argument("--expected-revision", type=int)

    # plan
    p_plan = sub.add_parser("plan", parents=[common], help="Draft, critique, freeze, or amend contracts")
    plan_sub = p_plan.add_subparsers(dest="subcmd", required=True)

    p_pd = plan_sub.add_parser("draft", parents=[common])
    p_pd.add_argument("--run-id", required=True)
    p_pd.add_argument("--milestone", required=True)
    p_pd.add_argument("--spec-json")
    p_pd.add_argument("--summary")
    p_pd.add_argument("--criteria-json")
    p_pd.add_argument("--boundary-json")
    p_pd.add_argument("--checklist-json")
    p_pd.add_argument("--verify-json")
    p_pd.add_argument("--questions-json")
    p_pd.add_argument("--expected-revision", type=int)

    p_pc = plan_sub.add_parser("critique", parents=[common])
    p_pc.add_argument("--run-id", required=True)
    p_pc.add_argument("--milestone", required=True)
    p_pc.add_argument("--notes", required=True)
    p_pc.add_argument("--questions-json")
    p_pc.add_argument("--expected-revision", type=int)

    p_po = plan_sub.add_parser("override-critique", parents=[common])
    p_po.add_argument("--run-id", required=True)
    p_po.add_argument("--milestone", required=True)
    p_po.add_argument("--mode", required=True, choices=["skip", "force"])
    p_po.add_argument("--expected-revision", type=int)

    p_pf = plan_sub.add_parser("freeze", parents=[common])
    p_pf.add_argument("--run-id", required=True)
    p_pf.add_argument("--milestone", required=True)
    p_pf.add_argument("--answers-json")
    p_pf.add_argument("--expected-revision", type=int)

    p_pa = plan_sub.add_parser("amend", parents=[common])
    p_pa.add_argument("--run-id", required=True)
    p_pa.add_argument("--milestone", required=True)
    p_pa.add_argument("--reason", required=True)
    p_pa.add_argument("--spec-json")
    p_pa.add_argument("--summary")
    p_pa.add_argument("--criteria-json")
    p_pa.add_argument("--boundary-json")
    p_pa.add_argument("--checklist-json")
    p_pa.add_argument("--verify-json")
    p_pa.add_argument("--expected-revision", type=int)

    # submit / decide / dispute / answer
    p_sub = sub.add_parser("submit", parents=[common], help="Submit a milestone round")
    p_sub.add_argument("--run-id", required=True)
    p_sub.add_argument("--milestone", required=True)
    p_sub.add_argument("--summary", required=True)
    p_sub.add_argument("--blocked", action="store_true")
    p_sub.add_argument("--candidate-tree")
    p_sub.add_argument("--diff")
    p_sub.add_argument("--diff-file")
    p_sub.add_argument("--changed-path", action="append", default=[])
    p_sub.add_argument(
        "--verify-status",
        default="not_run",
        choices=["not_run", "passed", "failed", "skipped"],
    )
    p_sub.add_argument("--verify-log")
    p_sub.add_argument("--verify-log-file")
    p_sub.add_argument("--fix-gate-json")
    p_sub.add_argument("--capture-git", action="store_true")
    p_sub.add_argument("--run-verify", action="store_true")
    p_sub.add_argument("--fix-cmds-json")
    p_sub.add_argument("--empty-delta-note", help="Why the captured tree has no changes although the contract expects edits")
    p_sub.add_argument("--expected-revision", type=int)

    p_chk = sub.add_parser("checkout", parents=[common], help="Export isolated baseline/candidate checkout")
    p_chk.add_argument("--run-id", required=True)
    p_chk.add_argument("--milestone", required=True)
    p_chk.add_argument("--which", default="candidate", choices=["baseline", "candidate"])
    p_chk.add_argument("--round", type=int, dest="round_number")
    p_chk.add_argument("--dest")
    p_chk.add_argument("--no-symlink-deps", action="store_true")

    p_diff = sub.add_parser("diff", parents=[common], help="Show captured round diff")
    p_diff.add_argument("--run-id", required=True)
    p_diff.add_argument("--milestone", required=True)
    p_diff.add_argument("--round", type=int, dest="round_number")

    p_evid = sub.add_parser("evidence", parents=[common], help="Show verify logs and fix-gate evidence")
    p_evid.add_argument("--run-id", required=True)
    p_evid.add_argument("--milestone", required=True)
    p_evid.add_argument("--round", type=int, dest="round_number")

    p_probe = sub.add_parser("probe-baseline", parents=[common], help="Run command on isolated baseline tree")
    p_probe.add_argument("--run-id", required=True)
    p_probe.add_argument("--milestone", required=True)
    p_probe.add_argument("--cmd", dest="probe_cmd", required=True)
    p_probe.add_argument("--timeout", type=int, default=60)
    p_probe.add_argument("--signature", help="Regex that must appear in baseline output to count as reproduced")

    p_dec = sub.add_parser("decide", parents=[common], help="Record a review verdict")
    p_dec.add_argument("--run-id", required=True)
    p_dec.add_argument("--milestone", required=True)
    p_dec.add_argument(
        "--verdict",
        required=True,
        choices=["approve", "changes_requested", "holding_for_user"],
    )
    p_dec.add_argument("--summary", required=True)
    p_dec.add_argument("--probe-note")
    p_dec.add_argument("--findings-json")
    p_dec.add_argument("--evidence-sha256")
    p_dec.add_argument("--expected-revision", type=int)
    p_dec.add_argument("--round", type=int)
    p_dec.add_argument(
        "--resolved", action="append", default=None, help="Finding key(s) from the last reviewed round now fixed (K1 or K1,K2)"
    )

    p_disp = sub.add_parser("dispute", parents=[common], help="Dispute a finding via limitation")
    p_disp.add_argument("--run-id", required=True)
    p_disp.add_argument("--milestone", required=True)
    p_disp.add_argument("--finding", required=True)
    p_disp.add_argument("--limitation", required=True)
    p_disp.add_argument("--note", default="")
    p_disp.add_argument("--expected-revision", type=int)

    p_ans = sub.add_parser("answer", parents=[common], help="Answer an open human question")
    p_ans.add_argument("--run-id", required=True)
    p_ans.add_argument("--question", required=True)
    p_ans.add_argument("--choice", required=True)
    p_ans.add_argument("--note", default="")

    # limitation
    p_lim = sub.add_parser("limitation", parents=[common], help="Manage Accepted Limitations")
    lim_sub = p_lim.add_subparsers(dest="subcmd", required=True)
    p_la = lim_sub.add_parser("add", parents=[common])
    p_la.add_argument("--statement", required=True)
    p_la.add_argument("--path", action="append", required=True, dest="paths")
    p_la.add_argument("--rationale", required=True)
    p_la.add_argument("--failure-signature", default="")

    p_ll = lim_sub.add_parser("list", parents=[common])
    p_ll.add_argument("--include-retired", action="store_true")

    p_lr = lim_sub.add_parser("retire", parents=[common])
    p_lr.add_argument("--limitation", required=True)
    p_lr.add_argument("--reason", required=True)

    # discuss
    p_disc = sub.add_parser("discuss", parents=[common], help="Peer discussions")
    disc_sub = p_disc.add_subparsers(dest="subcmd", required=True)
    p_dc = disc_sub.add_parser("create", parents=[common])
    p_dc.add_argument("--topic", required=True)
    p_dc.add_argument("--mode", required=True, choices=["pair", "group"])
    p_dc.add_argument("--participants-json", required=True)
    p_dc.add_argument("--brief", default="")
    p_dc.add_argument("--brief-file")
    p_dc.add_argument("--max-rounds", type=int, default=4)
    p_dc.add_argument("--run-id")
    p_dc.add_argument("--milestone")
    p_dc.add_argument("--phase", choices=["plan", "build", "review"])
    p_dc.add_argument(
        "--creator-pane-id",
        default=None,
        help="Herdr pane to notify on standalone discussion round cap (default: HERDR_PANE_ID)",
    )
    p_dc.add_argument("--creator-session-ref", help="Native harness session ID for Stop-hook routing")

    p_dp = disc_sub.add_parser("post", parents=[common])
    p_dp.add_argument("--conversation", required=True)
    p_dp.add_argument("--sender", required=True)
    p_dp.add_argument("--kind", required=True)
    p_dp.add_argument("--body")
    p_dp.add_argument("--body-file")
    p_dp.add_argument("--next-floor")
    p_dp.add_argument("--reply-to", type=int)
    p_dp.add_argument("--expected-revision", type=int)

    p_dx = disc_sub.add_parser("conclude", parents=[common])
    p_dx.add_argument("--conversation", required=True)
    p_dx.add_argument("--summary", required=True)
    p_dx.add_argument("--dissent-json")
    p_dx.add_argument("--cancel", action="store_true")
    p_dx.add_argument("--expected-revision", type=int)

    p_ds = disc_sub.add_parser("show", parents=[common])
    p_ds.add_argument("--conversation", required=True)

    # spawn
    p_sp = sub.add_parser("spawn", parents=[common], help="Parallel context-isolated subagents")
    sp_sub = p_sp.add_subparsers(dest="subcmd", required=True)
    p_sc = sp_sub.add_parser("create", parents=[common])
    p_sc.add_argument("--workers-json", required=True)
    p_sc.add_argument("--wake", default="all", choices=["each", "all"])
    p_sc.add_argument("--max-parallel", type=int, default=4)
    p_sc.add_argument("--run-id")
    p_sc.add_argument("--milestone")
    p_sc.add_argument("--phase", choices=["plan", "build", "review"])
    p_sc.add_argument(
        "--creator-pane-id",
        default=None,
        help="Herdr pane to notify when standalone spawn workers complete (default: HERDR_PANE_ID)",
    )
    p_sc.add_argument("--creator-session-ref", help="Native harness session ID for Stop-hook routing")

    p_sd = sp_sub.add_parser("complete", parents=[common])
    p_sd.add_argument("--spawn", required=True)
    p_sd.add_argument("--summary", required=True)
    p_sd.add_argument("--result", default="")
    p_sd.add_argument("--result-file")

    p_sf = sp_sub.add_parser("fail", parents=[common])
    p_sf.add_argument("--spawn", required=True)
    p_sf.add_argument("--error", required=True)

    p_ss = sp_sub.add_parser("show", parents=[common])
    p_ss.add_argument("--batch", required=True)

    # prompt
    p_prm = sub.add_parser("prompt", parents=[common], help="Render role-clean compact prompt")
    p_prm.add_argument("--run-id", required=True)
    p_prm.add_argument("--milestone", required=True)
    p_prm.add_argument("--role", default="builder", choices=["builder", "reviewer", "critique"])
    p_prm.add_argument("--delta", action="store_true")
    p_prm.add_argument("--model")

    # catalog
    p_cat = sub.add_parser("catalog", parents=[common], help="Manage harness & model catalog")
    cat_sub = p_cat.add_subparsers(dest="subcmd", required=True)
    p_cshow = cat_sub.add_parser("show", parents=[common])
    p_cshow.add_argument("--summary", action="store_true")

    p_ch = cat_sub.add_parser("set-harness", parents=[common])
    p_ch.add_argument("--name", required=True)
    p_ch.add_argument("--command")
    p_ch.add_argument("--launch-args-json")
    p_ch.add_argument("--alias-quirks-json")
    p_ch.add_argument("--effort-flag")
    p_ch.add_argument("--stop-hook-behavior")
    p_ch.add_argument("--notes")

    p_cm = cat_sub.add_parser("set-model", parents=[common])
    p_cm.add_argument("--model", required=True)
    p_cm.add_argument("--harness", required=True)
    p_cm.add_argument("--tier", default="standard")
    p_cm.add_argument("--capability", action="append", default=[], dest="capabilities")
    p_cm.add_argument("--when-to-use", default="")
    p_cm.add_argument("--avoid-when", default="")
    p_cm.add_argument("--notes", default="")

    p_cr = cat_sub.add_parser("remove", parents=[common])
    p_cr.add_argument("--kind", required=True, choices=["harness", "model"])
    p_cr.add_argument("--name", required=True)

    p_cdet = cat_sub.add_parser("detect", parents=[common])
    p_cdet.add_argument("--rc-file", action="append", default=[])

    # feedback
    p_fb = sub.add_parser("feedback", parents=[common], help="Log and inspect V2 feedback")
    fb_sub = p_fb.add_subparsers(dest="subcmd", required=True)
    p_fbl = fb_sub.add_parser("log", parents=[common])
    p_fbl.add_argument("--model", required=True)
    p_fbl.add_argument("--role", default="builder", choices=["builder", "reviewer"])
    p_fbl.add_argument("--classification", default="model-gap", choices=["model-gap", "plan-gap", "clean_pass"])
    p_fbl.add_argument("--tag", default="general")
    p_fbl.add_argument("--summary", default="")
    p_fbl.add_argument("--run-id", default="")

    fb_sub.add_parser("digest", parents=[common])

    # models
    p_mod = sub.add_parser("models", parents=[common], help="Scorecards and role-scoped profiles")
    p_mod.add_argument("--review", action="store_true")
    p_mod.add_argument("--adopt", action="store_true")
    p_mod.add_argument("--model")
    p_mod.add_argument("--role", default="builder", choices=["builder", "reviewer"])
    p_mod.add_argument("--bullets-json")

    # help
    p_hlp = sub.add_parser("help", parents=[common], help="Show role or workflow playbook")
    p_hlp.add_argument("topic")

    # watch / ack-pickup / doctor / conduct / usage / sync
    p_watch = sub.add_parser("watch", parents=[common], help="Watch outbox events for Stop-hook wake (exit 3)")
    p_watch.add_argument("--after", type=int, default=0)
    p_watch.add_argument("--workflow-kind")
    p_watch.add_argument("--workflow-id")
    p_watch.add_argument("--target-role")
    p_watch.add_argument("--session-id")
    p_watch.add_argument("--orchestrator", dest="orchestrator_id", help="Watch all projects tracked by this orchestrator")
    p_watch.add_argument("--skip-sent", action="store_true")
    p_watch.add_argument("--timeout", type=float, default=1.0)
    p_watch.add_argument("--poll-interval", type=float, default=0.05)

    p_ack = sub.add_parser("ack-pickup", parents=[common], help="Confirm generation-bound pickup of delivery")
    p_ack_target = p_ack.add_mutually_exclusive_group(required=True)
    p_ack_target.add_argument("--delivery")
    p_ack_target.add_argument("--event", type=int, help="Event id from the prompt's receipt line")
    p_ack.add_argument("--session", required=True)
    p_ack.add_argument("--generation", type=int, required=True)

    p_doc = sub.add_parser("doctor", parents=[common], help="Diagnose runtime, hooks, and wake delivery")
    p_doc.add_argument("--test-wake", action="store_true")

    p_cond = sub.add_parser("conduct", parents=[common], help="Run foreground Herdr delivery and idle fallback loop")
    p_cond.add_argument("--once", action="store_true")
    p_cond.add_argument("--after", type=int, default=None)
    p_cond.add_argument("--max-steps", type=int, default=None)
    p_cond.add_argument("--poll-interval", type=float, default=0.2)
    p_cond.add_argument("--timeout", type=float)

    p_use = sub.add_parser("usage", parents=[common], help="Read or auto-discover transcript token usage")
    p_use.add_argument("--harness")
    p_use.add_argument("--transcript")
    p_use.add_argument("--record", action="store_true")
    p_use.add_argument("--run-id", default="")
    p_use.add_argument("--role", default="")

    p_sync = sub.add_parser("sync", parents=[common], help="Dry-run or apply explicit skill sync")
    p_sync.add_argument("--target", required=True)
    p_sync.add_argument("--apply", action="store_true")

    p_hr = sub.add_parser("hook-resolve", parents=[common], help="Resolve active project + session from stdin hook payload")
    p_hr.add_argument("--cwd", default=".")

    p_ses = sub.add_parser("session", parents=[common], help="Manage hook registration for live sessions")
    ses_sub = p_ses.add_subparsers(dest="subcmd", required=True)
    p_sreg = ses_sub.add_parser("register", parents=[common])
    p_sreg.add_argument("--session-id")
    p_sreg.add_argument("--role")
    p_sreg.add_argument("--run-id")
    p_sreg.add_argument("--milestone")
    p_sreg.add_argument("--pane-id")
    p_sreg.add_argument("--harness-session-ref")

    # orchestrator (FirstMate multi-project hub)
    p_orch = sub.add_parser("orchestrator", parents=[common], help="FirstMate-style multi-project orchestrator hub")
    orch_sub = p_orch.add_subparsers(dest="subcmd", required=True)

    p_oa = orch_sub.add_parser("attach", parents=[common], help="Attach current chat pane/session as orchestrator")
    p_oa.add_argument("--name", default="firstmate")
    p_oa.add_argument("--pane-id")
    p_oa.add_argument("--harness")
    p_oa.add_argument("--model")
    p_oa.add_argument("--harness-session-ref")
    p_oa.add_argument("--start-conductor", action="store_true", help="Launch companion multi-project conductor pane")

    p_os = orch_sub.add_parser("start", parents=[common], help="Launch a dedicated visible Herdr orchestrator pane")
    p_os.add_argument("--name", default="firstmate")
    p_os.add_argument("--harness", default="claude")
    p_os.add_argument("--model")
    p_os.add_argument("--cwd")
    p_os.add_argument("--no-conductor", action="store_true", help="Do not auto-start companion conductor pane")

    p_ost = orch_sub.add_parser("status", parents=[common], help="Show cross-project status of delegated work")
    p_ost.add_argument("--orchestrator", dest="orchestrator_id")

    p_oreg = orch_sub.add_parser("register", parents=[common], help="Track an existing project workflow under an orchestrator")
    p_oreg.add_argument("--orchestrator", dest="orchestrator_id")
    p_oreg.add_argument("--workflow-kind", required=True, choices=["run", "spawn", "discuss"])
    p_oreg.add_argument("--workflow-id", required=True)
    p_oreg.add_argument("--title", default="")

    p_oc = orch_sub.add_parser("conduct", parents=[common], help="Run multi-project conductor across all tracked projects")
    p_oc.add_argument("--orchestrator", dest="orchestrator_id")
    p_oc.add_argument("--once", action="store_true")
    p_oc.add_argument("--max-steps", type=int, default=None)
    p_oc.add_argument("--poll-interval", type=float, default=0.5)
    p_oc.add_argument("--timeout", type=float, default=None, help="Seconds to run (0 = continuous until stopped)")

    p_ox = orch_sub.add_parser("stop", parents=[common], help="Close an orchestrator registration")
    p_ox.add_argument("--orchestrator", dest="orchestrator_id")

    return parser


def _extract_contract_spec(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "spec_json", None):
        spec = _load_json_input(args.spec_json)
        if not isinstance(spec, dict):
            raise ValidationError("INVALID_SPEC", "--spec-json must decode to an object.")
        return spec
    return {
        "summary": args.summary,
        "criteria": _load_json_input(args.criteria_json, default=[]),
        "boundary_rows": _load_json_input(args.boundary_json, default=[]),
        "checklist": _load_json_input(args.checklist_json, default=[]),
        "verify_cmds": _load_json_input(args.verify_json, default=[]),
        "questions": _load_json_input(getattr(args, "questions_json", None), default=[]),
    }


def _resolve_caller(args: argparse.Namespace, store: DocketStore) -> str:
    explicit = getattr(args, "caller", None)
    env_caller = os.environ.get("DOCKET_CALLER", "").strip()
    env_role = os.environ.get("DOCKET_ROLE", "").strip()
    env_session_id = os.environ.get("DOCKET_SESSION_ID", "").strip()

    if (
        env_session_id
        and store.db_path.is_file()
        and args.cmd not in {"init", "db-info", "version", "help", "hook-resolve", "doctor", "watch", "orchestrator"}
    ):
        requested, bound_meta = resolve_and_authorize_bound_session(
            store,
            env_session_id,
            cmd=args.cmd,
            subcmd=getattr(args, "subcmd", None),
            explicit_caller=explicit,
            env_caller=env_caller,
            env_role=env_role,
            target_run_id=getattr(args, "run_id", None),
            target_milestone=getattr(args, "milestone", None),
            target_question=getattr(args, "question", None),
            target_conversation=getattr(args, "conversation", None),
            target_spawn=getattr(args, "spawn", None),
            target_sender=getattr(args, "sender", None),
            target_ack_session=getattr(args, "session", None),
            register_session_id=getattr(args, "session_id", None),
            register_role=getattr(args, "role", None),
        )
        store.bound_session = bound_meta
        return requested

    if explicit:
        return str(explicit)
    if env_caller:
        return env_caller
    if env_role:
        return env_role
    if os.environ.get("DOCKET_ORCHESTRATOR_ID", "").strip():
        return "orchestrator"
    env_pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if env_pane:
        hub = OrchestratorHub(state_dir=resolve_state_dir())
        if hub.db_path.is_file() and hub.find_active(pane_id=env_pane) is not None:
            return "orchestrator"
    return "planner"


def _dispatch(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Any:
    if args.cmd == "version":
        return {"version": VERSION, "schema_version": SCHEMA_VERSION}

    if args.cmd == "orchestrator":
        hub = OrchestratorHub(state_dir=resolve_state_dir())
        cfg_dir = resolve_config_dir()
        if args.subcmd == "attach":
            pane_hint = (args.pane_id or os.environ.get("HERDR_PANE_ID") or "").strip() or None
            herdr_client = HerdrClient(Path.cwd()) if (pane_hint or args.start_conductor) else None
            return hub.attach(
                name=args.name,
                pane_id=pane_hint,
                harness=args.harness,
                model=args.model,
                harness_session_ref=args.harness_session_ref,
                herdr=herdr_client,
                start_conductor=bool(args.start_conductor),
                config_dir=cfg_dir,
            )
        if args.subcmd == "start":
            target_cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd().resolve()
            return hub.start(
                HerdrClient(target_cwd),
                name=args.name,
                harness=args.harness,
                model=args.model,
                cwd=target_cwd,
                start_conductor=not bool(args.no_conductor),
                config_dir=cfg_dir,
            )
        if args.subcmd == "status":
            oid = (args.orchestrator_id or os.environ.get("DOCKET_ORCHESTRATOR_ID") or "").strip() or None
            pane = os.environ.get("HERDR_PANE_ID", "").strip() or None
            return hub.status(orchestrator_id=oid, pane_id=pane)
        if args.subcmd == "register":
            oid = (args.orchestrator_id or os.environ.get("DOCKET_ORCHESTRATOR_ID") or "").strip() or None
            if not oid:
                found = hub.find_active(pane_id=os.environ.get("HERDR_PANE_ID", "").strip() or None)
                if found is None:
                    raise ValidationError("ORCHESTRATOR_REQUIRED", "Specify --orchestrator or attach an active orchestrator first.")
                oid = found["orchestrator_id"]
            proj_path = Path(getattr(args, "project", os.environ.get("DOCKET_PROJECT", "."))).resolve()
            return hub.register_delegation(
                oid,
                project_root=proj_path,
                workflow_kind=args.workflow_kind,
                workflow_id=args.workflow_id,
                title=args.title,
            )
        if args.subcmd == "conduct":
            oid = (args.orchestrator_id or os.environ.get("DOCKET_ORCHESTRATOR_ID") or "").strip() or None
            if not oid:
                found = hub.find_active(pane_id=os.environ.get("HERDR_PANE_ID", "").strip() or None)
                if found is None:
                    raise ValidationError("ORCHESTRATOR_REQUIRED", "Specify --orchestrator or attach an active orchestrator first.")
                oid = found["orchestrator_id"]
            if args.once:
                return hub.conduct_step(oid, config_dir=cfg_dir)
            max_steps = args.max_steps if args.max_steps is not None else (0 if args.timeout is not None else 20)
            return hub.conduct_loop(
                oid,
                config_dir=cfg_dir,
                max_steps=max_steps,
                poll_interval=args.poll_interval,
                timeout=args.timeout,
            )
        if args.subcmd == "stop":
            oid = (args.orchestrator_id or os.environ.get("DOCKET_ORCHESTRATOR_ID") or "").strip() or None
            if not oid:
                found = hub.find_active(pane_id=os.environ.get("HERDR_PANE_ID", "").strip() or None)
                if found is None:
                    raise ValidationError("ORCHESTRATOR_REQUIRED", "Specify --orchestrator or attach an active orchestrator first.")
                oid = found["orchestrator_id"]
            return hub.stop(oid, herdr=HerdrClient(Path.cwd()))

    if args.cmd == "watch" and getattr(args, "orchestrator_id", None):
        hub = OrchestratorHub(state_dir=resolve_state_dir())
        exit_code, payload = hub.watch_orchestrator(
            args.orchestrator_id,
            timeout=args.timeout,
            poll_interval=args.poll_interval,
            skip_sent=args.skip_sent,
        )
        return {"__exit_code__": exit_code, **payload}

    project_arg = getattr(args, "project", os.environ.get("DOCKET_PROJECT", "."))
    store = DocketStore(Path(project_arg).resolve())
    if args.cmd == "init":
        return store.init_db(authority_mode=args.authority_mode)
    if args.cmd == "db-info":
        return store.db_info()

    caller = _resolve_caller(args, store)
    request_id = getattr(args, "request_id", None)
    user_instruction = getattr(args, "user_instruction", None)

    engine = DocketEngine(store, feedback_state_dir=resolve_state_dir())
    collab = CollabEngine(store)

    if args.cmd == "status":
        return engine.get_snapshot(run_id=args.run_id)
    if args.cmd == "events":
        return {
            "events": engine.get_events(
                after_event_id=args.after,
                workflow_kind=args.workflow_kind,
                workflow_id=args.workflow_id,
                limit=args.limit,
            )
        }

    if args.cmd == "run":
        if args.subcmd == "create":
            state_dir = resolve_state_dir()
            hub = OrchestratorHub(state_dir=state_dir)
            env_pane = os.environ.get("HERDR_PANE_ID", "").strip() or None
            req_orch_id = (args.orchestrator_id or os.environ.get("DOCKET_ORCHESTRATOR_ID") or "").strip() or None
            active_orch = (
                hub.find_active(orchestrator_id=req_orch_id, pane_id=None if req_orch_id else env_pane)
                if hub.db_path.is_file()
                else None
            )
            is_delegated = bool(args.delegate) or (active_orch is not None and not bool(args.local))
            eff_planner_harness = args.planner_harness or ("claude" if is_delegated else None)
            orch_pane = (
                (args.orchestrator_pane_id or "").strip()
                or (str(active_orch["pane_id"] or "").strip() if active_orch else "")
                or (env_pane or "")
            ) or None
            orch_ref = (
                (str(active_orch["harness_session_ref"] or "").strip() if active_orch else "")
                or (_detect_env_session_ref() or "")
            ) or None
            orch_harness = (str(active_orch["harness"] or "").strip() if active_orch else "") or None
            if not orch_harness:
                if os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip():
                    orch_harness = "claude"
                elif os.environ.get("CODEX_THREAD_ID", "").strip():
                    orch_harness = "codex"
                elif os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip():
                    orch_harness = "agy"
            orch_transcript = (str(active_orch["transcript_path"] or "").strip() if active_orch else "") or None
            orch_id = active_orch["orchestrator_id"] if active_orch else req_orch_id

            created = engine.create_run(
                caller,
                title=args.title,
                goal=args.goal,
                role_mode=args.role_mode,
                authority_mode=args.authority_mode,
                repo_root=args.repo_root,
                planner_harness=eff_planner_harness,
                planner_model=args.planner_model,
                reviewer_harness=args.reviewer_harness,
                reviewer_model=args.reviewer_model,
                delegated=is_delegated,
                orchestrator_id=orch_id if is_delegated else None,
                orchestrator_pane_id=orch_pane if is_delegated else None,
                orchestrator_harness=orch_harness if is_delegated else None,
                orchestrator_session_ref=orch_ref if is_delegated else None,
                orchestrator_transcript_path=orch_transcript if is_delegated else None,
                request_id=request_id,
            )
            if is_delegated:
                if created.get("orchestrator_session_id"):
                    register_session_hook(
                        store,
                        session_id=str(created["orchestrator_session_id"]),
                        pane_id=orch_pane,
                        harness_session_ref=orch_ref,
                        state_dir=state_dir,
                    )
                if active_orch is not None:
                    hub.register_delegation(
                        active_orch["orchestrator_id"],
                        project_root=store.project_root,
                        workflow_kind="run",
                        workflow_id=created["run_id"],
                        title=args.title,
                    )
            else:
                pane = (args.planner_pane_id if args.planner_pane_id is not None else (env_pane or "")).strip()
                with store.read_tx() as conn:
                    run_status = conn.execute("SELECT status FROM runs WHERE run_id = ?", (created["run_id"],)).fetchone()
                    has_planner = conn.execute(
                        """
                        SELECT 1 FROM sessions WHERE workflow_kind = 'run' AND workflow_id = ? AND role = 'planner'
                          AND status IN ('pending', 'active', 'idle')
                        """,
                        (created["run_id"],),
                    ).fetchone()
                # Only the first registration on a live run binds the creator pane, so a replayed create keeps a
                # newer binding and never revives a cancelled or finished run.
                if pane and has_planner is None and run_status is not None and run_status["status"] == "active":
                    register_session_hook(
                        store, role="planner", run_id=created["run_id"], pane_id=pane, state_dir=state_dir
                    )
            # The response stays exactly the recorded run.create result; the planner binding is visible in status.
            return created
        if args.subcmd == "finish":
            return engine.finish_run(
                caller,
                args.run_id,
                integration_override=args.integration_override,
                user_instruction=user_instruction,
                request_id=request_id,
            )
        if args.subcmd == "integrate":
            return engine.integrate_run(caller, args.run_id, request_id=request_id)
        if args.subcmd == "cancel":
            return engine.cancel_run(
                caller,
                args.run_id,
                reason=args.reason,
                user_instruction=user_instruction,
                request_id=request_id,
            )

    if args.cmd == "milestone":
        if args.subcmd == "add":
            if args.independent and args.depends_on:
                raise ValidationError("INVALID_DEPENDENCY", "--independent cannot be combined with --depends-on.")
            return engine.add_milestone(
                caller,
                args.run_id,
                code=args.code,
                title=args.title,
                depends_on=[] if args.independent else args.depends_on,
                builder_harness=args.builder_harness,
                builder_model=args.builder_model,
                reviewer_harness=args.reviewer_harness,
                reviewer_model=args.reviewer_model,
                max_correction_rounds=args.max_correction_rounds,
                request_id=request_id,
            )
        if args.subcmd == "reassign":
            return engine.reassign_milestone(
                caller,
                args.run_id,
                args.milestone,
                builder_harness=args.builder_harness,
                builder_model=args.builder_model,
                reviewer_harness=args.reviewer_harness,
                reviewer_model=args.reviewer_model,
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "handoff":
            return engine.handoff_milestone(
                caller,
                args.run_id,
                args.milestone,
                role=args.role,
                harness=args.harness,
                model=args.model,
                reason=args.reason,
                expected_revision=args.expected_revision,
                request_id=request_id,
            )

    if args.cmd == "plan":
        if args.subcmd == "draft":
            spec = _extract_contract_spec(args)
            return engine.draft_contract(
                caller,
                args.run_id,
                args.milestone,
                summary=spec.get("summary") or "",
                criteria=spec.get("criteria") or [],
                boundary_rows=spec.get("boundary_rows") or [],
                checklist=spec.get("checklist"),
                verify_cmds=spec.get("verify_cmds"),
                expects_edits=spec.get("expects_edits", True),
                non_goals=_spec_non_goals(spec),
                questions=spec.get("questions"),
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "critique":
            return engine.record_critique(
                caller,
                args.run_id,
                args.milestone,
                notes=args.notes,
                questions=_load_json_input(args.questions_json, default=[]),
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "override-critique":
            return engine.override_critique(
                caller,
                args.run_id,
                args.milestone,
                mode=args.mode,
                user_instruction=user_instruction,
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "freeze":
            return engine.freeze_contract(
                caller,
                args.run_id,
                args.milestone,
                user_instruction=user_instruction,
                answers=_load_json_input(args.answers_json, default={}),
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "amend":
            spec = _extract_contract_spec(args)
            return engine.amend_contract(
                caller,
                args.run_id,
                args.milestone,
                summary=spec.get("summary") or "",
                criteria=spec.get("criteria") or [],
                boundary_rows=spec.get("boundary_rows") or [],
                reason=args.reason,
                checklist=spec.get("checklist"),
                verify_cmds=spec.get("verify_cmds"),
                expects_edits=spec.get("expects_edits", True),
                non_goals=_spec_non_goals(spec),
                user_instruction=user_instruction,
                expected_revision=args.expected_revision,
                request_id=request_id,
            )

    if args.cmd == "submit":
        return engine.submit_round(
            caller,
            args.run_id,
            args.milestone,
            summary=args.summary,
            blocked=args.blocked,
            candidate_tree=args.candidate_tree,
            diff_text=_read_text_or_file(args.diff, args.diff_file),
            changed_paths=args.changed_path,
            verify_status=args.verify_status,
            verify_log_text=_read_text_or_file(args.verify_log, args.verify_log_file),
            fix_gate=_load_json_input(args.fix_gate_json, default=None),
            capture_git=args.capture_git,
            run_verify=args.run_verify,
            fix_check_cmds=_load_json_input(args.fix_cmds_json, default=None),
            empty_delta_note=args.empty_delta_note,
            expected_revision=args.expected_revision,
            request_id=request_id,
        )

    if args.cmd == "checkout":
        return engine.export_milestone_checkout(
            args.run_id,
            args.milestone,
            which=args.which,
            round_number=args.round_number,
            dest_dir=args.dest,
            symlink_deps=not args.no_symlink_deps,
        )

    if args.cmd == "diff":
        return engine.get_round_diff(
            args.run_id,
            args.milestone,
            round_number=args.round_number,
        )

    if args.cmd == "evidence":
        return engine.get_round_evidence(
            args.run_id,
            args.milestone,
            round_number=args.round_number,
        )

    if args.cmd == "probe-baseline":
        return engine.probe_milestone_baseline(
            args.run_id,
            args.milestone,
            cmd=args.probe_cmd,
            timeout=args.timeout,
            signature=args.signature,
        )

    if args.cmd == "decide":
        return engine.decide_round(
            caller,
            args.run_id,
            args.milestone,
            verdict=args.verdict,
            summary=args.summary,
            probe_note=args.probe_note,
            findings=_load_json_input(args.findings_json, default=[]),
            evidence_sha256=args.evidence_sha256,
            expected_revision=args.expected_revision,
            expected_round=args.round,
            resolved_keys=(
                [k.strip() for item in args.resolved for k in item.split(",") if k.strip()]
                if args.resolved is not None
                else None
            ),
            request_id=request_id,
        )

    if args.cmd == "dispute":
        return engine.dispute_finding(
            caller,
            args.run_id,
            args.milestone,
            args.finding,
            limitation_id=args.limitation,
            note=args.note,
            expected_revision=args.expected_revision,
            request_id=request_id,
        )

    if args.cmd == "answer":
        return engine.answer_question(
            caller,
            args.run_id,
            args.question,
            choice=args.choice,
            note=args.note,
            user_instruction=user_instruction,
            request_id=request_id,
        )

    if args.cmd == "limitation":
        if args.subcmd == "add":
            return engine.add_limitation(
                caller,
                statement=args.statement,
                paths=args.paths,
                rationale=args.rationale,
                failure_signature=args.failure_signature,
                user_instruction=user_instruction,
                request_id=request_id,
            )
        if args.subcmd == "list":
            return {"limitations": engine.list_limitations(include_retired=args.include_retired)}
        if args.subcmd == "retire":
            return engine.retire_limitation(
                caller,
                args.limitation,
                reason=args.reason,
                user_instruction=user_instruction,
                request_id=request_id,
            )

    if args.cmd == "discuss":
        if args.subcmd == "create":
            state_dir = resolve_state_dir()
            hub = OrchestratorHub(state_dir=state_dir)
            env_pane = os.environ.get("HERDR_PANE_ID", "").strip() or None
            creator_pane = (args.creator_pane_id if args.creator_pane_id is not None else env_pane) or None
            active_orch = (
                hub.find_active(
                    orchestrator_id=os.environ.get("DOCKET_ORCHESTRATOR_ID", "").strip() or None,
                    pane_id=creator_pane,
                )
                if hub.db_path.is_file()
                else None
            )
            eff_pane = creator_pane or (str(active_orch["pane_id"] or "").strip() if active_orch else None) or None
            eff_ref = (
                (args.creator_session_ref or "").strip()
                or (str(active_orch["harness_session_ref"] or "").strip() if active_orch else "")
                or (_detect_env_session_ref() or "")
            ) or None
            eff_harness = (str(active_orch["harness"] or "").strip() if active_orch else "") or None
            brief = _read_text_or_file(args.brief, args.brief_file) or ""
            created_disc = collab.create_discussion(
                caller,
                topic=args.topic,
                mode=args.mode,
                participants=_load_json_input(args.participants_json),
                brief=brief,
                max_rounds=args.max_rounds,
                run_id=args.run_id,
                milestone_ref=args.milestone,
                phase=args.phase,
                creator_pane_id=eff_pane if args.run_id is None else None,
                creator_harness=eff_harness if args.run_id is None else None,
                creator_session_ref=eff_ref if args.run_id is None else None,
                request_id=request_id,
            )
            if args.run_id is None and created_disc.get("creator_session_id"):
                register_session_hook(
                    store,
                    session_id=str(created_disc["creator_session_id"]),
                    pane_id=eff_pane,
                    harness_session_ref=eff_ref,
                    state_dir=state_dir,
                )
            if active_orch is not None:
                hub.register_delegation(
                    active_orch["orchestrator_id"],
                    project_root=store.project_root,
                    workflow_kind="discuss",
                    workflow_id=created_disc["conversation_id"],
                    title=args.topic,
                )
            return created_disc
        if args.subcmd == "post":
            body = _read_text_or_file(args.body, args.body_file) or ""
            return collab.post_message(
                caller,
                args.conversation,
                sender=args.sender,
                kind=args.kind,
                body=body,
                next_floor=args.next_floor,
                reply_to_seq=args.reply_to,
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "conclude":
            return collab.conclude_discussion(
                caller,
                args.conversation,
                summary=args.summary,
                dissent=_load_json_input(args.dissent_json, default=None),
                cancel=args.cancel,
                expected_revision=args.expected_revision,
                request_id=request_id,
            )
        if args.subcmd == "show":
            return collab.get_discussion(args.conversation)

    if args.cmd == "spawn":
        if args.subcmd == "create":
            state_dir = resolve_state_dir()
            hub = OrchestratorHub(state_dir=state_dir)
            env_pane = os.environ.get("HERDR_PANE_ID", "").strip() or None
            creator_pane = (args.creator_pane_id if args.creator_pane_id is not None else env_pane) or None
            active_orch = (
                hub.find_active(
                    orchestrator_id=os.environ.get("DOCKET_ORCHESTRATOR_ID", "").strip() or None,
                    pane_id=creator_pane,
                )
                if hub.db_path.is_file()
                else None
            )
            eff_pane = creator_pane or (str(active_orch["pane_id"] or "").strip() if active_orch else None) or None
            eff_ref = (
                (args.creator_session_ref or "").strip()
                or (str(active_orch["harness_session_ref"] or "").strip() if active_orch else "")
                or (_detect_env_session_ref() or "")
            ) or None
            eff_harness = (str(active_orch["harness"] or "").strip() if active_orch else "") or None
            created_sp = collab.create_spawn_batch(
                caller,
                workers=_load_json_input(args.workers_json),
                wake_mode=args.wake,
                max_parallel=args.max_parallel,
                run_id=args.run_id,
                milestone_ref=args.milestone,
                phase=args.phase,
                creator_pane_id=eff_pane if args.run_id is None else None,
                creator_harness=eff_harness if args.run_id is None else None,
                creator_session_ref=eff_ref if args.run_id is None else None,
                request_id=request_id,
            )
            if args.run_id is None and created_sp.get("creator_session_id"):
                register_session_hook(
                    store,
                    session_id=str(created_sp["creator_session_id"]),
                    pane_id=eff_pane,
                    harness_session_ref=eff_ref,
                    state_dir=state_dir,
                )
            if active_orch is not None:
                worker_names = ", ".join(w["worker_name"] for w in created_sp.get("spawns") or [])
                hub.register_delegation(
                    active_orch["orchestrator_id"],
                    project_root=store.project_root,
                    workflow_kind="spawn",
                    workflow_id=created_sp["batch_id"],
                    title=worker_names,
                )
            return created_sp
        if args.subcmd == "complete":
            res_text = _read_text_or_file(args.result, args.result_file) or ""
            return collab.complete_spawn(
                caller,
                args.spawn,
                summary=args.summary,
                result_text=res_text,
                request_id=request_id,
            )
        if args.subcmd == "fail":
            return collab.fail_spawn(
                caller,
                args.spawn,
                error_text=args.error,
                request_id=request_id,
            )
        if args.subcmd == "show":
            return collab.get_spawn_batch(args.batch)

    if args.cmd == "prompt":
        if args.role == "builder":
            txt = render_builder_prompt(
                engine, args.run_id, args.milestone, delta=args.delta, model_id=args.model
            )
        elif args.role == "reviewer":
            txt = render_reviewer_prompt(engine, args.run_id, args.milestone, model_id=args.model)
        else:
            txt = render_critique_prompt(engine, args.run_id, args.milestone)
        return {"role": args.role, "delta": bool(args.delta), "bytes": len(txt.encode("utf-8")), "prompt": txt}

    if args.cmd == "catalog":
        cfg_dir = resolve_config_dir()
        if args.subcmd == "show":
            if args.summary:
                return {"summary": render_catalog_summary(cfg_dir)}
            return load_catalog(cfg_dir)
        if args.subcmd == "set-harness":
            return set_harness(
                args.name,
                command=args.command,
                launch_args=_load_json_input(args.launch_args_json, default=None),
                alias_quirks=_load_json_input(args.alias_quirks_json, default=None),
                effort_flag=args.effort_flag,
                stop_hook_behavior=args.stop_hook_behavior,
                notes=args.notes,
                config_dir=cfg_dir,
            )
        if args.subcmd == "set-model":
            return set_model(
                args.model,
                harness=args.harness,
                tier=args.tier,
                capabilities=args.capabilities,
                when_to_use=args.when_to_use,
                avoid_when=args.avoid_when,
                notes=args.notes,
                config_dir=cfg_dir,
            )
        if args.subcmd == "remove":
            return remove_entry(args.kind, args.name, config_dir=cfg_dir)
        if args.subcmd == "detect":
            rcs = [Path(p) for p in args.rc_file] if args.rc_file else None
            return detect_environment(rc_files=rcs, config_dir=cfg_dir)

    if args.cmd == "feedback":
        st_dir = resolve_state_dir()
        if args.subcmd == "log":
            return append_feedback(
                {
                    "origin": "manual",
                    "run": args.run_id,
                    "model": args.model,
                    "role": args.role,
                    "classification": args.classification,
                    "tag": args.tag,
                    "summary": args.summary,
                },
                state_dir=st_dir,
            )
        if args.subcmd == "digest":
            return {"scorecards": model_scorecards(state_dir=st_dir)}

    if args.cmd == "models":
        st_dir = resolve_state_dir()
        cfg_dir = resolve_config_dir()
        if args.adopt:
            if not args.model:
                raise ValidationError("MODEL_REQUIRED", "models --adopt requires --model.")
            bullets = _load_json_input(args.bullets_json, default=[])
            return adopt_profile(args.model, args.role, bullets, config_dir=cfg_dir)
        if args.review:
            if not args.model:
                raise ValidationError("MODEL_REQUIRED", "models --review requires --model.")
            out = review_profile_candidates(args.model, args.role, state_dir=st_dir)
            out["active_profile"] = load_role_profile(
                args.model, args.role, config_dir=cfg_dir, state_dir=st_dir
            )
            return out
        return {"scorecards": model_scorecards(state_dir=st_dir)}

    if args.cmd == "help":
        return {"topic": args.topic, "text": get_help_text(args.topic)}

    if args.cmd == "watch":
        exit_code, payload = watch_for_wake(
            store,
            after_event_id=args.after,
            workflow_kind=args.workflow_kind,
            workflow_id=args.workflow_id,
            target_role=args.target_role,
            session_id=args.session_id,
            skip_sent=args.skip_sent,
            timeout=args.timeout,
            poll_interval=args.poll_interval,
        )
        return {"__exit_code__": exit_code, **payload}

    if args.cmd == "ack-pickup":
        return ack_pickup(
            store,
            delivery_id=args.delivery,
            event_id=args.event,
            session_id=args.session,
            generation=args.generation,
            caller=caller,
            request_id=request_id,
        )

    if args.cmd == "doctor":
        res = run_doctor(store, test_wake=args.test_wake, config_dir=resolve_config_dir())
        return {"__exit_code__": 0 if res.get("ok") else 1, **res}

    if args.cmd == "conduct":
        conductor = Conductor(
            store,
            HerdrClient(store.project_root),
            config_dir=resolve_config_dir(),
            state_dir=resolve_state_dir(),
        )
        after_cursor = (
            args.after
            if args.after is not None
            else int(store.get_meta("conductor_cursor", "0") or "0")
        )
        if args.once:
            return conductor.step(after_event_id=after_cursor)
        max_steps = args.max_steps if args.max_steps is not None else (0 if args.timeout is not None else 20)
        return conductor.run_loop(
            after_event_id=after_cursor,
            max_steps=max_steps,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
        )

    if args.cmd == "usage":
        if args.run_id and not args.transcript:
            return collect_run_usage(
                store,
                args.run_id,
                record=args.record,
                state_dir=resolve_state_dir(),
            )
        if not args.harness or not args.transcript:
            raise ValidationError(
                "INVALID_USAGE_ARGS",
                "Specify --run-id for auto-discovery, or both --harness and --transcript.",
            )
        usage = parse_transcript_usage(args.harness, args.transcript)
        if args.record:
            rec = record_usage_feedback(
                usage,
                run_id=args.run_id,
                role=args.role,
                state_dir=resolve_state_dir(),
            )
            usage["recorded"] = True
            usage["record_at"] = rec["at"]
        return usage

    if args.cmd == "sync":
        skill_src = Path(__file__).resolve().parent.parent
        return sync_skill(skill_src, args.target, apply=args.apply)

    if args.cmd == "hook-resolve":
        stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
        target = resolve_hook_target(
            stdin_text, cwd=args.cwd, state_dir=resolve_state_dir()
        )
        if getattr(args, "as_json", False):
            return target or {}
        if target is None:
            return {"__raw_text__": ""}
        skip_flag = 1 if target.get("stop_hook_active") else 0
        return {"__raw_text__": f"{target['project_root']}\t{target['session_id']}\t{skip_flag}\n"}

    if args.cmd == "session" and args.subcmd == "register":
        return register_session_hook(
            store,
            session_id=args.session_id,
            role=args.role,
            run_id=args.run_id,
            milestone_ref=args.milestone,
            pane_id=args.pane_id,
            harness_session_ref=args.harness_session_ref,
            state_dir=resolve_state_dir(),
        )

    parser.error(f"Unknown command: {args.cmd}")
    raise AssertionError("unreachable")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, "as_json", False))

    try:
        payload = _dispatch(args, parser)
        exit_code = 0
        if isinstance(payload, dict) and "__raw_text__" in payload and not as_json:
            sys.stdout.write(str(payload["__raw_text__"]))
            return 0
        if isinstance(payload, dict) and "__exit_code__" in payload:
            exit_code = int(payload.pop("__exit_code__"))
        if args.cmd == "watch" and not as_json:
            if payload.get("banner"):
                print(payload["banner"])
        elif args.cmd == "orchestrator" and getattr(args, "subcmd", None) == "status" and not as_json:
            print(render_orchestrator_status_text(payload))
        elif args.cmd in {"status", "evidence"} and not as_json:
            project = Path(getattr(args, "project", os.environ.get("DOCKET_PROJECT", "."))).resolve()
            if args.cmd == "status":
                print(render_status_text(payload, project, args.run_id))
            else:
                print(render_evidence_text(payload, project, args.milestone))
        else:
            _print_output(payload, as_json=as_json)
        return exit_code
    except DocketError as exc:
        if as_json:
            print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
    except sqlite3.OperationalError as exc:
        err = DocketError("DB_ERROR", str(exc))
        if as_json:
            print(json.dumps(err.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"error [{err.code}]: {err.message}", file=sys.stderr)
        return 1
