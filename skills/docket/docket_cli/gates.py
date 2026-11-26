"""Mechanical verify, fix-fail-before, and baseline-probe gates for Docket V2."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from .common import ensure_private_dir, new_id
from .evidence import export_checkout
from .storage import DocketStore

_IMPORT_ERROR_MARKERS: tuple[str, ...] = ("ImportError", "ModuleNotFoundError")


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
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            exit_code = int(proc.returncode)
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + "\n[TIMEOUT]"
            timed_out = True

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


def _run_shell_cmd(cmd: str, cwd: Path, timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        combined = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        return int(proc.returncode), combined
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return 124, out + "\n[TIMEOUT]"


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
        export_checkout(store, repo_info, baseline_tree, base_dir, symlink_deps=True, scope=scope)
        export_checkout(store, repo_info, candidate_tree, cand_dir, symlink_deps=True, scope=scope)

        checks: list[dict[str, Any]] = []
        any_failed = False
        any_na = False

        for crit_id, cmd in sorted(fix_checks.items()):
            b_code, b_out = _run_shell_cmd(cmd, base_dir, timeout)
            c_code, c_out = _run_shell_cmd(cmd, cand_dir, timeout)

            if b_code != 0 and any(m in b_out for m in _IMPORT_ERROR_MARKERS):
                status = "not_applicable"
                any_na = True
            elif b_code == 0:
                status = "failed_baseline_passed"
                any_failed = True
            elif c_code != 0:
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
    scope: str | None = None,
) -> dict[str, Any]:
    """Run a diagnostic probe against an isolated export of baseline_tree."""
    work_base = store.data_root / "work" / scope if scope else (store.data_root / "work")
    work_root = ensure_private_dir(work_base)
    base_dir = work_root / f"probe-{new_id()}"
    try:
        export_checkout(store, repo_info, baseline_tree, base_dir, symlink_deps=True, scope=scope)
        exit_code, output = _run_shell_cmd(cmd, base_dir, timeout)
        return {
            "baseline_reproduced": exit_code != 0,
            "exit_code": exit_code,
            "output": output,
        }
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)
