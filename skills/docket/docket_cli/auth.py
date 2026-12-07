"""Single caller/command authorization seam for Docket V2."""

from __future__ import annotations

from typing import Any

from .errors import AuthError

VALID_CALLERS: frozenset[str] = frozenset(
    {
        "human",
        "ui",
        "orchestrator",
        "planner",
        "builder",
        "reviewer",
        "participant",
        "spawn_worker",
        "conductor",
    }
)

VALID_AUTHORITY_MODES: frozenset[str] = frozenset(
    {"planner-proxy", "direct-ui", "os-isolated"}
)

VALID_ROLE_MODES: frozenset[str] = frozenset({"2-role", "3-role"})

PROTECTED_COMMANDS: frozenset[str] = frozenset(
    {
        "contract.freeze",
        "contract.amend",
        "question.answer",
        "limitation.add",
        "limitation.retire",
        "milestone.override_critique",
        "run.cancel",
        "run.finish_override",
    }
)

_PLANNER_COMMANDS: frozenset[str] = frozenset(
    {
        "run.create",
        "milestone.add",
        "contract.draft",
        "milestone.reassign",
        "milestone.handoff",
        "run.finish",
        "run.integrate",
    }
)

_REVIEWER_COMMANDS: frozenset[str] = frozenset(
    {
        "contract.critique",
        "round.decide",
    }
)

_BUILDER_COMMANDS: frozenset[str] = frozenset(
    {
        "round.submit",
        "finding.dispute",
    }
)

_COLLAB_COMMANDS: frozenset[str] = frozenset(
    {
        "discuss.create",
        "discuss.post",
        "discuss.conclude",
        "spawn.create",
        "spawn.complete",
        "spawn.fail",
        "delivery.ack",
    }
)

KNOWN_COMMANDS: frozenset[str] = (
    PROTECTED_COMMANDS
    | _PLANNER_COMMANDS
    | _REVIEWER_COMMANDS
    | _BUILDER_COMMANDS
    | _COLLAB_COMMANDS
)


def authorize(
    caller: str,
    command: str,
    *,
    authority_mode: str = "planner-proxy",
    role_mode: str = "2-role",
    user_instruction: str | None = None,
    mechanical: bool = False,
) -> None:
    """Validate caller authority for command, failing closed on any violation."""
    if caller not in VALID_CALLERS:
        raise AuthError(
            "INVALID_CALLER",
            f"Unknown caller {caller!r}.",
            details={"caller": caller},
        )
    if authority_mode not in VALID_AUTHORITY_MODES:
        raise AuthError(
            "INVALID_AUTHORITY_MODE",
            f"Unknown authority_mode {authority_mode!r}.",
            details={"authority_mode": authority_mode},
        )
    if role_mode not in VALID_ROLE_MODES:
        raise AuthError(
            "INVALID_ROLE_MODE",
            f"Unknown role_mode {role_mode!r}.",
            details={"role_mode": role_mode},
        )
    if command not in KNOWN_COMMANDS:
        raise AuthError(
            "UNKNOWN_COMMAND",
            f"Command {command!r} is not registered in authorize().",
            details={"command": command},
        )

    if command in PROTECTED_COMMANDS:
        if caller in {"human", "ui"}:
            return
        if caller in {"planner", "orchestrator"}:
            if authority_mode != "planner-proxy":
                raise AuthError(
                    "HUMAN_AUTHORITY_REQUIRED",
                    f"Command {command!r} requires human or ui caller under authority_mode={authority_mode!r}.",
                    details={"caller": caller, "command": command, "authority_mode": authority_mode},
                )
            # The one mechanical exception: a timeout-only amendment within the frozen max_timeout_s caps.
            if not (user_instruction or "").strip() and not (mechanical and command == "contract.amend"):
                raise AuthError(
                    "USER_INSTRUCTION_REQUIRED",
                    f"Command {command!r} via planner-proxy requires a non-empty user_instruction.",
                    details={"caller": caller, "command": command},
                )
            return
        raise AuthError(
            "FORBIDDEN_ROLE",
            f"Caller {caller!r} is never permitted to invoke human-protected command {command!r}.",
            details={"caller": caller, "command": command},
        )

    if command in _COLLAB_COMMANDS:
        if caller in {"human", "ui", "orchestrator", "planner", "builder", "reviewer", "participant", "spawn_worker"}:
            return
        raise AuthError(
            "FORBIDDEN_ROLE",
            f"Caller {caller!r} is not permitted to invoke {command!r}.",
            details={"caller": caller, "command": command},
        )

    # Zero authority leakage: discuss participants, spawn workers, and conductor
    # cannot mutate run, milestone, contract, round, or finding state.
    if caller in {"participant", "spawn_worker", "conductor"}:
        raise AuthError(
            "FORBIDDEN_ROLE",
            f"Caller {caller!r} cannot invoke coding-run command {command!r}.",
            details={"caller": caller, "command": command},
        )

    if command in _PLANNER_COMMANDS:
        if caller in {"human", "ui", "orchestrator", "planner"}:
            return
        raise AuthError(
            "FORBIDDEN_ROLE",
            f"Caller {caller!r} cannot invoke planner command {command!r}.",
            details={"caller": caller, "command": command},
        )

    if command in _REVIEWER_COMMANDS:
        if caller in {"human", "ui", "reviewer"}:
            return
        raise AuthError(
            "FORBIDDEN_ROLE",
            f"Caller {caller!r} cannot invoke reviewer command {command!r}.",
            details={"caller": caller, "command": command},
        )

    if command in _BUILDER_COMMANDS:
        if caller in {"human", "ui", "builder"}:
            return
        if caller == "planner" and role_mode == "2-role":
            return
        raise AuthError(
            "FORBIDDEN_ROLE",
            f"Caller {caller!r} cannot invoke builder command {command!r} in {role_mode}.",
            details={"caller": caller, "command": command, "role_mode": role_mode},
        )


def resolve_and_authorize_bound_session(
    store: Any,
    env_session_id: str,
    *,
    cmd: str,
    subcmd: str | None = None,
    explicit_caller: str | None = None,
    env_caller: str = "",
    env_role: str = "",
    target_run_id: str | None = None,
    target_milestone: str | None = None,
    target_question: str | None = None,
    target_conversation: str | None = None,
    target_spawn: str | None = None,
    target_sender: str | None = None,
    target_ack_session: str | None = None,
    register_session_id: str | None = None,
    register_role: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Validate DOCKET_SESSION_ID scope and return (resolved_caller, bound_session_meta)."""
    with store.read_tx() as conn:
        ses = conn.execute(
            """
            SELECT role, status, workflow_kind, workflow_id, milestone_id, agent_name, generation, pane_id
            FROM sessions WHERE session_id = ?
            """,
            (env_session_id,),
        ).fetchone()
        if ses is None:
            raise AuthError(
                "SESSION_NOT_FOUND",
                f"Bound DOCKET_SESSION_ID {env_session_id!r} was not found in store {store.project_root}.",
            )
        if ses["status"] in {"retired", "closed"}:
            raise AuthError(
                "SESSION_RETIRED",
                f"Bound session {env_session_id!r} is {ses['status']!r} and can no longer execute commands.",
            )
        bound_role = str(ses["role"])
        wf_kind = str(ses["workflow_kind"])
        wf_id = str(ses["workflow_id"])
        requested = (explicit_caller or env_caller or env_role or bound_role).strip()
        if requested != bound_role:
            allow_2role_builder = False
            if bound_role == "planner" and requested == "builder" and wf_kind == "run":
                if target_run_id is None or target_run_id == wf_id:
                    r_row = conn.execute(
                        "SELECT role_mode FROM runs WHERE run_id = ?", (wf_id,)
                    ).fetchone()
                    allow_2role_builder = r_row is not None and r_row["role_mode"] == "2-role"
            if not allow_2role_builder:
                raise AuthError(
                    "CALLER_MISMATCH",
                    f"Bound session {env_session_id!r} has role {bound_role!r}, cannot act as {requested!r}.",
                )

        if cmd == "ack-pickup" and target_ack_session != env_session_id:
            allow_alias_ack = False
            if bound_role == "planner" and wf_kind == "run" and target_ack_session:
                r_row = conn.execute(
                    "SELECT role_mode FROM runs WHERE run_id = ?", (wf_id,)
                ).fetchone()
                alias_row = conn.execute(
                    """
                    SELECT role, status, workflow_kind, workflow_id, pane_id FROM sessions
                    WHERE session_id = ?
                    """,
                    (target_ack_session,),
                ).fetchone()
                allow_alias_ack = (
                    r_row is not None
                    and r_row["role_mode"] == "2-role"
                    and alias_row is not None
                    and alias_row["workflow_kind"] == "run"
                    and alias_row["workflow_id"] == wf_id
                    and alias_row["role"] == "builder"
                    and alias_row["status"] not in {"retired", "closed"}
                )
                if (
                    not allow_alias_ack
                    and alias_row is not None
                    and alias_row["role"] == "creator"
                    and alias_row["workflow_kind"] in {"spawn", "discuss"}
                    and alias_row["status"] not in {"retired", "closed"}
                    and ses["pane_id"]
                    and alias_row["pane_id"] == ses["pane_id"]
                ):
                    allow_alias_ack = True
            if not allow_alias_ack:
                raise AuthError(
                    "SCOPE_MISMATCH",
                    f"Bound session {env_session_id!r} cannot acknowledge delivery for session {target_ack_session!r}.",
                )

        if cmd == "session" and subcmd == "register":
            if register_session_id is not None and register_session_id != env_session_id:
                raise AuthError(
                    "SCOPE_MISMATCH",
                    f"Bound session {env_session_id!r} cannot register session {register_session_id!r}.",
                )
            if register_role is not None and register_role != bound_role:
                raise AuthError(
                    "CALLER_MISMATCH",
                    f"Bound session {env_session_id!r} has role {bound_role!r}, cannot register role {register_role!r}.",
                )
            if target_run_id is not None and (wf_kind != "run" or target_run_id != wf_id):
                raise AuthError(
                    "SCOPE_MISMATCH",
                    f"Bound session {env_session_id!r} cannot register against run {target_run_id!r}.",
                )

        if wf_kind == "run":
            if bound_role == "planner":
                run_del = conn.execute("SELECT delegated FROM runs WHERE run_id = ?", (wf_id,)).fetchone()
                is_delegated_planner = run_del is not None and int(run_del["delegated"] or 0) == 1
                is_protected_cli = (
                    (cmd == "plan" and subcmd in {"freeze", "amend", "override-critique"})
                    or cmd == "answer"
                    or (cmd == "limitation" and subcmd in {"add", "retire"})
                    or (cmd == "run" and subcmd == "cancel")
                )
                if is_delegated_planner and is_protected_cli:
                    raise AuthError(
                        "FORBIDDEN_ROLE",
                        f"Delegated planner session {env_session_id!r} cannot execute human-protected command "
                        f"'{cmd}{(' ' + subcmd) if subcmd else ''}'; route approval through the orchestrator or --caller human.",
                    )
            if cmd in {"run", "milestone", "plan", "submit", "decide", "dispute", "answer"}:
                if cmd == "run" and subcmd == "create":
                    raise AuthError(
                        "SCOPE_MISMATCH",
                        f"Run-bound session {env_session_id!r} cannot create a separate run.",
                    )
                if target_run_id is not None and target_run_id != wf_id:
                    raise AuthError(
                        "SCOPE_MISMATCH",
                        f"Bound session {env_session_id!r} owns run {wf_id!r}, not {target_run_id!r}.",
                    )
                if bound_role != "planner" and ses["milestone_id"] is not None:
                    if target_milestone is not None:
                        ms_row = conn.execute(
                            "SELECT milestone_id FROM milestones WHERE run_id = ? AND (milestone_id = ? OR code = ?)",
                            (wf_id, target_milestone, target_milestone),
                        ).fetchone()
                        if ms_row is None or str(ms_row["milestone_id"]) != str(ses["milestone_id"]):
                            raise AuthError(
                                "SCOPE_MISMATCH",
                                f"Bound session {env_session_id!r} is scoped to milestone {ses['milestone_id']!r}, not {target_milestone!r}.",
                            )
                    elif cmd == "answer":
                        q_row = conn.execute(
                            "SELECT milestone_id FROM questions WHERE run_id = ? AND code = ?",
                            (target_run_id or wf_id, target_question),
                        ).fetchone()
                        if q_row is None or str(q_row["milestone_id"]) != str(ses["milestone_id"]):
                            raise AuthError(
                                "SCOPE_MISMATCH",
                                f"Bound session {env_session_id!r} cannot answer question {target_question!r} outside milestone {ses['milestone_id']!r}.",
                            )
            elif cmd == "discuss":
                if subcmd == "create":
                    if target_run_id is not None and target_run_id != wf_id:
                        raise AuthError(
                            "SCOPE_MISMATCH",
                            f"Bound session {env_session_id!r} owns run {wf_id!r}, not {target_run_id!r}.",
                        )
                    if bound_role != "planner" and ses["milestone_id"] is not None and target_milestone is not None:
                        ms_row = conn.execute(
                            "SELECT milestone_id FROM milestones WHERE run_id = ? AND (milestone_id = ? OR code = ?)",
                            (target_run_id or wf_id, target_milestone, target_milestone),
                        ).fetchone()
                        if ms_row is None or str(ms_row["milestone_id"]) != str(ses["milestone_id"]):
                            raise AuthError(
                                "SCOPE_MISMATCH",
                                f"Bound session {env_session_id!r} is scoped to milestone {ses['milestone_id']!r}, not {target_milestone!r}.",
                            )
                elif subcmd == "post":
                    raise AuthError(
                        "SCOPE_MISMATCH",
                        f"Run-bound session {env_session_id!r} ({bound_role!r}) cannot post as a discussion participant.",
                    )
                elif subcmd == "conclude":
                    c_row = conn.execute(
                        "SELECT run_id, creator_session_id FROM conversations WHERE conversation_id = ?",
                        (target_conversation,),
                    ).fetchone()
                    allowed_conclude = False
                    if c_row is not None:
                        if bound_role == "planner":
                            allowed_conclude = (
                                str(c_row["run_id"] or "") == wf_id
                                or str(c_row["creator_session_id"] or "") == env_session_id
                            )
                        else:
                            allowed_conclude = str(c_row["creator_session_id"] or "") == env_session_id
                    if not allowed_conclude:
                        raise AuthError(
                            "SCOPE_MISMATCH",
                            f"Bound run session {env_session_id!r} ({bound_role!r}) cannot conclude unrelated discussion {target_conversation!r}.",
                        )
            elif cmd == "spawn":
                if subcmd == "create":
                    if target_run_id is not None and target_run_id != wf_id:
                        raise AuthError(
                            "SCOPE_MISMATCH",
                            f"Bound session {env_session_id!r} owns run {wf_id!r}, not {target_run_id!r}.",
                        )
                    if bound_role != "planner" and ses["milestone_id"] is not None and target_milestone is not None:
                        ms_row = conn.execute(
                            "SELECT milestone_id FROM milestones WHERE run_id = ? AND (milestone_id = ? OR code = ?)",
                            (target_run_id or wf_id, target_milestone, target_milestone),
                        ).fetchone()
                        if ms_row is None or str(ms_row["milestone_id"]) != str(ses["milestone_id"]):
                            raise AuthError(
                                "SCOPE_MISMATCH",
                                f"Bound session {env_session_id!r} is scoped to milestone {ses['milestone_id']!r}, not {target_milestone!r}.",
                            )
                elif subcmd in {"complete", "fail"}:
                    raise AuthError(
                        "SCOPE_MISMATCH",
                        f"Run-bound session {env_session_id!r} cannot complete or fail spawn tasks.",
                    )
        elif wf_kind == "discuss":
            if cmd in {"run", "milestone", "plan", "submit", "decide", "dispute", "answer", "limitation", "spawn"}:
                raise AuthError(
                    "SCOPE_MISMATCH",
                    f"Discussion-bound session {env_session_id!r} cannot run {cmd!r}.",
                )
            if cmd == "discuss" and subcmd in {"create", "post", "conclude"}:
                if subcmd == "create" or target_conversation != wf_id:
                    raise AuthError(
                        "SCOPE_MISMATCH",
                        f"Bound session {env_session_id!r} owns discussion {wf_id!r}.",
                    )
                if subcmd == "post" and target_sender != ses["agent_name"]:
                    raise AuthError(
                        "CALLER_MISMATCH",
                        f"Bound session {env_session_id!r} is participant {ses['agent_name']!r}, cannot post as {target_sender!r}.",
                    )
        elif wf_kind == "spawn":
            if cmd in {"run", "milestone", "plan", "submit", "decide", "dispute", "answer", "limitation", "discuss"}:
                raise AuthError(
                    "SCOPE_MISMATCH",
                    f"Spawn-bound session {env_session_id!r} cannot run {cmd!r}.",
                )
            if cmd == "spawn" and subcmd in {"create", "complete", "fail"}:
                if subcmd == "create" or target_spawn != wf_id:
                    raise AuthError(
                        "SCOPE_MISMATCH",
                        f"Bound session {env_session_id!r} owns spawn {wf_id!r}.",
                    )

    return requested, {"session_id": env_session_id, "generation": int(ses["generation"])}
