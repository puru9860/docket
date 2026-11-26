"""Mechanical verify, fix-fail-before, and baseline-probe gates for Docket V2."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
from typing import Any

from .common import ensure_private_dir, new_id
from .evidence import export_checkout
from .storage import DocketStore

_IMPORT_ERROR_MARKERS: tuple[str, ...] = ("ImportError", "ModuleNotFoundError")


_STRIP_GIT_GATE_ENV: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
    }
)


def _isolated_cmd_env(cwd: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("DOCKET_")
        and k not in _STRIP_GIT_GATE_ENV
        and not re.fullmatch(r"GIT_CONFIG_(KEY|VALUE)_\d+", k)
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("PIP_CACHE_DIR", str(cwd / ".docket-tmp-pip-cache"))
    env["npm_config_cache"] = str(cwd / ".docket-tmp-npm-cache")
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
    return env


def _run_shell_isolated(cmd: str, cwd: Path, timeout: int) -> tuple[int, str, str, bool]:
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=str(cwd),
        env=_isolated_cmd_env(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        exit_code = int(proc.returncode or 0)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            out_rem, err_rem = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            out_rem, err_rem = "", ""
        stdout = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + (out_rem or "")
        stderr = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + (err_rem or "") + "\n[TIMEOUT]"
        exit_code = 124
    return exit_code, stdout, stderr, timed_out


def run_verify_commands(
    commands: list[str],
    cwd: Path,
    *,
    timeout: int = 120,
) -> dict[str, Any]:
    """Run verify commands sequentially inside cwd and capture full logs."""
    clean_cmds = [str(c).strip() for c in commands if str(c).strip()]
    if not clean_cmds:
        return {"status": "skipped", "log_text": "", "results": []}

    results: list[dict[str, Any]] = []
    chunks: list[str] = []
    all_passed = True

    for cmd in clean_cmds:
        t0 = time.monotonic()
        exit_code, stdout, stderr, timed_out = _run_shell_isolated(cmd, cwd, timeout)

        duration_ms = int((time.monotonic() - t0) * 1000)
        if exit_code != 0:
            all_passed = False
        results.append(
            {
                "command": cmd,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "timed_out": timed_out,
            }
        )
        chunks.append(
            f"$ {cmd}\n[exit={exit_code} duration_ms={duration_ms}]\n"
            f"{stdout}"
            + (f"[stderr]\n{stderr}" if stderr else "")
        )

    return {
        "status": "passed" if all_passed else "failed",
        "log_text": "\n---\n".join(chunks),
        "results": results,
    }


def _run_shell_cmd(cmd: str, cwd: Path, timeout: int) -> tuple[int, str, bool]:
    exit_code, stdout, stderr, timed_out = _run_shell_isolated(cmd, cwd, timeout)
    combined = (stdout or "") + (("\n" + stderr) if stderr else "")
    return exit_code, combined, timed_out


def run_fix_fail_before_gate(
    store: DocketStore,
    repo_info: dict[str, str],
    baseline_tree: str,
    candidate_tree: str,
    fix_checks: dict[str, str],
    *,
    timeout: int = 60,
    scope: str | None = None,
) -> dict[str, Any]:
    """Run public-entry fail-before/pass-after checks on isolated baseline and candidate trees."""
    if not fix_checks:
        return {"overall": "skipped", "checks": []}

    work_base = store.data_root / "work" / scope if scope else (store.data_root / "work")
    work_root = ensure_private_dir(work_base)
    tag = new_id("fg")
    base_dir = work_root / f"{tag}-base"
    cand_dir = work_root / f"{tag}-cand"

    try:
        export_checkout(store, repo_info, baseline_tree, base_dir, symlink_deps=True, allow_work_dir=True, scope=scope)
        export_checkout(store, repo_info, candidate_tree, cand_dir, symlink_deps=True, allow_work_dir=True, scope=scope)

        checks: list[dict[str, Any]] = []
        any_failed = False
        any_na = False

        for crit_id, cmd in sorted(fix_checks.items()):
            b_code, b_out, b_timeout = _run_shell_cmd(cmd, base_dir, timeout)
            c_code, c_out, c_timeout = _run_shell_cmd(cmd, cand_dir, timeout)

            if b_timeout or b_code in (126, 127):
                status = "infra_error"
                any_failed = True
            elif b_code != 0 and any(m in b_out for m in _IMPORT_ERROR_MARKERS):
                status = "not_applicable"
                any_na = True
            elif b_code == 0:
                status = "failed_baseline_passed"
                any_failed = True
            elif c_timeout or c_code != 0:
                status = "failed_candidate"
                any_failed = True
            else:
                status = "passed"

            checks.append(
                {
                    "criterion_id": crit_id,
                    "command": cmd,
                    "status": status,
                    "baseline_exit": b_code,
                    "candidate_exit": c_code,
                    "baseline_timed_out": b_timeout,
                    "candidate_timed_out": c_timeout,
                    "baseline_output_excerpt": b_out[-500:],
                    "candidate_output_excerpt": c_out[-500:],
                }
            )

        if any_failed:
            overall = "failed"
        elif any_na:
            overall = "not_applicable"
        else:
            overall = "passed"
        return {"overall": overall, "checks": checks}
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)
        shutil.rmtree(cand_dir, ignore_errors=True)


def probe_baseline(
    store: DocketStore,
    repo_info: dict[str, str],
    baseline_tree: str,
    cmd: str,
    *,
    timeout: int = 60,
    symlink_deps: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    """Run a diagnostic probe against an isolated export of baseline_tree."""
    work_base = store.data_root / "work" / scope if scope else (store.data_root / "work")
    work_root = ensure_private_dir(work_base)
    base_dir = work_root / f"probe-{new_id()}"
    try:
        export_checkout(
            store, repo_info, baseline_tree, base_dir, symlink_deps=symlink_deps, allow_work_dir=True, scope=scope
        )
        exit_code, output, timed_out = _run_shell_cmd(cmd, base_dir, timeout)
        infra_error = bool(timed_out or exit_code in (126, 127))
        return {
            "baseline_reproduced": bool(exit_code != 0 and not infra_error),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "infra_error": infra_error,
            "output": output,
        }
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)
