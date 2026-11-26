"""Visible-pane Herdr transport adapter and safe launch-arg builder for Docket V2."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any, Callable

from .catalog import load_catalog, resolve_config_dir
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
        except (OSError, subprocess.TimeoutExpired) as exc:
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
        return list(res.get("panes") or []) if isinstance(res, dict) else []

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


def build_launch_args(
    harness: str,
    model: str | None = None,
    *,
    config_dir: Path | str | None = None,
) -> list[str]:
    """Assemble interactive CLI flags in the launcher; opencode gets --auto automatically."""
    clean_harness = (harness or "").strip().lower()
    cat = load_catalog(config_dir)
    h_cfg = cat["harnesses"].get(clean_harness) or {}
    raw_args = [str(a) for a in (h_cfg.get("launch_args") or [])]

    if not raw_args:
        cfg_file = resolve_config_dir(config_dir) / "config.json"
        if cfg_file.is_file():
            try:
                cfg_obj = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(cfg_obj, dict):
                    raw_args = [str(a) for a in (cfg_obj.get(f"{clean_harness}_launch_args") or [])]
            except (OSError, ValueError):
                pass

    quirks = h_cfg.get("alias_quirks") or {}
    if clean_harness == "codex" and quirks.get("already_passes_yolo", True):
        raw_args = [a for a in raw_args if a != "--yolo"]
    elif clean_harness == "agy" and quirks.get("already_passes_skip_permissions", True):
        raw_args = [a for a in raw_args if a != "--dangerously-skip-permissions"]
    elif clean_harness == "opencode" and not quirks.get("already_passes_auto", False):
        if "--auto" not in raw_args:
            raw_args.insert(0, "--auto")

    if model and model.strip():
        clean_model = model.strip()
        model_flag = "-m" if clean_harness == "codex" else "--model"
        if model_flag not in raw_args and "-m" not in raw_args and "--model" not in raw_args:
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
) -> dict[str, Any]:
    """Write blob -> persist pending delivery -> prompt Herdr -> persist observed outcome."""
    with store.read_tx() as conn:
        ses = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if ses is None:
        raise NotFoundError("SESSION_NOT_FOUND", f"Session {session_id!r} not found.")

    agent_name = str(ses["agent_name"])
    herdr_name = normalize_herdr_name(agent_name)
    pane_id = ses["pane_id"]
    generation = int(ses["generation"])

    # Slow I/O (blob write) runs BEFORE write_tx().
    payload_sha = store.put_blob(payload_text)
    delivery_id = new_id("dlv")
    now = utc_now()

    with store.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO deliveries (
                delivery_id, event_id, session_id, generation, payload_blob_sha256,
                method, status, attempt, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 1, ?, ?)
            """,
            (delivery_id, event_id, session_id, generation, payload_sha, method, now, now),
        )

    final_status = "sent"
    error_text: str | None = None
    turn_confirmed = False
    pane_excerpt = ""

    try:
        herdr.prompt_agent(herdr_name, payload_text)
        try:
            info = herdr.get_agent(herdr_name)
            turn_confirmed = _agent_is_busy(info)
        except HerdrError:
            turn_confirmed = False
        if not turn_confirmed and pane_id:
            try:
                pane_excerpt = herdr.read_pane(str(pane_id), lines=15)
                if "thinking" in pane_excerpt.lower() or "working" in pane_excerpt.lower():
                    turn_confirmed = True
            except HerdrError:
                pass
        final_status = "started" if turn_confirmed else "sent"
    except HerdrError as exc:
        final_status = "failed"
        error_text = f"[{exc.code}] {exc.message}"

    with store.write_tx() as conn:
        conn.execute(
            "UPDATE deliveries SET status = ?, error_text = ?, updated_at = ? WHERE delivery_id = ?",
            (final_status, error_text, utc_now(), delivery_id),
        )

    return {
        "delivery_id": delivery_id,
        "event_id": event_id,
        "session_id": session_id,
        "agent_name": agent_name,
        "generation": generation,
        "status": final_status,
        "turn_confirmed": turn_confirmed,
        "error_text": error_text,
    }
