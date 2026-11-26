"""Spawn rules: one parent hands tasks to independent agents and collects their answers.

Pure functions over parsed transcript records; `discussions` owns files, locks, and delivery.
Each agent sees only its own brief and the follow-ups addressed to it, so agents stay
blind to each other and to the parent's conversation unless the parent passes it on.
"""

from __future__ import annotations

from .common import SUPPORTED_HARNESSES, die
from .discussion_groups import group_name_problem


SPAWN_PROTOCOL = "spawn-v1"
SPAWN_AGENTS = (1, 8)
SPAWN_ANSWERS = ("result", "blocked")
SPAWN_KINDS = (*SPAWN_ANSWERS, "message", "close")
SPAWN_WAKES = ("each", "all")


def spawn_agent(value: str) -> tuple[str, str, str]:
    """Parse NAME:HARNESS[:MODEL]; the model is a request, never an observation."""
    name, _, rest = value.partition(":")
    harness, _, model = rest.partition(":")
    problem = group_name_problem(name) or (
        "" if harness in SUPPORTED_HARNESSES else f"harness must be one of {', '.join(SUPPORTED_HARNESSES)}")
    if problem:
        die(f"--agent {value}: {problem}")
    return name, harness, model.strip() or "unknown"


def spawn_roster(meta: dict) -> list[str]:
    """The immutable roster, invoker first, or an empty list when the document cannot hold one."""
    roster = meta.get("roster", "").split(",")
    valid = (roster[0] == "invoker" and len(set(roster)) == len(roster)
             and SPAWN_AGENTS[0] <= len(roster) - 1 <= SPAWN_AGENTS[1]
             and not any(group_name_problem(name) for name in roster[1:]))
    return roster if valid else []


def spawn_record_valid(record: dict, roster: list[str]) -> bool:
    sender, kind, to = record.get("sender"), record.get("kind"), record.get("to")
    if sender == "invoker":
        return (kind == "message" and to in roster[1:]) or (kind == "close" and to == "all")
    return sender in roster[1:] and kind in SPAWN_ANSWERS and to == "invoker"


def spawn_replay(roster: list[str], messages: list[dict]) -> dict[str, dict]:
    """Each agent's state: pending until it answers, again pending after a follow-up."""
    states = {name: {"state": "pending", "assigned": 0, "answer": 0} for name in roster[1:]}
    for m in messages:
        if m["sender"] == "invoker":
            if m["kind"] == "message":
                states[m["to"]].update(state="pending", assigned=m["sequence"])
            continue
        if states[m["sender"]]["state"] != "pending":
            die(f"DAMAGED spawn history: message {m['sequence']} answers no open task")
        states[m["sender"]].update(state="done" if m["kind"] == "result" else "blocked",
                                   answer=m["sequence"])
    return states


def spawn_launchable(roster: list[str], states: dict, joined: dict, limit: int) -> list[str]:
    """Unstarted pending agents the parent may launch now, in roster order."""
    unstarted = [n for n in roster[1:] if not joined.get(n) and states[n]["state"] == "pending"]
    if not limit:
        return unstarted
    working = sum(1 for n in roster[1:] if joined.get(n) and states[n]["state"] == "pending")
    return unstarted[:max(0, limit - working)]


def spawn_transition(view: dict, who: str, kind: str, to: str) -> dict:
    """Check one write against the roster and each agent's state; return its fields."""
    if view["status"] == "closed":
        die(f"spawn {view['id']} is closed; start a new spawn with a new ID")
    if kind in SPAWN_ANSWERS:
        if who not in view["agents"]:
            die(f"--{kind} needs --as one of {', '.join(view['agents'])}")
        if view["states"][who]["state"] != "pending":
            die(f"{who} already answered its task; wait for a follow-up from the parent")
        return {"sender": who, "kind": kind, "to": "invoker"}
    if who != "invoker":
        die("only the invoker sends follow-ups or closes a spawn")
    if kind == "close":
        return {"sender": who, "kind": kind, "to": "all"}
    if to not in view["agents"]:
        die(f"--send needs --to one of {', '.join(view['agents'])}")
    return {"sender": who, "kind": kind, "to": to}


def spawn_invoker_due(view: dict, unread: list[dict]) -> bool:
    """Whether new answers are worth waking the parent for under its wake policy.

    A block always wakes, and so does a freed slot with agents still waiting to launch.
    """
    if not unread:
        return False
    if view["wake"] == "each" or view["launchable"]:
        return True
    if any(m["kind"] == "blocked" for m in unread):
        return True
    return all(s["state"] != "pending" for s in view["states"].values())
