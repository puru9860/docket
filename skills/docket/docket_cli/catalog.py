"""Agent-managed model and harness capability catalog (~/.config/docket/catalog.json)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

from .common import atomic_write_bytes, canonical_json, ensure_private_dir, utc_now
from .errors import NotFoundError, StorageError, ValidationError

KNOWN_HARNESSES: tuple[str, ...] = ("claude", "codex", "agy", "opencode", "herdr")
AGENT_HARNESSES: tuple[str, ...] = ("claude", "codex", "agy", "opencode")
_ALIAS_RE = re.compile(r"^\s*alias\s+([A-Za-z0-9_.-]+)=['\"]?(.*?)['\"]?\s*$")


def resolve_config_dir(config_dir: Path | str | None = None) -> Path:
    """Resolve user config directory respecting explicit overrides and DOCKET_CONFIG_DIR."""
    if config_dir is not None:
        return Path(config_dir).resolve()
    env_dir = os.environ.get("DOCKET_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.home() / ".config" / "docket").resolve()


def catalog_path(config_dir: Path | str | None = None) -> Path:
    return resolve_config_dir(config_dir) / "catalog.json"


def _empty_catalog() -> dict[str, Any]:
    return {"version": 1, "harnesses": {}, "models": {}}


def load_catalog(config_dir: Path | str | None = None) -> dict[str, Any]:
    """Load catalog.json cleanly, returning an empty v1 structure if absent."""
    path = catalog_path(config_dir)
    if not path.exists():
        return _empty_catalog()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StorageError("CATALOG_CORRUPT", f"Failed reading catalog {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StorageError("CATALOG_CORRUPT", f"Catalog {path} must be a JSON object.")
    return {
        "version": int(data.get("version", 1)),
        "harnesses": dict(data.get("harnesses") or {}),
        "models": dict(data.get("models") or {}),
    }


def save_catalog(data: dict[str, Any], *, config_dir: Path | str | None = None) -> Path:
    path = catalog_path(config_dir)
    ensure_private_dir(path.parent)
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_bytes(path, text.encode("utf-8"), mode=0o600)
    return path


def set_harness(
    name: str,
    *,
    command: str | None = None,
    launch_args: list[str] | None = None,
    alias_quirks: dict[str, Any] | None = None,
    effort_flag: str | None = None,
    stop_hook_behavior: str | None = None,
    notes: str | None = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Create or update a harness capability entry in catalog.json."""
    clean = (name or "").strip()
    if not clean:
        raise ValidationError("INVALID_HARNESS", "Harness name must be non-empty.")
    cat = load_catalog(config_dir)
    entry = dict(cat["harnesses"].get(clean) or {"name": clean, "command": clean})
    if command is not None:
        entry["command"] = command.strip()
    if launch_args is not None:
        entry["launch_args"] = [str(a) for a in launch_args]
    if alias_quirks is not None:
        entry["alias_quirks"] = dict(alias_quirks)
    if effort_flag is not None:
        entry["effort_flag"] = effort_flag.strip()
    if stop_hook_behavior is not None:
        entry["stop_hook_behavior"] = stop_hook_behavior.strip()
    if notes is not None:
        entry["notes"] = notes.strip()
    entry["updated_at"] = utc_now()
    cat["harnesses"][clean] = entry
    save_catalog(cat, config_dir=config_dir)
    return {"harness": clean, "entry": entry, "catalog_path": str(catalog_path(config_dir))}


def set_model(
    model_id: str,
    *,
    harness: str,
    tier: str = "standard",
    capabilities: list[str] | None = None,
    when_to_use: str = "",
    avoid_when: str = "",
    notes: str = "",
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Create or update a model capability entry in catalog.json."""
    clean_id = (model_id or "").strip()
    clean_harness = (harness or "").strip()
    if not clean_id or not clean_harness:
        raise ValidationError("INVALID_MODEL", "model_id and harness must be non-empty.")
    cat = load_catalog(config_dir)
    entry = dict(cat["models"].get(clean_id) or {})
    entry.update(
        {
            "model_id": clean_id,
            "harness": clean_harness,
            "tier": (tier or "standard").strip(),
            "capabilities": [str(c).strip() for c in (capabilities or []) if str(c).strip()],
            "when_to_use": (when_to_use or "").strip(),
            "avoid_when": (avoid_when or "").strip(),
            "notes": (notes or "").strip(),
            "updated_at": utc_now(),
        }
    )
    cat["models"][clean_id] = entry
    save_catalog(cat, config_dir=config_dir)
    return {"model_id": clean_id, "entry": entry, "catalog_path": str(catalog_path(config_dir))}


def remove_entry(
    kind: str,
    name: str,
    *,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Remove a harness or model entry from catalog.json."""
    if kind not in {"harness", "model"}:
        raise ValidationError("INVALID_KIND", f"kind must be 'harness' or 'model', got {kind!r}.")
    cat = load_catalog(config_dir)
    bucket = "harnesses" if kind == "harness" else "models"
    if name not in cat[bucket]:
        raise NotFoundError("ENTRY_NOT_FOUND", f"{kind} {name!r} is not in catalog.")
    del cat[bucket][name]
    save_catalog(cat, config_dir=config_dir)
    return {"removed": kind, "name": name}


def detect_environment(
    *,
    rc_files: list[Path] | None = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only probe of installed harnesses, config defaults, and shell alias quirks."""
    bins = {name: shutil.which(name) for name in KNOWN_HARNESSES}

    cfg_dir = resolve_config_dir(config_dir)
    cfg_path = cfg_dir / "config.json"
    existing_config: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_config = loaded
        except (OSError, ValueError):
            pass

    scan_files = (
        list(rc_files)
        if rc_files is not None
        else [Path.home() / ".zshrc", Path.home() / ".bashrc"]
    )
    aliases: dict[str, str] = {}
    quirks: dict[str, dict[str, Any]] = {}
    for rc in scan_files:
        if not rc.is_file():
            continue
        try:
            lines = rc.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            m = _ALIAS_RE.match(line)
            if not m:
                continue
            name, target = m.group(1), m.group(2)
            if name in AGENT_HARNESSES:
                aliases[name] = target
                if name == "codex" and "--yolo" in target.split():
                    quirks["codex"] = {
                        "already_passes_yolo": True,
                        "source": str(rc),
                        "note": "codex alias already supplies --yolo.",
                    }
                if name == "agy" and "--dangerously-skip-permissions" in target.split():
                    quirks["agy"] = {
                        "already_passes_skip_permissions": True,
                        "source": str(rc),
                        "note": "agy alias already supplies --dangerously-skip-permissions.",
                    }

    return {
        "binaries": bins,
        "aliases": aliases,
        "detected_quirks": quirks,
        "config_defaults": existing_config,
        "catalog_path": str(catalog_path(config_dir)),
    }


def _one_line(text: str, limit: int = 96) -> str:
    collapsed = " ".join(str(text or "").split())
    return (collapsed[: limit - 3] + "...") if len(collapsed) > limit else collapsed


def render_catalog_summary(config_dir: Path | str | None = None) -> str:
    """Return a concise <= 12-line capability summary (zero CLI flags or shell quirks)."""
    cat = load_catalog(config_dir)
    lines: list[str] = []
    for name in sorted(cat["harnesses"])[:5]:
        lines.append(f"- harness: {_one_line(name, 40)}")
    for mid in sorted(cat["models"])[:7]:
        m = cat["models"][mid]
        use = m.get("when_to_use") or ", ".join(m.get("capabilities") or [])
        line = f"- {_one_line(mid, 40)} [{_one_line(m.get('harness', '?'), 20)}, {_one_line(m.get('tier', 'standard'), 20)}]"
        if use:
            line += f": {_one_line(use, 80)}"
        lines.append(line)
    if not lines:
        return "(catalog empty; ask user before adding entries with `docket catalog set-harness|set-model`)"
    return "\n".join(lines[:12])
