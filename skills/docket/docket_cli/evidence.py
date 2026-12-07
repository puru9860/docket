"""Private-index Git capture, diffing, and isolated checkout export for Docket V2."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
from typing import Any

from .common import (
    CHECKOUT_NONCE_RELPATH,
    atomic_write_bytes,
    canonical_json,
    cmd_tokens,
    ensure_private_dir,
    new_id,
    run_workdir_lock,
    safe_remove_verified_dir,
    utc_now,
    verify_managed_checkout_identity,
)
from .errors import ConflictError, StorageError, ValidationError
from .storage import DocketStore

GIT_FIXED_CONFIG: tuple[str, ...] = (
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.submodule=short",
    "-c", "core.quotePath=false",
    "-c", "color.ui=false",
    "-c", "core.splitIndex=false",
    "-c", "core.fsmonitor=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.autocrlf=false",
    "-c", "filter.lfs.process=",
    "-c", "filter.lfs.clean=",
    "-c", "filter.lfs.smudge=",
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

# Cooperative same-UID dependency directory symlinks (node_modules, .venv, venv).
SHARED_DEP_DIRS: tuple[str, ...] = ("node_modules", ".venv", "venv")
READONLY_DEP_DIRS: tuple[str, ...] = SHARED_DEP_DIRS


def _resolve_effective_excludes_file(repo_path: Path, repo_env: dict[str, str]) -> str | None:
    """Resolve user/included global gitignore only when the repo itself does not set core.excludesFile."""
    local_res = _run_git(
        repo_path,
        "config",
        "--includes",
        "--path",
        "--null",
        "--get",
        "core.excludesFile",
        env=repo_env,
        timeout=5,
    )
    if local_res.returncode not in (0, 1):
        raise StorageError(
            "GIT_CONFIG_FAILED",
            f"git config core.excludesFile failed: {local_res.stderr.strip()}",
        )
    if local_res.returncode == 0 and local_res.stdout.rstrip("\x00"):
        return None

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in GIT_CALLER_ENV and not re.fullmatch(r"GIT_CONFIG_(KEY|VALUE)_\d+", k)
    }
    try:
        res = subprocess.run(
            ["git", "config", "--includes", "--path", "--null", "--get", "core.excludesFile"],
            cwd=str(repo_path),
            env=clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        raise StorageError("GIT_TIMEOUT", f"git config global excludes timed out: {exc}") from exc
    except OSError as exc:
        raise StorageError("GIT_CONFIG_FAILED", f"git config global excludes failed: {exc}") from exc
    if res.returncode not in (0, 1):
        raise StorageError(
            "GIT_CONFIG_FAILED",
            f"git config global core.excludesFile failed: {res.stderr.strip()}",
        )
    val = res.stdout.rstrip("\x00")
    if res.returncode == 0 and val:
        return val
    home_dir = Path(clean_env.get("HOME") or str(Path.home())).resolve()
    xdg_base = Path(clean_env.get("XDG_CONFIG_HOME") or (home_dir / ".config")).expanduser()
    xdg_ignore = xdg_base / "git" / "ignore"
    if xdg_ignore.is_file():
        return str(xdg_ignore)
    return None


def git_env() -> dict[str, str]:
    """Return environment stripped of caller Git overrides and safe against index locking."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in GIT_CALLER_ENV and not re.fullmatch(r"GIT_CONFIG_(KEY|VALUE)_\d+", k)
    }
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


def _run_git(
    cwd: Path | str,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: int = 120,
    text: bool = True,
    input_data: bytes | str | None = None,
    extra_config: tuple[str, ...] | list[str] = (),
) -> subprocess.CompletedProcess[Any]:
    try:
        return subprocess.run(
            ["git", *GIT_FIXED_CONFIG, *extra_config, *args],
            cwd=str(cwd),
            env=env if env is not None else git_env(),
            input=input_data,
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="surrogateescape" if text else None,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        sub = args[0] if args else "git"
        raise StorageError("GIT_TIMEOUT", f"git {sub} timed out after {timeout}s.") from exc
    except OSError as exc:
        raise StorageError("GIT_EXEC_FAILED", f"Failed executing git: {exc}") from exc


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


def _docket_exclude_paths(store: DocketStore, repo_path: Path) -> tuple[list[str], list[str]]:
    rel_dirs: list[str] = []
    pathspecs: list[str] = []
    for candidate_docket in (store.project_root / ".docket", repo_path / ".docket"):
        try:
            rel = os.path.relpath(candidate_docket.resolve(), repo_path)
        except ValueError:
            continue
        if rel != os.curdir and not rel.startswith(os.pardir):
            rel_posix = rel.replace(os.sep, "/")
            if rel_posix not in rel_dirs:
                rel_dirs.append(rel_posix)
                pathspecs.append(f":(exclude){rel_posix}")
    return rel_dirs, pathspecs


def _read_index_stage(repo_path: Path, env: dict[str, str]) -> dict[str, tuple[str, str]]:
    res = _run_git(repo_path, "ls-files", "--stage", "-z", env=env, text=False)
    if res.returncode != 0:
        return {}
    entries: dict[str, tuple[str, str]] = {}
    for rec in res.stdout.split(b"\0"):
        if not rec or b"\t" not in rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) < 3:
            continue
        entries[raw_path.decode("utf-8", errors="surrogateescape")] = (parts[0], parts[1])
    return entries


def _read_head_modes(repo_path: Path, head: str, env: dict[str, str]) -> dict[str, str]:
    if not head:
        return {}
    res = _run_git(repo_path, "ls-tree", "-r", "-z", head, env=env, text=False)
    if res.returncode != 0:
        return {}
    modes: dict[str, str] = {}
    for rec in res.stdout.split(b"\0"):
        if not rec or b"\t" not in rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) >= 1:
            modes[raw_path.decode("utf-8", errors="surrogateescape")] = parts[0]
    return modes


def _materialize_tree_closure(
    store: DocketStore, repo_path: Path, tree_sha: str, env_with_alt: dict[str, str]
) -> None:
    """Copy any objects reachable from tree_sha into store.git_objects_dir without alternates."""
    r_objs = _run_git(repo_path, "rev-list", "--objects", tree_sha, env=env_with_alt, text=False)
    if r_objs.returncode != 0:
        err = r_objs.stderr.decode("utf-8", errors="replace").strip()
        raise StorageError("GIT_CAPTURE_FAILED", f"git rev-list failed: {err}")

    shas: list[bytes] = []
    seen: set[bytes] = set()
    for line in r_objs.stdout.splitlines():
        oid = line.split(b" ", 1)[0].strip()
        if oid and oid not in seen:
            seen.add(oid)
            shas.append(oid)
    if not shas:
        return

    env_local = {k: v for k, v in env_with_alt.items() if k != "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    r_check = _run_git(
        repo_path,
        "cat-file",
        "--batch-check=%(objectname)",
        env=env_local,
        text=False,
        input_data=b"\n".join(shas) + b"\n",
    )
    missing: list[bytes] = []
    for raw_line in r_check.stdout.splitlines():
        if raw_line.endswith(b" missing"):
            missing.append(raw_line.split(b" ", 1)[0])
    if not missing:
        return

    pack_prefix = store.git_objects_dir / "pack" / f"docket-{new_id()}"
    r_pack = _run_git(
        repo_path,
        "pack-objects",
        "--quiet",
        str(pack_prefix),
        env=env_with_alt,
        text=False,
        input_data=b"\n".join(missing) + b"\n",
    )
    if r_pack.returncode != 0:
        err = r_pack.stderr.decode("utf-8", errors="replace").strip()
        raise StorageError("GIT_CAPTURE_FAILED", f"git pack-objects failed: {err}")

    r_verify = _run_git(repo_path, "rev-list", "--objects", tree_sha, env=env_local, text=False)
    if r_verify.returncode != 0:
        err = r_verify.stderr.decode("utf-8", errors="replace").strip()
        raise StorageError("GIT_CAPTURE_FAILED", f"self-contained object check failed: {err}")


_ATTR_FILTER_RE = re.compile(r"(?:^|\s)filter=([A-Za-z0-9_.-]+)")


def _repo_filter_disable_args(repo_path: Path, env: dict[str, str], *, git_dir: str | None = None) -> list[str]:
    """Disable filter.<name>.* clean/smudge/process/required config across local/included/worktree configs and attributes."""
    seen_kv: dict[str, str] = {}
    r = _run_git(
        repo_path,
        "config",
        "--includes",
        "--name-only",
        "--get-regexp",
        r"^filter\.",
        env=env,
    )
    if r.returncode == 0 and r.stdout:
        for raw_key in r.stdout.splitlines():
            key = raw_key.strip()
            if not key:
                continue
            lower = key.lower()
            if lower.endswith(".required"):
                seen_kv[key] = "false"
            elif lower.endswith((".clean", ".smudge", ".process")):
                seen_kv[key] = ""

    attr_files = [repo_path / ".gitattributes"]
    if git_dir:
        attr_files.append(Path(git_dir) / "info" / "attributes")
    else:
        attr_files.append(repo_path / ".git" / "info" / "attributes")
    for af in attr_files:
        if not af.is_file():
            continue
        try:
            text = af.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for m in _ATTR_FILTER_RE.finditer(stripped):
                fname = m.group(1)
                if fname == "lfs":
                    continue
                seen_kv.setdefault(f"filter.{fname}.clean", "")
                seen_kv.setdefault(f"filter.{fname}.smudge", "")
                seen_kv.setdefault(f"filter.{fname}.process", "")
                seen_kv.setdefault(f"filter.{fname}.required", "false")

    args: list[str] = []
    for k, v in sorted(seen_kv.items()):
        args.extend(["-c", f"{k}={v}"])
    return args


def resolve_and_materialize_tree(
    store: DocketStore,
    repo_info: dict[str, str],
    tree_ref: str,
    *,
    scope: str | None = None,
) -> str:
    """Resolve tree_ref to an immutable Git tree SHA and ensure its closure lives in Docket's store."""
    clean_ref = (tree_ref or "").strip()
    if not clean_ref or clean_ref.startswith("-"):
        raise ValidationError("INVALID_CANDIDATE_TREE", f"Invalid candidate tree reference {tree_ref!r}.")
    repo_path = Path(repo_info["path"])
    index_path = _work_index_path(store, "res", scope=scope)
    env = private_git_env(store, repo_info, index_path)
    try:
        r_rev = _run_git(repo_path, "rev-parse", "--verify", "--quiet", f"{clean_ref}^{{tree}}", env=env)
        if r_rev.returncode != 0:
            raise ValidationError(
                "INVALID_CANDIDATE_TREE",
                f"Candidate tree {clean_ref!r} does not exist or is not a Git tree.",
            )
        resolved_sha = r_rev.stdout.strip().lower()
        empty_tree = (repo_info.get("empty_tree") or "").strip()
        expected_lens = {len(empty_tree)} if len(empty_tree) in {40, 64} else {40, 64}
        if len(resolved_sha) not in expected_lens or not re.fullmatch(r"[0-9a-f]+", resolved_sha):
            raise ValidationError(
                "INVALID_CANDIDATE_TREE",
                f"Candidate tree {clean_ref!r} did not resolve to a valid Git tree SHA.",
            )
        _materialize_tree_closure(store, repo_path, resolved_sha, env)
        return resolved_sha
    except OSError as exc:
        raise StorageError("GIT_CAPTURE_FAILED", f"Git capture filesystem error: {exc}") from exc
    finally:
        index_path.unlink(missing_ok=True)


def capture_tree(
    store: DocketStore, repo_root: Path | str, *, scope: str | None = None
) -> dict[str, Any]:
    """Capture the working tree + staged modes into Docket's private object store cleanly."""
    repo_info = inspect_repo(repo_root)
    repo_path = Path(repo_info["path"])
    index_path = _work_index_path(store, "cap", scope=scope)
    env = private_git_env(store, repo_info, index_path)
    filter_args = _repo_filter_disable_args(repo_path, env, git_dir=repo_info.get("git_dir"))
    excludes_file = _resolve_effective_excludes_file(repo_path, env)
    excludes_args = ["-c", f"core.excludesFile={excludes_file}"] if excludes_file else []
    orig_index = Path(repo_info["git_dir"]) / "index"

    try:
        if orig_index.is_file():
            shutil.copyfile(orig_index, index_path)
            pre_stage = _read_index_stage(repo_path, env)
        else:
            r_empty = _run_git(repo_path, "read-tree", "--empty", env=env)
            if r_empty.returncode != 0:
                raise StorageError("GIT_CAPTURE_FAILED", f"read-tree failed: {r_empty.stderr.strip()}")
            pre_stage = {}

        rel_dockets, _ = _docket_exclude_paths(store, repo_path)
        active_exclude_specs: list[str] = []
        for rel_posix in rel_dockets:
            ignored = False
            for probe_path in (rel_posix, f"{rel_posix}/"):
                r_ign = _run_git(
                    repo_path,
                    "check-ignore",
                    "--no-index",
                    "--quiet",
                    "--",
                    probe_path,
                    env=env,
                    extra_config=excludes_args,
                )
                if r_ign.returncode == 0:
                    ignored = True
                    break
            if not ignored:
                active_exclude_specs.append(f":(exclude){rel_posix}")
        head_modes = _read_head_modes(repo_path, repo_info["head"], env)

        r_add = _run_git(
            repo_path,
            "add",
            "--all",
            "--",
            ".",
            *active_exclude_specs,
            env=env,
            timeout=180,
            extra_config=[*excludes_args, *filter_args],
        )
        if r_add.returncode != 0:
            raise StorageError("GIT_CAPTURE_FAILED", f"git add failed: {r_add.stderr.strip()}")

        if pre_stage:
            post_stage = _read_index_stage(repo_path, env)
            for path_str, (pre_mode, pre_sha) in pre_stage.items():
                if path_str not in post_stage:
                    continue
                post_mode, post_sha = post_stage[path_str]
                if post_sha != pre_sha or post_mode == pre_mode:
                    continue
                head_mode = head_modes.get(path_str)
                should_restore = (
                    (head_mode is not None and pre_mode != head_mode and post_mode == head_mode)
                    or (
                        head_mode is None
                        and pre_mode == "100755"
                        and not os.access(repo_path / path_str, os.X_OK)
                    )
                )
                if should_restore and pre_mode in {"100644", "100755"}:
                    flag = "--chmod=+x" if pre_mode == "100755" else "--chmod=-x"
                    r_ch = _run_git(
                        repo_path, "update-index", flag, "--", path_str, env=env, extra_config=filter_args
                    )
                    if r_ch.returncode != 0:
                        raise StorageError(
                            "GIT_CAPTURE_FAILED",
                            f"git update-index failed for {path_str}: {r_ch.stderr.strip()}",
                        )

        for rel_posix in rel_dockets:
            r_rm = _run_git(
                repo_path,
                "rm",
                "-r",
                "--cached",
                "--ignore-unmatch",
                "-f",
                "--",
                rel_posix,
                env=env,
                extra_config=filter_args,
            )
            if r_rm.returncode != 0:
                raise StorageError(
                    "GIT_CAPTURE_FAILED",
                    f"git rm --cached failed for {rel_posix}: {r_rm.stderr.strip()}",
                )

        r_write = _run_git(repo_path, "write-tree", env=env, extra_config=filter_args)
        if r_write.returncode != 0:
            raise StorageError("GIT_CAPTURE_FAILED", f"write-tree failed: {r_write.stderr.strip()}")
        tree_sha = r_write.stdout.strip()
        if not tree_sha:
            raise StorageError("GIT_CAPTURE_FAILED", "git write-tree returned an empty SHA.")

        _materialize_tree_closure(store, repo_path, tree_sha, env)

        return {
            "tree_sha": tree_sha,
            "head": repo_info["head"],
            "branch": repo_info["branch"],
            "path": repo_info["path"],
            "git_dir": repo_info["git_dir"],
            "common_dir": repo_info["common_dir"],
            "captured_at": utc_now(),
        }
    except OSError as exc:
        raise StorageError("GIT_CAPTURE_FAILED", f"Git capture filesystem error: {exc}") from exc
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
    """Compute diff bytes/text and sorted changed paths between two private-store trees."""
    repo_path = Path(repo_info["path"])
    index_path = _work_index_path(store, "diff", scope=scope)
    env = private_git_env(store, repo_info, index_path)
    filter_args = _repo_filter_disable_args(repo_path, env)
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
            text=False,
            extra_config=filter_args,
        )
        if r_diff.returncode != 0:
            stderr_diff = r_diff.stderr.decode("utf-8", errors="replace").strip()
            raise StorageError("GIT_DIFF_FAILED", f"git diff failed: {stderr_diff}")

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
            extra_config=filter_args,
        )
        if r_names.returncode != 0:
            stderr_msg = r_names.stderr.decode("utf-8", errors="replace").strip()
            raise StorageError("GIT_DIFF_FAILED", f"git diff --name-only failed: {stderr_msg}")

        changed_paths = sorted(
            part.decode("utf-8", errors="replace")
            for part in r_names.stdout.split(b"\0")
            if part
        )
        diff_bytes = bytes(r_diff.stdout or b"")
        return {
            "diff_bytes": diff_bytes,
            "diff_text": diff_bytes.decode("utf-8", errors="replace"),
            "changed_paths": changed_paths,
        }
    except OSError as exc:
        raise StorageError("GIT_CAPTURE_FAILED", f"Git capture filesystem error: {exc}") from exc
    finally:
        index_path.unlink(missing_ok=True)


def export_checkout(
    store: DocketStore,
    repo_info: dict[str, str],
    tree_sha: str,
    dest_dir: Path,
    *,
    symlink_deps: bool = True,
    allow_managed_replace: bool = False,
    allow_work_dir: bool = False,
    scope: str | None = None,
) -> Path:
    """Materialize an isolated clean checkout of tree_sha into dest_dir safely."""
    raw_dest = Path(dest_dir)
    if raw_dest.is_symlink():
        raise ValidationError("INVALID_CHECKOUT_DEST", f"Checkout destination {raw_dest} cannot be a symlink.")

    repo_path = Path(repo_info["path"]).resolve()
    project_root = store.project_root.resolve()
    target = raw_dest.resolve()
    raw_checkouts = store.data_root / "checkouts"
    raw_work = store.data_root / "work"
    managed_checkouts = raw_checkouts.resolve()
    managed_work = raw_work.resolve()
    in_checkouts = not raw_checkouts.is_symlink() and target != managed_checkouts and target.is_relative_to(managed_checkouts)
    in_work = not raw_work.is_symlink() and (target == managed_work or target.is_relative_to(managed_work))
    is_managed = in_checkouts or in_work

    if target == repo_path or target == project_root:
        raise ValidationError("INVALID_CHECKOUT_DEST", "Cannot export checkout over source repository.")
    if repo_path.is_relative_to(target) or project_root.is_relative_to(target):
        raise ValidationError(
            "INVALID_CHECKOUT_DEST",
            f"Checkout destination {target} cannot be an ancestor of repository or project root.",
        )
    if (target.is_relative_to(repo_path) or target.is_relative_to(project_root)) and not is_managed:
        raise ValidationError(
            "INVALID_CHECKOUT_DEST",
            f"Checkout destination {target} cannot be inside source repository or project tree.",
        )
    managed_replace = bool(allow_managed_replace and in_checkouts and scope)
    if not managed_replace and target.exists():
        raise ValidationError(
            "DEST_ALREADY_EXISTS",
            f"Checkout destination {target} already exists; choose a new directory path.",
        )
    if not allow_managed_replace and not allow_work_dir and in_work:
        raise ValidationError(
            "INVALID_CHECKOUT_DEST",
            f"Explicit checkout destination {target} cannot be inside Docket's managed work directory.",
        )

    def _ensure_active_run() -> None:
        if not managed_replace:
            return
        assert scope is not None
        with store.read_tx() as conn:
            run_row = conn.execute("SELECT status FROM runs WHERE run_id = ?", (scope,)).fetchone()
            if run_row is not None and run_row["status"] != "active":
                raise ConflictError(
                    "RUN_NOT_ACTIVE",
                    f"Cannot publish managed checkout after run {scope!r} is {run_row['status']!r}.",
                )

    def _reconcile_pending_publish() -> None:
        if not managed_replace:
            return
        assert scope is not None
        pend = store.get_pending_checkout(scope, target.name)
        if not pend:
            return
        cur_rec = store.get_managed_checkout(scope, target.name)
        new_rec = pend.get("new") if isinstance(pend.get("new"), dict) else None
        old_rec = pend.get("old") if isinstance(pend.get("old"), dict) else None
        bak_name = str(pend.get("backup_name") or "").strip() or None
        bak_path = (target.parent / bak_name) if bak_name else None
        rec_errs: list[str] = []
        committed = (
            isinstance(cur_rec, dict)
            and isinstance(new_rec, dict)
            and bool(new_rec.get("nonce"))
            and cur_rec.get("nonce") == new_rec.get("nonce")
        )
        if committed:
            if bak_path is not None and bak_path.is_dir() and not bak_path.is_symlink():
                safe_remove_verified_dir(
                    bak_path, old_rec, expected_run_id=scope, expected_name=target.name, errors=rec_errs
                )
            if not (bak_path is not None and bak_path.exists()):
                store.clear_pending_checkout(scope, target.name)
            return

        if target.is_dir() and not target.is_symlink() and new_rec is not None:
            safe_remove_verified_dir(
                target, new_rec, expected_run_id=scope, expected_name=target.name, errors=rec_errs
            )
        if not target.exists() and not target.is_symlink() and bak_path is not None and bak_path.is_dir():
            if verify_managed_checkout_identity(
                bak_path, old_rec, expected_run_id=scope, expected_name=target.name
            ):
                try:
                    os.rename(bak_path, target)
                except OSError:
                    pass
        if not (bak_path is not None and bak_path.exists()):
            store.clear_pending_checkout(scope, target.name)

    def _run_export() -> None:
        _ensure_active_run()
        _reconcile_pending_publish()

        target.parent.mkdir(parents=True, exist_ok=True)
        reserved_explicit = False
        index_path: Path | None = None
        staging: Path | None = None
        backup: Path | None = None
        new_rec: dict[str, Any] | None = None
        pending_written = False
        published_new = False
        committed_new = False
        try:
            if not managed_replace:
                try:
                    os.mkdir(target, mode=0o700)
                    reserved_explicit = True
                except FileExistsError as exc:
                    raise ValidationError(
                        "DEST_ALREADY_EXISTS",
                        f"Checkout destination {target} already exists; choose a new directory path.",
                    ) from exc

            index_path = _work_index_path(store, "exp", scope=scope)
            env = private_git_env(store, repo_info, index_path)
            filter_args = _repo_filter_disable_args(repo_path, env, git_dir=repo_info.get("git_dir"))

            staging = target.parent / f".docket-exp-{new_id()}"
            staging.mkdir(mode=0o700)
            os.chmod(staging, 0o700)
            r_read = _run_git(repo_path, "read-tree", tree_sha, env=env, extra_config=filter_args)
            if r_read.returncode != 0:
                raise StorageError(
                    "GIT_EXPORT_FAILED",
                    f"git read-tree {tree_sha} failed: {r_read.stderr.strip()}",
                )
            prefix = str(staging)
            if not prefix.endswith(os.sep):
                prefix += os.sep
            r_chk = _run_git(
                repo_path, "checkout-index", "-a", "-f", f"--prefix={prefix}", env=env, extra_config=filter_args
            )
            if r_chk.returncode != 0:
                raise StorageError(
                    "GIT_EXPORT_FAILED",
                    f"git checkout-index failed: {r_chk.stderr.strip()}",
                )

            if symlink_deps:
                for dep_name in SHARED_DEP_DIRS:
                    src_dep = repo_path / dep_name
                    dst_dep = staging / dep_name
                    if not src_dep.is_dir() or dst_dep.exists() or dst_dep.is_symlink():
                        continue
                    resolved_src = src_dep.resolve()
                    try:
                        resolved_src.relative_to(repo_path)
                    except ValueError:
                        continue
                    dst_dep.symlink_to(resolved_src)

            if managed_replace:
                assert scope is not None
                _ensure_active_run()
                owner_nonce = secrets.token_hex(16)
                marker_path = staging / CHECKOUT_NONCE_RELPATH
                if marker_path.parent.is_symlink() or (marker_path.parent.exists() and not marker_path.parent.is_dir()):
                    raise ValidationError(
                        "INVALID_CHECKOUT_DEST",
                        f"Export staging {marker_path.parent} has conflicting .docket entry.",
                    )
                if marker_path.is_symlink() or marker_path.exists():
                    raise ValidationError(
                        "INVALID_CHECKOUT_DEST",
                        "Exported tree collides with reserved Docket checkout ownership path .docket/.checkout-owner.json.",
                    )
                ensure_private_dir(marker_path.parent)
                atomic_write_bytes(
                    marker_path,
                    (
                        canonical_json(
                            {
                                "docket_managed": True,
                                "run_id": scope,
                                "name": target.name,
                                "tree_sha": tree_sha,
                                "nonce": owner_nonce,
                            }
                        )
                        + "\n"
                    ).encode("utf-8"),
                    mode=0o600,
                )
                st_stg = os.lstat(staging)
                new_rec = {
                    "dev": st_stg.st_dev,
                    "ino": st_stg.st_ino,
                    "tree_sha": tree_sha,
                    "nonce": owner_nonce,
                }
                old_rec = store.get_managed_checkout(scope, target.name)
                if target.is_symlink() or target.exists():
                    if target.is_symlink():
                        raise ValidationError(
                            "DEST_ALREADY_EXISTS",
                            f"Managed checkout destination {target} is a symlink; refusing replacement.",
                        )
                    cand_bak = target.parent / f".docket-bak-{new_id()}"
                    try:
                        os.rename(target, cand_bak)
                    except OSError as exc:
                        raise ValidationError(
                            "DEST_ALREADY_EXISTS",
                            f"Could not stage existing destination {target} for ownership check: {exc}",
                        ) from exc
                    if not verify_managed_checkout_identity(
                        cand_bak, old_rec, expected_run_id=scope, expected_name=target.name
                    ):
                        restored = False
                        try:
                            os.rename(cand_bak, target)
                            restored = True
                        except OSError:
                            restored = False
                        detail = (
                            "remove it manually before replacing."
                            if restored
                            else f"preserved moved directory at {cand_bak} for manual recovery."
                        )
                        raise ValidationError(
                            "DEST_ALREADY_EXISTS",
                            f"Managed checkout destination {target} exists without Docket ownership record; {detail}",
                        )
                    backup = cand_bak
                store.set_pending_checkout(
                    scope,
                    target.name,
                    {
                        "new": new_rec,
                        "old": old_rec,
                        "backup_name": backup.name if backup is not None else None,
                    },
                )
                pending_written = True
                os.replace(staging, target)
                published_new = True
                st = os.lstat(target)
                store.register_managed_checkout(scope, target.name, st.st_dev, st.st_ino, tree_sha, owner_nonce)
                committed_new = True
            else:
                try:
                    os.rename(staging, target)
                    reserved_explicit = False
                except OSError as exc:
                    if exc.errno in {errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR, errno.EISDIR}:
                        raise ValidationError(
                            "DEST_ALREADY_EXISTS",
                            f"Checkout destination {target} was populated concurrently; refusing overwrite.",
                        ) from exc
                    raise
        except BaseException:
            committed_in_db = bool(committed_new)
            if not committed_in_db and published_new and scope and new_rec is not None:
                cur_db = store.get_managed_checkout(scope, target.name)
                committed_in_db = (
                    isinstance(cur_db, dict) and cur_db.get("nonce") == new_rec.get("nonce")
                )
            if committed_in_db:
                if backup is not None and backup.exists() and scope:
                    safe_remove_verified_dir(
                        backup, old_rec, expected_run_id=scope, expected_name=target.name, errors=[]
                    )
                if pending_written and scope and not (backup is not None and backup.exists()):
                    store.clear_pending_checkout(scope, target.name)
            elif published_new and scope and new_rec is not None:
                rb_errs: list[str] = []
                removed_pub = safe_remove_verified_dir(
                    target, new_rec, expected_run_id=scope, expected_name=target.name, errors=rb_errs
                )
                if removed_pub or not target.exists():
                    if backup is not None and backup.exists() and not target.exists():
                        try:
                            os.replace(backup, target)
                        except OSError:
                            pass
                    if pending_written and not (backup is not None and backup.exists()):
                        store.clear_pending_checkout(scope, target.name)
            else:
                if backup is not None and backup.exists() and not target.exists():
                    try:
                        os.replace(backup, target)
                    except OSError:
                        pass
                if pending_written and scope and not (backup is not None and backup.exists()):
                    store.clear_pending_checkout(scope, target.name)
            if reserved_explicit:
                try:
                    target.rmdir()
                except OSError:
                    pass
            if staging is not None and not published_new:
                shutil.rmtree(staging, ignore_errors=True)
            raise
        else:
            if backup is not None and backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            if pending_written and scope:
                store.clear_pending_checkout(scope, target.name)
        finally:
            if index_path is not None:
                index_path.unlink(missing_ok=True)

    if managed_replace and scope:
        with run_workdir_lock(store.data_root, scope):
            _run_export()
    else:
        _run_export()

    return target


def find_tracked_abs_paths(repo_root: Path | str, commands: list[str]) -> list[dict[str, str]]:
    """Return absolute or ~ paths in commands that resolve to the repo root or a tracked file/dir in it."""
    repo = Path(inspect_repo(repo_root)["path"])
    raw_paths: set[str] = set()
    for cmd in commands:
        for tok in cmd_tokens(cmd):
            for val in (tok, tok.split("=", 1)[1] if "=" in tok else ""):
                if val.startswith(("/", "~")):
                    raw_paths.add(val)
    hits: list[dict[str, str]] = []
    for raw in sorted(raw_paths):
        real = Path(os.path.realpath(os.path.expanduser(raw)))
        if real != repo and not real.is_relative_to(repo):
            continue
        if real == repo:
            hits.append({"path": raw, "resolved": str(real)})
            continue
        rel = real.relative_to(repo).as_posix()
        res = _run_git(repo, "ls-files", "-z", "--", f":(literal){rel}", timeout=30)
        if res.returncode != 0:
            raise StorageError(
                "GIT_INVENTORY_FAILED",
                f"git ls-files failed while checking command paths: {res.stderr.strip()}",
            )
        if res.stdout:
            hits.append({"path": raw, "resolved": str(real)})
    return hits


def assert_no_tracked_abs_paths(repo_root: Path | str, commands: list[str]) -> None:
    hits = find_tracked_abs_paths(repo_root, commands)
    if hits:
        raise ValidationError(
            "ABSOLUTE_REPO_PATH",
            "Commands must not reference tracked repo files by absolute path, because gates run them in an "
            f"exported checkout: {[h['path'] for h in hits]}. Use a path relative to the repo root, "
            "or a tool runner such as uv run.",
            details={"paths": hits},
        )
