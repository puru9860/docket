"""Docket V2 stdlib-only CLI package."""

from __future__ import annotations

import sys

if getattr(sys, "pycache_prefix", None) is None:
    sys.dont_write_bytecode = True

from .cli import main
from .common import VERSION

__all__ = ["VERSION", "main"]
