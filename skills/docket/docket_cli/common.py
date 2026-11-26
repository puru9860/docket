"""Shared stdlib-only primitives for Docket V2."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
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
    """Remove temporary --checkout exports and stale work entries for run_id."""
    removed_checkout = False
    chk_dir = data_root / "checkouts" / run_id
    if chk_dir.exists():
        shutil.rmtree(chk_dir, ignore_errors=True)
        removed_checkout = True

    work_dir = data_root / "work"
    removed_work = 0
    if work_dir.is_dir():
        for entry in list(work_dir.iterdir()):
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed_work += 1

    return {
        "run_id": run_id,
        "removed_checkout": removed_checkout,
        "removed_work_entries": removed_work,
    }
