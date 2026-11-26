"""Leased event delivery: pending records, claims, announcements, and the inbox."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import select
import sys
from pathlib import Path

from .common import (
    DELIVERY_LEASE_SECONDS, KNOWN_EVENT_ROLES, STATE_DIR, WORKFLOW_LEGACY_DECODE, die, now_s, stamp,
)
from .paths import root
from .publication import fault, publish, publish_json
from .policy import max_concurrency_of, need_run, require_preset_role
from .liveness import (
    check_session_id, live_dispatches, read_registration, reconcile_dispatches,
    session_path, sessions_dir,
)
from .events import derive_events
from .sessions import harness_process_ref, harness_session, hook_roots_dir, note_hook_root
from .state import armed


def delivery_dir(d: Path, role: str) -> Path:
    return d / ".delivery" / role


def delivery_slug(key: str) -> str:
    """A stable, filename-safe identity for one event key."""
    short = re.sub(r"[^A-Za-z0-9]+", "-", key)[:40].strip("-") or "event"
    return f"{short}-{hashlib.sha1(key.encode()).hexdigest()[:12]}"


def pending_path(d: Path, role: str, key: str) -> Path:
    return delivery_dir(d, role) / "pending" / f"{delivery_slug(key)}.json"


def lease_path(d: Path, role: str, key: str) -> Path:
    return delivery_dir(d, role) / "leases" / f"{delivery_slug(key)}.json"


def announce_dir(d: Path, role: str) -> Path:
    return delivery_dir(d, role) / "announce"


def announce_path(d: Path, role: str, key: str) -> Path:
    return announce_dir(d, role) / f"{delivery_slug(key)}.json"


def read_announce(d: Path, role: str, key: str) -> dict:
    path = announce_path(d, role, key)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def announce_active(d: Path, role: str, key: str, recipient: dict | None = None) -> bool:
    """Whether a native-hook announcement lease still covers this key.

    The ledger alone is not delivery truth: a watcher that crashes after
    writing the ledger but before the harness accepts the wake must not
    strand the event. An announcement lease bounds the suppression, so a
    restart re-announces the same actionable event once the lease expires
    while concurrent watchers still converge on one wake.
    """
    record = read_announce(d, role, key)
    if recipient is not None and not announcement_matches_recipient(record, recipient):
        return False
    if not record:
        return False
    try:
        until = float(record.get("lease_until", 0) or 0)
    except (TypeError, ValueError):
        return False
    return until > now_s()


def announcement_matches_recipient(record: dict, recipient: dict) -> bool:
    return (record.get("transport") in ("native-hook", "herdr")
            and record.get("session") == recipient.get("session")
            and record.get("session_generation") == recipient.get("generation"))


def announce_delivered(d: Path, role: str, key: str, recipient: dict | None = None) -> bool:
    """Native receipt requires pickup; a manual watcher keeps its output contract."""
    record = read_announce(d, role, key)
    if recipient is not None:
        return (announcement_matches_recipient(record, recipient)
                and bool(record.get("received_at")))
    return bool(record.get("delivered_at") or record.get("received_at"))


def mark_announce_delivered(d: Path, role: str, key: str) -> None:
    record = read_announce(d, role, key)
    if not record:
        return
    record["delivered_at"] = now_s()
    publish_json(announce_path(d, role, key), record)
    remember_receipt(d, role, key, record)


IDENTITY_FIELDS = ("revision", "round", "generation", "workflow")


def received_path(d: Path, role: str, key: str) -> Path:
    return delivery_dir(d, role) / "received" / f"{delivery_slug(key)}.json"


def remember_receipt(d: Path, role: str, key: str, announcement: dict) -> None:
    """Keep what a recipient took, past the retirement of its pending record.

    Readiness that depends on the live checkout flaps while anyone runs tests in it,
    and every flap retires and re-derives the same event; without this record each
    re-derivation woke the recipient again for work it already had.
    """
    publish_json(received_path(d, role, key), {
        "key": key, **{field: announcement.get(field) for field in IDENTITY_FIELDS},
        "role": role, "transport": announcement.get("transport", ""),
        "message": announcement.get("message", ""),
        "session": announcement.get("session", ""),
        "session_generation": announcement.get("session_generation", ""),
        "received_at": now_s()})


def pickup_conductor_receipts(d: Path, role: str, reg: dict) -> list[tuple[str, str]]:
    """Read delivered obligations without reclaiming them. Caller holds delivery_lock."""
    found = []
    for path in sorted((delivery_dir(d, role) / "received").glob("*.json")):
        try:
            receipt = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (not isinstance(receipt, dict) or receipt.get("picked_up_at")
                or receipt.get("session") != reg["session"]
                or receipt.get("session_generation") != reg["generation"]):
            continue
        key = str(receipt.get("key", ""))
        notice = read_announce(d, role, key)
        same_notice = announcement_matches_recipient(notice, reg) and all(
            notice.get(field) == receipt.get(field) for field in IDENTITY_FIELDS)
        if (receipt.get("transport") or (notice.get("transport") if same_notice else "")) != "herdr":
            continue
        pending = read_pending(d, role, key)
        same_pending = pending and all(pending.get(field) == receipt.get(field)
                                       for field in IDENTITY_FIELDS)
        message = (receipt.get("message") or (notice.get("message") if same_notice else "")
                   or (pending.get("message") if same_pending else "") or "delivered obligation")
        current, _ = event_actionable(d, {**receipt, "role": role})
        state = "already delivered" if current else "already delivered; no longer actionable; inspect current state"
        found.append((key, f"{state}: {message}"))
        # Dispatch can retire an implementor's startup event before pickup.
        # Its receipt remains context, never authority to act on stale work.
        receipt["picked_up_at"] = now_s()
        publish_json(path, receipt)
        if same_notice:
            notice["received_at"] = now_s()
            publish_json(announce_path(d, role, key), notice)
    return found


def received_before(d: Path, role: str, key: str, pending: dict,
                    recipient: dict | None = None) -> bool:
    """Whether this recipient already took this exact event identity."""
    try:
        record = json.loads(received_path(d, role, key).read_text())
    except (OSError, ValueError):
        return False
    if any(str(record.get(field)) != str(pending.get(field)) for field in IDENTITY_FIELDS):
        return False
    return recipient is None or (record.get("session") == recipient.get("session")
                                 and record.get("session_generation") == recipient.get("generation"))


def record_native_receipt(d: Path, role: str, key: str, pending: dict, reg: dict) -> None:
    """A duplicate acknowledgement repairs a crash between the two receipt writes."""
    announcement = read_announce(d, role, key)
    if announcement_matches_recipient(announcement, reg) and all(
            announcement.get(field) == pending.get(field)
            for field in ("revision", "round", "generation", "workflow")):
        if not announcement.get("received_at"):
            announcement["received_at"] = now_s()
            publish_json(announce_path(d, role, key), announcement)
        remember_receipt(d, role, key, announcement)


@contextlib.contextmanager
def delivery_lock(d: Path, role: str):
    """Serialize one role's delivery mutations. Derivation stays lock-free."""
    path = delivery_dir(d, role) / ".lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def delivery_log(d: Path, role: str, entry: dict[str, object]) -> None:
    """Append one transport record. The log is append-only; nothing rewrites it."""
    log = delivery_dir(d, role) / "log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"at": stamp(), **entry}, sort_keys=True) + "\n"
    with log.open("a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def check_registration(d: Path, sid: str, run: str, role: str) -> dict:
    """Validate a session registration before it may claim or acknowledge work.

    The registration is an accidental-misrouting guard, not a security
    boundary against another process with the same filesystem permissions.
    """
    reg = read_registration(sid)
    if not reg:
        die(f"unknown session {sid!r}; register it with `docket session {run} --register "
            f"--session {sid} --name NAME --role {role}`")
    if str(reg.get("run", "")) != run:
        die(f"session {sid!r} is registered for run {reg.get('run')!r}, not {run!r}")
    if str(reg.get("role", "")) != role:
        die(f"session {sid!r} is registered for role {reg.get('role')!r}, not {role!r}")
    if str(reg.get("workspace", "")) != str(root().resolve()):
        die(f"session {sid!r} is registered for workspace {reg.get('workspace')!r}; "
            "re-register it here before claiming work")
    return reg


def event_actionable(d: Path, ev: dict) -> tuple[bool, str]:
    """Whether a derived event still describes current durable state.

    A delayed event is actionable only when its key is still derived and its
    round, artifact revision, destination role, workflow, and generation still
    match. Anything else is stale and must be retired, never acted on.
    """
    role = str(ev.get("role", ""))
    key = str(ev.get("key", ""))
    current = {str(e["key"]): e for e in derive_events(d, role)}
    now = current.get(key)
    if now is None:
        return False, f"{key} is no longer derived from current lifecycle state"
    for field in ("round", "revision", "role", "workflow", "generation"):
        if str(now.get(field, "")) != str(ev.get(field, "")):
            return False, (f"{key} is stale for {field}: derived {now.get(field)!r}, "
                           f"event holds {ev.get(field)!r}")
    return True, ""


def retire_event(d: Path, role: str, key: str, why: str) -> None:
    """Drop a stale pending event and its lease, and record the retirement."""
    pending_path(d, role, key).unlink(missing_ok=True)
    lease_path(d, role, key).unlink(missing_ok=True)
    announce_path(d, role, key).unlink(missing_ok=True)
    delivery_log(d, role, {"kind": "retired", "key": key, "reason": why})


def ensure_pending(d: Path, role: str, ev: dict[str, object]) -> tuple[Path, bool]:
    """Make sure a derived event has a durable pending record. Idempotent."""
    path = pending_path(d, role, str(ev["key"]))
    if path.is_file():
        return path, False
    record = {k: ev.get(k, "") for k in ("key", "role", "workflow", "owner", "round",
                                         "generation", "revision", "message")}
    record["derived_at"] = stamp()
    record["attempts"] = 0
    publish_json(path, record)
    delivery_log(d, role, {"kind": "derived", "key": str(ev["key"])})
    return path, True


def sweep_role(d: Path, role: str) -> tuple[list[str], list[str]]:
    """Reconcile durable pending records with current derivation.

    Missing records for still-actionable events are recreated; records that
    are no longer derived, or whose identity no longer matches, are retired.
    Repeated and concurrent sweeps converge on one record per logical event.
    """
    derived = derive_events(d, role)
    by_key = {str(e["key"]): e for e in derived}
    for ev in derived:
        ensure_pending(d, role, ev)
    retired: list[str] = []
    pending_dir = delivery_dir(d, role) / "pending"
    if pending_dir.is_dir():
        for path in sorted(pending_dir.glob("*.json")):
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            key = str(record.get("key", ""))
            now = by_key.get(key)
            if now is None:
                retire_event(d, role, key, "no longer derived from lifecycle state")
                retired.append(key)
            elif any(str(now.get(f, "")) != str(record.get(f, "")) for f in
                     ("round", "revision", "role", "workflow", "generation")):
                retire_event(d, role, key, "superseded by a newer derivation")
                retired.append(key)
                ensure_pending(d, role, now)
    return sorted(by_key), sorted(retired)


def read_pending(d: Path, role: str, key: str) -> dict:
    path = pending_path(d, role, key)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_lease(d: Path, role: str, key: str) -> dict:
    path = lease_path(d, role, key)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def cmd_reconcile(a: argparse.Namespace) -> None:
    """Rebuild derived pending events from documents and retire stale ones.

    Idempotent: repeated and concurrent runs converge on one record per
    logical event. Read-only inspection commands never do this as a side
    effect; reconciliation is always explicit. Dispatch records are reconciled
    the same way: a record whose round, owner, or session no longer describes
    live work is released against the lifecycle documents and named.
    """
    d = need_run(a.run)
    if a.role:
        require_preset_role(d, a.role)
    roles = [a.role] if a.role else list(KNOWN_EVENT_ROLES)
    total_derived: list[str] = []
    total_retired: list[str] = []
    for role in roles:
        with delivery_lock(d, role):
            derived, retired = sweep_role(d, role)
        total_derived.extend(f"{role}:{key}" for key in derived)
        total_retired.extend(f"{role}:{key}" for key in retired)
    reconciled = reconcile_dispatches(d)
    live = live_dispatches(d)
    cap = max_concurrency_of(d)
    fault("delivery:reconcile")
    print(f"run {a.run}: {len(total_derived)} derived event(s), {len(total_retired)} retired")
    for item in sorted(total_retired):
        print(f"  retired {item}")
    for item in sorted(total_derived):
        print(f"  derived {item}")
    for item in reconciled:
        print(f"  reconciled dispatch {item}")
    if cap:
        print(f"  live execution capacity: {len(live)} live dispatch record(s) (cap {cap})")
    else:
        print(f"  live execution capacity: {len(live)} live dispatch record(s)")


def cmd_inbox(a: argparse.Namespace) -> None:
    """Claim one pending event under a bounded lease bound to a registration."""
    d = need_run(a.run)
    require_preset_role(d, a.role)
    if not a.claim:
        die("only --claim is supported: `docket inbox RUN --role ROLE --claim --session SESSION`")
    lease, pending, status = claim_event(d, a.run, a.role, a.session,
                                         lease_seconds=a.lease_secs)
    fault("delivery:before-send")
    key = str(lease["key"])
    if status == "already-held":
        print(f"already held by this session: {key}")
        print(f"  {pending.get('message', '')}")
        print(f"  lease until {lease.get('lease_until')} (attempt {lease.get('attempt', 0)})")
        return
    print(f"claimed {key} for session {a.session} (attempt {lease.get('attempt', 1)})")
    print(f"  {pending.get('message', '')}")
    print(f"  lease until {lease.get('lease_until')}; ack with "
          f"`docket events {a.run} --ack {key} --session {a.session}`")


def cmd_session(a: argparse.Namespace) -> None:
    """Register a delivery session, or list a run's registrations.

    A registration binds workspace, run, role, session ID, and session
    generation. Re-registration advances the generation without rewriting
    prior transport history, so a restarted session reusing an ID can never
    inherit the old generation's leases.
    """
    d = need_run(a.run)
    if a.list:
        found = []
        if sessions_dir().is_dir():
            for path in sorted(sessions_dir().glob("*.json")):
                reg = read_registration(path.stem)
                if reg.get("run") == a.run:
                    found.append(reg)
        if not found:
            print(f"run {a.run}: no registered sessions")
            return
        print(f"run {a.run}: {len(found)} registered session(s)")
        for reg in found:
            print(f"  {reg.get('session')}  role={reg.get('role')}  "
                  f"generation={reg.get('generation')}  name={reg.get('name')}")
        return
    if not a.register:
        die("use --register to create a registration or --list to show them")
    require_preset_role(d, a.role)
    sid = check_session_id(a.session)
    workspace = str(root().resolve())
    previous = read_registration(sid)
    if previous and str(previous.get("run", "")) != a.run:
        die(f"session {sid!r} is registered for run {previous.get('run')!r}; use a new session id")
    try:
        generation = int(previous.get("generation", 0) or 0) + 1
    except (TypeError, ValueError):
        generation = 1
    record: dict[str, object] = {
        "session": sid,
        "run": a.run,
        "role": a.role,
        "workspace": workspace,
        "generation": generation,
        "name": a.name or sid,
        "registered_at": stamp(),
    }
    if previous:
        record["previous_name"] = previous.get("name", "")
    record.update(proven_native_identity(a, a.role))
    note_hook_root(record.get("native_harness"))
    publish(sessions_dir() / f"{sid}.json",
            json.dumps(record, indent=2, sort_keys=True) + "\n")
    print(f"registered session {sid} for {a.run} {a.role} (generation {generation})")


def proven_native_identity(a: argparse.Namespace, role: str) -> dict:
    """The caller's native identity, only when it was noted for `role` itself.

    A supervisor arming or registering another role is not that role's session.
    """
    ref = getattr(a, "harness_session_ref", None)
    if not ref or getattr(a, "harness_session_role", "") != role:
        return {}
    process = harness_process_ref()
    return {"native_harness": ref,
            "native_process": {k: process.get(k, "") for k in ("harness", "pid", "start")}
            if process else {}}


def ensure_session_registration(run: str, sid: str, role: str, name: str,
                                native: dict | None = None) -> dict:
    """Register a worker session for dispatch unless it is already registered here.

    Unlike `docket session --register`, an existing matching registration is
    reused rather than advanced, so a retried dispatch stays the same writer.
    `native` fills a missing identity only and never replaces a recorded one.
    """
    check_session_id(sid)
    reg = read_registration(sid)
    workspace = str(root().resolve())
    if reg:
        if str(reg.get("run", "")) != run:
            die(f"session {sid!r} is registered for run {reg.get('run')!r}; use a new session id")
        if str(reg.get("role", "")) != role:
            die(f"session {sid!r} is registered for role {reg.get('role')!r}, not {role!r}")
        if str(reg.get("workspace", "")) != workspace:
            die(f"session {sid!r} is registered for workspace {reg.get('workspace')!r}; "
                f"re-register it here with `docket session {run} --register --session {sid} "
                f"--name NAME --role {role}`")
        if native and not reg.get("native_harness"):
            reg = {**reg, **native}
            publish_json(session_path(sid), reg)
        return reg
    record: dict[str, object] = {
        "session": sid, "run": run, "role": role, "workspace": workspace,
        "generation": 1, "name": name or sid, "registered_at": stamp(), **(native or {}),
    }
    publish(session_path(sid), json.dumps(record, indent=2, sort_keys=True) + "\n")
    print(f"registered session {sid} for {run} {role} (generation 1)")
    return record


def native_session_registration(run: str, role: str, *, create: bool = False,
                                session: str = "", native: dict | None = None) -> dict:
    """Bind a hook to a run, role, and harness process generation.

    Explicit transport IDs use the ordinary session registry. Automatically
    detected harness IDs are qualified by run and role, allowing a session to
    supervise explicitly armed runs without changing another run's registration.
    A terminal hook has no provable harness identity; its single-run fallback
    uses a console registration and refuses ambiguous selection in the watcher.
    """
    ref = harness_session([])
    if create:
        note_hook_root(ref)
    explicit = session or os.environ.get("DOCKET_SESSION", "").strip()
    if explicit:
        if create:
            ensure_session_registration(run, explicit, role, explicit, native)
        return check_registration(Path(), explicit, run, role)
    identity = f"{ref['harness']}:{ref['session_id']}" if ref else "console"
    sid = "native-" + hashlib.sha256(f"{identity}:{run}:{role}".encode()).hexdigest()[:32]
    reg = read_registration(sid)
    changed = not reg
    process = harness_process_ref() if ref else {}
    process_identity = {k: process.get(k, "") for k in ("harness", "pid", "start")} if process else {}
    # Codex runs commands under a shared app-server whose pid proves nothing, so an
    # unknown process on either side never reads as a restarted session.
    recorded = reg.get("native_process", {}) if reg else {}
    if reg and recorded and process_identity and recorded != process_identity:
        if not create:
            return {}
        reg = {**reg, "generation": int(reg["generation"]) + 1}
        changed = True
    if not reg and not create:
        return {}
    if not reg:
        reg = {"session": sid, "run": run, "role": role,
               "workspace": str(root().resolve()), "generation": 1,
               "name": identity, "registered_at": stamp()}
    if create and changed:
        reg.update(native_harness=ref or {}, native_process=process_identity)
        publish_json(session_path(sid), reg)
    return check_registration(Path(), sid, run, role)


def event_is_owned(d: Path, role: str, key: str) -> bool:
    """An active handling lease suppresses a hook only for its valid generation."""
    lease = read_lease(d, role, key)
    reg = read_registration(str(lease.get("session", ""))) if lease else {}
    try:
        active = float(lease.get("lease_until", 0) or 0) > now_s()
    except (TypeError, ValueError):
        active = False
    return bool(active and reg and reg.get("workspace") == str(root().resolve())
                and reg.get("run") == d.name and reg.get("role") == role
                and lease.get("session_generation") == reg.get("generation")
                and event_actionable(d, lease)[0])


def native_bound_runs(role: str) -> list[str]:
    """Only explicit or proven harness bindings select among concurrent runs."""
    explicit = os.environ.get("DOCKET_SESSION", "").strip()
    if explicit:
        reg = read_registration(explicit)
        if not reg:
            die(f"unknown DOCKET_SESSION={explicit}; register and arm its run first")
        check_registration(Path(), explicit, str(reg.get("run", "")), role)
        return [str(reg["run"])]
    ref = harness_session([])
    if not ref:
        return []
    found = []
    for path in sorted(sessions_dir().glob("*.json")):
        reg = read_registration(path.stem)
        native = reg.get("native_harness", {})
        if not isinstance(native, dict) or reg.get("role") != role:
            continue
        if all(native.get(k) == ref.get(k) for k in ("harness", "session_id")):
            run = str(reg.get("run", ""))
            if native_session_registration(run, role):
                found.append(run)
    return found


def native_bound_roles(ref: dict | None = None) -> list[str]:
    """Armed roles this harness session holds a current native registration for."""
    ref = ref or harness_session([])
    if not ref or not ref.get("session_id"):
        return []
    keys = [k for k in ("harness", "session_id") if ref.get(k)]
    roles = []
    for path in sorted(sessions_dir().glob("*.json")):
        reg = read_registration(path.stem)
        native = reg.get("native_harness", {})
        if not isinstance(native, dict) or not all(native.get(k) == ref.get(k) for k in keys):
            continue
        # The harness session id is the identity; the process differs between a
        # command run under Codex's shared app-server and the hook its TUI runs.
        run, role = str(reg.get("run", "")), str(reg.get("role", ""))
        if (run, role) in armed() and reg.get("workspace") == str(root().resolve()) \
                and role not in roles:
            roles.append(role)
    return roles


def hook_input_ref() -> dict[str, str]:
    """The session named by a Stop hook's JSON on stdin, or {} without one.

    Codex runs its Stop hook without CODEX_THREAD_ID, so the payload's
    `session_id` is the only identity the hook has. Antigravity names it
    `conversationId`.
    """
    try:
        if sys.stdin is None or sys.stdin.isatty() \
                or not select.select([sys.stdin], [], [], 2)[0]:
            return {}
        payload = json.loads(sys.stdin.read(1 << 20) or "{}")
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    sid = str(payload.get("session_id", payload.get("conversationId", "")))
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", sid):
        return {}
    transcript = str(payload.get("transcript_path", payload.get("transcriptPath", "")))
    harness = ("codex" if "/.codex/" in transcript else
               "claude" if "/.claude/" in transcript else
               "agy" if "/antigravity-cli/" in transcript else "")
    return {"session_id": sid, **({"harness": harness} if harness else {})}


def cmd_hook_resolve(_a: argparse.Namespace) -> None:
    """Print `ROOT<TAB>ROLE` the wake hook serves for this session, or nothing.

    ROLE is empty when the hook should watch joined discussions instead. The
    root this session last armed or joined in wins over the launch directory.
    """
    ref = harness_session([]) or hook_input_ref()
    candidates = []
    try:
        entry = json.loads((hook_roots_dir() / f"{ref.get('session_id', '')}.json").read_text())
        same = not (ref.get("harness") and entry.get("harness")) or ref["harness"] == entry["harness"]
        if same and (Path(entry["root"]) / STATE_DIR).is_dir():
            candidates.append(Path(entry["root"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    if (root() / STATE_DIR).is_dir() and root() not in candidates:
        candidates.append(root())

    declared = os.environ.get("DOCKET_ROLE", "").strip()
    for candidate in candidates:
        os.chdir(candidate)
        if not (candidate / STATE_DIR / "watch.conf").is_file():
            continue
        roles = [declared] if declared else native_bound_roles(ref)
        if len(roles) == 1 and roles[0] in KNOWN_EVENT_ROLES:
            print(f"{candidate}\t{roles[0]}")
            return
    for candidate in candidates:
        if (candidate / STATE_DIR / "conversations").is_dir():
            print(f"{candidate}\t")
            return


def inbox_ack(a: argparse.Namespace, d: Path) -> None:
    """Record receipt of a claimed event. Receipt is not completion."""
    with delivery_lock(d, a.role):
        pending = read_pending(d, a.role, a.ack)
        if not pending:
            print(f"{a.ack}: unknown or already retired; nothing to acknowledge")
            return
        lease = read_lease(d, a.role, a.ack)
        if not lease:
            die(f"{a.ack} is not claimed; claim it with "
                f"`docket inbox {a.run} --role {a.role} --claim --session {a.session}` first")
        reg = check_registration(d, a.session, a.run, a.role)
        if str(lease.get("session", "")) != a.session or str(
                lease.get("session_generation", "")) != str(reg.get("generation", 1)):
            die(f"{a.ack} is held by session {lease.get('session')!r} "
                f"(generation {lease.get('session_generation')!r}); stale registrations cannot "
                "acknowledge another session's claim")
        try:
            until = float(lease.get("lease_until", 0) or 0)
        except (TypeError, ValueError):
            until = 0
        if until <= now_s() and not lease.get("acked"):
            die(f"{a.ack}: the handling lease expired; re-claim it with "
                f"`docket inbox {a.run} --role {a.role} --claim --session {a.session}`")
        ok, why = event_actionable(d, pending)
        if not ok:
            retire_event(d, a.role, a.ack, f"acknowledged after becoming stale: {why}")
            die(f"{a.ack} is stale and was retired: {why}")
        if lease.get("acked") and str(lease.get("session", "")) == a.session:
            record_native_receipt(d, a.role, a.ack, pending, reg)
            delivery_log(d, a.role, {"kind": "duplicate-receipt", "key": a.ack,
                                     "session": a.session})
            print(f"{a.ack}: already received; duplicate acknowledgement is harmless")
            return
        try:
            lease_seconds = float(lease.get("lease_seconds", 0) or DELIVERY_LEASE_SECONDS)
        except (TypeError, ValueError):
            lease_seconds = DELIVERY_LEASE_SECONDS
        lease["acked"] = True
        lease["lease_until"] = now_s() + lease_seconds
        publish_json(lease_path(d, a.role, a.ack), lease)
        record_native_receipt(d, a.role, a.ack, pending, reg)
        delivery_log(d, a.role, {"kind": "receipt", "key": a.ack, "session": a.session})
        fault("delivery:receipt")
        print(f"received {a.ack} (handling lease until {lease['lease_until']})")
        print("Receipt is not completion: the durable verification finding, decision, or")
        print("resolution retires the event automatically.")


def inbox_retry(a: argparse.Namespace, d: Path) -> None:
    """Record why another delivery attempt is due and make it wake again.

    A wake delivered to the wrong watcher left `announce_delivered` behind,
    so clearing only the lease never woke the right role. Retry clears the
    announcement as well, after the same actionability check, so the next
    watcher for this role re-announces once. Claiming still enforces the
    session registration, so no other role or stale generation can take it,
    and the per-role ledger keeps the re-announcement from duplicating.
    """
    reason = (a.reason or "").strip()
    if not reason:
        die("--retry requires --reason TEXT")
    with delivery_lock(d, a.role):
        pending = read_pending(d, a.role, a.retry)
        if not pending:
            die(f"{a.retry}: unknown or already retired; nothing to retry")
        ok, why = event_actionable(d, pending)
        if not ok:
            retire_event(d, a.role, a.retry, f"retried after becoming stale: {why}")
            die(f"{a.retry} is stale and was retired: {why}")
        lease_path(d, a.role, a.retry).unlink(missing_ok=True)
        announce_path(d, a.role, a.retry).unlink(missing_ok=True)
        received_path(d, a.role, a.retry).unlink(missing_ok=True)
        delivery_log(d, a.role, {"kind": "retry", "key": a.retry, "reason": reason})
        fault("delivery:retry")
        print(f"{a.retry} will be attempted again: {reason}")


def paused_flag(d: Path, role: str) -> Path:
    return delivery_dir(d, role) / "paused"


def input_active_flag(d: Path, role: str) -> Path:
    return delivery_dir(d, role) / "input-active"


def outbox_path(d: Path, role: str, key: str) -> Path:
    return delivery_dir(d, role) / "outbox" / f"{delivery_slug(key)}.txt"


def claim_event(d: Path, run: str, role: str, session: str, key: str = "",
                lease_seconds: int = 0, expected: dict | None = None) -> tuple[dict, dict, str]:
    """Claim one pending event (or one specific key) for a registered session.

    Shared by inbox pickup and qualified delivery so both paths enforce the
    same registration, lease, and actionability rules. Returns the lease, the
    pending record, and whether the lease was newly `claimed` or `already-held`.
    """
    reg = check_registration(d, session, run, role)
    if expected is not None and not announcement_matches_recipient(expected, reg):
        die("native announcement belongs to another recipient generation")
    generation = reg.get("generation", 1)
    seconds = lease_seconds if lease_seconds and lease_seconds > 0 else DELIVERY_LEASE_SECONDS
    with delivery_lock(d, role):
        sweep_role(d, role)
        if key:
            keys = [key] if read_pending(d, role, key) else []
            if not keys:
                die(f"{key}: unknown or already retired for role {role}")
        else:
            pending_dir = delivery_dir(d, role) / "pending"
            keys = []
            if pending_dir.is_dir():
                for path in sorted(pending_dir.glob("*.json")):
                    try:
                        record = json.loads(path.read_text())
                    except (OSError, ValueError):
                        continue
                    if record.get("key"):
                        keys.append(str(record["key"]))
            keys.sort()
        for candidate in keys:
            pending = read_pending(d, role, candidate)
            if not pending:
                continue
            if expected is not None and any(pending.get(field) != expected.get(field) for field in
                                            ("key", "revision", "round", "generation", "workflow")):
                die(f"{candidate}: announcement moved; wait for its fresh wake before pickup")
            lease = read_lease(d, role, candidate)
            if lease:
                try:
                    until = float(lease.get("lease_until", 0) or 0)
                except (TypeError, ValueError):
                    until = 0
                if until > now_s() and (expected is None or event_is_owned(d, role, candidate)):
                    if (str(lease.get("session", "")) == session
                            and str(lease.get("session_generation", "")) == str(generation)):
                        return lease, pending, "already-held"
                    continue
                delivery_log(d, role, {"kind": "expired", "key": candidate,
                                       "session": str(lease.get("session", ""))})
            ok, why = event_actionable(d, pending)
            if not ok:
                retire_event(d, role, candidate, f"claimed after becoming stale: {why}")
                if key:
                    die(f"{key} is stale and was retired: {why}")
                continue
            try:
                attempt = int(pending.get("attempts", 0) or 0) + 1
            except (TypeError, ValueError):
                attempt = 1
            claimed_at = now_s()
            record = {
                "key": candidate,
                "role": role,
                "owner": pending.get("owner", ""),
                "round": pending.get("round", 0),
                "generation": pending.get("generation", 1),
                "revision": pending.get("revision", ""),
                "workflow": pending.get("workflow", WORKFLOW_LEGACY_DECODE),
                "session": session,
                "session_generation": generation,
                "session_name": reg.get("name", ""),
                "claimed_at": claimed_at,
                "lease_until": claimed_at + seconds,
                "lease_seconds": seconds,
                "attempt": attempt,
                "acked": False,
            }
            publish_json(lease_path(d, role, candidate), record)
            pending["attempts"] = attempt
            publish_json(pending_path(d, role, candidate), pending)
            delivery_log(d, role, {"kind": "claimed", "key": candidate, "session": session,
                                   "attempt": attempt, "lease_until": record["lease_until"]})
            return record, pending, "claimed"
        if key:
            die(f"{key} is not claimable for role {role}")
        held = []
        leases_dir = delivery_dir(d, role) / "leases"
        if leases_dir.is_dir():
            for path in leases_dir.glob("*.json"):
                try:
                    data = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                if data.get("key"):
                    held.append(f"{data['key']} (session {data.get('session')})")
        if held:
            die(f"no claimable events for role {role}: all pending events are leased:\n      "
                + "\n      ".join(f"- {item}" for item in sorted(held)))
        die(f"no pending events for role {role}")
