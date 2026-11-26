"""Read-only transcript discovery, token usage parsing, skill sync, and cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

from .common import VERSION, cleanup_run_workdirs, ensure_private_dir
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
        extras = sorted(p for p in extra_dir.rglob("*") if p.is_file()) if extra_dir.is_dir() else []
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
    bucket["total"] += int(inp) + int(out) + int(cache_read) + int(cache_write)


def parse_transcript_usage(harness: str, transcript_path: Path | str) -> dict[str, Any]:
    """Parse token usage counters read-only from Claude, Codex, OpenCode, or agy logs."""
    path = Path(transcript_path).resolve()
    if not path.is_file():
        raise ValidationError("TRANSCRIPT_NOT_FOUND", f"Transcript file {path} not found.")

    clean_harness = (harness or "").strip().lower()
    by_model: dict[str, dict[str, int]] = {}
    last_codex_totals: dict[str, int] = {}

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

        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
            u = msg["usage"]
            _add_model_usage(
                by_model,
                str(msg.get("model") or obj.get("model") or clean_harness),
                inp=int(u.get("input_tokens", 0) or 0),
                out=int(u.get("output_tokens", 0) or 0),
                cache_read=int(u.get("cache_read_input_tokens", 0) or 0),
                cache_write=int(u.get("cache_creation_input_tokens", 0) or 0),
            )
            continue

        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        if payload.get("type") == "token_count" and isinstance(info.get("last_token_usage"), dict):
            u = info["last_token_usage"]
            model = str(info.get("model") or obj.get("model") or "codex")
            _add_model_usage(
                by_model,
                model,
                inp=int(u.get("input_tokens", 0) or 0),
                out=int(u.get("output_tokens", 0) or 0),
                cache_read=int(u.get("cached_input_tokens", 0) or 0),
                reasoning=int(u.get("reasoning_output_tokens", 0) or 0),
            )
            continue

        if payload.get("type") == "token_count" and isinstance(info.get("total_token_usage"), dict):
            tot = info["total_token_usage"]
            model = str(info.get("model") or obj.get("model") or "codex")
            last_codex_totals[model] = max(
                last_codex_totals.get(model, 0),
                int(tot.get("total_tokens", 0) or 0),
            )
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
            )

    for model, cumulative in last_codex_totals.items():
        if model not in by_model:
            _add_model_usage(by_model, model, inp=cumulative)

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
    """Auto-discover live transcripts for all sessions in run_id and aggregate usage."""
    with store.read_tx() as conn:
        rows = conn.execute(
            """
            SELECT * FROM sessions
            WHERE harness IS NOT NULL AND harness != ''
              AND harness_session_ref IS NOT NULL AND harness_session_ref != ''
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

    sessions_out: list[dict[str, Any]] = []
    seen_refs: set[tuple[str, str]] = set()
    grand_total = 0

    for ses in rows:
        harness = str(ses["harness"]).lower()
        ref = str(ses["harness_session_ref"])
        key = (harness, ref)
        if key in seen_refs:
            continue
        seen_refs.add(key)
        files = discover_session_transcripts(
            harness, ref, claude_dir=claude_dir, codex_dir=codex_dir, agy_dir=agy_dir
        )
        if not files:
            sessions_out.append(
                {
                    "session_id": ses["session_id"],
                    "workflow_kind": ses["workflow_kind"],
                    "role": ses["role"],
                    "harness": harness,
                    "harness_session_ref": ref,
                    "found": False,
                    "total": 0,
                }
            )
            continue
        parsed = [parse_transcript_usage(harness, f) for f in files]
        merged = _merge_usage(parsed, harness, files)
        grand_total += int(merged["total"])
        if record:
            record_usage_feedback(merged, run_id=run_id, role=str(ses["role"]), state_dir=state_dir)
        sessions_out.append(
            {
                "session_id": ses["session_id"],
                "workflow_kind": ses["workflow_kind"],
                "role": ses["role"],
                "harness_session_ref": ref,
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
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    return append_feedback(
        {
            "origin": "usage",
            "run": run_id,
            "role": role,
            "harness": usage.get("harness"),
            "transcript": usage.get("transcript"),
            "by_model": usage.get("by_model") or {},
            "total": usage.get("total", 0),
        },
        state_dir=state_dir,
    )


def sync_skill(
    source_skill_dir: Path | str,
    target_dir: Path | str,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Dry-run or apply explicit rsync-equivalent copy excluding __pycache__ and *.pyc."""
    src = Path(source_skill_dir).resolve()
    dst = Path(target_dir).resolve()
    if not (src / "SKILL.md").is_file() or not (src / "bin" / "docket").is_file():
        raise ValidationError("INVALID_SKILL_SOURCE", f"{src} is missing SKILL.md or bin/docket.")
    if src == dst:
        raise ValidationError("INVALID_SYNC_TARGET", "Source and target skill directories match.")

    files: list[str] = []
    for item in sorted(src.rglob("*")):
        if "__pycache__" in item.parts or item.suffix == ".pyc" or ".ruff_cache" in item.parts:
            continue
        if item.is_file():
            files.append(str(item.relative_to(src)))

    if apply:
        if dst.exists():
            shutil.rmtree(dst)
        ensure_private_dir(dst.parent)
        shutil.copytree(
            src,
            dst,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".ruff_cache"),
        )
        bin_dst = dst / "bin" / "docket"
        if bin_dst.is_file():
            os.chmod(bin_dst, 0o755)

    return {
        "applied": bool(apply),
        "version": VERSION,
        "source": str(src),
        "target": str(dst),
        "file_count": len(files),
        "files": files,
    }


def cleanup_run_artifacts(store: DocketStore, run_id: str) -> dict[str, Any]:
    """Remove temporary --checkout exports and run-scoped work directory for run_id."""
    return cleanup_run_workdirs(store.data_root, run_id)
