"""Single caller/command authorization seam for Docket V2."""

from __future__ import annotations

from .errors import AuthError

VALID_CALLERS: frozenset[str] = frozenset(
    {
        "human",
        "ui",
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
        if caller == "planner":
            if authority_mode != "planner-proxy":
                raise AuthError(
                    "HUMAN_AUTHORITY_REQUIRED",
                    f"Command {command!r} requires human or ui caller under authority_mode={authority_mode!r}.",
                    details={"caller": caller, "command": command, "authority_mode": authority_mode},
                )
            if not (user_instruction or "").strip():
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
        if caller in {"human", "ui", "planner", "builder", "reviewer", "participant", "spawn_worker"}:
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
        if caller in {"human", "ui", "planner"}:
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
