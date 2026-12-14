"""Browser driver: web apps through agent-browser (Chrome over CDP, page accessibility tree).

How lookups work, and why (agent-browser 0.45 behaviour, see issue #1):
- `click <css>` acts on the first of several matches and `find role … --name` matches substrings, both silently.
  So this driver never lets agent-browser choose: it lists candidates itself and the runner requires exactly one.
- role / name / label locators: `snapshot -i [-s <scope>]`, then parse the `[ref=eN]` lines of *that* snapshot.
  (The JSON `refs` map is cumulative across snapshots and must not be used to list current elements.)
- css / testid / placeholder locators: `get count` (hidden elements count too), then a scoped snapshot to see
  whether a single match is actually rendered, and to get its ref when it is interactive.
- text-only locators are presence checks inside a scope (the open modal dialog, or the page); they can't be acted on.
- Refs die when the page re-renders. For a ref from the latest snapshot, agent-browser itself acts on the one element
  with the same role and name. For an older ref, or when that fallback finds nothing, it does nothing and says so
  ("Unknown ref" / "Could not locate element"). The driver then looks the element up again with the guide's locator
  and acts once more if exactly one matches; otherwise it aborts with `dispatched: False`, which tells the runner
  nothing was sent (even on a commit step).
- A native JS alert/confirm/prompt blocks every page read. It is visible as `surface: js_dialog`; any other lookup
  while one is open aborts with `unexpected_state` instead of guessing.

Saved logins (M4): agent-browser refuses `--state` / `state load` together with `--allowed-domains`, because loading
replays every saved origin. So a person logs in once in an unrestricted, headed login session (`--login-browser`),
the state is saved to a 0600 file, and this driver replays it itself: only cookies and localStorage of hosts inside
allowed_domains, each cookie with its own HttpOnly / Secure / SameSite / expiry flags. The replay happens when the
browser has no page yet (first run, or after it was closed) and whenever the file changes. Nothing is ever written
back to the file, so a run can't overwrite a good login.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from .base import COMMON_LOCATOR_KEYS, Abort, ClickResult, Driver, Match
from .private_file import exposure, fix_hint

AGENT_BROWSER = os.environ.get("AGENT_BROWSER", "agent-browser")

NOT_FOUND = ("did not match any element", "No accessibility node found", "Element not found")
BLOCKED = re.compile(r"A JavaScript (\w+) dialog is blocking the page: \"(.*?)\"", re.S)
# a ref from the latest snapshot whose element was replaced: agent-browser looks for the one element with the same
# role and name, and says this (having done nothing) when there isn't one
STALE_FALLBACK = re.compile(r"Could not locate element with role=")
SNAP_LINE = re.compile(r'^\s*- (\S+)(?: "((?:[^"\\]|\\.)*)")?.*?\[[^\]]*\bref=(e\d+)')
SURFACES = {"dialog": "dialog[open]", "page": None, "js_dialog": None}
STATE_DIR = Path.home() / ".config" / "guide-server" / "browser-state"
SAME_SITE = {"strict": "Strict", "lax": "Lax", "none": "None"}


def host_allowed(url: str, allowed: list[str]) -> bool:
    """`allowed` entries are host names, or `*.example.com` for any subdomain (as agent-browser uses them)."""
    host = (urlsplit(url).hostname or "").lower()
    for d in allowed:
        d = d.lower()
        if host == d or (d.startswith("*.") and (host == d[2:] or host.endswith(d[1:]))):
            return True
    return False


class _NotFound(Exception):
    pass


class _Stale(Abort):
    """The ref no longer exists (the page re-rendered). Nothing was dispatched."""

    def __init__(self, detail: str):
        super().__init__("element_stale", detail, {"dispatched": False})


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
        self.state_path = Path(os.path.expanduser(cfg["state"])) if cfg.get("state") else STATE_DIR / f"{self.session}.json"
        self.replay_state = True      # False for the login session itself
        self._state_loaded: int | None = None  # mtime_ns of the state file replayed into this browser
        self._checked = False         # start check done for the current run
        self.attach: list[str] = []   # e.g. ["--auto-connect"]: drive an existing Chrome (login import only)

    @property
    def headed(self) -> bool:
        return self._headed

    # ---- agent-browser CLI ---------------------------------------------------

    def run(self, *args: str, timeout: float = 60, stdin: str | None = None) -> dict:
        cmd = [AGENT_BROWSER, "--session", self.session, "--json", "--no-auto-dialog", *self.attach]
        if self.allowed_domains:
            cmd += ["--allowed-domains", ",".join(self.allowed_domains)]
        if self._headed:
            cmd.append("--headed")
        cmd += list(args)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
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
        if "Unknown ref" in err or STALE_FALLBACK.search(err):
            raise _Stale(f"{' '.join(args[:2])}: {err[:200]}")
        if any(s in err for s in NOT_FOUND):
            raise _NotFound(err)
        raise Abort("action_failed" if args and args[0] in ("click", "fill", "dialog", "select", "focus", "press")
                    else "browser_error",
                    f"{' '.join(args[:2])}: {err[:300]}")

    def begin_run(self) -> None:
        self._checked = False

    def _start(self, open_page: bool = True) -> None:
        """Once per run: if the browser has no page yet, or the saved login changed, replay the login and open
        start_url (open_page=False when the caller is about to navigate anyway)."""
        if self._checked:
            return
        self._checked = True
        try:
            url = self.run("get", "url").get("url") or ""
        except (Abort, _NotFound):
            url = ""
        fresh = not url or url.startswith(("about:", "chrome:"))
        stamp = self._state_stamp() if self.replay_state else None
        if fresh:
            self._state_loaded = None  # a new browser: nothing of the old replay survives
        if stamp is not None and stamp != self._state_loaded:
            self._replay_state()
            self._state_loaded = stamp
            fresh = True  # the replay left the page on some origin's root
        if fresh and open_page:
            self.run("open", self.start_url)

    # ---- saved login -----------------------------------------------------------

    def _allowed(self, url: str) -> bool:
        return not self.allowed_domains or host_allowed(url, self.allowed_domains)

    def _state_stamp(self) -> int | None:
        try:
            st = self.state_path.stat()
        except FileNotFoundError:
            return None
        if why := exposure(self.state_path):
            raise Abort("auth_state_error", f"the saved login {self.state_path.name} is {why} "
                        f"(run: {fix_hint(self.state_path)})")
        return st.st_mtime_ns

    def _replay_state(self) -> None:
        """Replay cookies and localStorage of allowed hosts from the saved login (values never reach the result)."""
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            cookies = [c for c in data.get("cookies") or []
                       if self._allowed("http://" + str(c.get("domain", "")).lstrip(".") + "/")]
            origins = [o for o in data.get("origins") or [] if self._allowed(str(o.get("origin", "")))]
        except (OSError, ValueError, AttributeError) as e:
            raise Abort("auth_state_error", f"cannot read the saved login {self.state_path.name}: {type(e).__name__}")
        for c in cookies:
            args = ["cookies", "set", str(c["name"]), str(c["value"]), "--domain", str(c["domain"]),
                    "--path", str(c.get("path") or "/")]
            if c.get("httpOnly"):
                args.append("--http-only")
            if c.get("secure"):
                args.append("--secure")
            if str(c.get("sameSite", "")).lower() in SAME_SITE:
                args += ["--same-site", SAME_SITE[str(c["sameSite"]).lower()]]
            if not c.get("session") and float(c.get("expires") or -1) > 0:
                args += ["--expires", str(int(c["expires"]))]
            try:
                self.run(*args)
            except (Abort, _NotFound):
                raise Abort("auth_state_error", f"could not restore cookie {c['name']!r} for {c['domain']}") from None
        for o in origins:
            items = [[str(i["name"]), str(i["value"])] for i in o.get("localStorage") or []]
            if not items:
                continue
            self.run("open", str(o["origin"]).rstrip("/") + "/")
            js = ("(() => { const kv = %s; for (const [k, v] of kv) localStorage.setItem(k, v); return kv.length })()"
                  % json.dumps(items, ensure_ascii=False))
            self.run("eval", "--stdin", stdin=js)

    def save_state(self, path: Path) -> dict:
        """Save this session's login to `path` (0600, directory 0700, atomic replace). Returns counts only."""
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.unlink(missing_ok=True)
        self.run("state", "save", str(tmp))
        os.chmod(tmp, 0o600)
        data = json.loads(tmp.read_text(encoding="utf-8"))
        os.replace(tmp, path)
        return self.state_counts(data)

    def read_page_login(self) -> dict:
        """The current page's login, in `state save` format: the cookies the browser sends to this page (HttpOnly
        ones included) and its origin's localStorage. Nothing from other sites is read."""
        cookies = self.run("cookies", "get").get("cookies") or []
        parts = urlsplit(self.run("get", "url").get("url") or "")
        origin = f"{parts.scheme}://{parts.netloc}"
        raw = self.run("eval", "JSON.stringify(Object.entries(localStorage))").get("result")
        items = json.loads(raw) if isinstance(raw, str) else (raw or [])
        storage = [{"name": str(k), "value": str(v)} for k, v in items]
        return {"cookies": cookies, "origins": [{"origin": origin, "localStorage": storage}] if storage else []}

    @staticmethod
    def write_state(path: Path, data: dict) -> None:
        """Write a login file the way save_state does: 0600, directory 0700, atomic replace."""
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)

    def state_counts(self, data: dict) -> dict:
        cookies, origins = data.get("cookies") or [], data.get("origins") or []
        return {"cookies": len(cookies), "origins": len(origins),
                "allowed_cookies": sum(self._allowed("http://" + str(c.get("domain", "")).lstrip(".") + "/")
                                       for c in cookies),
                "allowed_origins": sum(self._allowed(str(o.get("origin", ""))) for o in origins)}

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
        found = self._find(loc, within)
        for m in found:  # remembered so a ref that went stale can be looked up again
            m.raw.setdefault("loc", loc)
            m.raw.setdefault("within", within)
        return found

    def _refind(self, m: Match) -> Match:
        loc = m.raw.get("loc")
        found = [x for x in self.find(loc, m.raw.get("within")) if x.raw.get("actionable")] if loc else []
        if len(found) > 1 and loc.get("pick") in ("first", "last"):
            found = [found[-1] if loc["pick"] == "last" else found[0]]
        if len(found) != 1:
            raise Abort("element_missing" if not found else "element_ambiguous",
                        f"{m.ref} went stale (the page re-rendered) and looking it up again found {len(found)}",
                        {"dispatched": False})
        return found[0]

    def _do(self, m: Match, verb: str, *rest: str) -> tuple[dict, bool]:
        """Run `verb <ref> rest…`; if the ref went stale, look the element up again and try once more."""
        try:
            return self.run(verb, self._actionable(m), *rest), False
        except _Stale:
            pass
        return self.run(verb, self._actionable(self._refind(m)), *rest), True

    def _find(self, loc: dict, within: Match | None = None) -> list[Match]:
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
        data, refound = self._do(m, "click")
        note = ("; re-found after a re-render" if refound else "") + \
               ("; a JavaScript dialog opened" if data.get("dialogOpened") else "")
        # agent-browser reports the click as dispatched, not its effect: the next step must prove it.
        return ClickResult(verified=False, detail=f"dispatched{note}")

    def set_value(self, m: Match, value: str) -> None:
        self._do(m, "fill", "--", value)

    def value_of(self, m: Match) -> str | None:
        if m.ref == "js_dialog" or not m.raw.get("actionable"):
            return m.value
        try:
            try:
                v = self.run("get", "value", m.ref).get("value")
            except _Stale:
                m = self._refind(m)
                v = self.run("get", "value", m.ref).get("value")
        except _NotFound:
            return None
        return v if v not in (None, "") else self._text(m.ref) or v

    def navigate(self, url: str) -> None:
        self._start(open_page=False)
        self.run("open", url)

    def select(self, m: Match, value: str, by: str = "label") -> None:
        self._do(m, "select", "--by", by, "--", value)

    def press(self, key: str, m: Match | None = None) -> ClickResult:
        self._start()
        if m is not None:
            self._do(m, "focus")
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
