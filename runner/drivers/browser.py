"""Browser driver: web apps through agent-browser (Chrome over CDP, page accessibility tree).

How lookups work, and why (agent-browser 0.45 behaviour, see issue #1):
- `click <css>` acts on the first of several matches and `find role … --name` matches substrings, both silently.
  So this driver never lets agent-browser choose: it lists candidates itself and the runner requires exactly one.
- role / name / label locators: `snapshot -i [-s <scope>]`, then parse the `[ref=eN]` lines of *that* snapshot.
  (The JSON `refs` map is cumulative across snapshots and must not be used to list current elements.)
- css / testid / placeholder locators: `get count` (hidden elements count too), then a scoped snapshot to see
  whether a single match is actually rendered, and to get its ref when it is interactive.
- text-only locators are presence checks inside a scope (the open modal dialog, or the page); they can't be acted on.
- A native JS alert/confirm/prompt blocks every page read. It is visible as `surface: js_dialog`; any other lookup
  while one is open aborts with `unexpected_state` instead of guessing.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from .base import COMMON_LOCATOR_KEYS, Abort, ClickResult, Driver, Match

AGENT_BROWSER = os.environ.get("AGENT_BROWSER", "agent-browser")

NOT_FOUND = ("did not match any element", "No accessibility node found", "Element not found")
BLOCKED = re.compile(r"A JavaScript (\w+) dialog is blocking the page: \"(.*?)\"", re.S)
SNAP_LINE = re.compile(r'^\s*- (\S+)(?: "((?:[^"\\]|\\.)*)")?.*?\[[^\]]*\bref=(e\d+)')
SURFACES = {"dialog": "dialog[open]", "page": None, "js_dialog": None}


class _NotFound(Exception):
    pass


def _css_quote(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


class BrowserDriver(Driver):
    kind = "browser"
    locator_keys = COMMON_LOCATOR_KEYS | {"css", "testid", "label", "placeholder", "surface"}

    def __init__(self, guide: dict):
        super().__init__(guide)
        cfg = guide.get("browser") or {}
        if not cfg.get("start_url"):
            raise Abort("guide_error", "browser guides need browser.start_url")
        self.start_url: str = cfg["start_url"]
        self.session: str = cfg.get("session") or re.sub(r"[^\w-]", "-", self.app).strip("-") or "guide"
        self.allowed_domains: list[str] = list(cfg.get("allowed_domains") or [])
        self._headed = bool(cfg.get("headed"))
        self._started = False

    @property
    def headed(self) -> bool:
        return self._headed

    # ---- agent-browser CLI ---------------------------------------------------

    def run(self, *args: str, timeout: float = 60) -> dict:
        cmd = [AGENT_BROWSER, "--session", self.session, "--json", "--no-auto-dialog"]
        if self.allowed_domains:
            cmd += ["--allowed-domains", ",".join(self.allowed_domains)]
        if self._headed:
            cmd.append("--headed")
        cmd += list(args)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        try:
            env = json.loads(p.stdout)
        except json.JSONDecodeError:
            raise Abort("agent_browser_bad_output", f"{args[0] if args else ''}: {p.stdout[:200]} {p.stderr[:200]}")
        if env.get("success"):
            return env.get("data") or {}
        err = str(env.get("error") or "")
        if m := BLOCKED.search(err):
            raise Abort("unexpected_state", f"a JavaScript {m.group(1)} dialog is open: {m.group(2)[:200]!r}",
                        {"js_dialog": m.group(1)})
        if any(s in err for s in NOT_FOUND):
            raise _NotFound(err)
        raise Abort("action_failed" if args and args[0] in ("click", "fill", "dialog", "select", "focus", "press")
                    else "browser_error",
                    f"{' '.join(args[:2])}: {err[:300]}")

    def _start(self) -> None:
        """Open start_url once per driver if the session has no page yet."""
        if self._started:
            return
        self._started = True
        try:
            url = self.run("get", "url").get("url") or ""
        except (Abort, _NotFound):
            url = ""
        if not url or url.startswith(("about:", "chrome:")):
            self.run("open", self.start_url)

    # ---- lookups -------------------------------------------------------------

    def _scope(self, loc: dict, within: Match | None) -> str | None:
        surface = loc.get("surface", "page")
        if surface not in SURFACES:
            raise Abort("guide_error", f"browser surface '{surface}' unknown (use {sorted(SURFACES)})")
        if within:
            if not within.raw.get("css"):
                raise Abort("guide_error", "browser 'within' needs an element located by css / testid / placeholder")
            return within.raw["css"]
        return SURFACES[surface]

    @staticmethod
    def _css_of(loc: dict) -> str | None:
        if loc.get("css"):
            return str(loc["css"])
        if loc.get("testid"):
            return f"[data-testid={_css_quote(str(loc['testid']))}]"
        if loc.get("placeholder"):
            return f"[placeholder={_css_quote(str(loc['placeholder']))}]"
        return None

    def _snapshot_refs(self, scope: str | None) -> list[tuple[str, str, str]]:
        """(ref, role, name) for each interactive element in a fresh snapshot of the scope."""
        try:
            snap = self.run("snapshot", "-i", *(["-s", scope] if scope else []))
        except _NotFound:
            return []
        out = []
        for line in (snap.get("snapshot") or "").splitlines():
            if m := SNAP_LINE.match(line):
                out.append((m.group(3), m.group(1), json.loads(f'"{m.group(2)}"') if m.group(2) is not None else ""))
        return out

    def _text(self, target: str) -> str:
        try:
            return self.run("get", "text", target).get("text") or ""
        except _NotFound:
            return ""

    def find(self, loc: dict, within: Match | None = None) -> list[Match]:
        self._start()
        if loc.get("surface") == "js_dialog":
            st = self.run("dialog", "status")
            msg = st.get("message") or ""
            if not st.get("hasDialog") or ("text" in loc and str(loc["text"]) not in msg):
                return []
            return [Match(ref="js_dialog", name=st.get("type"), value=msg, raw={"actionable": False})]

        scope = self._scope(loc, within)
        css = self._css_of(loc)
        name = loc.get("name", loc.get("label"))
        role = loc.get("role")

        if css:
            sel = f"{scope} {css}" if scope else css
            n = int(self.run("get", "count", sel).get("count") or 0)
            if n == 0:
                return []
            if n > 1:  # the runner reports these as ambiguous; they are never acted on
                return [Match(ref=f"{sel} (match {i + 1} of {n})", raw={"actionable": False}) for i in range(n)]
            refs = self._snapshot_refs(sel)
            if not refs and not self._rendered(sel):
                return []  # present in the DOM but hidden
            m = Match(ref=f"@{refs[0][0]}" if len(refs) == 1 else sel,
                      name=refs[0][2] if len(refs) == 1 else None, raw={"css": sel, "actionable": True})
            if (role and (len(refs) != 1 or refs[0][1] != role)) or (name is not None and not self._name_ok(m.name, name, loc)):
                return []
            return [m] if self._filters_ok(m, loc) else []

        if role or name is not None:
            found = [Match(ref=f"@{ref}", name=nm, raw={"role": r, "actionable": True})
                     for ref, r, nm in self._snapshot_refs(scope)
                     if (not role or r == role) and (name is None or self._name_ok(nm, name, loc))]
            return [m for m in found if self._filters_ok(m, loc)]

        if "text" in loc:  # presence of text in the scope
            target = scope or "body"
            if str(loc["text"]) in self._text(target):
                return [Match(ref=target, value=str(loc["text"]), raw={"actionable": False})]
            return []
        raise Abort("guide_error", f"locator {loc} has nothing to look for (role, name, css, testid, text …)")

    def _rendered(self, sel: str) -> bool:
        try:
            self.run("snapshot", "-c", "-s", sel)
            return True
        except _NotFound:
            return False

    @staticmethod
    def _name_ok(actual: str | None, want: str, loc: dict) -> bool:
        actual = actual or ""
        return actual == str(want) if loc.get("exact") else str(want) in actual

    def _filters_ok(self, m: Match, loc: dict) -> bool:
        if "text" in loc and str(loc["text"]) not in self._text(m.raw.get("css") or m.ref):
            return False
        if "value" in loc and self.value_of(m) != str(loc["value"]):
            return False
        return True

    # ---- actions -------------------------------------------------------------

    @staticmethod
    def _actionable(m: Match) -> str:
        if not m.raw.get("actionable"):
            raise Abort("guide_error", f"'{m.ref}' is a presence check (text / js_dialog / ambiguous), not a control")
        return m.ref

    def click(self, m: Match) -> ClickResult:
        data = self.run("click", self._actionable(m))
        note = "; a JavaScript dialog opened" if data.get("dialogOpened") else ""
        # agent-browser reports the click as dispatched, not its effect: the next step must prove it.
        return ClickResult(verified=False, detail=f"dispatched{note}")

    def set_value(self, m: Match, value: str) -> None:
        self.run("fill", self._actionable(m), "--", value)

    def value_of(self, m: Match) -> str | None:
        if m.ref == "js_dialog" or not m.raw.get("actionable"):
            return m.value
        try:
            v = self.run("get", "value", m.ref).get("value")
        except _NotFound:
            return None
        return v if v not in (None, "") else self._text(m.ref) or v

    def navigate(self, url: str) -> None:
        self._started = True
        self.run("open", url)

    def select(self, m: Match, value: str, by: str = "label") -> None:
        self.run("select", self._actionable(m), "--by", by, "--", value)

    def press(self, key: str, m: Match | None = None) -> ClickResult:
        self._start()
        if m is not None:
            self.run("focus", self._actionable(m))
        data = self.run("press", "--", key)
        note = "; a JavaScript dialog opened" if data.get("dialogOpened") else ""
        return ClickResult(verified=False, detail=f"pressed {key}{note}")

    def answer_dialog(self, accept: bool, text: str | None = None) -> ClickResult:
        """Accept or dismiss a native JS alert/confirm/prompt."""
        st = self.run("dialog", "status")
        if not st.get("hasDialog"):
            raise Abort("element_missing", "no JavaScript dialog is open")
        self.run("dialog", "accept" if accept else "dismiss", *([text] if accept and text is not None else []))
        return ClickResult(verified=False, detail=f"{'accepted' if accept else 'dismissed'} {st.get('type')}")

    def dialog_text(self, surfaces: list[str] | None) -> str:
        self._start()
        st = self.run("dialog", "status")
        if st.get("hasDialog"):
            return st.get("message") or ""
        return self._text("dialog[open]")

    def screenshot(self, path: Path) -> bool:
        try:
            self.run("screenshot", str(path))
            return True
        except (Abort, _NotFound):
            return False

    def current_url(self) -> str | None:
        self._start()
        return self.run("get", "url").get("url")

    def close(self) -> None:
        try:
            self.run("close")
        except (Abort, _NotFound):
            pass
