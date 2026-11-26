"""Shared stdlib-only primitives for Docket V2."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
from typing import Any

VERSION = "2.0.0-dev"
SCHEMA_VERSION = 1


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp with second precision and Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(obj: Any) -> str:
    """Serialize obj deterministically with sorted keys and compact separators."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_json(obj: Any) -> str:
    """Return the lowercase hex SHA-256 digest of canonical JSON for obj."""
    return sha256_bytes(canonical_json(obj).encode("utf-8"))


def new_id(prefix: str = "") -> str:
    """Generate a random hex identifier with an optional prefix."""
    token = secrets.token_hex(8)
    if prefix:
        return f"{prefix}_{token}"
    return secrets.token_hex(12)


def ensure_private_dir(path: Path) -> Path:
    """Create path and any missing parents, enforcing 0o700 on path."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write data to path atomically via a fsynced temp file and os.replace."""
    ensure_private_dir(path.parent)
    tmp_name = f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    tmp_path = path.parent / tmp_name
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.fchmod(fd, mode)
    except BaseException:
        os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    else:
        os.close(fd)

    os.replace(tmp_path, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def cleanup_run_workdirs(data_root: Path, run_id: str) -> dict[str, Any]:
    """Remove temporary --checkout exports and run-scoped work directory for run_id only."""
    removed_checkout = False
    chk_dir = data_root / "checkouts" / run_id
    if chk_dir.exists():
        shutil.rmtree(chk_dir, ignore_errors=True)
        removed_checkout = True

    removed_work = False
    run_work_dir = data_root / "work" / run_id
    if run_work_dir.exists():
        shutil.rmtree(run_work_dir, ignore_errors=True)
        removed_work = True

    return {
        "run_id": run_id,
        "removed_checkout": removed_checkout,
        "removed_work": removed_work,
    }


_HERDR_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def normalize_herdr_name(raw_name: str) -> str:
    """Normalize a logical agent name into a valid Herdr identifier."""
    candidate = str(raw_name or "").strip()
    if _HERDR_NAME_RE.fullmatch(candidate):
        return candidate
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", candidate.lower()).strip("-_")
    if not cleaned:
        cleaned = "agent"
    if not cleaned[0].isalpha():
        cleaned = f"a-{cleaned}"
    if len(cleaned) <= 32 and _HERDR_NAME_RE.fullmatch(cleaned):
        return cleaned
    suffix = sha256_bytes(candidate.encode("utf-8"))[:6]
    prefix = cleaned[: 32 - 1 - len(suffix)].rstrip("-_") or "agent"
    return f"{prefix}-{suffix}"

