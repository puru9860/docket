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
SCHEMA_VERSION = 3
CHECKOUT_OWNER_FILE = ".docket-checkout-owner.json"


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


def _fsync_dir(path: Path) -> None:
    dir_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def ensure_private_dir(path: Path) -> Path:
    """Create path and any missing parents, enforcing 0o700 and durability on new dirs."""
    resolved = Path(path)
    missing: list[Path] = []
    cur = resolved
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    resolved.mkdir(parents=True, exist_ok=True)
    for d in reversed(missing):
        if d == resolved or resolved.is_relative_to(d):
            os.chmod(d, 0o700)
        if d.parent.exists():
            _fsync_dir(d.parent)
    os.chmod(resolved, 0o700)
    return resolved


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
    _fsync_dir(path.parent)


def _remove_dir_tree(target: Path, errors: list[str]) -> bool:
    if not target.exists():
        return False
    def _on_error(_fn: Any, p: str, exc_info: Any) -> None:
        errors.append(f"{p}: {exc_info[1]}")

    shutil.rmtree(target, onerror=_on_error)
    return not target.exists()


def cleanup_run_workdirs(data_root: Path, run_id: str) -> dict[str, Any]:
    """Remove owned --checkout exports and run-scoped work directory for run_id only."""
    errors: list[str] = []
    checkouts_root = data_root / "checkouts"
    work_root = data_root / "work"
    removed_checkout = False

    if checkouts_root.is_symlink():
        errors.append(f"{checkouts_root}: symlinked checkouts root skipped")
    else:
        chk_dir = checkouts_root / run_id
        if chk_dir.is_symlink():
            errors.append(f"{chk_dir}: symlinked run checkout directory skipped")
        elif chk_dir.is_dir():
            for child in sorted(chk_dir.iterdir()):
                if child.is_symlink() or not child.is_dir():
                    continue
                marker = child / CHECKOUT_OWNER_FILE
                if marker.is_file() and not marker.is_symlink():
                    if _remove_dir_tree(child, errors):
                        removed_checkout = True
            try:
                if not any(chk_dir.iterdir()):
                    chk_dir.rmdir()
                    removed_checkout = True
            except OSError:
                pass

    removed_work = False
    if work_root.is_symlink():
        errors.append(f"{work_root}: symlinked work root skipped")
    else:
        run_work_dir = work_root / run_id
        if run_work_dir.is_symlink():
            errors.append(f"{run_work_dir}: symlinked run work directory skipped")
        else:
            removed_work = _remove_dir_tree(run_work_dir, errors)

    return {
        "run_id": run_id,
        "removed_checkout": removed_checkout,
        "removed_work": removed_work,
        "errors": errors,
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

