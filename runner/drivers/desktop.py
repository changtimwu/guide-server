"""Desktop driver: native apps through agent-desktop (OS accessibility tree: macOS AX, Windows UI Automation).

Which window: by default every lookup is scoped to the app (`--app`). A guide's top-level `window:` narrows it to
one of the app's windows, chosen once per run from `list-windows`: the window whose own id is `native_id`, whose
title is `title`, and/or that `contains` an element with that id. Zero or several such windows abort the run. That
matters when the app is a host process with more than one window (e.g. a WPF window inside powershell.exe, next
to the console). Lookups with a `surface` (dialogs, sheets) stay app-wide, because a dialog may be its own window.

Windows (UI Automation), as measured with agent-desktop 1.4.0 on the WPF nursing mock (#2):
- A Win32 MessageBox (#32770) is a child `window` (states: modal) of its owner, found in the owner's window scope.
  `--surface alert` doesn't exist there and `sheet` refuses it. Its buttons swallow a headed click and take an
  unfocused headless click as focus only, so in headed mode the driver focuses an element inside a child window
  (headed) and then clicks it headless. A headless guide can't focus, and its first click there does nothing.
- A ListBox or DataGrid has no Select action of its own: an item is selected by clicking it (a grid row by
  clicking one of its cells). A ComboBox can only be opened headed; its choice is read back from the item's
  `selected` state (the box has no value), and its items stay in the tree under the box once it has been opened.
- A text label's text is its name (value is null); a DataGrid has no value or text: it is read row by row.
- `find --state` has no `enabled`: a locator's `states: [enabled]` is checked here as "not disabled".
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

from .base import COMMON_LOCATOR_KEYS, Abort, ClickResult, Driver, Match



def _find_cli() -> str:
    """The agent-desktop executable. On Windows npm installs a .cmd shim, which subprocess can't start without a
    shell, so the native exe from the npm package is used instead (faster too: no Node launcher)."""
    if os.environ.get("AGENT_DESKTOP"):
        return os.environ["AGENT_DESKTOP"]
    found = shutil.which("agent-desktop")
    if found and found.lower().endswith(".cmd"):
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
        exe = Path(found).parent / "node_modules" / "agent-desktop" / "bin" / f"agent-desktop-win32-{arch}.exe"
        if exe.is_file():
            return str(exe)
    return found or "agent-desktop"


AGENT_DESKTOP = _find_cli()

# agent-desktop errors that mean "not there (yet)": polling treats them as no match.
NOT_FOUND_CODES = ("NOT_FOUND", "ELEMENT_NOT_FOUND", "WINDOW_NOT_FOUND", "SURFACE_NOT_FOUND",
                   "APP_NOT_FOUND", "ACTION_NOT_SUPPORTED")


class DesktopDriver(Driver):
    kind = "desktop"
    locator_keys = COMMON_LOCATOR_KEYS | {"native_id", "surface", "states", "window_id"}

    def __init__(self, guide: dict):
        super().__init__(guide)
        req = guide.get("requires") or {}
        self._headed = bool(req.get("headed"))
        self._typed = self._headed and req.get("text_input", "typed") == "typed"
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
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)  # agent-desktop speaks UTF-8; Windows' default codepage would garble it
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError:
            raise Abort("agent_desktop_bad_output", f"{' '.join(cmd[:3])}…: {p.stdout[:200]} {p.stderr[:200]}")

    def _act(self, verb: str, ref: str, value: str | None = None, *extra: str, headed: bool | None = None) -> dict:
        env = self.run(verb, ref, *extra, *(["--stdin"] if value is not None else []), stdin=value, headed=headed)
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
        states = list(loc.get("states", []))
        for st in states:
            if st != "enabled":  # agent-desktop has a `disabled` state but no `enabled` one: filtered below
                args += ["--state", st]
        if within:
            args += ["--root", within.ref]
        env = self.run(*args, headed=False)
        if not env.get("ok"):
            if env.get("error", {}).get("code") in NOT_FOUND_CODES:
                return []
            raise Abort("find_failed", json.dumps(env.get("error"), ensure_ascii=False)[:400])
        return [Match(ref=m.get("ref_id"), name=m.get("name"), value=m.get("value"), raw=m)
                for m in env["data"].get("matches", [])
                if "enabled" not in states or "disabled" not in (m.get("states") or [])]

    def value_of(self, m: Match) -> str | None:
        if m.raw.get("role") in ("grid", "table"):
            return self._table_text(m)
        return m.value if m.value is not None else m.name  # a label (Windows TextBlock) carries its text as name

    def _table_text(self, table: Match) -> str:
        """A grid as JSON: one object per row, {column header: cell value}, plus the row's own name as `_row`."""
        env = self.run("snapshot", *self._scope(), "--root", table.ref, headed=False)
        if not env.get("ok"):
            raise Abort("action_failed", f"snapshot {table.ref}: {env.get('error', {}).get('code')}")
        root = env["data"].get("tree", {})
        headers: list[str] = []
        rows: list[dict] = []

        def walk(n: dict) -> None:
            if n.get("role") == "column" and n.get("name"):
                headers.append(n["name"])
            elif n.get("role") == "row":
                cells = [c for c in n.get("children", []) if c.get("role") == "cell"]
                row = {"_row": n.get("name")}
                for i, c in enumerate(cells):
                    row[headers[i] if i < len(headers) else str(i)] = c["value"] if c.get("value") is not None else c.get("name")
                rows.append(row)
                return
            for c in n.get("children", []):
                walk(c)

        walk(root)
        return json.dumps(rows, ensure_ascii=False)

    def click(self, m: Match) -> ClickResult:
        headed = None
        if self._headed and any(str(p).startswith("window") for p in (m.raw.get("path") or [])[1:]):
            # A button in a Win32 MessageBox (a child window) swallows a headed click, and an unfocused one takes
            # a headless click as focus only. Measured on Windows (#2): headed focus, then a headless click, works.
            self._act("focus", m.ref)
            headed = False
        delivery = self._act("click", m.ref, headed=headed).get("disposition", {}).get("delivery")
        return ClickResult(verified=delivery == "delivered_verified", detail=f"delivery={delivery}")

    def set_value(self, m: Match, value: str) -> None:
        # Headed guides type real keystrokes (some apps ignore AX value changes) unless `requires.text_input:
        # semantic`; headless sets the value.
        self._act("type" if self._typed else "set-value", m.ref, value)

    def expand(self, m: Match) -> None:
        self._act("expand", m.ref)

    def select_item(self, item: Match, owner: Match, dropdown: bool) -> str:
        label = item.name or item.value
        if not label:
            raise Abort("action_failed", f"select {item.ref}: the item has no name to select it by",
                        {"dispatched": False})
        try:
            self._act("select", owner.ref, None, label)
        except Abort as e:
            if dropdown or "ACTION_NOT_SUPPORTED" not in e.detail:
                raise
            self._select_by_click(item)  # a WPF ListBox / DataGrid has no Select action of its own
        if dropdown:
            try:
                self._act("collapse", owner.ref)
            except Abort:
                pass  # most dropdowns close by themselves after a choice; the runner reads the result back
        return label

    def _select_by_click(self, item: Match) -> None:
        """Click a list item to select it; a grid row is selected through one of its cells (clicking the row
        itself only runs its default action)."""
        target = item.ref
        if item.raw.get("role") == "row":
            env = self.run("find", *self._scope(), "--root", item.ref, "--role", "cell", headed=False)
            cells = env["data"].get("matches", []) if env.get("ok") else []
            if not cells:
                raise Abort("action_failed", f"select {item.ref}: the row has no cell to click", {"dispatched": False})
            target = cells[0]["ref_id"]
        self._act("click", target)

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

    def screenshot(self, path: Path) -> list[Path]:
        try:
            scope = self._scope()
        except Abort:
            scope = ["--app", self.app]  # an audit screenshot must not turn into an error of its own
        shots = [path] if self.run("screenshot", *scope, str(path), headed=False).get("ok") else []
        try:
            shots += self._dialog_shots(path)
        except (Abort, KeyError, TypeError):
            pass
        return shots

    def _dialog_shots(self, path: Path) -> list[Path]:
        """A modal child window (a Windows MessageBox) is a window of its own, so a screenshot of the chosen window
        leaves it out (#2, W3). Each open one is saved next to `path` as <stem>-dialog[-N].png."""
        if not self.window_spec or not self._window_id:
            return []
        env = self.run("find", "--window-id", self._window_id, "--role", "window", "--state", "modal", headed=False)
        titles = {m.get("name") for m in env["data"].get("matches", [])} if env.get("ok") else set()
        if not titles:
            return []
        wins = self.run("list-windows", "--app", self.app, headed=False)
        wins = (wins.get("data") or []) if wins.get("ok") else []
        pid = next((w.get("pid") for w in wins if w.get("id") == self._window_id), None)
        shots = []
        for w in wins:
            if w.get("id") != self._window_id and w.get("pid") == pid and w.get("title") in titles:
                out = path.with_name(f"{path.stem}-dialog{'-' + str(len(shots) + 1) if shots else ''}.png")
                if self.run("screenshot", "--window-id", w["id"], str(out), headed=False).get("ok"):
                    shots.append(out)
        return shots
