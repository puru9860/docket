"""Shared stdlib-only primitives for Docket V2."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
from typing import Any, Iterator

VERSION = "2.0.0-dev"
SCHEMA_VERSION = 3
CHECKOUT_OWNER_FILE = ".docket-checkout-owner.json"
CHECKOUT_NONCE_RELPATH = Path(".docket") / ".checkout-owner.json"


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


@contextmanager
def run_workdir_lock(data_root: Path, run_id: str) -> Iterator[None]:
    """Serialize managed checkout publication and run cleanup per run_id."""
    if data_root.is_symlink():
        yield
        return
    lock_dir = data_root / "work"
    if lock_dir.is_symlink():
        yield
        return
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f".run-{re.sub(r'[^A-Za-z0-9_.-]', '_', run_id)}.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def verify_managed_checkout_identity(
    target: Path,
    rec: dict[str, Any] | None,
    *,
    expected_run_id: str | None = None,
    expected_name: str | None = None,
) -> bool:
    """Verify target matches DB-recorded (dev, ino) AND non-symlink per-export nonce file."""
    if not isinstance(rec, dict):
        return False
    raw_dev = rec.get("dev")
    raw_ino = rec.get("ino")
    if isinstance(raw_dev, bool) or isinstance(raw_ino, bool) or not isinstance(raw_dev, int) or not isinstance(raw_ino, int):
        return False
    raw_expected_nonce = rec.get("nonce")
    if not isinstance(raw_expected_nonce, str):
        return False
    expected_nonce = raw_expected_nonce.strip()
    if not expected_nonce or not expected_nonce.isascii() or target.is_symlink() or not target.is_dir():
        return False
    try:
        st = os.lstat(target)
    except OSError:
        return False
    if (st.st_dev, st.st_ino) != (raw_dev, raw_ino):
        return False
    marker = target / CHECKOUT_NONCE_RELPATH
    if marker.parent.is_symlink() or not marker.parent.is_dir():
        return False
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        m_st = os.lstat(marker)
        if m_st.st_size > 4096:
            return False
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("docket_managed") is not True:
        return False
    want_name = expected_name if expected_name is not None else target.name
    if not isinstance(data.get("name"), str) or data.get("name") != want_name:
        return False
    if expected_run_id is not None and (not isinstance(data.get("run_id"), str) or data.get("run_id") != expected_run_id):
        return False
    raw_nonce = data.get("nonce")
    if not isinstance(raw_nonce, str) or not raw_nonce or not raw_nonce.isascii():
        return False
    return hmac.compare_digest(raw_nonce, expected_nonce)


def _remove_dir_tree(target: Path, errors: list[str]) -> bool:
    if not target.exists():
        return False
    def _on_error(_fn: Any, p: str, exc_info: Any) -> None:
        errors.append(f"{p}: {exc_info[1]}")

    shutil.rmtree(target, onerror=_on_error)
    return not target.exists()


def cleanup_run_workdirs(
    data_root: Path,
    run_id: str,
    *,
    managed_records: dict[str, dict[str, Any]] | None = None,
    load_managed_records: Any = None,
) -> dict[str, Any]:
    """Remove Docket-owned managed checkout exports (move-then-validate under lock) and run work dir."""
    errors: list[str] = []
    removed_managed_names: list[str] = []
    removed_checkout = False
    removed_work = False

    with run_workdir_lock(data_root, run_id):
        records = load_managed_records() if load_managed_records is not None else (managed_records or {})
        checkouts_root = data_root / "checkouts"
        work_root = data_root / "work"

        if checkouts_root.is_symlink():
            errors.append(f"{checkouts_root}: symlinked checkouts root skipped")
        else:
            chk_dir = checkouts_root / run_id
            if chk_dir.is_symlink():
                errors.append(f"{chk_dir}: symlinked run checkout directory skipped")
            elif chk_dir.is_dir():
                for child in sorted(chk_dir.iterdir()):
                    if child.is_symlink():
                        continue
                    if child.name.startswith((".docket-rm-", ".docket-bak-", ".docket-exp-")):
                        errors.append(
                            f"{child}: leftover temporary directory from interrupted cleanup/export; inspect and remove manually"
                        )
                        continue
                    if child.is_file() and child.name.startswith(".") and child.name.endswith(".docket-owner"):
                        # Remove orphaned legacy v2-r2 sibling markers whose checkout dir is gone.
                        target_name = child.name[1 : -len(".docket-owner")]
                        if target_name and not (chk_dir / target_name).exists():
                            try:
                                child.unlink()
                                removed_checkout = True
                            except OSError as exc:
                                errors.append(f"{child}: {exc}")
                        continue
                    if not child.is_dir():
                        continue
                    rec = records.get(child.name)
                    if not isinstance(rec, dict) or not isinstance(rec.get("nonce"), str) or not str(rec.get("nonce") or "").strip():
                        continue
                    quarantine = chk_dir / f".docket-rm-{new_id()}"
                    try:
                        os.rename(child, quarantine)
                    except OSError as exc:
                        errors.append(f"{child}: rename before validation failed: {exc}")
                        continue
                    if not verify_managed_checkout_identity(
                        quarantine, rec, expected_run_id=run_id, expected_name=child.name
                    ):
                        try:
                            os.rename(quarantine, child)
                        except OSError as exc:
                            errors.append(
                                f"{child}: ownership check failed after move; preserved directory at {quarantine}: {exc}"
                            )
                        continue
                    if _remove_dir_tree(quarantine, errors):
                        removed_checkout = True
                        removed_managed_names.append(child.name)
                try:
                    if not any(chk_dir.iterdir()):
                        chk_dir.rmdir()
                        removed_checkout = True
                except OSError:
                    pass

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
        "removed_managed_names": removed_managed_names,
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

