"""Desktop driver: native apps through agent-desktop (OS accessibility tree: macOS AX, Windows UI Automation).

Which window: by default every lookup is scoped to the app (`--app`). A guide's top-level `window:` narrows it to
one of the app's windows, chosen once per run from `list-windows`: the window whose own id is `native_id`, whose
title is `title`, and/or that `contains` an element with that id. Zero or several such windows abort the run. That
matters when the app is a host process with more than one window (e.g. a WPF window inside powershell.exe, next
to the console). Lookups with a `surface` (dialogs, sheets) stay app-wide, because a dialog may be its own window.
"""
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
        w = guide.get("window")
        self.window_spec: dict = dict(w) if isinstance(w, dict) else {}  # a bad value is the checker's to report
        self._window_id: str | None = None   # resolved from window_spec once per run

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

    def _act(self, verb: str, ref: str, value: str | None = None, *extra: str) -> dict:
        env = self.run(verb, ref, *extra, *(["--stdin"] if value is not None else []), stdin=value)
        if not env.get("ok"):
            err = env.get("error", {})
            raise Abort("action_failed", f"{verb} {ref}: {err.get('code')} {err.get('message', '')[:200]}",
                        {"retry": err.get("disposition", {}).get("retry")})
        return env.get("data", {})

    def _is(self, ref: str, prop: str) -> bool | None:
        env = self.run("is", ref, "--property", prop, headed=False)
        if not env.get("ok"):
            err = env.get("error", {})
            raise Abort("action_failed", f"is {prop} {ref}: {err.get('code')} {err.get('message', '')[:200]}")
        data = env.get("data", {})
        return bool(data["result"]) if data.get("applicable", True) and "result" in data else None

    # ---- which window --------------------------------------------------------

    def begin_run(self) -> None:
        self._window_id = None  # windows come and go: choose again on every run

    def _scope(self, loc: dict | None = None) -> list[str]:
        loc = loc or {}
        if loc.get("window_id"):
            return ["--window-id", str(loc["window_id"])]
        if self.window_spec and not loc.get("surface"):
            return ["--window-id", self.window_id()]
        return ["--app", self.app]

    def window_id(self) -> str:
        if self._window_id:
            return self._window_id
        env = self.run("list-windows", "--app", self.app, headed=False)
        if not env.get("ok"):
            if env.get("error", {}).get("code") in NOT_FOUND_CODES:
                raise Abort("window_missing", f"{self.app} has no windows", {"dispatched": False})
            raise Abort("find_failed", json.dumps(env.get("error"), ensure_ascii=False)[:400])
        spec = self.window_spec
        chosen = []
        for w in env.get("data") or []:
            if "title" in spec and w.get("title") != spec["title"]:
                continue
            if "native_id" in spec and not any(m.get("path") == [] for m in
                                               self._find_in(w["id"], spec["native_id"])):
                continue  # the window element itself must carry the id
            if "contains" in spec and not self._find_in(w["id"], spec["contains"]):
                continue
            chosen.append(w["id"])
        if not chosen:
            raise Abort("window_missing", f"no {self.app} window matches {spec}", {"dispatched": False})
        if len(chosen) > 1:
            raise Abort("window_ambiguous", f"{len(chosen)} {self.app} windows match {spec}: {chosen}",
                        {"dispatched": False})
        self._window_id = chosen[0]
        return self._window_id

    def _find_in(self, window_id: str, native_id: str) -> list[dict]:
        env = self.run("find", "--window-id", window_id, "--native-id", native_id, headed=False)
        return env["data"].get("matches", []) if env.get("ok") else []

    # ---- Driver --------------------------------------------------------------

    def find(self, loc: dict, within: Match | None = None) -> list[Match]:
        args = ["find", *self._scope(loc)]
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

    def expand(self, m: Match) -> None:
        self._act("expand", m.ref)

    def select_item(self, item: Match, owner: Match, dropdown: bool) -> str:
        label = item.name or item.value
        if not label:
            raise Abort("action_failed", f"select {item.ref}: the item has no name to select it by",
                        {"dispatched": False})
        self._act("select", owner.ref, None, label)
        if dropdown:
            try:
                self._act("collapse", owner.ref)
            except Abort:
                pass  # most dropdowns close by themselves after a choice; the runner reads the result back
        return label

    def is_selected(self, m: Match) -> bool | None:
        return self._is(m.ref, "selected")

    def set_checked(self, m: Match, checked: bool) -> None:
        self._act("check" if checked else "uncheck", m.ref)

    def is_checked(self, m: Match) -> bool | None:
        return self._is(m.ref, "checked")

    def dialog_text(self, surfaces: list[str] | None) -> str:
        return "\n".join(self._surface_text(s) for s in (surfaces or ["sheet", "alert"]))

    def _surface_text(self, surface: str) -> str:
        env = self.run("snapshot", "--app", self.app, "--surface", surface, "--compact", headed=False)  # app-wide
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
        try:
            scope = self._scope()
        except Abort:
            scope = ["--app", self.app]  # an audit screenshot must not turn into an error of its own
        return bool(self.run("screenshot", *scope, str(path), headed=False).get("ok"))
