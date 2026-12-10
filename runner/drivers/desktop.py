"""Desktop driver: native apps through agent-desktop (OS accessibility tree)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .base import COMMON_LOCATOR_KEYS, Abort, ClickResult, Driver, Match

AGENT_DESKTOP = os.environ.get("AGENT_DESKTOP", "agent-desktop")

# agent-desktop errors that mean "not there (yet)": polling treats them as no match.
NOT_FOUND_CODES = ("NOT_FOUND", "ELEMENT_NOT_FOUND", "WINDOW_NOT_FOUND", "SURFACE_NOT_FOUND",
                   "APP_NOT_FOUND", "ACTION_NOT_SUPPORTED")


class DesktopDriver(Driver):
    kind = "desktop"
    locator_keys = COMMON_LOCATOR_KEYS | {"native_id", "surface", "states", "window_id"}

    def __init__(self, guide: dict):
        super().__init__(guide)
        self._headed = bool((guide.get("requires") or {}).get("headed"))

    @property
    def headed(self) -> bool:
        return self._headed

    # ---- agent-desktop CLI ---------------------------------------------------

    def run(self, *args: str, stdin: str | None = None, headed: bool | None = None, timeout: float = 60) -> dict:
        cmd = [AGENT_DESKTOP]
        if self._headed if headed is None else headed:
            cmd.append("--headed")
        cmd += list(args)
        if self.trace:
            cmd += ["--trace", str(self.trace)]
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError:
            raise Abort("agent_desktop_bad_output", f"{' '.join(cmd[:3])}…: {p.stdout[:200]} {p.stderr[:200]}")

    def _act(self, verb: str, ref: str, value: str | None = None) -> dict:
        env = self.run(verb, ref, *(["--stdin"] if value is not None else []), stdin=value)
        if not env.get("ok"):
            err = env.get("error", {})
            raise Abort("action_failed", f"{verb} {ref}: {err.get('code')} {err.get('message', '')[:200]}",
                        {"retry": err.get("disposition", {}).get("retry")})
        return env.get("data", {})

    # ---- Driver --------------------------------------------------------------

    def find(self, loc: dict, within: Match | None = None) -> list[Match]:
        args = ["find"]
        args += ["--window-id", loc["window_id"]] if loc.get("window_id") else ["--app", self.app]
        for key, flag in (("role", "--role"), ("name", "--name"), ("native_id", "--native-id"),
                          ("text", "--text"), ("value", "--value"), ("surface", "--surface")):
            if loc.get(key) is not None:
                args += [flag, str(loc[key])]
        if loc.get("exact"):
            args.append("--exact")
        for st in loc.get("states", []):
            args += ["--state", st]
        if within:
            args += ["--root", within.ref]
        env = self.run(*args, headed=False)
        if not env.get("ok"):
            if env.get("error", {}).get("code") in NOT_FOUND_CODES:
                return []
            raise Abort("find_failed", json.dumps(env.get("error"), ensure_ascii=False)[:400])
        return [Match(ref=m.get("ref_id"), name=m.get("name"), value=m.get("value"), raw=m)
                for m in env["data"].get("matches", [])]

    def click(self, m: Match) -> ClickResult:
        delivery = self._act("click", m.ref).get("disposition", {}).get("delivery")
        return ClickResult(verified=delivery == "delivered_verified", detail=f"delivery={delivery}")

    def set_value(self, m: Match, value: str) -> None:
        # Headed guides type real keystrokes (some apps ignore AX value changes); headless sets the value.
        self._act("type" if self._headed else "set-value", m.ref, value)

    def dialog_text(self, surfaces: list[str] | None) -> str:
        return "\n".join(self._surface_text(s) for s in (surfaces or ["sheet", "alert"]))

    def _surface_text(self, surface: str) -> str:
        env = self.run("snapshot", "--app", self.app, "--surface", surface, "--compact", headed=False)
        if not env.get("ok"):
            return ""
        out: list[str] = []

        def walk(n: dict) -> None:
            for k in ("name", "value", "description"):
                if n.get(k):
                    out.append(str(n[k]))
            for c in n.get("children", []):
                walk(c)

        walk(env["data"].get("tree", {}))
        return "\n".join(out)

    def screenshot(self, path: Path) -> bool:
        return bool(self.run("screenshot", "--app", self.app, str(path), headed=False).get("ok"))
