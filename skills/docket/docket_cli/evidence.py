"""Private-index Git capture, diffing, and isolated checkout export for Docket V2."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from .common import ensure_private_dir, new_id, utc_now
from .errors import StorageError, ValidationError
from .storage import DocketStore

GIT_FIXED_CONFIG: tuple[str, ...] = (
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.submodule=short",
    "-c", "core.quotePath=false",
    "-c", "color.ui=false",
)

GIT_CALLER_ENV: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)

READONLY_DEP_DIRS: tuple[str, ...] = ("node_modules", ".venv", "venv")


def git_env() -> dict[str, str]:
    """Return environment stripped of caller Git overrides and safe against index locking."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in GIT_CALLER_ENV and not re.fullmatch(r"GIT_CONFIG_(KEY|VALUE)_\d+", k)
    }
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run_git(
    cwd: Path | str,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: int = 120,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        ["git", *GIT_FIXED_CONFIG, *args],
        cwd=str(cwd),
        env=env if env is not None else git_env(),
        capture_output=True,
        text=text,
        encoding="utf-8" if text else None,
        errors="surrogateescape" if text else None,
        timeout=timeout,
    )


def inspect_repo(repo_root: Path | str) -> dict[str, str]:
    """Resolve and validate a Git checkout without mutating it."""
    candidate = Path(repo_root).resolve()
    if not candidate.is_dir():
        raise ValidationError("NOT_A_GIT_REPO", f"Repository path {candidate} does not exist.")

    res = _run_git(
        candidate,
        "rev-parse",
        "--show-toplevel",
        "--git-dir",
        "--git-common-dir",
        timeout=15,
    )
    if res.returncode != 0:
        raise ValidationError(
            "NOT_A_GIT_REPO",
            f"{candidate} is not a Git repository: {res.stderr.strip()}",
        )
    lines = res.stdout.splitlines()
    if len(lines) < 3:
        raise ValidationError("NOT_A_GIT_REPO", f"Unexpected rev-parse output for {candidate}.")

    toplevel = Path(lines[0]).resolve()
    raw_git_dir = Path(lines[1])
    git_dir = (raw_git_dir if raw_git_dir.is_absolute() else candidate / raw_git_dir).resolve()
    raw_common_dir = Path(lines[2])
    common_dir = (
        raw_common_dir if raw_common_dir.is_absolute() else candidate / raw_common_dir
    ).resolve()

    sym = _run_git(toplevel, "symbolic-ref", "--short", "HEAD", timeout=10)
    if sym.returncode == 0 and sym.stdout.strip():
        branch = sym.stdout.strip()
    else:
        abbr = _run_git(toplevel, "rev-parse", "--abbrev-ref", "HEAD", timeout=10)
        branch = abbr.stdout.strip() if abbr.returncode == 0 else ""

    head_res = _run_git(toplevel, "rev-parse", "--verify", "HEAD", timeout=10)
    head = head_res.stdout.strip() if head_res.returncode == 0 else ""

    empty_res = _run_git(toplevel, "hash-object", "-t", "tree", os.devnull, timeout=10)
    empty_tree = empty_res.stdout.strip() if empty_res.returncode == 0 else ""

    return {
        "path": str(toplevel),
        "git_dir": str(git_dir),
        "common_dir": str(common_dir),
        "branch": branch,
        "head": head,
        "empty_tree": empty_tree,
    }


def private_git_env(
    store: DocketStore, repo_info: dict[str, str], index_path: Path
) -> dict[str, str]:
    """Build a Git environment writing only to Docket's private index and object store."""
    objects_dir = ensure_private_dir(store.git_objects_dir)
    ensure_private_dir(objects_dir / "info")
    ensure_private_dir(objects_dir / "pack")
    ensure_private_dir(index_path.parent)

    alternates: list[str] = []
    for base in (repo_info["common_dir"], repo_info["git_dir"]):
        obj = str((Path(base) / "objects").resolve())
        if obj not in alternates and Path(obj).is_dir():
            alternates.append(obj)

    env = git_env()
    env["GIT_DIR"] = repo_info["git_dir"]
    env["GIT_WORK_TREE"] = repo_info["path"]
    env["GIT_INDEX_FILE"] = str(index_path)
    env["GIT_OBJECT_DIRECTORY"] = str(objects_dir)
    if alternates:
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(alternates)
    return env


def _work_index_path(
    store: DocketStore, prefix: str = "idx", *, scope: str | None = None
) -> Path:
    base = store.data_root / "work"
    if scope:
        base = base / scope
    work_dir = ensure_private_dir(base)
    return work_dir / f"{prefix}-{new_id()}"


def capture_tree(
    store: DocketStore, repo_root: Path | str, *, scope: str | None = None
) -> dict[str, Any]:
    """Capture the entire working tree into Docket's private object store cleanly."""
    repo_info = inspect_repo(repo_root)
    repo_path = Path(repo_info["path"])
    index_path = _work_index_path(store, "cap", scope=scope)
    env = private_git_env(store, repo_info, index_path)

    try:
        r_empty = _run_git(repo_path, "read-tree", "--empty", env=env)
        if r_empty.returncode != 0:
            raise StorageError("GIT_CAPTURE_FAILED", f"read-tree failed: {r_empty.stderr.strip()}")

        r_add = _run_git(repo_path, "add", "--all", "--", ".", env=env, timeout=180)
        if r_add.returncode != 0:
            raise StorageError("GIT_CAPTURE_FAILED", f"git add failed: {r_add.stderr.strip()}")

        # Never capture Docket's own .docket state directories as candidate/baseline code.
        for candidate_docket in (store.project_root / ".docket", repo_path / ".docket"):
            try:
                rel = os.path.relpath(candidate_docket.resolve(), repo_path)
            except ValueError:
                continue
            if rel != os.curdir and not rel.startswith(os.pardir):
                rel_posix = rel.replace(os.sep, "/")
                _run_git(
                    repo_path,
                    "rm",
                    "-r",
                    "--cached",
                    "--ignore-unmatch",
                    "-f",
                    "--",
                    rel_posix,
                    env=env,
                )

        r_write = _run_git(repo_path, "write-tree", env=env)
        if r_write.returncode != 0:
            raise StorageError("GIT_CAPTURE_FAILED", f"write-tree failed: {r_write.stderr.strip()}")
        tree_sha = r_write.stdout.strip()
        if not tree_sha:
            raise StorageError("GIT_CAPTURE_FAILED", "git write-tree returned an empty SHA.")

        return {
            "tree_sha": tree_sha,
            "head": repo_info["head"],
            "branch": repo_info["branch"],
            "path": repo_info["path"],
            "git_dir": repo_info["git_dir"],
            "common_dir": repo_info["common_dir"],
            "captured_at": utc_now(),
        }
    finally:
        index_path.unlink(missing_ok=True)


def diff_trees(
    store: DocketStore,
    repo_info: dict[str, str],
    baseline_tree: str,
    candidate_tree: str,
    *,
    scope: str | None = None,
) -> dict[str, Any]:
    """Compute diff text and sorted changed paths between two private-store trees."""
    repo_path = Path(repo_info["path"])
    index_path = _work_index_path(store, "diff", scope=scope)
    env = private_git_env(store, repo_info, index_path)
    try:
        r_diff = _run_git(
            repo_path,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--binary",
            baseline_tree,
            candidate_tree,
            env=env,
            timeout=180,
        )
        if r_diff.returncode != 0:
            raise StorageError("GIT_DIFF_FAILED", f"git diff failed: {r_diff.stderr.strip()}")

        r_names = _run_git(
            repo_path,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "-z",
            baseline_tree,
            candidate_tree,
            env=env,
            text=False,
        )
        if r_names.returncode != 0:
            stderr_msg = r_names.stderr.decode("utf-8", errors="replace").strip()
            raise StorageError("GIT_DIFF_FAILED", f"git diff --name-only failed: {stderr_msg}")

        changed_paths = sorted(
            part.decode("utf-8", errors="surrogateescape")
            for part in r_names.stdout.split(b"\0")
            if part
        )
        return {
            "diff_text": r_diff.stdout,
            "changed_paths": changed_paths,
        }
    finally:
        index_path.unlink(missing_ok=True)


def export_checkout(
    store: DocketStore,
    repo_info: dict[str, str],
    tree_sha: str,
    dest_dir: Path,
    *,
    symlink_deps: bool = True,
    scope: str | None = None,
) -> Path:
    """Materialize an isolated clean checkout of tree_sha into dest_dir."""
    repo_path = Path(repo_info["path"]).resolve()
    target = Path(dest_dir).resolve()
    if target == repo_path:
        raise ValidationError("INVALID_CHECKOUT_DEST", "Cannot export checkout over source repository.")
    if target.exists():
        shutil.rmtree(target)
    ensure_private_dir(target.parent)
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)

    index_path = _work_index_path(store, "exp", scope=scope)
    env = private_git_env(store, repo_info, index_path)
    try:
        r_read = _run_git(repo_path, "read-tree", tree_sha, env=env)
        if r_read.returncode != 0:
            raise StorageError(
                "GIT_EXPORT_FAILED",
                f"git read-tree {tree_sha} failed: {r_read.stderr.strip()}",
            )
        prefix = str(target)
        if not prefix.endswith(os.sep):
            prefix += os.sep
        r_chk = _run_git(repo_path, "checkout-index", "-a", "-f", f"--prefix={prefix}", env=env)
        if r_chk.returncode != 0:
            raise StorageError(
                "GIT_EXPORT_FAILED",
                f"git checkout-index failed: {r_chk.stderr.strip()}",
            )
    finally:
        index_path.unlink(missing_ok=True)

    if symlink_deps:
        for dep_name in READONLY_DEP_DIRS:
            src_dep = repo_path / dep_name
            dst_dep = target / dep_name
            if not src_dep.is_dir() or dst_dep.exists() or dst_dep.is_symlink():
                continue
            resolved_src = src_dep.resolve()
            try:
                resolved_src.relative_to(repo_path)
            except ValueError:
                continue
            dst_dep.symlink_to(resolved_src)

    return target
