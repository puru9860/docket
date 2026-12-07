"""Read-only transcript discovery, token usage parsing, skill sync, and cleanup."""

from __future__ import annotations

from datetime import datetime, timezone
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from .common import VERSION, _fsync_dir, cleanup_run_workdirs, new_id
from .errors import ValidationError
from .feedback import append_feedback
from .storage import DocketStore

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _claude_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override).resolve()
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return (Path(env) if env else (Path.home() / ".claude")).resolve()


def _codex_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override).resolve()
    env = os.environ.get("CODEX_HOME", "").strip()
    return (Path(env) if env else (Path.home() / ".codex")).resolve()


def _agy_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override).resolve()
    env = os.environ.get("AGY_HOME", "").strip()
    return (Path(env) if env else (Path.home() / ".gemini" / "antigravity-cli")).resolve()


def _codex_shard_thread(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for _ in range(8):
                line = fh.readline()
                if not line:
                    break
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("type") == "session_meta":
                    payload = rec.get("payload")
                    if isinstance(payload, dict):
                        return str(payload.get("id") or "")
    except OSError:
        pass
    return ""


def discover_session_transcripts(
    harness: str,
    session_ref: str,
    *,
    claude_dir: Path | str | None = None,
    codex_dir: Path | str | None = None,
    agy_dir: Path | str | None = None,
) -> list[Path]:
    """Locate live session transcript files on disk for Claude, Codex, or agy."""
    sid = (session_ref or "").strip()
    if not _SAFE_SESSION_RE.fullmatch(sid):
        return []
    kind = (harness or "").strip().lower()

    if kind == "claude":
        base = _claude_dir(claude_dir) / "projects"
        mains = sorted(base.glob(f"*/{sid}.jsonl"))
        if not mains:
            return []
        extra_dir = mains[0].parent / sid
        extras = sorted(p for p in extra_dir.rglob("*.jsonl") if p.is_file()) if extra_dir.is_dir() else []
        return [mains[0], *extras]

    if kind == "codex":
        home = _codex_dir(codex_dir)
        by_name: dict[str, Path] = {}
        for pattern in ("sessions/*/*/*", "archived_sessions"):
            for path in home.glob(f"{pattern}/rollout-*-{sid}.jsonl"):
                by_name.setdefault(path.name, path)
            for path in home.glob(f"{pattern}/rollout-*-{sid}_*.jsonl"):
                if path.name not in by_name and _codex_shard_thread(path) == sid:
                    by_name[path.name] = path
        return [by_name[name] for name in sorted(by_name)]

    if kind == "agy":
        full = _agy_dir(agy_dir) / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
        return [full] if full.is_file() else []

    return []


def _add_model_usage(
    by_model: dict[str, dict[str, int]],
    model: str,
    *,
    inp: int = 0,
    out: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    reasoning: int = 0,
    total_includes_cache: bool = True,
) -> None:
    key = (model or "unknown").strip() or "unknown"
    bucket = by_model.setdefault(
        key,
        {
            "calls": 0,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "total": 0,
        },
    )
    bucket["calls"] += 1
    bucket["input"] += int(inp)
    bucket["output"] += int(out)
    bucket["cache_read"] += int(cache_read)
    bucket["cache_write"] += int(cache_write)
    bucket["reasoning"] += int(reasoning)
    delta_total = int(inp) + int(out)
    if total_includes_cache:
        delta_total += int(cache_read) + int(cache_write)
    bucket["total"] += delta_total


def parse_transcript_usage(harness: str, transcript_path: Path | str) -> dict[str, Any]:
    """Parse token usage counters read-only from Claude, Codex, OpenCode, or agy logs."""
    path = Path(transcript_path).resolve()
    if not path.is_file():
        raise ValidationError("TRANSCRIPT_NOT_FOUND", f"Transcript file {path} not found.")

    clean_harness = (harness or "").strip().lower()
    by_model: dict[str, dict[str, int]] = {}
    prev_cum: dict[str, int] = {"inp": 0, "out": 0, "cr": 0, "reas": 0, "tot": 0}
    claude_by_id: dict[str, tuple[str, int, int, int, int]] = {}
    active_codex_model: str | None = None

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue

        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        if obj.get("type") == "turn_context" and isinstance(payload, dict) and payload.get("model"):
            active_codex_model = str(payload["model"]).strip() or active_codex_model
            continue

        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
            u = msg["usage"]
            model_name = str(msg.get("model") or obj.get("model") or clean_harness)
            inp_v = int(u.get("input_tokens", 0) or 0)
            out_v = int(u.get("output_tokens", 0) or 0)
            cr_v = int(u.get("cache_read_input_tokens", 0) or 0)
            cw_v = int(u.get("cache_creation_input_tokens", 0) or 0)
            msg_id = str(msg.get("id") or "").strip()
            if msg_id:
                claude_by_id[msg_id] = (model_name, inp_v, out_v, cr_v, cw_v)
            else:
                _add_model_usage(
                    by_model,
                    model_name,
                    inp=inp_v,
                    out=out_v,
                    cache_read=cr_v,
                    cache_write=cw_v,
                    total_includes_cache=True,
                )
            continue

        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        if payload.get("type") == "token_count":
            tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else None
            last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
            codex_model = str(
                info.get("model") or payload.get("model") or obj.get("model") or active_codex_model or "codex"
            )
            cum_total = 0
            ti = to = tcr = treas = 0
            if tot is not None:
                ti = int(tot.get("input_tokens", 0) or 0)
                to = int(tot.get("output_tokens", 0) or 0)
                tcr = int(tot.get("cached_input_tokens", 0) or 0)
                treas = int(tot.get("reasoning_output_tokens", 0) or 0)
                cum_total = int(tot.get("total_tokens", 0) or (ti + to))
                if cum_total > 0 and cum_total == prev_cum["tot"]:
                    continue
            if last_u is not None:
                li = int(last_u.get("input_tokens", 0) or 0)
                lo = int(last_u.get("output_tokens", 0) or 0)
                lcr = int(last_u.get("cached_input_tokens", 0) or 0)
                lreas = int(last_u.get("reasoning_output_tokens", 0) or 0)
                # Codex cached_input_tokens & reasoning_output_tokens are subsets of input/output totals.
                _add_model_usage(
                    by_model,
                    codex_model,
                    inp=li,
                    out=lo,
                    cache_read=lcr,
                    reasoning=lreas,
                    total_includes_cache=False,
                )
                if tot is not None and cum_total >= prev_cum["tot"]:
                    prev_cum = {
                        "inp": max(prev_cum["inp"], ti),
                        "out": max(prev_cum["out"], to),
                        "cr": max(prev_cum["cr"], tcr),
                        "reas": max(prev_cum["reas"], treas),
                        "tot": cum_total,
                    }
                else:
                    prev_cum["inp"] += li
                    prev_cum["out"] += lo
                    prev_cum["cr"] += lcr
                    prev_cum["reas"] += lreas
                    prev_cum["tot"] += li + lo
                continue
            if tot is not None:
                if cum_total > prev_cum["tot"]:
                    di = max(0, ti - prev_cum["inp"])
                    do = max(0, to - prev_cum["out"])
                    dcr = max(0, tcr - prev_cum["cr"])
                    dreas = max(0, treas - prev_cum["reas"])
                    if di > 0 or do > 0:
                        _add_model_usage(
                            by_model,
                            codex_model,
                            inp=di,
                            out=do,
                            cache_read=dcr,
                            reasoning=dreas,
                            total_includes_cache=False,
                        )
                    prev_cum = {
                        "inp": max(prev_cum["inp"], ti),
                        "out": max(prev_cum["out"], to),
                        "cr": max(prev_cum["cr"], tcr),
                        "reas": max(prev_cum["reas"], treas),
                        "tot": cum_total,
                    }
                continue

        if isinstance(obj.get("usage"), dict):
            u = obj["usage"]
            _add_model_usage(
                by_model,
                str(obj.get("model") or clean_harness or "unknown"),
                inp=int(u.get("input_tokens", u.get("input", 0)) or 0),
                out=int(u.get("output_tokens", u.get("output", 0)) or 0),
                cache_read=int(u.get("cache_read", u.get("cache_read_input_tokens", 0)) or 0),
                cache_write=int(u.get("cache_write", u.get("cache_creation_input_tokens", 0)) or 0),
                reasoning=int(u.get("reasoning_tokens", u.get("reasoning", 0)) or 0),
                total_includes_cache=True,
            )

    for model_name, inp_v, out_v, cr_v, cw_v in claude_by_id.values():
        _add_model_usage(
            by_model,
            model_name,
            inp=inp_v,
            out=out_v,
            cache_read=cr_v,
            cache_write=cw_v,
            total_includes_cache=True,
        )

    totals = {
        "calls": sum(v["calls"] for v in by_model.values()),
        "input": sum(v["input"] for v in by_model.values()),
        "output": sum(v["output"] for v in by_model.values()),
        "cache_read": sum(v["cache_read"] for v in by_model.values()),
        "cache_write": sum(v["cache_write"] for v in by_model.values()),
        "reasoning": sum(v["reasoning"] for v in by_model.values()),
        "total": sum(v["total"] for v in by_model.values()),
    }
    return {
        "harness": clean_harness,
        "transcript": str(path),
        "models": sorted(by_model),
        "by_model": by_model,
        **totals,
    }


def _merge_usage(files_usage: list[dict[str, Any]], harness: str, files: list[Path]) -> dict[str, Any]:
    by_model: dict[str, dict[str, int]] = {}
    for u in files_usage:
        for mid, vals in (u.get("by_model") or {}).items():
            b = by_model.setdefault(
                mid,
                {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0, "total": 0},
            )
            for k in b:
                b[k] += int(vals.get(k, 0) or 0)
    return {
        "harness": harness,
        "transcript": str(files[0]) if files else "",
        "files": [str(p) for p in files],
        "models": sorted(by_model),
        "by_model": by_model,
        "calls": sum(v["calls"] for v in by_model.values()),
        "input": sum(v["input"] for v in by_model.values()),
        "output": sum(v["output"] for v in by_model.values()),
        "cache_read": sum(v["cache_read"] for v in by_model.values()),
        "cache_write": sum(v["cache_write"] for v in by_model.values()),
        "reasoning": sum(v["reasoning"] for v in by_model.values()),
        "total": sum(v["total"] for v in by_model.values()),
    }


def _parse_ts(val: str | None) -> float | None:
    if not val:
        return None
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _discover_unbound_transcripts(
    harness: str,
    cwds: set[str],
    created_at: str | None,
    closed_at: str | None,
    *,
    claude_dir: Path | str | None = None,
    codex_dir: Path | str | None = None,
    used_paths: set[str],
) -> tuple[str | None, list[Path]]:
    """Best-effort read-only match by cwd + session time window when harness_session_ref is unbound."""
    kind = (harness or "").strip().lower()
    t_start = (_parse_ts(created_at) or 0.0) - 10.0
    t_end = (_parse_ts(closed_at) or datetime.now(timezone.utc).timestamp()) + 10.0

    if kind == "codex":
        home = _codex_dir(codex_dir)
        matches: list[tuple[float, str, Path]] = []
        for pattern in ("sessions/*/*/*", "archived_sessions"):
            for p in home.glob(f"{pattern}/rollout-*.jsonl"):
                if str(p.resolve()) in used_paths:
                    continue
                try:
                    with p.open(encoding="utf-8", errors="replace") as fh:
                        first_line = fh.readline()
                    rec = json.loads(first_line)
                    payload = rec.get("payload") if isinstance(rec, dict) else None
                    if not isinstance(payload, dict) or rec.get("type") != "session_meta":
                        continue
                    pcwd = str(Path(str(payload.get("cwd") or "")).resolve())
                    ts = _parse_ts(str(payload.get("timestamp") or rec.get("timestamp") or ""))
                    if pcwd in cwds and ts is not None and t_start <= ts <= t_end:
                        matches.append((ts, str(payload.get("id") or ""), p))
                except (OSError, ValueError):
                    continue
        if len(matches) == 1:
            return (matches[0][1] or None), [matches[0][2]]
        return None, []

    if kind == "claude":
        base = _claude_dir(claude_dir) / "projects"
        matches_c: list[tuple[float, str, Path]] = []
        for cwd_str in cwds:
            encoded = re.sub(r"[^A-Za-z0-9]", "-", cwd_str)
            p_dir = base / encoded
            if not p_dir.is_dir():
                continue
            for p in p_dir.glob("*.jsonl"):
                if str(p.resolve()) in used_paths:
                    continue
                try:
                    with p.open(encoding="utf-8", errors="replace") as fh:
                        first_ts: float | None = None
                        for _ in range(5):
                            ln = fh.readline()
                            if not ln:
                                break
                            rec = json.loads(ln)
                            if isinstance(rec, dict) and rec.get("timestamp"):
                                first_ts = _parse_ts(str(rec["timestamp"]))
                                break
                    if first_ts is not None and t_start <= first_ts <= t_end:
                        matches_c.append((first_ts, p.stem, p))
                except (OSError, ValueError):
                    continue
        if len(matches_c) == 1:
            sid, main_p = matches_c[0][1], matches_c[0][2]
            extra_dir = main_p.parent / sid
            extras = sorted(x for x in extra_dir.rglob("*.jsonl") if x.is_file()) if extra_dir.is_dir() else []
            return sid, [main_p, *extras]
        return None, []

    return None, []


def collect_run_usage(
    store: DocketStore,
    run_id: str,
    *,
    record: bool = False,
    state_dir: Path | str | None = None,
    claude_dir: Path | str | None = None,
    codex_dir: Path | str | None = None,
    agy_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Auto-discover live transcripts for sessions in run_id and aggregate usage."""
    with store.read_tx() as conn:
        run_row = conn.execute("SELECT repo_root FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        repo_root_str = str(Path(str(run_row["repo_root"])).resolve()) if (run_row and run_row["repo_root"]) else None
        rows = conn.execute(
            """
            SELECT * FROM sessions
            WHERE harness IS NOT NULL AND harness != ''
              AND (
                  (workflow_kind = 'run' AND workflow_id = ?)
                  OR (workflow_kind = 'discuss' AND workflow_id IN (
                      SELECT conversation_id FROM conversations WHERE run_id = ?
                  ))
                  OR (workflow_kind = 'spawn' AND workflow_id IN (
                      SELECT spawn_id FROM spawns WHERE run_id = ?
                  ))
              )
            ORDER BY created_at
            """,
            (run_id, run_id, run_id),
        ).fetchall()

    cwds = {str(store.project_root.resolve())}
    if repo_root_str:
        cwds.add(repo_root_str)

    sessions_out: list[dict[str, Any]] = []
    seen_refs: set[tuple[str, str]] = set()
    used_paths: set[str] = set()
    grand_total = 0

    for ses in rows:
        harness = str(ses["harness"]).lower()
        ref = str(ses["harness_session_ref"] or "").strip()
        if ref:
            key = (harness, ref)
            if key in seen_refs:
                continue
            seen_refs.add(key)
            files = discover_session_transcripts(
                harness, ref, claude_dir=claude_dir, codex_dir=codex_dir, agy_dir=agy_dir
            )
            reason = "transcript_not_found"
        else:
            fallback_ref, files = _discover_unbound_transcripts(
                harness,
                cwds,
                ses["created_at"],
                ses["closed_at"],
                claude_dir=claude_dir,
                codex_dir=codex_dir,
                used_paths=used_paths,
            )
            ref = fallback_ref or ""
            reason = "unbound_session"
        if not files:
            sessions_out.append(
                {
                    "session_id": ses["session_id"],
                    "workflow_kind": ses["workflow_kind"],
                    "role": ses["role"],
                    "harness": harness,
                    "harness_session_ref": ref or None,
                    "found": False,
                    "reason": reason,
                    "total": 0,
                }
            )
            continue
        for f in files:
            used_paths.add(str(f.resolve()))
        parsed = [parse_transcript_usage(harness, f) for f in files]
        merged = _merge_usage(parsed, harness, files)
        grand_total += int(merged["total"])
        if record:
            record_usage_feedback(
                merged,
                run_id=run_id,
                role=str(ses["role"]),
                session_id=str(ses["session_id"]),
                harness_session_ref=ref or None,
                state_dir=state_dir,
            )
        sessions_out.append(
            {
                "session_id": ses["session_id"],
                "workflow_kind": ses["workflow_kind"],
                "role": ses["role"],
                "harness_session_ref": ref or None,
                "found": True,
                **merged,
            }
        )

    return {
        "run_id": run_id,
        "sessions": sessions_out,
        "total": grand_total,
    }


def record_usage_feedback(
    usage: dict[str, Any],
    *,
    run_id: str = "",
    role: str = "",
    session_id: str = "",
    harness_session_ref: str | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    return append_feedback(
        {
            "origin": "usage",
            "run": run_id,
            "role": role,
            "session_id": session_id,
            "harness_session_ref": harness_session_ref,
            "harness": usage.get("harness"),
            "transcript": usage.get("transcript"),
            "by_model": usage.get("by_model") or {},
            "total": usage.get("total", 0),
        },
        state_dir=state_dir,
    )


def _atomic_exchange_dirs(staging: Path, dst: Path) -> bool:
    """Atomically swap staging and dst via Linux renameat2(RENAME_EXCHANGE); return True if swapped."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            return False
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        rc = int(fn(-100, os.fsencode(staging), -100, os.fsencode(dst), 2))
        if rc == 0:
            return True
        err = ctypes.get_errno()
        if err in {errno.ENOSYS, errno.EINVAL, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}:
            return False
        raise OSError(err, os.strerror(err), str(staging), None, str(dst))
    except AttributeError:
        return False


def _fsync_tree(root: Path) -> None:
    """Fsync staged files and directories before publishing."""
    for dirpath, _dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink() or not fp.is_file():
                continue
            fd = os.open(fp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        _fsync_dir(dp)


def _validate_sync_target_layout(
    dst: Path, files: list[str]
) -> tuple[list[str], list[tuple[str, str, int | None]], list[tuple[str, int | None]]]:
    """Validate dst has no nested symlinks or type conflicts on source paths and inventory target-only entries."""
    src_rel_set = set(files)
    src_dir_set: set[str] = set()
    for rel_str in files:
        parts = Path(rel_str).parts
        cur = dst
        acc_parts: list[str] = []
        for idx, part in enumerate(parts):
            cur = cur / part
            is_leaf = idx == len(parts) - 1
            if not is_leaf:
                acc_parts.append(part)
                src_dir_set.add("/".join(acc_parts))
            if cur.is_symlink():
                raise ValidationError(
                    "INVALID_SYNC_TARGET",
                    f"Sync target contains symlink at {cur.relative_to(dst).as_posix()}; refusing write through symlink.",
                )
            if is_leaf:
                if cur.is_dir():
                    raise ValidationError(
                        "INVALID_SYNC_TARGET",
                        f"Sync target has a directory where source expects file {rel_str}.",
                    )
            elif cur.exists() and not cur.is_dir():
                raise ValidationError(
                    "INVALID_SYNC_TARGET",
                    f"Sync target has non-directory component {cur.relative_to(dst).as_posix()}.",
                )

    preserved_files: list[str] = []
    preserved_symlinks: list[tuple[str, str, int | None]] = []
    preserved_empty_dirs: list[tuple[str, int | None]] = []
    for root_dir, dirnames, filenames in os.walk(dst, followlinks=False):
        root_path = Path(root_dir)
        kept_dirs: list[str] = []
        has_kept_entry = False
        for dname in sorted(dirnames):
            if dname in {"__pycache__", ".ruff_cache"}:
                continue
            dp = root_path / dname
            if dp.is_symlink():
                rel_posix = dp.relative_to(dst).as_posix()
                if rel_posix not in src_rel_set and rel_posix not in src_dir_set:
                    preserved_symlinks.append((rel_posix, os.readlink(dp), None))
                    has_kept_entry = True
                continue
            kept_dirs.append(dname)
            has_kept_entry = True
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            if fname.endswith(".pyc"):
                continue
            fp = root_path / fname
            rel_posix = fp.relative_to(dst).as_posix()
            if fp.is_symlink():
                if rel_posix not in src_rel_set and rel_posix not in src_dir_set:
                    preserved_symlinks.append((rel_posix, os.readlink(fp), None))
                    has_kept_entry = True
                continue
            if not fp.is_file():
                continue
            has_kept_entry = True
            if rel_posix not in src_rel_set:
                preserved_files.append(rel_posix)
        if root_path != dst and not has_kept_entry:
            rel_dir = root_path.relative_to(dst).as_posix()
            if rel_dir not in src_rel_set and rel_dir not in src_dir_set:
                preserved_empty_dirs.append((rel_dir, root_path.stat().st_mode & 0o777))
    return sorted(preserved_files), sorted(preserved_symlinks), sorted(preserved_empty_dirs)


def sync_skill(
    source_skill_dir: Path | str,
    target_dir: Path | str,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Dry-run or apply whole-tree skill replacement (atomic renameat2 on Linux, rollback-safe fallback elsewhere) preserving target-only entries."""
    raw_target = Path(target_dir)
    if raw_target.is_symlink():
        raise ValidationError("INVALID_SYNC_TARGET", f"Sync target {raw_target} cannot be a symlink.")
    src = Path(source_skill_dir).resolve()
    dst = raw_target.resolve()
    if not (src / "SKILL.md").is_file() or not (src / "bin" / "docket").is_file():
        raise ValidationError("INVALID_SKILL_SOURCE", f"{src} is missing SKILL.md or bin/docket.")
    if src == dst or src.is_relative_to(dst) or dst.is_relative_to(src):
        raise ValidationError(
            "INVALID_SYNC_TARGET",
            f"Sync target {dst} cannot equal, contain, or be inside source {src}.",
        )
    if dst.exists() and not ((dst / "SKILL.md").is_file() and (dst / "bin" / "docket").is_file()):
        raise ValidationError(
            "INVALID_SYNC_TARGET",
            f"Existing target {dst} does not contain SKILL.md and bin/docket; refusing overwrite.",
        )

    files: list[str] = []
    for item in sorted(src.rglob("*")):
        if "__pycache__" in item.parts or item.suffix == ".pyc" or ".ruff_cache" in item.parts:
            continue
        if item.is_file():
            files.append(str(item.relative_to(src)))

    if dst.exists():
        preserved_files, preserved_symlinks, preserved_empty_dirs = _validate_sync_target_layout(dst, files)
    else:
        preserved_files, preserved_symlinks, preserved_empty_dirs = [], [], []
    preserved = sorted(
        set(preserved_files) | {rel for rel, _, _ in preserved_symlinks} | {rel for rel, _ in preserved_empty_dirs}
    )

    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        staging = dst.parent / f".docket-sync-{new_id()}"
        backup: Path | None = None
        swapped = False
        restored = False
        try:
            shutil.copytree(
                src,
                staging,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".ruff_cache"),
            )
            for rel_posix in preserved_files:
                src_extra = dst / rel_posix
                dst_extra = staging / rel_posix
                dst_extra.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_extra, dst_extra)
                os.chmod(dst_extra, src_extra.stat().st_mode & 0o777)
            for rel_posix, link_target, _ in preserved_symlinks:
                dst_link = staging / rel_posix
                dst_link.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(link_target, dst_link)
            for rel_posix, d_mode in preserved_empty_dirs:
                dst_dir = staging / rel_posix
                dst_dir.mkdir(parents=True, exist_ok=True)
                if d_mode is not None:
                    os.chmod(dst_dir, d_mode)

            bin_dst = staging / "bin" / "docket"
            if bin_dst.is_file():
                os.chmod(bin_dst, 0o755)
            hooks_dir = staging / "hooks"
            if hooks_dir.is_dir():
                for sh_file in hooks_dir.glob("*.sh"):
                    os.chmod(sh_file, 0o755)
            smoke = subprocess.run(
                [str(bin_dst), "version", "--json"],
                cwd=str(staging),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if smoke.returncode != 0:
                raise ValidationError(
                    "INVALID_SKILL_SOURCE",
                    f"Staged skill smoke check failed: {smoke.stderr.strip() or smoke.stdout.strip()}",
                )
            _fsync_tree(staging)
            if not dst.exists():
                os.rename(staging, dst)
                swapped = True
            elif _atomic_exchange_dirs(staging, dst):
                swapped = True
            else:
                backup = dst.parent / f".docket-sync-bak-{new_id()}"
                os.replace(dst, backup)
                os.replace(staging, dst)
                swapped = True
            _fsync_dir(dst.parent)
        except BaseException:
            if backup is not None and backup.exists() and not dst.exists():
                try:
                    os.replace(backup, dst)
                    restored = True
                except OSError:
                    pass
            raise
        finally:
            if backup is not None and backup.exists() and (swapped or restored):
                shutil.rmtree(backup, ignore_errors=True)
            shutil.rmtree(staging, ignore_errors=True)

    return {
        "applied": bool(apply),
        "version": VERSION,
        "source": str(src),
        "target": str(dst),
        "file_count": len(files),
        "files": files,
        "preserved_target_only_files": preserved,
    }


def cleanup_run_artifacts(store: DocketStore, run_id: str) -> dict[str, Any]:
    """Remove temporary --checkout exports and run-scoped work directory for run_id."""
    return cleanup_run_workdirs(store.data_root, run_id)


# Docket renders these prompts into the planner pane; they arrive as user messages but never carry human authority.
_DOCKET_PROMPT_PREFIXES: tuple[str, ...] = (
    "# Docket Event",
    "# Correction Delta",
    "# Builder Task",
    "# Review",
    "# Pre-Code Critique",
)


def _is_docket_prompt(text: str) -> bool:
    body = re.sub(r"^\s*<pasted_content[^>]*>", "", text).lstrip()
    return body.startswith(_DOCKET_PROMPT_PREFIXES)


def _block_texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return []


def _ask_answers(rec: dict[str, Any]) -> list[str]:
    """The human's selected answers and notes from a Claude AskUserQuestion result (never the question text)."""
    result = rec.get("toolUseResult")
    answers = result.get("answers") if isinstance(result, dict) else None
    annotations = result.get("annotations") if isinstance(result, dict) else None
    if not isinstance(answers, dict) or not isinstance(annotations, (dict, type(None))):
        return []
    texts = [v for v in answers.values() if isinstance(v, str)]
    for note in (annotations or {}).values():
        if isinstance(note, dict) and isinstance(note.get("notes"), str):
            texts.append(note["notes"])
    return texts


def human_inputs(harness: str, path: Path | str) -> list[tuple[float, str]] | None:
    """Human-input messages (timestamp, text) of a Claude main transcript; None when unreadable or unrecognized.

    Only Claude records typed input apart from harness-injected text. Codex logs its own envelopes (shell
    output, internal context) as user input_text, so Codex, agy and OpenCode planners fail closed here.
    """
    if (harness or "").strip().lower() != "claude":
        return None
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    recognized = False
    ask_ids: set[str] = set()
    out: list[tuple[float, str]] = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # a partial trailing record while the harness is still writing
        if not isinstance(rec, dict):
            continue
        ts = _parse_ts(rec.get("timestamp"))
        msg = rec.get("message")
        if rec.get("type") not in {"user", "assistant"} or not isinstance(msg, dict):
            continue
        recognized = True
        if rec.get("isSidechain") or rec.get("isMeta"):
            continue
        content = msg.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if rec["type"] == "assistant":
            ask_ids.update(
                str(b.get("id")) for b in blocks if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion"
            )
            continue
        if any(b.get("type") == "tool_result" and str(b.get("tool_use_id")) in ask_ids and not b.get("is_error")
               for b in blocks):
            texts = _ask_answers(rec)
        else:
            texts = ["\n".join(_block_texts(content))]
        if ts is None:
            continue
        # Judged per logical message: a Docket-rendered prompt never contributes any of its blocks.
        out.extend((ts, t) for t in texts if t.strip() and not _is_docket_prompt(t))
    return out if recognized else None


def verify_human_instruction(harness: str, path: Path | str, instruction: str, after: str) -> bool:
    """True when instruction appears verbatim in a human message stamped strictly after the `after` second."""
    norm = " ".join((instruction or "").split())
    cutoff = _parse_ts(after)
    inputs = human_inputs(harness, path)
    if not norm or cutoff is None or inputs is None:
        return False
    return any(int(ts) > int(cutoff) and norm in " ".join(text.split()) for ts, text in inputs)


def main_transcript(harness: str, session_ref: str) -> Path | None:
    """The single main transcript file a planner's human input is read from (never subagent files)."""
    files = discover_session_transcripts(harness, session_ref)
    return files[0] if files and (harness or "").strip().lower() == "claude" else None
