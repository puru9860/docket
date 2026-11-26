"""Thin CLI entry point for Docket V2 (Phase 0 commands)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

from .common import SCHEMA_VERSION, VERSION
from .errors import DocketError
from .storage import DocketStore


def _print_output(data: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
        return
    for key, value in data.items():
        if isinstance(value, (dict, list)):
            print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        else:
            print(f"{key}: {value}")


def make_common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--project",
        default=argparse.SUPPRESS,
        help="Project root containing .docket/v2 (default: current directory)",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    common = make_common_parser()
    parser = argparse.ArgumentParser(
        prog="docket",
        description="Docket V2 clean-slate CLI",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("version", parents=[common], help="Show Docket V2 version")
    sub.add_parser("init", parents=[common], help="Initialize .docket/v2 SQLite WAL store")
    sub.add_parser("db-info", parents=[common], help="Inspect .docket/v2 store metadata")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    project_arg = getattr(args, "project", os.environ.get("DOCKET_PROJECT", "."))
    as_json = bool(getattr(args, "as_json", False))
    project_root = Path(project_arg).resolve()

    try:
        if args.cmd == "version":
            payload = {"version": VERSION, "schema_version": SCHEMA_VERSION}
            _print_output(payload, as_json=as_json)
            return 0

        store = DocketStore(project_root)
        if args.cmd == "init":
            payload = store.init_db()
            _print_output(payload, as_json=as_json)
            return 0
        if args.cmd == "db-info":
            payload = store.db_info()
            _print_output(payload, as_json=as_json)
            return 0

        parser.error(f"Unknown command: {args.cmd}")
        return 2
    except DocketError as exc:
        if as_json:
            print(json.dumps(exc.to_dict(), indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
