"""Drivers the guide runner can use. A guide picks one with `driver:` (default: desktop)."""
from __future__ import annotations

from .base import Abort, ClickResult, Driver, Match
from .desktop import DesktopDriver

DRIVERS: dict[str, type[Driver]] = {DesktopDriver.kind: DesktopDriver}


def make_driver(guide: dict) -> Driver:
    kind = guide.get("driver", "desktop")
    if kind not in DRIVERS:
        raise Abort("guide_error", f"unknown driver '{kind}' (available: {sorted(DRIVERS)})")
    return DRIVERS[kind](guide)


__all__ = ["Abort", "ClickResult", "Driver", "Match", "DRIVERS", "make_driver"]
