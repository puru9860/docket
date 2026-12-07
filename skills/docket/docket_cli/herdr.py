"""Visible-pane Herdr transport adapter and safe launch-arg builder for Docket V2."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any, Callable

from .catalog import detect_environment, load_catalog, resolve_config_dir
from .common import new_id, normalize_herdr_name, utc_now
from .errors import DocketError, NotFoundError
from .storage import DocketStore

SubprocessRunner = Callable[[list[str], Path], subprocess.CompletedProcess[str]]


class HerdrError(DocketError):
    default_code = "HERDR_ERROR"


def _default_runner(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=40)


class HerdrClient:
    """Thin adapter around visible Herdr tabs, panes, and interactive agent commands."""

    def __init__(self, cwd: Path | str, *, runner: SubprocessRunner | None = None) -> None:
        self.cwd = Path(cwd).resolve()
        self.runner = runner or _default_runner

    def _call(self, *args: str, raw: bool = False) -> Any:
        argv = ["herdr", *args]
        try:
            proc = self.runner(argv, self.cwd)
        except subprocess.TimeoutExpired as exc:
            raise HerdrError("HERDR_TIMEOUT", f"Timed out executing {argv!r}: {exc}") from exc
        except OSError as exc:
            raise HerdrError("HERDR_EXEC_FAILED", f"Failed executing {argv!r}: {exc}") from exc
        if proc.returncode != 0:
            msg = proc.stderr.strip() or proc.stdout.strip() or f"herdr exited {proc.returncode}"
            code = "HERDR_ERROR"
            try:
                err_obj = json.loads(msg)
                if isinstance(err_obj, dict) and isinstance(err_obj.get("error"), dict):
                    code = str(err_obj["error"].get("code") or code)
                    msg = str(err_obj["error"].get("message") or msg)
            except (ValueError, TypeError):
                pass
            raise HerdrError(code, msg)
        if raw:
            return proc.stdout
        try:
            parsed = json.loads(proc.stdout)
        except ValueError as exc:
            raise HerdrError("HERDR_INVALID_JSON", f"Herdr returned invalid JSON: {exc}") from exc
        if isinstance(parsed, dict) and "result" in parsed:
            return parsed["result"]
        return parsed

    def list_tabs(self) -> list[dict[str, Any]]:
        res = self._call("tab", "list")
        return list(res.get("tabs") or []) if isinstance(res, dict) else []

    def list_panes(self) -> list[dict[str, Any]]:
        res = self._call("pane", "list")
        if not isinstance(res, dict) or not isinstance(res.get("panes"), list):
            raise HerdrError("HERDR_INVALID_RESPONSE", "herdr pane list returned no panes list.")
        return list(res["panes"])

    def create_tab(self, label: str, *, cwd: Path | str | None = None) -> dict[str, Any]:
        target_cwd = str(Path(cwd).resolve() if cwd is not None else self.cwd)
        return self._call("tab", "create", "--cwd", target_cwd, "--label", label, "--no-focus")

    def split_pane(
        self,
        pane_id: str,
        *,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        target_cwd = str(Path(cwd).resolve() if cwd is not None else self.cwd)
        args = ["pane", "split", "--pane", pane_id, "--direction", "down", "--cwd", target_cwd, "--no-focus"]
        for k, v in sorted((env or {}).items()):
            args.extend(["--env", f"{k}={v}"])
        return self._call(*args)

    def read_pane(self, pane_id: str, *, lines: int = 40) -> str:
        return str(self._call("pane", "read", pane_id, "--lines", str(lines), "--format", "text", raw=True))

    def get_agent(self, name: str) -> dict[str, Any]:
        res = self._call("agent", "get", name)
        return dict(res) if isinstance(res, dict) else {}

    def start_agent(
        self,
        name: str,
        kind: str,
        pane_id: str,
        *,
        launch_args: list[str] | None = None,
    ) -> dict[str, Any]:
        args = ["agent", "start", name, "--kind", kind, "--pane", pane_id]
        if launch_args:
            args.append("--")
            args.extend(launch_args)
        return self._call(*args)

    def prompt_agent(
        self,
        name: str,
        text: str,
        *,
        wait_working: bool = False,
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        args = ["agent", "prompt", name, text]
        if wait_working:
            args.extend(["--wait", "--until", "working", "--timeout", str(timeout_ms)])
        return self._call(*args)

    def close_pane(self, pane_id: str) -> dict[str, Any]:
        return self._call("pane", "close", pane_id)

    def run_in_pane(self, pane_id: str, command: list[str]) -> dict[str, Any]:
        return self._call("pane", "run", pane_id, *command)


def _strip_model_flags(args: list[str]) -> list[str]:
    cleaned: list[str] = []
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in {"-m", "--model"}:
            skip_next = True
            continue
        if token.startswith("-m=") or token.startswith("--model="):
            continue
        cleaned.append(token)
    return cleaned


def build_launch_args(
    harness: str,
    model: str | None = None,
    *,
    config_dir: Path | str | None = None,
    rc_files: list[Path] | None = None,
) -> list[str]:
    """Assemble interactive CLI flags in the launcher; opencode gets --auto without --model."""
    clean_harness = (harness or "").strip().lower()
    cat = load_catalog(config_dir)
    h_cfg = cat["harnesses"].get(clean_harness) or {}
    has_launch_args = "launch_args" in h_cfg
    raw_args = [str(a) for a in (h_cfg.get("launch_args") or [])]

    if not has_launch_args:
        cfg_file = resolve_config_dir(config_dir) / "config.json"
        if cfg_file.is_file():
            try:
                cfg_obj = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(cfg_obj, dict):
                    raw_args = [str(a) for a in (cfg_obj.get(f"{clean_harness}_launch_args") or [])]
            except (OSError, ValueError):
                pass

    if "alias_quirks" in h_cfg and isinstance(h_cfg.get("alias_quirks"), dict):
        quirks = h_cfg["alias_quirks"]
    else:
        quirks = detect_environment(rc_files=rc_files, config_dir=config_dir)["detected_quirks"].get(clean_harness, {})

    if clean_harness == "codex" and quirks.get("already_passes_yolo", False):
        raw_args = [a for a in raw_args if a != "--yolo"]
    elif clean_harness == "agy" and quirks.get("already_passes_skip_permissions", False):
        raw_args = [a for a in raw_args if a != "--dangerously-skip-permissions"]
    elif clean_harness == "opencode" and not quirks.get("already_passes_auto", False):
        if "--auto" not in raw_args:
            raw_args.insert(0, "--auto")

    effort_flag = str(h_cfg.get("effort_flag") or "").strip()
    default_effort = str(h_cfg.get("default_effort") or "").strip()
    if effort_flag and default_effort and effort_flag not in raw_args:
        raw_args.extend([effort_flag, default_effort])

    if model and model.strip():
        clean_model = model.strip()
        if clean_harness == "opencode":
            explicit_flag = str(h_cfg.get("model_flag") or "").strip()
            if explicit_flag:
                raw_args = _strip_model_flags(raw_args)
                raw_args.extend([explicit_flag, clean_model])
        else:
            model_flag = str(h_cfg.get("model_flag") or ("-m" if clean_harness == "codex" else "--model")).strip()
            raw_args = _strip_model_flags(raw_args)
            raw_args.extend([model_flag, clean_model])

    return raw_args


def _agent_is_busy(agent_info: dict[str, Any]) -> bool:
    agent = agent_info.get("agent") if isinstance(agent_info.get("agent"), dict) else agent_info
    state = str((agent or {}).get("agent_status") or (agent or {}).get("state") or "").strip().lower()
    return state in {"working", "busy", "running", "active"}


def deliver_to_session(
    store: DocketStore,
    herdr: HerdrClient,
    *,
    event_id: int,
    session_id: str,
    payload_text: str,
    method: str = "herdr_prompt",
    max_attempts: int = 3,
) -> dict[str, Any]:
    """Write blob -> persist pending delivery -> prompt Herdr -> persist observed outcome."""
    with store.read_tx() as conn:
        ses = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if ses is None:
        raise NotFoundError("SESSION_NOT_FOUND", f"Session {session_id!r} not found.")

    agent_name = str(ses["agent_name"])
    herdr_name = str(ses["herdr_name"] or "").strip() or normalize_herdr_name(agent_name)
    pane_id = str(ses["pane_id"] or "").strip()
    generation = int(ses["generation"])

    # Slow I/O (blob write) runs BEFORE write_tx().
    payload_sha = store.put_blob(payload_text)
    new_delivery_id = new_id("dlv")
    now = utc_now()

    with store.write_tx() as conn:
        ins_cur = conn.execute(
            """
            INSERT OR IGNORE INTO deliveries (
                delivery_id, event_id, session_id, generation, payload_blob_sha256,
                method, status, attempt, last_nudge_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 1, ?, ?, ?)
            """,
            (new_delivery_id, event_id, session_id, generation, payload_sha, method, now, now, now),
        )
        row = conn.execute(
            """
            SELECT delivery_id, status, method, attempt FROM deliveries
            WHERE event_id = ? AND session_id = ? AND generation = ?
            """,
            (event_id, session_id, generation),
        ).fetchone()
        assert row is not None
        delivery_id = str(row["delivery_id"])
        claimed_attempt = 1 if ins_cur.rowcount > 0 else int(row["attempt"]) + 1
        if ins_cur.rowcount == 0:
            cur_st = str(row["status"])
            cur_method = str(row["method"] or "")
            if (
                int(row["attempt"]) >= int(max_attempts)
                or cur_st in {"picked_up", "started", "pending"}
                or (cur_st == "sent" and cur_method != "stop_hook")
            ):
                return {
                    "delivery_id": delivery_id,
                    "event_id": event_id,
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "generation": generation,
                    "status": cur_st,
                    "turn_confirmed": cur_st in {"picked_up", "started"},
                    "error_text": None,
                }
            claim_cur = conn.execute(
                """
                UPDATE deliveries
                SET status = 'pending', method = ?, payload_blob_sha256 = ?,
                    attempt = ?, last_nudge_at = ?, updated_at = ?
                WHERE delivery_id = ? AND attempt = ?
                  AND (status = 'failed' OR (status = 'sent' AND method = 'stop_hook'))
                """,
                (method, payload_sha, claimed_attempt, now, now, delivery_id, int(row["attempt"])),
            )
            if claim_cur.rowcount == 0:
                latest_row = conn.execute(
                    "SELECT status FROM deliveries WHERE delivery_id = ?", (delivery_id,)
                ).fetchone()
                latest_st = str(latest_row["status"]) if latest_row is not None else cur_st
                return {
                    "delivery_id": delivery_id,
                    "event_id": event_id,
                    "session_id": session_id,
                    "agent_name": agent_name,
                    "generation": generation,
                    "status": latest_st,
                    "turn_confirmed": latest_st in {"picked_up", "started"},
                    "error_text": None,
                }

    final_status = "sent"
    error_text: str | None = None
    turn_confirmed = False
    active_target = herdr_name
    if pane_id and herdr_name != pane_id:
        try:
            probe_info = herdr.get_agent(herdr_name)
            probe_agent = probe_info.get("agent") if isinstance(probe_info.get("agent"), dict) else probe_info
            resolved_pane = str((probe_agent or {}).get("pane_id") or "").strip()
            if resolved_pane and resolved_pane != pane_id:
                active_target = pane_id
        except HerdrError:
            pass

    try:
        try:
            herdr.prompt_agent(active_target, payload_text, wait_working=True, timeout_ms=2500)
        except HerdrError as first_exc:
            if first_exc.code == "agent_not_found" and pane_id and pane_id != active_target:
                active_target = pane_id
                herdr.prompt_agent(active_target, payload_text, wait_working=True, timeout_ms=2500)
            else:
                raise
        try:
            info = herdr.get_agent(active_target)
            turn_confirmed = _agent_is_busy(info)
        except HerdrError:
            turn_confirmed = False
        # A busy pane is not a receipt: only ack-pickup or the session's own Docket action marks pickup.
        final_status = "sent"
    except HerdrError as exc:
        error_text = f"[{exc.code}] {exc.message}"
        if exc.code in {"timeout", "agent_prompt_stalled", "HERDR_TIMEOUT"}:
            # Prompt submission may have reached the pane before waiting timed out; record 'sent' and do not auto-replay.
            final_status = "sent"
        else:
            final_status = "failed"

    with store.write_tx() as conn:
        conn.execute(
            """
            UPDATE deliveries SET status = ?, error_text = ?, updated_at = ?
            WHERE delivery_id = ? AND attempt = ? AND status != 'picked_up'
            """,
            (final_status, error_text, utc_now(), delivery_id, claimed_attempt),
        )
        cur_row = conn.execute("SELECT status FROM deliveries WHERE delivery_id = ?", (delivery_id,)).fetchone()
        cur_status = str(cur_row["status"]) if cur_row is not None else final_status

    return {
        "delivery_id": delivery_id,
        "event_id": event_id,
        "session_id": session_id,
        "agent_name": agent_name,
        "generation": generation,
        "status": cur_status,
        "turn_confirmed": turn_confirmed or cur_status == "picked_up",
        "error_text": error_text,
    }
