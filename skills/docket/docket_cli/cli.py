"""Docket: file-protocol coordination for a planner/orchestrator/implementor agent pipeline."""

from __future__ import annotations

import argparse
import re
import sys

from .common import (
    ACTING_ROLES, DEFAULT_REVIEWER, EVIDENCE_MODES, KNOWN_EVENT_ROLES, MODES,
    SUPPORTED_HARNESSES, TOPOLOGIES, WORKFLOWS,
)
from .profiles import PROFILE_TOKEN_BUDGET
from .sessions import cmd_usage, note_command_session
from .discussion_groups import participant_name
from .discussions import DISCUSSION_PARTICIPANTS, cmd_discuss
from .spawns import cmd_spawn
from .spawn_rules import SPAWN_AGENTS, SPAWN_WAKES
from .models import cmd_feedback, cmd_models
from .assignments import cmd_config
from .policy import ASSIGNMENT_ROLES
from .five_role import ROUTE_TABLE, cmd_escalate_mode, cmd_escalation, cmd_route
from .delivery import cmd_hook_resolve, cmd_inbox, cmd_reconcile, cmd_session
from .signalling import cmd_arm, cmd_disarm, cmd_events, cmd_instruct, cmd_pickup, cmd_watch
from .health import cmd_health
from .submission import cmd_submit
from .amendments import cmd_amendment, cmd_propose_amendment
from .transitions import cmd_decide
from .verifier import cmd_verify
from .qualification import cmd_delivery
from .doctor import cmd_doctor
from .playbooks import HELP_TOPICS
from .prompts import cmd_prompt, cmd_role_help
from .improvements import cmd_improvements, cmd_retrospective
from .suite import cmd_suite
from .metrics import cmd_metrics
from .release import cmd_release
from .packets import cmd_review_packet
from .dispatch import cmd_dispatch, cmd_resume, cmd_switch_model
from .conductor import cmd_conduct, cmd_reopen
from .commands import (
    cmd_assign, cmd_batch_entry, cmd_bundle, cmd_depend, cmd_diff, cmd_handoff, cmd_init,
    cmd_migrate, cmd_preflight, cmd_roots, cmd_scope, cmd_set_model, cmd_status,
    cmd_validate_task, cmd_plan_apply, cmd_launch, cmd_finish,
)


def owner_argument(value: str) -> str:
    """The one parser boundary for owner IDs used in paths and lifecycle state."""
    if value == "orch" or re.fullmatch(r"T[0-9]+", value):
        return value
    raise argparse.ArgumentTypeError("owner must be T<digits> or orch")


def task_ids_argument(value: str) -> str:
    """Validate a single task ID or a comma-separated list before any command runs."""
    if not value or any(not re.fullmatch(r"T[0-9]+", item.strip())
                        for item in value.split(",")):
        raise argparse.ArgumentTypeError("task id must be T<digits>")
    return value


def task_id_argument(value: str) -> str:
    if not re.fullmatch(r"T[0-9]+", value.strip()):
        raise argparse.ArgumentTypeError("task id must be T<digits>")
    return value


def diff_target_argument(value: str) -> str:
    """`diff run` addresses the run baseline; other targets are owners."""
    return value if value == "run" else owner_argument(value)


def dependency_edge_argument(value: str) -> str:
    member, separator, dep = value.partition(":")
    if not separator or ":" in dep:
        raise argparse.ArgumentTypeError("dependency must be MEMBER:DEP with task IDs")
    task_id_argument(member)
    task_id_argument(dep)
    return value


def main() -> None:
    # A path that is not UTF-8 travels as surrogate escapes; printing one must show
    # it, never crash the command that met it.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="docket", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("plan", help="apply one complete JSON plan atomically")
    q.add_argument("action", choices=("apply",))
    q.add_argument("run")
    q.add_argument("--file", required=True)
    q.set_defaults(fn=cmd_plan_apply, parser=p)

    q = sub.add_parser("launch", help="open the conductor pane and arm this planner")
    q.add_argument("run")
    q.set_defaults(fn=cmd_launch)

    q = sub.add_parser("finish", help="receipt completion, record feedback, archive usage and disarm")
    q.add_argument("run")
    q.add_argument("--feedback", required=True, help="planner feedback text or none")
    q.set_defaults(fn=cmd_finish)

    q = sub.add_parser("discuss", help="exchange attributed peer messages outside the coding lifecycle")
    q.add_argument("discussion", nargs="?", help="stable discussion ID, e.g. C01")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--start", action="store_true", help="create a discussion and peer launch prompt")
    g.add_argument("--join", action="store_true", help="bind this harness session to a participant")
    g.add_argument("--send", action="store_true", help="reply to the latest message")
    g.add_argument("--propose", action="store_true", help="propose a conclusion for the peer to accept")
    g.add_argument("--accept", type=int, metavar="N", help="accept the other agent's latest proposal")
    g.add_argument("--dissent", type=int, metavar="N",
                   help="group only: let pending proposal N conclude with your named dissent")
    g.add_argument("--pause", action="store_true", help="interrupt the discussion with a reason")
    g.add_argument("--continue", dest="continue_discussion", action="store_true",
                   help="continue a paused or concluded discussion with new direction")
    g.add_argument("--close", action="store_true", help="close permanently with a summary or reason")
    g.add_argument("--read", action="store_true", help="inspect the transcript without consuming messages")
    g.add_argument("--pickup", action="store_true", help="read incoming messages and record receipt")
    g.add_argument("--watch", action="store_true", help="wait for an incoming message; exits 2 on wake")
    g.add_argument("--prompt", action="store_true", help="render a participant's launch or recovery prompt")
    g.add_argument("--list", action="store_true", help="list discussions and their states")
    g.add_argument("--watch-joined", action="store_true", help=argparse.SUPPRESS)
    q.add_argument("--as", dest="as_participant", type=participant_name, default="", metavar="NAME",
                   help=f"{', '.join(DISCUSSION_PARTICIPANTS)}, or a group roster name")
    q.add_argument("--session", default="", help="explicit session ID; otherwise identify this harness")
    q.add_argument("--replace", action="store_true", help="replace an old participant session at join")
    q.add_argument("--reply-to", type=int, metavar="N", help="latest transcript sequence, initially 0")
    q.add_argument("--topic", default="", help="discussion topic")
    q.add_argument("--purpose", choices=("feedback", "brainstorm", "second-opinion"), default="feedback")
    text_input = q.add_mutually_exclusive_group()
    text_input.add_argument("--message", default="", help="briefing, reply, or control reason")
    text_input.add_argument("--message-file", default="", help="read exact message text from a file")
    q.add_argument("--harness", choices=SUPPORTED_HARNESSES, default="", help="requested peer harness")
    q.add_argument("--model", default="", help="requested peer model; never claimed as observed")
    q.add_argument("--peer", action="append", default=[], metavar="NAME:HARNESS[:MODEL]",
                   help="start a group discussion; give two to four named peers")
    q.add_argument("--max-turns", type=int, default=12, help="agent turns per phase before pausing")
    q.add_argument("--json", action="store_true", help="inspect structured message envelopes")
    q.add_argument("--timeout", type=int, default=28800)
    q.add_argument("--interval", type=int, default=5)
    q.set_defaults(fn=cmd_discuss)

    q = sub.add_parser("spawn", help="hand tasks to fresh, independent agents and collect their answers")
    q.add_argument("spawn", nargs="?", help="stable spawn ID, e.g. S01")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--start", action="store_true", help="record the agents, their briefs, and launch prompts")
    g.add_argument("--join", action="store_true", help="bind this harness session to an agent")
    g.add_argument("--result", action="store_true", help="agent: return the answer to its task")
    g.add_argument("--blocked", action="store_true", help="agent: say exactly why the task cannot be done")
    g.add_argument("--send", action="store_true", help="invoker: send a follow-up --to one agent")
    g.add_argument("--close", action="store_true", help="invoker: close the spawn with a reason")
    g.add_argument("--pickup", action="store_true", help="read what is addressed to you and record receipt")
    g.add_argument("--results", action="store_true", help="show every agent's latest answer")
    g.add_argument("--read", action="store_true", help="inspect the whole transcript without consuming it")
    g.add_argument("--watch", action="store_true", help="wait for something addressed to you; exits 2 on wake")
    g.add_argument("--prompt", action="store_true", help="render an agent's launch prompt")
    g.add_argument("--list", action="store_true", help="list spawns and how many agents answered")
    q.add_argument("--as", dest="as_participant", type=participant_name, default="", metavar="NAME",
                   help="the agent's name; invoker by default for --send, --close, --pickup, --watch")
    q.add_argument("--session", default="", help="explicit session ID; otherwise identify this harness")
    q.add_argument("--replace", action="store_true", help="replace an agent's dead session at join")
    q.add_argument("--to", type=participant_name, default="", metavar="NAME", help="follow-up recipient")
    q.add_argument("--agent", action="append", default=[], metavar="NAME:HARNESS[:MODEL]",
                   help=f"{SPAWN_AGENTS[0]} to {SPAWN_AGENTS[1]} agents to start with --start")
    q.add_argument("--brief", action="append", default=[], metavar="NAME=FILE",
                   help="one agent's own task brief, instead of the shared --message-file")
    q.add_argument("--topic", default="", help="one-line label for listings")
    q.add_argument("--wake", choices=SPAWN_WAKES, default="each",
                   help="wake the invoker on each answer, or once all agents answered (a block always wakes)")
    q.add_argument("--max-parallel", type=int, default=0,
                   help="agents working at once; the rest are queued until a slot frees (0: no cap)")
    text_input = q.add_mutually_exclusive_group()
    text_input.add_argument("--message", default="", help="shared brief, answer, follow-up, or close reason")
    text_input.add_argument("--message-file", default="", help="read exact text from a file")
    q.add_argument("--json", action="store_true", help="inspect the structured view")
    q.add_argument("--timeout", type=int, default=28800)
    q.add_argument("--interval", type=int, default=5)
    q.set_defaults(fn=cmd_spawn)

    q = sub.add_parser("conduct", help="drive quick milestone workers in Herdr without model tokens")
    q.add_argument("run")
    q.add_argument("--once", action="store_true", help="reconcile and deliver once, then return")
    q.add_argument("--interval", type=float, default=2, help="seconds between reconciliations")
    q.add_argument("--stall-seconds", type=float, default=300, help="idle obligation stall threshold")
    q.add_argument("--outage-seconds", type=float, default=180, help="sustained Herdr outage threshold")
    q.set_defaults(fn=cmd_conduct)

    q = sub.add_parser("reopen", help="resume a milestone worker's recorded native session in Herdr")
    q.add_argument("run")
    q.add_argument("--milestone", required=True)
    q.add_argument("--role", choices=("implementor", "reviewer"), required=True)
    q.set_defaults(fn=cmd_reopen)

    q = sub.add_parser("config", help="show effective or recorded role and milestone assignments")
    q.add_argument("run", nargs="?", default="", help="inspect frozen run policy instead of live config")
    q.add_argument("--json", action="store_true")
    q.set_defaults(fn=cmd_config)

    q = sub.add_parser("init", help="scaffold a run and its plan")
    q.add_argument("run")
    q.add_argument("--harness", default="claude", choices=SUPPORTED_HARNESSES)
    q.add_argument("--mode", choices=MODES,
                   help="run preset; defaults to quick; standard is deprecated for new runs")
    q.add_argument("--agents", type=int, default=0,
                   help="assert the preset's physical session count")
    q.add_argument("--topology", default="", choices=("", *TOPOLOGIES))
    q.add_argument("--evidence-mode", choices=EVIDENCE_MODES,
                   help="review evidence for this run; defaults to what the workspace supports")
    q.add_argument("--workflow", choices=WORKFLOWS,
                   help="low-level lifecycle policy; legacy preserves current semantics")
    q.add_argument("--root", action="append", default=[], metavar="ALIAS=PATH",
                   help="declare a checkout root; repeat per checkout, default is this one")
    q.add_argument("--title", default="", help="plan title")
    q.add_argument("--objective", default="",
                   help="what done means for the whole run; fills the plan Objective")
    q.add_argument("--approach", default="",
                   help="the shape of the solution and why; fills the plan Approach")
    q.set_defaults(fn=cmd_init)

    q = sub.add_parser("assign", help="open a task and its first report")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument, help="task id such as T03, or 'orch'")
    q.add_argument("--complexity", default="low", choices=["low", "high"])
    q.add_argument("--risk", default="low", choices=["low", "high"],
                   help="risk tier: high for concurrency, security, oracle-change, or "
                        "harness-plumbing work needing stronger verification")
    q.add_argument("--executor", default="implementor", choices=["implementor", "orchestrator"])
    q.add_argument("--tier", choices=["small", "self"], help=argparse.SUPPRESS)
    q.add_argument("--harness", default="", choices=("", *SUPPORTED_HARNESSES),
                   help="the worker's harness; recorded assignment or claude for a task, the supervisor's own "
                        "harness for the aggregate")
    q.add_argument("--clear-assignment", action="store_true",
                   help="clear an undispatched quick task's explicit harness/model choices and inherit its milestone")
    q.add_argument("--model", default="")
    q.add_argument("--effort", default="", help="requested reasoning effort when supported by the harness")
    q.add_argument("--file", action="append", default=[], help="allowed path; repeat for multiple paths")
    q.add_argument("--files", default="", help=argparse.SUPPRESS)
    q.add_argument("--verify", default="")
    q.add_argument("--verify-timeout", type=int, default=900)
    q.add_argument("--env", action="append", default=[], metavar="NAME=value",
                   help="declared environment input for verification; repeat per input")
    q.add_argument("--recipe", default="", metavar="PATH",
                   help="project-local verification recipe manifest the task's verify command runs")
    q.add_argument("--depends-on", action="append", default=[], metavar="TASK",
                   type=task_ids_argument,
                   help="task that must be approved first; repeat per dependency")
    q.add_argument("--title", default="", help="task title")
    q.add_argument("--goal", default="", help="what must be true when the task is done")
    q.add_argument("--criterion", action="append", default=[], metavar="TEXT",
                   help="mechanically checkable acceptance criterion; repeat per criterion")
    q.add_argument("--no-default-criteria", action="store_true",
                   help="omit the standard sibling-site, regression, and side-effect criteria")
    q.add_argument("--out-of-scope", action="append", default=[], metavar="TEXT",
                   help="hard constraint the task must not cross; repeat per constraint")
    q.add_argument("--decision", action="append", default=[], metavar="TEXT",
                   help="decision already made that the implementor must follow; repeat")
    q.add_argument("--as", dest="as_role", default="", choices=("", *ACTING_ROLES),
                   help="acting role; new quick task assignments belong to the planner")
    q.set_defaults(fn=cmd_assign)

    q = sub.add_parser("validate-task", help="gate functional task intent before implementor discovery")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.set_defaults(fn=cmd_validate_task)

    q = sub.add_parser("scope", help="validate and claim an implementor-authored discovery scope")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--submit", action="store_true", help="validate the capsule and claim its paths")
    q.set_defaults(fn=cmd_scope)

    q = sub.add_parser("handoff", help="open or submit a resumable partial-implementation checkpoint")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--submit", action="store_true", help="validate the latest handoff and mark it ready")
    q.set_defaults(fn=cmd_handoff)

    q = sub.add_parser("set-model", help="record the active model verified in the live harness")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--actual", required=True, help="exact active model label or provider/model id")
    q.add_argument("--effort", default="", help="verified active effort when exposed by the harness")
    q.add_argument("--harness", default="", choices=("", *SUPPORTED_HARNESSES),
                   help="the worker's harness, when it changed since dispatch; the worker's own "
                        "session records it without this flag")
    q.set_defaults(fn=cmd_set_model)

    q = sub.add_parser(
        "submit", help="validate a report, freeze the round, and hand it to the reviewer"
    )
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--blocked", action="store_true", help="submit as blocked and request a reviewer decision")
    q.add_argument("--skip-verify", action="store_true", help="skip the task's verify command")
    q.add_argument("--skip-verify-reason", default="", help="required audit reason when skipping verification")
    q.add_argument("--verify-timeout", type=int, help="override the task-level timeout")
    q.add_argument("--feedback", default=None, help="round feedback text or none; optional, never a gate")
    q.add_argument("--background", action="store_true",
                   help="run the full submit transition detached from a short harness shell call")
    q.add_argument("--check", action="store_true",
                   help="list what the gate would refuse in the current report; runs nothing, "
                        "freezes nothing, and changes nothing")
    q.add_argument("--background-worker", action="store_true", help=argparse.SUPPRESS)
    q.add_argument("--as", dest="as_role", default="",
                   choices=("", *ACTING_ROLES),
                   help="acting role; required and enforced in five-role runs")
    q.set_defaults(fn=cmd_submit)

    q = sub.add_parser("verify", help="record a numbered verifier finding for a submitted round")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--result", required=True, choices=["pass", "fail", "uncertain"],
                   help="a pass means ready for review, never approved")
    q.add_argument("--detail", default="",
                   help="numbered defects or uncertainty, linked to evidence")
    q.add_argument("--verifier", default="",
                   help="verifier identity recorded in the artifact (default: verifier)")
    q.add_argument("--model", default="",
                   help="verifier model that ran the check, recorded as metadata")
    q.add_argument("--effort", default="",
                   help="verifier reasoning effort, recorded as metadata when supported")
    q.add_argument("--open-correction", action="store_true",
                   help="open a correction round from a failure under configured policy")
    q.add_argument("--as", dest="as_role", default="",
                   choices=("", *ACTING_ROLES),
                   help="acting role; must be verifier in five-role runs")
    q.set_defaults(fn=cmd_verify)

    q = sub.add_parser("route", help="route one exception to its owning role")
    q.add_argument("run")
    q.add_argument("--kind", required=True,
                   help=f"one of: {', '.join(sorted(ROUTE_TABLE))}")
    q.add_argument("--owner", default=None, type=owner_argument,
                   help="the affected task, when there is one")
    q.add_argument("--note", default="", help="with --kind blocked: the answer you already gave")
    q.set_defaults(fn=cmd_route)

    q = sub.add_parser("migrate", help="migrate a run to five-role-v1 explicitly")
    q.add_argument("run")
    q.add_argument("--to", required=True, help="target workflow (five-role-v1)")
    q.set_defaults(fn=cmd_migrate)

    q = sub.add_parser("escalate-mode", help="record that a quick run needs standard separation")
    q.add_argument("run")
    q.add_argument("--reason", required=True,
                   help="why quick no longer fits; records a request and performs no migration")
    q.set_defaults(fn=cmd_escalate_mode)

    q = sub.add_parser("prompt", help="render a bounded, deterministic role prompt")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--role", required=True,
                   choices=ACTING_ROLES)
    q.add_argument("--model", default="", help="executing model, recorded as metadata only")
    q.add_argument("--profile", default="", help="force one reviewed model profile")
    q.add_argument("--max-tokens", type=int, default=PROFILE_TOKEN_BUDGET,
                   help="guidance budget in estimated tokens (default 600)")
    q.add_argument("--stage", default="",
                   choices=["", "initial", "correction", "resume", "verification", "review"],
                   help="inspect one stage explicitly; empty derives it from lifecycle state")
    q.set_defaults(fn=cmd_prompt)

    q = sub.add_parser("feedback", help="record, list, or digest workflow observations")
    q.add_argument("run", nargs="?", default="")
    q.add_argument("--digest", action="store_true",
                   help="summarize the user-level log across runs and projects")
    q.add_argument("--since", default="", help="digest only records at or after this date")
    q.add_argument("--top", type=int, default=10, help="recurring items to show in a digest")
    q.add_argument("--log", default="", help="read this log instead of the user-level one")
    q.add_argument("--add", action="store_true", help="record one observation")
    q.add_argument("--list", action="store_true", help="list recorded observations")
    q.add_argument("--import-ops", action="store_true",
                   help="reconcile durable transport records into observations")
    q.add_argument("--role", default="", help="author role")
    q.add_argument("--category", default="", help="observation category")
    q.add_argument("--body", default="", help="observed behavior, impact, and outcome")
    q.add_argument("--task", default=None, type=owner_argument, help="related task")
    q.add_argument("--round", default="", help="related round")
    q.add_argument("--model", default="", help="model id")
    q.add_argument("--provider", default="", help="provider name")
    q.add_argument("--harness", default="", help="harness and version")
    q.add_argument("--origin", default="agent", choices=["agent", "machine"])
    q.add_argument("--prompt-digest", default="", help="rendered prompt digest")
    q.add_argument("--profile-revisions", default="", help="selected profile revisions")
    q.add_argument("--evidence", default="", help="evidence paths")
    q.add_argument("--confidence", default="low",
                   choices=["low", "medium", "high"])
    q.set_defaults(fn=cmd_feedback)

    q = sub.add_parser("models", help="per-model outcomes, review packets, and profiles")
    q.add_argument("--review", default="", metavar="MODEL",
                   help="print the evidence packet for updating one model's profile")
    q.add_argument("--adopt", default="", metavar="FILE",
                   help="validate a reviewed profile and install it for that model")
    q.add_argument("--alias", default="", metavar="NAME=ID",
                   help="count another name (a display label, a provider prefix) as that model id")
    q.add_argument("--import", dest="import_runs", nargs="*", default=None, metavar="RUN",
                   help="backfill cases from runs' artifacts (every run here when none named)")
    q.add_argument("--since", default="", help="only cases at or after this date")
    q.add_argument("--log", default="", help="read this log instead of the user-level one")
    q.add_argument("--run", default="", metavar="RUN",
                   help="per-run scorecard: only cases from this run")
    q.set_defaults(fn=cmd_models)

    q = sub.add_parser("escalation", help="grant an exhausted correction chain more rounds")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--grant", type=int, required=True, metavar="N",
                   help="how many more local correction rounds the chain may use")
    q.add_argument("--reason", default="", help="why more rounds are worth it")
    q.add_argument("--as", dest="as_role", default="", help="the plan owner's role")
    q.set_defaults(fn=cmd_escalation)

    q = sub.add_parser("usage", help="token usage per role from each harness session transcript")
    q.add_argument("run")
    q.add_argument("--archive", action="store_true",
                   help="copy each transcript to the user-level state directory and log its usage")
    q.add_argument("--json", action="store_true", help="print machine-readable rows")
    q.set_defaults(fn=cmd_usage)

    q = sub.add_parser("improvements", help="list and advance the improvement backlog")
    q.add_argument("--add", action="store_true", help="record a cross-run finding")
    q.add_argument("--from-feedback", default="", metavar="RUN/FID",
                   help="promote a run observation into this project's backlog")
    q.add_argument("--title", default="", help="finding title, for --add")
    q.add_argument("--body", default="", help="finding detail, for --add")
    q.add_argument("--category", default="", help="filter, or category for --add")
    q.add_argument("--role", default="", help="filter by affected role")
    q.add_argument("--model", default="", help="filter by affected model")
    q.add_argument("--status", default="",
                   choices=["", "observed", "proposed", "trial", "adopted", "rejected"])
    q.add_argument("--run", default="", help="filter by run in linked evidence")
    q.add_argument("--severity", default="", help="severity, for --add")
    q.add_argument("--impact", default="", help="known impact, for --add")
    q.add_argument("--evidence", default="", help="linked evidence, for --add")
    q.add_argument("--propose", default="", metavar="ID", help="propose finding ID")
    q.add_argument("--expected", default="", help="expected benefit, for --propose")
    q.add_argument("--change", default="", help="intended change, for --propose")
    q.add_argument("--eval", default="", help="evaluation case, for --propose")
    q.add_argument("--trial", default="", metavar="ID", help="trial finding ID")
    q.add_argument("--note", default="", help="trial note, for --trial")
    q.add_argument("--adopt", default="", metavar="ID", help="adopt finding ID")
    q.add_argument("--change-rev", default="", help="actual change revision, for --adopt")
    q.add_argument("--trial-result", default="", help="trial result, for --adopt")
    q.add_argument("--reject", default="", metavar="ID", help="reject finding ID")
    q.add_argument("--rationale", default="", help="rationale, for --reject")
    q.set_defaults(fn=cmd_improvements)

    q = sub.add_parser("retrospective", help="summarize a run mechanically, without model calls")
    q.add_argument("run")
    q.set_defaults(fn=cmd_retrospective)

    q = sub.add_parser("review-packet", help="generate a pinned reviewer packet")
    q.add_argument("run")
    q.add_argument("--role", required=True, help="must be reviewer")
    q.add_argument("--correction", default=None, type=task_id_argument,
                   help="focus one task's correction packet instead of the milestone")
    q.add_argument("--batch", default="",
                   help="focus one closed batch's reviewable members instead of every task under review")
    q.add_argument("--final", action="store_true",
                   help="final release packet: requires a frozen release with the "
                        "aggregate, passing integration verification, "
                        "qualifications, and suite result")
    q.add_argument("--release", default="",
                   help="frozen release digest for --final (default: the single "
                        "frozen release, refusing zero or several)")
    q.add_argument("--out", default="", help="write the packet to a file")
    q.set_defaults(fn=cmd_review_packet)

    q = sub.add_parser("metrics", help="measure a run from artifacts")
    q.add_argument("run")
    q.set_defaults(fn=cmd_metrics)

    q = sub.add_parser("release", help="freeze the exact inputs a final packet may present")
    q.add_argument("run")
    q.add_argument("--freeze", action="store_true",
                   help="validate and freeze qualifications, "
                        "integration, suite, and milestones into one digest")
    q.add_argument("--suite-artifact", default="",
                   help="suite qualification artifact path for --freeze (default: "
                        "the single artifact under .suite/); the suite must have "
                        "been captured with docket suite RUN --qualify")
    q.add_argument("--milestone", action="append", default=[],
                   help="pin M=DIGEST for M in M4..M11; repeatable, for --freeze")
    q.set_defaults(fn=cmd_release)

    q = sub.add_parser("suite", help="run the suite once with source and outputs captured")
    q.add_argument("run")
    q.add_argument("--qualify", action="store_true",
                   help="capture source, run the suite, and freeze the execution record")
    q.add_argument("--command", default="",
                   help="the exact suite invocation to run, for --qualify")
    q.add_argument("--timeout", default="1800",
                   help="abort the suite run after this many seconds, for --qualify")
    q.set_defaults(fn=cmd_suite)

    q = sub.add_parser("dispatch", help="dispatch one task round to one session")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--session", default="", required=True,
                   help="registered worker session that will hold the round")
    q.add_argument("--agent", default="", help="human-readable agent name")
    q.add_argument("--model", default="", help="requested model, within approved policy")
    q.add_argument("--register", action="store_true",
                   help="register --session for this run and role first when it is new")
    q.set_defaults(fn=cmd_dispatch)

    q = sub.add_parser("resume", help="resume a dispatched task under a new session")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--session", default="", required=True,
                   help="registered worker session taking over")
    q.add_argument("--agent", default="", help="human-readable agent name")
    q.add_argument("--reason", default="", help="why the previous session stopped")
    q.add_argument("--model", default="",
                   help="approved model for the replacement session (default: the recorded one)")
    q.add_argument("--on-limit", action="store_true",
                   help="select the next approved fallback after Codex usage exhaustion")
    q.add_argument("--harness", default="", choices=("", "claude", "codex", "opencode"),
                   help="replacement harness for --on-limit; use a non-Codex provider")
    q.add_argument("--register", action="store_true",
                   help="register --session for this run and role first when it is new")
    q.set_defaults(fn=cmd_resume)

    q = sub.add_parser("switch-model", help="move along the approved model fallback list")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--model", required=True, help="the fallback model to use")
    q.add_argument("--session", default="",
                   help="new session when in-place switching is unsupported")
    q.set_defaults(fn=cmd_switch_model)

    q = sub.add_parser("propose-amendment", help="propose a compact contract amendment")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--need", default="", help="the decision needed")
    q.add_argument("--conflicts", default="", help="the conflicting constraints")
    q.add_argument("--evidence", default="", help="evidence pointers")
    q.add_argument("--alternative", default="", help="the recommended alternative")
    q.add_argument("--impact", default="", help="impact on acceptance and dependencies")
    q.set_defaults(fn=cmd_propose_amendment)

    q = sub.add_parser("amendment", help="accept or reject a proposed amendment")
    q.add_argument("run")
    q.add_argument("--accept", default="", metavar="ID", help="accept amendment ID")
    q.add_argument("--reject", default="", metavar="ID", help="reject amendment ID")
    q.add_argument("--by", default="planner", help="deciding role (default: planner)")
    q.add_argument("--reason", default="", help="rationale, required for --reject")
    q.set_defaults(fn=cmd_amendment)

    q = sub.add_parser("decide", help="approve a report or request changes")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    g = q.add_mutually_exclusive_group(required=True)
    g.add_argument("--approve", action="store_true")
    g.add_argument("--changes", action="store_true")
    g.add_argument("--waive", action="store_true", help="accept a blocked report without claiming it passed")
    g.add_argument("--reopen", action="store_true", help="reopen a waived task: preserve prior evidence, reclaim scope")
    q.add_argument("--reason", default="",
                   help="rationale recorded in the decision artifact; required for a new --waive or --reopen, "
                        "and never needed again when finishing an interrupted transition")
    q.add_argument("--change", action="append", default=[],
                   help="one required change for --changes; repeat for more. Each item is "
                        "numbered and the correction is applied in one call instead of "
                        "opening a draft first")
    q.add_argument("--amendment", default="", metavar="ID",
                   help="accepted requirement change that invalidated this frozen round; "
                        "use with --changes to open an uncharged re-verification round")
    q.add_argument("--reviewer", default=None,
                   help=f"reviewer recorded in the decision artifact (default: {DEFAULT_REVIEWER})")
    q.add_argument("--re-review", action="store_true",
                   help="re-verify and re-review a report body that changed after review began")
    q.add_argument("--verify-timeout", type=int, help="override the task-level re-verification timeout")
    q.add_argument("--as", dest="as_role", default="",
                   choices=("", *ACTING_ROLES),
                   help="acting role; required and enforced in five-role runs")
    q.set_defaults(fn=cmd_decide)

    q = sub.add_parser("status", help="show every owner's round and state")
    q.add_argument("run")
    q.add_argument("--role", choices=ACTING_ROLES,
                   help="planner view hides task-level traffic")
    q.set_defaults(fn=cmd_status)

    q = sub.add_parser("diff", help="show worktree paths changed since task assignment")
    q.add_argument("run")
    q.add_argument("target", type=diff_target_argument)
    q.set_defaults(fn=cmd_diff)

    q = sub.add_parser("bundle", help="show the frozen evidence bundle for a task round")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--round", type=int, help="a specific round; default is the newest")
    q.add_argument("--list", action="store_true", help="list every bundle frozen for this owner")
    q.set_defaults(fn=cmd_bundle)

    q.add_argument("--checkout", nargs="?", const="", default=None, metavar="DIR",
                   help="export frozen trees; omit DIR for a fresh private directory")
    q.add_argument("--baseline", action="store_true", help="materialize the task baseline for negative controls")

    q = sub.add_parser("depend", help="record consumption of another task's frozen evidence")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--on", default=None, metavar="TASK", type=task_id_argument,
                   help="the task whose frozen evidence this one consumes; omit to list")
    q.set_defaults(fn=cmd_depend)

    q = sub.add_parser("roots", help="show or declare the run's checkout roots")
    q.add_argument("run")
    q.add_argument("--declare", nargs="*", metavar="ALIAS=PATH",
                   help="declare the roots explicitly; omit values for this checkout alone")
    q.add_argument("--redeclare", nargs="*", metavar="ALIAS=PATH",
                   help="replace the declaration; refused once a baseline references it")
    q.set_defaults(fn=cmd_roots)

    q = sub.add_parser("preflight", help="record a task's verification baseline before implementation")
    q.add_argument("run")
    q.add_argument("owner", type=owner_argument)
    q.add_argument("--verify-timeout", type=int, help="override the task-level timeout")
    q.set_defaults(fn=cmd_preflight)

    q = sub.add_parser("instruct", help="wake a supervising role with a direct instruction")
    q.add_argument("run")
    q.add_argument("--role", required=True, choices=KNOWN_EVENT_ROLES,
                   help="recipient role")
    q.add_argument("--message", default="", help="instruction text")
    q.add_argument("--resolve", default="", metavar="ID",
                   help="close an instruction after handling it")
    q.add_argument("--by", default="planner", help="issuing role, recorded for audit")
    q.set_defaults(fn=cmd_instruct)

    q = sub.add_parser("watch", help="block until something needs you, then exit 2")
    q.add_argument("run", nargs="?")
    q.add_argument("--role", required=True, choices=KNOWN_EVENT_ROLES,
                   help="required recipient role; prevents cross-role event consumption")
    q.add_argument("--armed", action="store_true", help="watch this role's runs in .docket/watch.conf")
    q.add_argument("--interval", type=int, default=5)
    q.add_argument("--timeout", type=int, default=28800)
    q.set_defaults(fn=cmd_watch)

    q = sub.add_parser("hook-resolve",
                       help="print the .docket root and role the wake hook serves for this harness session")
    q.set_defaults(fn=cmd_hook_resolve)

    q = sub.add_parser("events", help="inspect a role's pending events without consuming them")
    q.add_argument("run")
    q.add_argument("--role", required=True, choices=KNOWN_EVENT_ROLES,
                   help="whose events to inspect; inspection never claims another role's events")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--peek", action="store_true",
                   help="explicit non-consuming inspection; the default when neither --ack nor --retry is given")
    g.add_argument("--ack", default="", metavar="EVENT",
                   help="record receipt of a claimed event (requires --session); receipt is not completion")
    g.add_argument("--retry", default="", metavar="EVENT",
                   help="record why another delivery attempt is due (requires --reason)")
    q.add_argument("--session", default="",
                   help="the claiming session id, bound to its registration")
    q.add_argument("--reason", default="",
                   help="why another attempt is due, for --retry")
    q.set_defaults(fn=cmd_events)

    q = sub.add_parser("inbox", help="claim a pending event under a bounded lease")
    q.add_argument("run")
    q.add_argument("--role", required=True, choices=KNOWN_EVENT_ROLES,
                   help="whose inbox to claim from; wrong-role claims are refused")
    q.add_argument("--claim", action="store_true",
                   help="grant one bounded lease to this session")
    q.add_argument("--session", default="", required=True,
                   help="the registered session id that will hold the lease")
    q.add_argument("--lease-secs", type=int, default=0,
                   help="bounded lease length in seconds (default 300)")
    q.set_defaults(fn=cmd_inbox)

    q = sub.add_parser("reconcile", help="rebuild derived pending events and retire stale ones")
    q.add_argument("run")
    q.add_argument("--role", choices=KNOWN_EVENT_ROLES,
                   help="reconcile one role; default is orchestrator and planner")
    q.set_defaults(fn=cmd_reconcile)

    q = sub.add_parser("session", help="register a delivery session or list registrations")
    q.add_argument("run")
    q.add_argument("--register", action="store_true",
                   help="create a registration, or advance the generation when re-registering")
    q.add_argument("--list", action="store_true", help="show this run's registrations")
    q.add_argument("--session", default="", help="session id (letters, digits, '.', '_' or '-')")
    q.add_argument("--name", default="", help="human-readable agent name for this session")
    q.add_argument("--role", default="orchestrator",
                   choices=ACTING_ROLES,
                   help="role this session may claim and acknowledge")
    q.set_defaults(fn=cmd_session)

    q = sub.add_parser("batch", help="create, close, verify, and decide explicit review batches")
    q.add_argument("run")
    q.add_argument("--create", default="", metavar="ID",
                   help="open a batch with explicit membership (requires --members)")
    q.add_argument("--members", default=None, type=task_ids_argument,
                   help="comma-separated task ids, e.g. T01,T02; closed at --close")
    q.add_argument("--depends-on", action="append", default=[], metavar="MEMBER:DEP",
                   type=dependency_edge_argument,
                   help="explicit dependency; repeat per edge")
    q.add_argument("--milestone", action="store_true",
                   help="this batch is an integration milestone for capable review")
    q.add_argument("--close", default="", metavar="ID",
                   help="close batch membership before dispatch")
    q.add_argument("--verify", default="", metavar="ID",
                   help="run the declared full-suite command once this batch is ready and "
                        "freeze command, output, source, and member bundles (new quick uses "
                        "the planner-declared --create command; standard requires --command)")
    q.add_argument("--command", default="",
                   help="the exact full-suite invocation: at --create in new quick, "
                        "at --verify in standard")
    q.add_argument("--timeout", default="900",
                   help="abort the batch verify run after this many seconds, for --verify")
    q.add_argument("--approve", default="", metavar="ID",
                   help="record one milestone reviewer decision approving every submitted "
                        "member, bound to the frozen full-suite pass")
    q.add_argument("--reviewer", default=None,
                   help="reviewer recorded in the milestone decision (default: reviewer)")
    q.add_argument("--reason", default="",
                   help="reviewer-authored milestone decision reason, frozen before approval")
    for role in ASSIGNMENT_ROLES:
        label = role.replace("_", "-")
        q.add_argument(f"--{label}-harness", dest=f"{role}_harness", default="", choices=SUPPORTED_HARNESSES,
                       help=f"milestone {role} harness, within the recorded user policy")
        q.add_argument(f"--{label}-model", dest=f"{role}_model", default="",
                       help=f"milestone {role} model; requires --assignment-reason")
    q.add_argument("--assignment-reason", default="", help="planner reason for milestone assignment overrides")
    q.add_argument("--reviewer-context", choices=("continue", "fresh"), default=None)
    q.add_argument("--continuity-reason", default="", help="reason for explicit reviewer context choice")
    q.add_argument("--as", dest="as_role", default="",
                   choices=("", *ACTING_ROLES),
                   help="acting role; milestone approval requires the reviewer")
    q.add_argument("--list", action="store_true", help="show this run's batches")
    q.set_defaults(fn=cmd_batch_entry)

    q = sub.add_parser("health", help="show execution health separately from report state")
    q.add_argument("run")
    q.add_argument("--owner", default=None, type=owner_argument,
                   help="one task; default is every task")
    q.add_argument("--flag-stall", default=None, metavar="OWNER", type=owner_argument,
                   help="record a stall incident (requires --cause)")
    q.add_argument("--cause", default="", help="what stalled, for --flag-stall")
    q.add_argument("--resolve-stall", default="", metavar="ID",
                   help="close a stall incident, e.g. T01-1")
    q.set_defaults(fn=cmd_health)

    q = sub.add_parser("delivery", help="pause, probe, queue, and qualifiedly deliver notifications")
    q.add_argument("run")
    q.add_argument("--role", required=True,
                   choices=KNOWN_EVENT_ROLES)
    g = q.add_mutually_exclusive_group(required=True)
    g.add_argument("--pause", action="store_true",
                   help="queue notifications without consuming them or pausing work")
    g.add_argument("--resume", action="store_true", help="resume qualified delivery")
    g.add_argument("--queued", action="store_true", help="show the queued count and keys")
    g.add_argument("--probe", action="store_true",
                   help="capability-test the delivery boundary; never over-claims")
    g.add_argument("--send", default="", metavar="EVENT",
                   help="qualifiedly deliver one event to --session")
    g.add_argument("--service-status", action="store_true",
                   help="show whether a supervised delivery service exists")
    g.add_argument("--qualify", action="store_true",
                   help="qualify delivery against disposable real processes, or record "
                        "an honest blocked artifact")
    q.add_argument("--session", default="",
                   help="registered recipient session, for --send")
    q.add_argument("--lease-secs", type=int, default=0,
                   help="bounded lease length in seconds (default 300)")
    q.set_defaults(fn=cmd_delivery)

    q = sub.add_parser("arm", help="arm the watcher for a run and role")
    q.add_argument("run")
    q.add_argument("--role", required=True, choices=KNOWN_EVENT_ROLES)
    q.add_argument("--session", default="", help="bind an explicit transport session; otherwise detect this harness")
    q.set_defaults(fn=cmd_arm)

    q = sub.add_parser("pickup", help="receive native wakes for this registered session generation")
    q.add_argument("run")
    q.add_argument("--role", required=True, choices=KNOWN_EVENT_ROLES)
    q.add_argument("--session", default="", help="explicit registered transport session")
    q.set_defaults(fn=cmd_pickup)

    q = sub.add_parser("disarm", help="disarm a run/role, or everything")
    q.add_argument("run", nargs="?")
    q.add_argument("--role", choices=KNOWN_EVENT_ROLES)
    q.set_defaults(fn=cmd_disarm)

    q = sub.add_parser("doctor", help="report available dispatch and wake options")
    q.set_defaults(fn=cmd_doctor)

    q = sub.add_parser("help", help="print a role playbook or command help")
    q.add_argument("role", choices=sorted(set(HELP_TOPICS) | set(sub.choices)), metavar="NAME")
    q.add_argument("--run", default="", help="render guidance for this recorded run")
    q.add_argument("--owner", type=owner_argument, default=None,
                   help="task or orch for active run guidance")
    q.set_defaults(fn=cmd_role_help)

    a = p.parse_args()
    if a.cmd == "help" and a.role not in HELP_TOPICS:
        if a.run or a.owner:
            p.error("command help does not take --run or --owner; use active guidance with a role name")
        sub.choices[a.role].print_help()
        return
    note_command_session(a)
    a.fn(a)
