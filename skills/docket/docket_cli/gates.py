"""Mechanical verify, fix-fail-before, and baseline-probe gates for Docket V2."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from typing import Any, Iterator

from .common import cmd_tokens
from .errors import ValidationError
from .evidence import export_checkout
from .storage import DocketStore

_IMPORT_ERROR_MARKERS: tuple[str, ...] = ("ImportError", "ModuleNotFoundError")

DEFAULT_VERIFY_TIMEOUT = 120
DEFAULT_FIX_TIMEOUT = 60
MAX_TIMEOUT = 3600
BASELINE_VERIFY_FORMAT = 2
_BAD_OUTCOMES = frozenset({"failed", "error"})
_OUTCOMES = frozenset({"passed", "failed", "error", "skipped"})
_VERIFY_KEYS = frozenset({"cmd", "timeout_s", "max_timeout_s", "compare", "targets"})
_SPEC_KEYS = ("timeout_s", "max_timeout_s", "fail_signature", "compare", "targets")


def _timeouts(raw: dict[str, Any], default: int, label: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for key in ("timeout_s", "max_timeout_s"):
        if key not in raw:
            continue
        val = raw[key]
        if isinstance(val, bool) or not isinstance(val, int) or not 1 <= val <= MAX_TIMEOUT:
            raise ValidationError("INVALID_TIMEOUT", f"{label}: {key} must be an integer in 1..{MAX_TIMEOUT}.")
        out[key] = val
    timeout = out.get("timeout_s", default)
    cap = out.get("max_timeout_s")
    if cap is not None:
        if "timeout_s" not in out and cap < default:
            raise ValidationError(
                "INVALID_TIMEOUT",
                f"{label}: max_timeout_s {cap} is below the default {default}s; set timeout_s explicitly.",
            )
        if cap < timeout:
            raise ValidationError("INVALID_TIMEOUT", f"{label}: max_timeout_s must be >= timeout_s.")
    out["timeout_s"] = timeout
    return out


_PYTEST_SHORT_WITH_ARG = frozenset("kmprcoWn")


def _short_cluster_exits_first(tok: str) -> bool:
    """True when a short-option cluster like -xra sets -x; an argument-taking option ends the cluster."""
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return False
    for ch in tok[1:]:
        if ch == "x":
            return True
        if ch in _PYTEST_SHORT_WITH_ARG:
            return False
    return False


def _pytest_compare_fields(raw: dict[str, Any], cmd: str, label: str) -> dict[str, Any]:
    compare = raw.get("compare")
    targets = raw.get("targets")
    if compare is None:
        if targets is not None:
            raise ValidationError("INVALID_CHECK_SPEC", f"{label}: targets require compare='pytest'.")
        return {}
    if compare != "pytest":
        raise ValidationError("INVALID_CHECK_SPEC", f"{label}: compare must be 'pytest'.")
    for tok in cmd_tokens(cmd):
        if tok.startswith(("--exitfirst", "--maxfail")) or _short_cluster_exits_first(tok):
            raise ValidationError(
                "PYTEST_FLAG_UNSUPPORTED",
                f"{label}: {tok!r} is not supported with compare='pytest' (early stop hides later failures).",
            )
    norm_targets: list[str] = []
    if targets is not None:
        if not isinstance(targets, list) or not all(isinstance(t, str) and t.strip() for t in targets):
            raise ValidationError("INVALID_CHECK_SPEC", f"{label}: targets must be a list of pytest node IDs.")
        norm_targets = [t.strip() for t in targets]
        for t in norm_targets:
            file_part = _target_file(t)
            if file_part.startswith(("/", "~")) or ".." in Path(file_part).parts or not file_part.endswith(".py"):
                raise ValidationError(
                    "INVALID_CHECK_SPEC", f"{label}: target {t!r} must start with a repo-relative .py path."
                )
    return {"compare": "pytest", "targets": norm_targets}


def normalize_verify_entry(raw: Any, idx: int) -> dict[str, Any]:
    """Validate one verify entry (string or object) into its normalized object form."""
    label = f"verify entry #{idx}"
    if isinstance(raw, str):
        raw = {"cmd": raw}
    if not isinstance(raw, dict):
        raise ValidationError("INVALID_VERIFY_ENTRY", f"{label} must be a string or an object.")
    unknown = sorted(set(raw) - _VERIFY_KEYS)
    if unknown:
        raise ValidationError("INVALID_VERIFY_ENTRY", f"{label} has unknown keys {unknown}.")
    cmd = raw.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValidationError("INVALID_VERIFY_ENTRY", f"{label} requires a non-empty cmd.")
    entry: dict[str, Any] = {"cmd": cmd.strip()}
    entry.update(_timeouts(raw, DEFAULT_VERIFY_TIMEOUT, label))
    entry.update(_pytest_compare_fields(raw, cmd, label))
    return entry


def coerce_verify_entries(raw_list: list[Any]) -> list[dict[str, Any]]:
    """Read stored verify entries, upgrading legacy plain strings."""
    out = []
    for raw in raw_list:
        if isinstance(raw, str):
            if raw.strip():
                out.append({"cmd": raw.strip(), "timeout_s": DEFAULT_VERIFY_TIMEOUT})
        elif isinstance(raw, dict) and str(raw.get("cmd") or "").strip():
            out.append(raw)
    return out


def normalize_check_spec(crit: dict[str, Any], cid: str, kind: str) -> tuple[str | None, dict[str, Any] | None]:
    """Validate a criterion's executable check, returning (check_cmd, spec)."""
    cmd = str(crit.get("check_cmd") or "").strip() or None
    label = f"criterion {cid!r}"
    if cmd is None:
        if kind == "fix":
            raise ValidationError(
                "CHECK_CMD_REQUIRED",
                f"Fix {label} requires an explicit check_cmd; boundary_check is review prose and is never executed.",
            )
        if any(crit.get(k) is not None for k in _SPEC_KEYS):
            raise ValidationError("INVALID_CHECK_SPEC", f"{label}: check settings require check_cmd.")
        return None, None
    spec: dict[str, Any] = _timeouts(crit, DEFAULT_FIX_TIMEOUT, label)
    spec.update(_pytest_compare_fields(crit, cmd, label))
    sig = crit.get("fail_signature")
    if sig is not None:
        if not isinstance(sig, str) or not sig.strip():
            raise ValidationError("INVALID_CHECK_SPEC", f"{label}: fail_signature must be a non-empty regex.")
        try:
            re.compile(sig)
        except re.error as exc:
            raise ValidationError("INVALID_CHECK_SPEC", f"{label}: fail_signature is not a valid regex: {exc}") from exc
        spec["fail_signature"] = sig
    if kind == "fix" and spec.get("compare") == "pytest" and not spec.get("targets"):
        raise ValidationError(
            "INTENDED_FAILURE_REQUIRED",
            f"Fix {label} with compare='pytest' must list the targets that fail on the baseline.",
        )
    if kind == "fix" and "fail_signature" not in spec and not spec.get("targets"):
        raise ValidationError(
            "INTENDED_FAILURE_REQUIRED",
            f"Fix {label} must declare fail_signature or compare='pytest' with targets so only the intended failure counts as reproduced.",
        )
    return cmd, spec


def fix_check(cmd: str, spec: dict[str, Any] | None) -> dict[str, Any]:
    """Return the executable fix-check record (command plus normalized spec)."""
    return {"cmd": cmd, **(spec or {"timeout_s": DEFAULT_FIX_TIMEOUT})}


# Loaded by pytest through PYTHONPATH and -p; it records pytest's own node IDs, so Docket never rebuilds them.
_PLUGIN_MODULE = "_docket_pytest_report"
_PLUGIN_SOURCE = """
import json, os

def _write(rec):
    with open(os.environ["DOCKET_PYTEST_REPORT"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\\n")

def pytest_sessionstart(session):
    _write({"kind": "session", "maxfail": int(getattr(session.config.option, "maxfail", 0) or 0)})

def pytest_runtest_logreport(report):
    _write({"kind": "test", "nodeid": report.nodeid, "when": report.when, "outcome": report.outcome})

def pytest_collectreport(report):
    if report.failed:
        _write({"kind": "collect", "nodeid": report.nodeid})

def pytest_sessionfinish(session, exitstatus):
    _write({"kind": "finish", "exitstatus": int(exitstatus)})
"""


def parse_pytest_report(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read the plugin's JSON lines into outcome sets per node ID, or (None, reason) when unusable."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines if line.strip()]
    except (OSError, ValueError):
        return None, "missing_results"
    sessions = [r for r in records if isinstance(r, dict) and r.get("kind") == "session"]
    finishes = [r for r in records if isinstance(r, dict) and r.get("kind") == "finish"]
    if not sessions:
        return None, "missing_results"
    if any(r.get("maxfail") for r in sessions):
        return None, "early_stop_configured"
    if len(finishes) != len(sessions):
        return None, "incomplete_report"
    tests: dict[str, set[str]] = {}
    collection: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            return None, "incomplete_report"
        if rec.get("kind") == "collect":
            collection.add(f"collection:{rec.get('nodeid')}")
        elif rec.get("kind") == "test":
            when, outcome = rec.get("when"), rec.get("outcome")
            if outcome == "skipped":
                mapped = "skipped"
            elif outcome == "failed":
                mapped = "failed" if when == "call" else "error"
            elif outcome == "passed" and when == "call":
                mapped = "passed"
            else:
                continue
            tests.setdefault(str(rec.get("nodeid")), set()).add(mapped)
    return {"tests": {k: sorted(v) for k, v in sorted(tests.items())}, "collection_errors": sorted(collection)}, None


def _target_passed(parsed: dict[str, Any], target: str) -> bool:
    outcomes = set(parsed["tests"].get(target) or [])
    return "passed" in outcomes and not (outcomes & (_BAD_OUTCOMES | {"skipped"}))


def _target_file(target: str) -> str:
    return target.split("::", 1)[0]


def baseline_state(base: dict[str, Any] | None) -> str:
    if base is None:
        return "unavailable"
    parsed = base.get("parsed")
    # Exit 2 is an interrupted session (for example a collection abort); skip-only maps ran nothing.
    if base.get("timed_out") or base.get("exit_code") == 2 or not parsed:
        return "incomplete"
    if not any(set(o) - {"skipped"} for o in parsed["tests"].values()):
        return "incomplete"
    return "complete"


def compare_pytest(
    base: dict[str, Any] | None,
    cand: dict[str, Any] | None,
    *,
    exit_code: int,
    timed_out: bool,
    targets: list[str],
    problem: str | None = None,
) -> dict[str, Any]:
    """Judge a candidate pytest run against its baseline run by node ID."""
    state = baseline_state(base)
    out: dict[str, Any] = {
        "baseline_state": state,
        "reasons": [],
        "new_failures": [],
        "preexisting_failures": [],
        "missing_tests": [],
        "new_collection_errors": [],
        "preexisting_collection_errors": [],
        "unmet_targets": [],
    }
    reasons = out["reasons"]
    if timed_out:
        reasons.append("timeout")
    if cand is None:
        reasons.append(problem or "missing_results")
        out["unmet_targets"] = list(targets)
        return out
    if exit_code in (3, 4, 5):
        reasons.append(f"pytest_exit_{exit_code}")
    out["unmet_targets"] = [t for t in targets if not _target_passed(cand, t)]
    if out["unmet_targets"]:
        reasons.append("unmet_targets")
    cand_tests = cand["tests"]
    if state != "complete":
        failing = sorted(k for k, o in cand_tests.items() if set(o) & _BAD_OUTCOMES)
        out["new_failures"] = failing
        out["new_collection_errors"] = list(cand["collection_errors"])
        if exit_code != 0 or failing or cand["collection_errors"]:
            reasons.append("strict_mode_failure")
        if not any("passed" in o for o in cand_tests.values()):
            reasons.append("no_passing_tests")
        return out
    base_parsed = base["parsed"]  # type: ignore[index]
    base_tests = base_parsed["tests"]
    for key, outcomes in cand_tests.items():
        bad = set(outcomes) & _BAD_OUTCOMES
        if not bad:
            continue
        if bad - set(base_tests.get(key) or []):
            out["new_failures"].append(key)
        else:
            out["preexisting_failures"].append(key)
    out["missing_tests"] = sorted(set(base_tests) - set(cand_tests))
    base_coll = set(base_parsed["collection_errors"])
    out["new_collection_errors"] = sorted(set(cand["collection_errors"]) - base_coll)
    out["preexisting_collection_errors"] = sorted(set(cand["collection_errors"]) & base_coll)
    if out["new_failures"]:
        reasons.append("new_failures")
    if out["new_collection_errors"]:
        reasons.append("new_collection_errors")
    if not cand_tests and (base_tests or targets):
        reasons.append("no_tests")
    return out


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


def _run_shell_isolated(
    cmd: str, cwd: Path, timeout: int, extra_env: dict[str, str] | None = None
) -> tuple[int, str, str, bool]:
    env = _isolated_cmd_env(cwd)
    env.update(extra_env or {})
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=str(cwd),
        env=env,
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


@contextmanager
def isolated_export(
    store: DocketStore,
    repo_info: dict[str, str],
    tree: str,
    label: str,
    *,
    scope: str | None = None,
    symlink_deps: bool = True,
) -> Iterator[Path]:
    """Export tree outside the project, so tools that search parent dirs for config cannot see the live repo."""
    roots = [Path(repo_info["path"]).resolve(), store.project_root.resolve()]
    bases = [Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp"), Path.home()]
    base = next(
        (
            b.resolve()
            for b in bases
            if b.is_dir() and os.access(b, os.W_OK) and not any(b.resolve().is_relative_to(r) for r in roots)
        ),
        None,
    )
    if base is None:
        raise ValidationError("NO_OUTSIDE_TEMP_DIR", "No writable temp directory outside the repository and project.")
    parent = Path(tempfile.mkdtemp(prefix=f"docket-{label}-", dir=base))
    try:
        dest = parent / "tree"
        export_checkout(store, repo_info, tree, dest, symlink_deps=symlink_deps, scope=scope)
        yield dest
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def _run_pytest(
    cmd: str, cwd: Path, timeout: int
) -> tuple[int, str, bool, dict[str, Any] | None, str | None]:
    # A fresh report dir per execution holds the plugin and its output, so stale output never counts.
    report_dir = Path(tempfile.mkdtemp(prefix="docket-pytest-"))
    out_path = report_dir / "report.jsonl"
    (report_dir / f"{_PLUGIN_MODULE}.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")
    pythonpath = os.environ.get("PYTHONPATH", "")
    extra = {
        "PYTHONPATH": f"{report_dir}{os.pathsep}{pythonpath}" if pythonpath else str(report_dir),
        "PYTEST_ADDOPTS": f"{os.environ.get('PYTEST_ADDOPTS', '')} -p {_PLUGIN_MODULE}".strip(),
        "DOCKET_PYTEST_REPORT": str(out_path),
    }
    try:
        code, stdout, stderr, timed_out = _run_shell_isolated(cmd, cwd, timeout, extra)
        parsed, problem = parse_pytest_report(out_path)
        return code, stdout + (("\n" + stderr) if stderr else ""), timed_out, parsed, problem
    finally:
        shutil.rmtree(report_dir, ignore_errors=True)


def valid_baseline_result(rec: Any, cmd: str) -> bool:
    """Check the shape of one stored compute_baseline_verify record for cmd."""
    if not isinstance(rec, dict) or set(rec) != {"cmd", "exit_code", "timed_out", "parsed"} or rec["cmd"] != cmd:
        return False
    if isinstance(rec.get("exit_code"), bool) or not isinstance(rec.get("exit_code"), int):
        return False
    if not isinstance(rec.get("timed_out"), bool):
        return False
    parsed = rec["parsed"]
    if parsed is None:
        return True
    if not isinstance(parsed, dict) or set(parsed) != {"tests", "collection_errors"}:
        return False
    tests = parsed.get("tests") if isinstance(parsed, dict) else None
    coll = parsed.get("collection_errors") if isinstance(parsed, dict) else None
    return (
        isinstance(tests, dict)
        and all(
            isinstance(k, str)
            and isinstance(v, list)
            and bool(v)
            and all(isinstance(o, str) and o in _OUTCOMES for o in v)
            and v == sorted(set(v))
            for k, v in tests.items()
        )
        and isinstance(coll, list)
        and all(isinstance(c, str) and c.startswith("collection:") for c in coll)
    )


def compute_baseline_verify(entries: list[dict[str, Any]], base_dir: Path) -> list[dict[str, Any] | None]:
    """Run compare=pytest entries on a baseline export; None for exit-zero entries."""
    out: list[dict[str, Any] | None] = []
    for entry in entries:
        if entry.get("compare") != "pytest":
            out.append(None)
            continue
        code, _, timed_out, parsed, _ = _run_pytest(entry["cmd"], base_dir, int(entry["timeout_s"]))
        out.append({"cmd": entry["cmd"], "exit_code": code, "timed_out": timed_out, "parsed": parsed})
    return out


def run_verify_commands(
    entries: list[Any],
    cwd: Path,
    *,
    baseline: list[dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Run verify entries sequentially inside cwd; compare=pytest entries are judged against baseline."""
    norm = coerce_verify_entries(entries)
    if not norm:
        return {"status": "skipped", "log_text": "", "results": []}

    results: list[dict[str, Any]] = []
    chunks: list[str] = []
    summary: list[str] = []
    all_passed = True

    for idx, entry in enumerate(norm):
        cmd = entry["cmd"]
        timeout = int(entry.get("timeout_s") or DEFAULT_VERIFY_TIMEOUT)
        t0 = time.monotonic()
        res: dict[str, Any] = {"command": cmd, "timeout_s": timeout}
        if entry.get("compare") == "pytest":
            exit_code, output, timed_out, parsed, problem = _run_pytest(cmd, cwd, timeout)
            base = baseline[idx] if baseline is not None and idx < len(baseline) else None
            cmp = compare_pytest(
                base, parsed, exit_code=exit_code, timed_out=timed_out, targets=entry.get("targets") or [], problem=problem
            )
            passed = not cmp["reasons"]
            res.update({"compare": "pytest", **cmp})
            summary.append(
                f"[{'PASS' if passed else 'FAIL'}] {cmd} (baseline {cmp['baseline_state']}): "
                f"reasons={cmp['reasons']} new_failures={cmp['new_failures']} "
                f"preexisting_failures={cmp['preexisting_failures']} missing_tests={cmp['missing_tests']} "
                f"new_collection_errors={cmp['new_collection_errors']} unmet_targets={cmp['unmet_targets']}"
            )
        else:
            exit_code, stdout, stderr, timed_out = _run_shell_isolated(cmd, cwd, timeout)
            output = stdout + (f"[stderr]\n{stderr}" if stderr else "")
            passed = exit_code == 0
        duration_ms = int((time.monotonic() - t0) * 1000)
        all_passed = all_passed and passed
        res.update({"exit_code": exit_code, "duration_ms": duration_ms, "timed_out": timed_out, "passed": passed})
        results.append(res)
        chunks.append(f"$ {cmd}\n[exit={exit_code} duration_ms={duration_ms} timeout_s={timeout}]\n{output}")

    log_text = "\n---\n".join(chunks)
    if summary:
        log_text = "## Comparator summary\n" + "\n".join(summary) + "\n---\n" + log_text
    return {
        "status": "passed" if all_passed else "failed",
        "log_text": log_text,
        "results": results,
    }


def _run_shell_cmd(cmd: str, cwd: Path, timeout: int) -> tuple[int, str, bool]:
    exit_code, stdout, stderr, timed_out = _run_shell_isolated(cmd, cwd, timeout)
    combined = (stdout or "") + (("\n" + stderr) if stderr else "")
    return exit_code, combined, timed_out


def signature_matches(signature: str | None, output: str) -> bool:
    return signature is None or re.search(signature, output, re.MULTILINE) is not None


def _overlay_targets(cand_dir: Path, base_dir: Path, targets: list[str]) -> None:
    """Copy the targets' test files from the candidate export onto a pristine baseline export."""
    cand_root, base_root = cand_dir.resolve(), base_dir.resolve()
    for rel in sorted({_target_file(t) for t in targets}):
        src = cand_dir / rel
        dst = base_dir / rel
        src_real = src.resolve()
        if not src_real.is_relative_to(cand_root) or not src_real.is_file() or src.is_symlink():
            raise ValidationError("INVALID_TARGET_PATH", f"Target file {rel!r} is not a regular file in the candidate tree.")
        for parent in [dst, *dst.parents]:
            if parent == base_dir:
                break
            if parent.is_symlink():
                raise ValidationError("INVALID_TARGET_PATH", f"Target path {rel!r} crosses a symlink in the baseline export.")
        if not dst.parent.resolve().is_relative_to(base_root):
            raise ValidationError("INVALID_TARGET_PATH", f"Target path {rel!r} escapes the baseline export.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_real, dst)


def _classify_pytest_fix(
    check: dict[str, Any], b_code: int, b_out: str, b_parsed: dict[str, Any] | None
) -> str | None:
    targets = check.get("targets") or []
    if b_parsed is None:
        return "infra_error"
    if not targets:
        return "baseline_target_missing"
    coll = set(b_parsed["collection_errors"])
    if any(f"collection:{_target_file(t)}" in coll for t in targets):
        return "not_applicable"
    outcomes = [set(b_parsed["tests"].get(t) or []) for t in targets]
    if any(not o for o in outcomes):
        return "baseline_target_missing"
    if b_code == 0 or not all(o & _BAD_OUTCOMES for o in outcomes):
        return "failed_baseline_passed"
    if not signature_matches(check.get("fail_signature"), b_out):
        return "baseline_unexpected_failure"
    return None


def run_fix_fail_before_gate(
    store: DocketStore,
    repo_info: dict[str, str],
    baseline_tree: str,
    candidate_tree: str,
    fix_checks: dict[str, Any],
    *,
    scope: str | None = None,
) -> dict[str, Any]:
    """Run public-entry fail-before/pass-after checks on isolated baseline and candidate trees."""
    if not fix_checks:
        return {"overall": "skipped", "checks": []}

    checks: list[dict[str, Any]] = []
    any_failed = False
    any_na = False

    for idx, (crit_id, raw) in enumerate(sorted(fix_checks.items())):
        check = fix_check(raw, None) if isinstance(raw, str) else dict(raw)
        cmd = str(check["cmd"])
        timeout = int(check.get("timeout_s") or DEFAULT_FIX_TIMEOUT)
        pytest_mode = check.get("compare") == "pytest"
        reasons: list[str] = []
        # Fresh exports per check, and the overlay is copied before either command runs, so no check
        # can see files written by another check or by its own commands.
        with ExitStack() as stack:
            base_dir = stack.enter_context(isolated_export(store, repo_info, baseline_tree, "fixbase", scope=scope))
            cand_dir = stack.enter_context(isolated_export(store, repo_info, candidate_tree, "fixcand", scope=scope))
            if pytest_mode:
                _overlay_targets(cand_dir, base_dir, check.get("targets") or [])
                b_code, b_out, b_timeout, b_parsed, _ = _run_pytest(cmd, base_dir, timeout)
                c_code, c_out, c_timeout, c_parsed, c_problem = _run_pytest(cmd, cand_dir, timeout)
            else:
                b_code, b_out, b_timeout = _run_shell_cmd(cmd, base_dir, timeout)
                c_code, c_out, c_timeout = _run_shell_cmd(cmd, cand_dir, timeout)
                b_parsed = c_parsed = c_problem = None

        if b_timeout or b_code in (126, 127):
            status = "infra_error"
        elif pytest_mode:
            status = _classify_pytest_fix(check, b_code, b_out, b_parsed) or ""
            if not status:
                reasons = compare_pytest(
                    {"parsed": b_parsed, "timed_out": False, "exit_code": b_code},
                    c_parsed,
                    exit_code=c_code,
                    timed_out=c_timeout,
                    targets=check.get("targets") or [],
                    problem=c_problem,
                )["reasons"]
                status = "failed_candidate" if reasons else "passed"
        elif b_code == 0:
            status = "failed_baseline_passed"
        elif not (check.get("fail_signature") and signature_matches(check["fail_signature"], b_out)) and any(
            m in b_out for m in _IMPORT_ERROR_MARKERS
        ):
            status = "not_applicable"
        elif not signature_matches(check.get("fail_signature"), b_out):
            status = "baseline_unexpected_failure"
        elif c_timeout or c_code != 0:
            status = "failed_candidate"
        else:
            status = "passed"
        if status == "not_applicable":
            any_na = True
        elif status != "passed":
            any_failed = True

        checks.append(
            {
                "criterion_id": crit_id,
                "command": cmd,
                "spec": {k: check[k] for k in _SPEC_KEYS if k in check},
                "status": status,
                "reasons": reasons,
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


def probe_baseline(
    store: DocketStore,
    repo_info: dict[str, str],
    baseline_tree: str,
    cmd: str,
    *,
    timeout: int = DEFAULT_FIX_TIMEOUT,
    signature: str | None = None,
    symlink_deps: bool = False,
    scope: str | None = None,
) -> dict[str, Any]:
    """Run a diagnostic probe against an isolated export of baseline_tree."""
    with isolated_export(store, repo_info, baseline_tree, "probe", scope=scope, symlink_deps=symlink_deps) as base_dir:
        exit_code, output, timed_out = _run_shell_cmd(cmd, base_dir, timeout)
        infra_error = bool(timed_out or exit_code in (126, 127))
        sig_ok = signature_matches(signature, output)
        return {
            "baseline_reproduced": bool(exit_code != 0 and not infra_error and sig_ok),
            "signature_matched": sig_ok if signature is not None else None,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "infra_error": infra_error,
            "output": output,
        }
