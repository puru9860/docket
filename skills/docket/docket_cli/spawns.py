"""Spawn: a parent agent hands tasks to fresh, independent agents and collects their answers."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from .common import STATE_DIR, die, stamp
from .paths import root
from .publication import publish, publish_json
from .locks import run_lock
from .sessions import calling_harness
from .spawn_rules import SPAWN_AGENTS, SPAWN_PROTOCOL, spawn_agent, spawn_transition
from .discussions import (
    discussion_check_participant, discussion_directory, discussion_join, discussion_message_text,
    discussion_native_identity, discussion_protocol, discussion_registration, discussion_render,
    discussion_unread, discussion_watch, spawn_view,
)


def spawn_load(d: Path) -> dict:
    protocol = discussion_protocol(d)
    if not protocol:
        die(f"no spawn {d.name}; start one with `docket spawn {d.name} --start`")
    if protocol != SPAWN_PROTOCOL:
        die(f"{d.name} is a discussion; use `docket discuss {d.name}`")
    return spawn_view(d)


def spawn_briefs(a: argparse.Namespace, names: list[str]) -> dict[str, str]:
    """Every agent's brief: its own --brief NAME=FILE, else the shared message."""
    shared = discussion_message_text(a, required=False)
    own = {}
    for spec in a.brief:
        name, _, path = spec.partition("=")
        if name not in names or not path:
            die(f"--brief {spec}: give NAME=FILE for one of {', '.join(names)}")
        if name in own:
            die(f"--brief names {name} twice")
        try:
            own[name] = Path(path).read_text()
        except (OSError, UnicodeError) as exc:
            die(f"cannot read --brief {spec}: {exc}")
    briefs = {name: own.get(name, shared) for name in names}
    missing = [name for name, text in briefs.items() if not text.strip()]
    if missing:
        die(f"no brief for {', '.join(missing)}: give --message-file for every agent "
            "or --brief NAME=FILE for each")
    return briefs


def spawn_start(d: Path, a: argparse.Namespace) -> None:
    topic = (a.topic or "").strip()
    if "\n" in topic or "\r" in topic:
        die("--topic must be a single line")
    agents = [spawn_agent(value) for value in a.agent]
    if not SPAWN_AGENTS[0] <= len(agents) <= SPAWN_AGENTS[1]:
        die(f"a spawn needs {SPAWN_AGENTS[0]} to {SPAWN_AGENTS[1]} --agent entries")
    names = [name for name, _, _ in agents]
    if len(set(names)) != len(names):
        die("--agent names must be distinct")
    if a.max_parallel < 0:
        die("--max-parallel must be zero (no cap) or positive")
    briefs = spawn_briefs(a, names)
    meta = {"protocol": SPAWN_PROTOCOL, "discussion": d.name, "status": "open", "wake": a.wake,
            "max_parallel": str(a.max_parallel), "created_at": stamp(),
            "roster": ",".join(["invoker", *names]),
            "invoker_harness": calling_harness() or "unknown", "invoker_model": "unknown"}
    for name, harness, model in agents:
        meta[f"{name}_harness"], meta[f"{name}_model"] = harness, model
        meta[f"{name}_brief"] = "sha256:" + hashlib.sha256(briefs[name].encode()).hexdigest()
    text = discussion_render(meta, f"## Topic\n\n{topic or 'untitled'}\n")
    with run_lock(d):
        if (d / "discussion.mdx").exists():
            die(f"{d.name} already exists; use a new ID")
        # The document commits the spawn, so it lands after every brief it pins.
        for name in names:
            publish(d / "briefs" / f"{name}.md", briefs[name])
        publish(d / "discussion.mdx", text)
        if discussion_native_identity() or a.session:
            discussion_join(d, argparse.Namespace(as_participant="invoker", session=a.session, replace=False))
        for name in names:
            publish(d / ".prompts" / f"{name}.txt", spawn_prompt(d, name))
    view = spawn_view(d)
    print(f"spawn {d.name}: open | wake {view['wake']} | "
          f"max parallel {view['max_parallel'] or 'all'} | {len(names)} agent(s)")
    for name, harness, model in agents:
        when = "launch now" if name in view["launchable"] else "queued"
        print(f"{name}: {harness}, model {model} | {when} | prompt: {d / '.prompts' / f'{name}.txt'}")
    print("Start each launch-now agent in its own fresh, visible harness session and send it its "
          "prompt file, then end your turn; you are woken when answers are due.")


def spawn_prompt(d: Path, who: str) -> str:
    view = spawn_view(d)
    if who not in view["agents"]:
        die(f"--prompt needs --as one of {', '.join(view['agents'])}")
    meta = view["metadata"]
    sid = discussion_registration(d, who).get("session", f"{d.name}-{who}")
    base, identity = f"docket spawn {d.name}", f"--as {who} --session {sid}"
    return (f"You are agent {who} in Docket spawn {d.name}: another agent handed you one task. "
            "Stay in this visible harness session.\n"
            f"Join first, from this session: `{base} --join {identity}`.\n"
            "Work only from the task below and the files it names. You were deliberately not given "
            "the requesting agent's conversation, so do not go looking for it, and do not read other "
            f"agents' briefs or answers under {STATE_DIR}/conversations/.\n"
            f"When done, write your complete answer to a file and return it: "
            f"`{base} --result {identity} --message-file FILE`.\n"
            f"If you cannot do the task properly, say exactly why instead: "
            f"`{base} --blocked {identity} --message-file FILE`. An honest block beats a guessed result.\n"
            "Then end your turn. If the requesting agent sends a follow-up you are woken for it; read it "
            f"with `{base} --pickup {identity}` and answer again the same way.\n"
            f"If the join reports no native wake binding, wait with `{base} --watch {identity}` "
            "as its guidance describes.\n\n"
            f"Spawn status: {view['status']}. Harness requested: {meta[f'{who}_harness']}; "
            f"model requested: {meta[f'{who}_model']}.\n\n## Task\n\n{view['briefs'][who]}\n")


def spawn_append(d: Path, a: argparse.Namespace, kind: str) -> None:
    who = a.as_participant or ("invoker" if kind in ("message", "close") else "")
    if not who:
        die(f"--{kind} needs --as NAME")
    text = discussion_message_text(a)
    with run_lock(d):
        view = spawn_load(d)
        reg = discussion_check_participant(d, who, a.session)
        fields = spawn_transition(view, who, kind, a.to)
        seq = len(view["messages"])
        meta = {"discussion": d.name, "sequence": str(seq + 1), "reply_to": str(seq),
                "parent_digest": view["digest"], "sender": who, "sender_kind": "agent",
                "to": fields["to"], "kind": kind, "status": "closed" if kind == "close" else "open",
                "at": stamp(), "session": reg["session"], "generation": reg["generation"],
                "harness": reg.get("harness", "unknown"),
                "harness_observed": reg.get("harness_observed", "no"),
                "model_requested": reg.get("model_requested", "unknown")}
        publish(d / "messages" / f"{seq + 1:06d}.mdx", discussion_render(meta, text))
    print(f"[agent:{who}] spawn {d.name} message {seq + 1}: {kind} -> {fields['to']}")
    if who != "invoker":
        print("Answer recorded. End your turn; you are woken only for a follow-up.")


def spawn_print(view: dict, messages: list[dict], who: str) -> None:
    print(f"spawn {view['id']}: {view['status']} | wake {view['wake']}")
    for name in view["agents"] if who == "invoker" else [who]:
        meta = view["metadata"]
        print(f"  {name}: {view['states'][name]['state']} | harness {meta[f'{name}_harness']} | "
              f"model requested {meta[f'{name}_model']} | "
              f"{'joined' if view['joined'][name] else 'not started'}")
    if who == "invoker" and view["launchable"]:
        print(f"  launch next: {', '.join(view['launchable'])}")
    for m in messages:
        print(f"\n[{m['sender_kind']}:{m['sender']}] spawn={view['id']} seq={m['sequence']} "
              f"kind={m['kind']} to={m['to']} harness={m['harness']} "
              f"harness-observed={m.get('harness_observed', 'no')} model-requested={m['model_requested']}")
        print(m["body"], end="" if m["body"].endswith("\n") else "\n")
        print(f"[end {m['kind']} {m['sequence']}]")


def spawn_pickup(d: Path, a: argparse.Namespace) -> None:
    who = a.as_participant or "invoker"
    with run_lock(d):
        reg = discussion_check_participant(d, who, a.session)
        view = spawn_load(d)
        if who not in ("invoker", *view["agents"]):
            die(f"--pickup needs --as invoker or one of {', '.join(view['agents'])}")
        spawn_print(view, discussion_unread(d, who, reg, view), who)
        sys.stdout.flush()
        publish_json(d / ".delivery" / f"{who}-receipt.json",
                     {"session": reg["session"], "generation": reg["generation"],
                      "through": len(view["messages"]), "received_at": stamp()})


def spawn_results(view: dict) -> None:
    """Each agent's latest answer side by side, for the parent to compare or merge."""
    latest = {view["messages"][s["answer"] - 1]["sender"]: view["messages"][s["answer"] - 1]
              for s in view["states"].values() if s["answer"]}
    spawn_print(view, [latest[name] for name in view["agents"] if name in latest], "invoker")


def cmd_spawn(a: argparse.Namespace) -> None:
    if a.list:
        for path in sorted((root() / STATE_DIR / "conversations").glob("*/discussion.mdx")):
            if discussion_protocol(path.parent) != SPAWN_PROTOCOL:
                continue
            view = spawn_view(path.parent)
            answered = sum(1 for s in view["states"].values() if s["state"] != "pending")
            print(f"{view['id']}  {view['status']}  {answered}/{len(view['agents'])} answered  {view['topic']}")
        return
    if not a.spawn:
        die("give a spawn ID, or use --list")
    d = discussion_directory(a.spawn)
    if a.start:
        spawn_start(d, a)
    elif a.join:
        with run_lock(d):
            spawn_load(d)
            discussion_join(d, a)
    elif a.prompt:
        print(spawn_prompt(d, a.as_participant), end="")
    elif a.pickup:
        spawn_pickup(d, a)
    elif a.watch:
        spawn_load(d)
        discussion_watch(argparse.Namespace(
            watch_joined=False, discussion=a.spawn, as_participant=a.as_participant or "invoker",
            session=a.session, timeout=a.timeout, interval=a.interval))
    elif a.result or a.blocked or a.send or a.close:
        spawn_append(d, a, "result" if a.result else "blocked" if a.blocked else
                     "close" if a.close else "message")
    elif a.results:
        spawn_results(spawn_load(d))
    else:
        view = spawn_load(d)
        if a.json:
            print(json.dumps(view, indent=2))
        else:
            spawn_print(view, view["messages"], "invoker")
