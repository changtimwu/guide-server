#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6"]
# ///
"""
Prototype RPA runner: replays an LLM-written "guide" against a desktop app through agent-desktop,
with no LLM at runtime.

  uv run runner/rpa_runner.py guides/mocktrader.yaml buy symbol=2330 qty=1000 price=1050 [--dry-run]
  uv run runner/rpa_runner.py guides/mocktrader.yaml --serve 127.0.0.1:8765
      (every request needs `Authorization: Bearer <token>`; token from $GUIDE_SERVER_TOKEN or --token-file)
  uv run runner/rpa_runner.py guides/mocktrader.yaml --serve 0.0.0.0:8765 \
      --tls-cert server.crt --tls-key server.key [--tls-client-ca ca.crt]      (HTTPS, optional mTLS)
  uv run runner/rpa_runner.py guides/mockwebtrader.yaml --login-browser
      (web apps: a person logs in once in a browser window; the login is saved 0600 and replayed by later runs)
  uv run runner/rpa_runner.py guides/mockwebtrader.yaml --import-login-from-chrome [--chrome-cdp PORT]
      (or copy the site's login from the Chrome you already use; it needs remote debugging turned on)

The guide stores *lookups* (role / name / native_id / text / surface), never refs. Every step finds its
element fresh, acts, and verifies. Anything unexpected aborts; nothing is ever improvised.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import ssl
import sqlite3
import sys
import threading
import urllib.parse
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

from drivers import Abort, BrowserDriver, Driver, Match, make_driver
from drivers.private_file import exposure, fix_hint
from guide_schema import PLACEHOLDER, checked_value, host_allowed, resolve_url, step_verb, validate_guide

POLL_S = 0.3
# aborts that happen before the app is looked at, or that say something more specific than "logged out"
NOT_UI_REASONS = {"bad_params", "limit", "guide_error", "auth_state_error"}


# --------------------------------------------------------------------------- runner


def fill(obj: Any, params: dict) -> Any:
    """Substitute {param} placeholders in strings, recursively (regex counts like {4} are not placeholders)."""
    if isinstance(obj, str):
        return PLACEHOLDER.sub(lambda m: str(params[m.group(1)]) if m.group(1) in params else m.group(0), obj)
    if isinstance(obj, list):
        return [fill(x, params) for x in obj]
    if isinstance(obj, dict):
        return {k: fill(v, params) for k, v in obj.items()}
    return obj


@dataclass
class RunResult:
    ok: bool
    action: str
    params: dict
    dry_run: bool
    started: str
    steps: list[dict] = field(default_factory=list)
    error: dict | None = None
    committed: bool = False
    commit_attempted: bool = False
    audit: list[str] = field(default_factory=list)


class Runner:
    def __init__(self, guide: dict, audit_dir: Path | None = None):
        self.guide = guide
        self.elements: dict[str, dict] = guide.get("elements", {})
        self.audit_dir = audit_dir
        self.driver: Driver = make_driver(guide)
        self.validate()

    def validate(self) -> None:
        """Fail at load time, not mid-run (guide_schema.validate_guide lists every problem at once)."""
        validate_guide(self.guide, self.driver)

    # ---- element resolution -------------------------------------------------

    def locator(self, key: str, params: dict) -> dict:
        if key not in self.elements:
            raise Abort("guide_error", f"unknown element '{key}'")
        return fill(self.elements[key], params)

    def matches(self, key: str, params: dict) -> list[Match]:
        loc = self.locator(key, params)
        within = self.resolve(loc["within"], params) if loc.get("within") else None
        return self.driver.find(loc, within)

    def resolve(self, key: str, params: dict) -> Match:
        """Return exactly one freshly found element; fail closed on zero or many."""
        loc = self.locator(key, params)
        found = self.matches(key, params)
        pick = loc.get("pick")  # "first" / "last" only if the guide author says duplicates are expected
        if not found:
            raise Abort("element_missing", f"'{key}' not found", loc)
        if len(found) > 1 and pick not in ("first", "last"):
            raise Abort("element_ambiguous", f"'{key}' matched {len(found)} elements", [m.ref for m in found])
        return found[-1] if pick == "last" else found[0]

    def wait_for(self, key: str, params: dict, timeout_ms: int, gone: bool = False,
                 fail_if: list[str] | None = None) -> None:
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            for bad in fail_if or []:
                if self.matches(bad, params):
                    raise Abort("unexpected_state", f"'{bad}' appeared while waiting for '{key}'", bad)
            present = bool(self.matches(key, params))
            if present != gone:
                return
            if time.monotonic() >= deadline:
                raise Abort("timeout", f"waited {timeout_ms} ms for '{key}' to {'disappear' if gone else 'appear'}")
            time.sleep(POLL_S)

    # ---- actions ------------------------------------------------------------

    def screenshot(self, label: str, result: RunResult) -> None:
        if not self.audit_dir:
            return
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        path = self.audit_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{result.action}-{label}.png"
        got = self.driver.screenshot(path)  # True, or the files written (a desktop dialog may add its own)
        if got:
            result.audit += [str(p) for p in got] if isinstance(got, list) else [str(path)]

    # ---- guard rails --------------------------------------------------------

    def check_params(self, action: dict, params: dict) -> None:
        for p in action.get("params", []):
            name = p if isinstance(p, str) else p["name"]
            if name not in params:
                raise Abort("bad_params", f"missing '{name}'")
            if isinstance(p, dict):
                v = str(params[name])
                if "pattern" in p and not re.fullmatch(p["pattern"], v):
                    raise Abort("bad_params", f"'{name}'={v!r} does not match {p['pattern']}")
                if p.get("type") in ("int", "number"):
                    try:
                        num = int(v) if p["type"] == "int" else float(v)
                    except ValueError:
                        raise Abort("bad_params", f"'{name}'={v!r} is not {p['type']}")
                    if "min" in p and num < p["min"]:
                        raise Abort("limit", f"'{name}'={num} < min {p['min']}")
                    if "max" in p and num > p["max"]:
                        raise Abort("limit", f"'{name}'={num} > max {p['max']}")
                if "allowed" in p and v not in [str(a) for a in p["allowed"]]:
                    raise Abort("limit", f"'{name}'={v!r} not in allowed list")
        for lim in action.get("limits", []):
            expr = fill(lim["max_product"], params)  # e.g. ["{qty}", "{price}"]
            prod = 1.0
            for x in expr:
                prod *= float(x)
            if prod > float(lim["max"]):
                raise Abort("limit", f"{lim.get('name', 'product')}={prod:g} > max {lim['max']}")

    # ---- main loop ----------------------------------------------------------

    def run(self, action_name: str, params: dict, dry_run: bool = False) -> RunResult:
        result = RunResult(ok=False, action=action_name, params=params, dry_run=dry_run,
                           started=datetime.now().isoformat(timespec="seconds"))
        actions = self.guide.get("actions", {})
        if action_name not in actions:
            result.error = {"reason": "guide_error", "detail": f"unknown action '{action_name}'"}
            return result
        action = actions[action_name]
        try:
            self.check_params(action, params)
            self.driver.begin_run()
            for i, raw in enumerate(action["steps"]):
                step = fill(raw, params)
                verb, arg = step_verb(step)
                commit = bool(raw.get("commit")) if isinstance(raw, dict) else False
                if commit and dry_run:
                    result.steps.append({"i": i, "step": verb, "ok": True, "skipped": "dry_run (commit step)"})
                    self.screenshot("dryrun-before-commit", result)
                    self._abort_cleanup(action, params, result)
                    result.ok = True
                    return result
                t0 = time.monotonic()
                if commit:
                    if not any(a.endswith("-confirm.png") for a in result.audit):
                        self.screenshot("confirm", result)  # the screen just before the irreversible step
                    result.commit_attempted = True  # from here on the outcome may be irreversible
                try:
                    detail = self.step(verb, arg, params, result, commit)
                except Abort as e:
                    if commit and isinstance(e.data, dict) and e.data.get("dispatched") is False:
                        result.commit_attempted = False  # the driver knows nothing was sent
                    raise
                result.steps.append({"i": i, "step": verb, "ok": True,
                                     "ms": int((time.monotonic() - t0) * 1000), **({"detail": detail} if detail else {})})
                if commit:
                    result.committed = True
            result.ok = True
        except Abort as e:
            if not result.commit_attempted and e.reason not in NOT_UI_REASONS and self.logged_out():
                key = self.guide["logged_out_when"]
                e = Abort("auth_expired", f"the app shows '{key}': the login has expired or was never saved. "
                          "Log in again (browser guides: --login-browser or --import-login-from-chrome); "
                          "nothing was committed. "
                          f"[{e.reason}: {e.detail}]", e.data)
            result.error = {"reason": e.reason, "detail": e.detail, "data": e.data,
                            "after_commit": result.commit_attempted}
            touched_ui = bool(result.steps)
            result.steps.append({"step": "ABORT", "ok": False, "reason": e.reason, "detail": e.detail})
            if touched_ui:
                self.screenshot("abort", result)
                if not result.commit_attempted:
                    self._abort_cleanup(action, params, result)
        return result

    def select_item(self, item_key: str, open_key: str | None, params: dict) -> str:
        """Select an element found by its own lookup (e.g. a list item whose id is a chart number) through the
        control that owns it: the dropdown to `open` first, or the list the item is `within`. Then read back."""
        owner_key = open_key or self.elements[item_key]["within"]
        owner = self.resolve(owner_key, params)
        if open_key:
            self.driver.expand(owner)  # a dropdown's items exist only while it is open (WPF, many others)
            owner = self.resolve(owner_key, params)  # refs are per lookup: opening it changed the tree
        item = self.resolve(item_key, params)
        label = self.driver.select_item(item, owner, dropdown=bool(open_key))
        if open_key:
            # A WPF ComboBox has no value or name of its own, but its items stay in the tree (Windows, #2): the
            # item reads back as selected. Where the items are gone once it is closed, the box shows the label.
            items = self.matches(item_key, params)
            if len(items) == 1 and self.driver.is_selected(items[0]) is True:
                return f"selected {label!r}"
            box = self.resolve(open_key, params)
            shown = (self.driver.value_of(box) or box.name or "").strip()
            if shown != label:
                raise Abort("verify_failed", f"'{open_key}' shows {shown!r} after selecting {label!r}")
        elif self.driver.is_selected(self.resolve(item_key, params)) is not True:
            raise Abort("verify_failed", f"'{item_key}' is not selected after selecting it")
        return f"selected {label!r}"

    def logged_out(self) -> bool:
        """True if the guide's logged_out_when element is on screen (best effort: False if it can't be checked)."""
        key = self.guide.get("logged_out_when")
        if not key:
            return False
        try:
            return bool(self.matches(key, {}))
        except Abort:
            return False

    def _abort_cleanup(self, action: dict, params: dict, result: RunResult) -> None:
        """Best-effort steps to leave the app in a neutral state (e.g. cancel an open dialog)."""
        for raw in action.get("on_abort", []):
            step = fill(raw, params)
            verb, arg = step_verb(step)
            try:
                if verb == "dismiss_dialog_if_present":
                    if self.driver.find({"surface": "js_dialog"}):
                        res = self.driver.answer_dialog(accept=False)
                        result.steps.append({"step": "cleanup", "dialog": res.detail})
                if verb == "click_if_present":
                    if self.matches(arg, params):
                        self.driver.click(self.resolve(arg, params))
                        result.steps.append({"step": "cleanup", "clicked": arg})
            except Abort as e:
                result.steps.append({"step": "cleanup_failed", "detail": e.detail})

    def step(self, verb: str, arg: Any, params: dict, result: RunResult, commit: bool) -> str | None:
        if verb == "precheck":
            for key in ([arg["exists"]] if isinstance(arg.get("exists"), str) else arg.get("exists", [])):
                if not self.matches(key, params):
                    raise Abort("precheck_failed", f"'{key}' not present")
            for key in ([arg["absent"]] if isinstance(arg.get("absent"), str) else arg.get("absent", [])):
                if self.matches(key, params):
                    raise Abort("precheck_failed", f"'{key}' is present")
            return None
        if verb == "set_value":
            self.driver.set_value(self.resolve(arg["target"], params), str(arg["value"]))
            return None
        if verb == "verify" and "url_matches" in arg:
            url = self.driver.current_url() or ""
            if not re.search(str(arg["url_matches"]), url):
                raise Abort("verify_failed", f"page is {url!r}, expected to match {arg['url_matches']!r}")
            return f"url={url!r}"
        if verb == "verify":
            loc_matches = self.matches(arg["target"], params)
            if len(loc_matches) != 1:
                raise Abort("verify_failed", f"'{arg['target']}' matched {len(loc_matches)}")
            actual = (self.driver.value_of(loc_matches[0]) or "").strip()
            if "value_equals" in arg and actual != str(arg["value_equals"]):
                raise Abort("verify_failed", f"'{arg['target']}' value {actual!r} != {arg['value_equals']!r}")
            if "value_contains" in arg and str(arg["value_contains"]) not in actual:
                raise Abort("verify_failed", f"'{arg['target']}' value {actual!r} lacks {arg['value_contains']!r}")
            if "value_matches" in arg and not re.search(str(arg["value_matches"]), actual):
                raise Abort("verify_failed", f"'{arg['target']}' value {actual!r} doesn't match {arg['value_matches']!r}")
            return f"value={actual!r}"
        if verb == "click":
            target = arg["target"] if isinstance(arg, dict) else arg
            res = self.driver.click(self.resolve(target, params))
            if commit and not res.verified:
                # Not an error by itself; the following wait must prove the outcome. Never retry a commit.
                return f"{res.detail} (outcome must be proven by next step)"
            return res.detail
        if verb == "wait":
            key = arg.get("appears") or arg.get("gone")
            self.wait_for(key, params, int(arg.get("timeout_ms", 5000)), gone="gone" in arg,
                          fail_if=arg.get("fail_if"))
            return None
        if verb == "verify_dialog_shows":
            texts = arg if isinstance(arg, list) else arg["contains"]
            blob = self.driver.dialog_text(None if isinstance(arg, list) else arg.get("surfaces"))
            missing = [t for t in texts if str(t) not in blob]
            if missing:
                raise Abort("verify_failed", f"dialog does not show {missing}", blob[:400])
            self.screenshot("confirm", result)
            return f"dialog shows {texts}"
        if verb == "read":
            found = self.matches(arg["target"], params)
            val = (self.driver.value_of(found[0]) or found[0].name) if found else None
            return f"{arg['target']}={val!r}"
        if verb == "navigate":
            b = self.guide.get("browser") or {}
            url = resolve_url(b.get("start_url", ""), arg.get("url") if isinstance(arg, dict) else arg)
            if b.get("allowed_domains") and not host_allowed(url, b["allowed_domains"]):
                raise Abort("navigation_blocked", f"{url!r} is not within allowed_domains")
            self.driver.navigate(url)
            return f"url={self.driver.current_url()!r}"
        if verb == "select" and "value" in arg:
            self.driver.select(self.resolve(arg["target"], params), str(arg["value"]), arg.get("by", "label"))
            return None
        if verb == "select":
            return self.select_item(arg["target"], arg.get("open"), params)
        if verb == "check":
            want = checked_value(arg["checked"])
            self.driver.set_checked(self.resolve(arg["target"], params), want)
            now = self.driver.is_checked(self.resolve(arg["target"], params))  # read back from a fresh lookup
            if now is not want:
                raise Abort("verify_failed", f"'{arg['target']}' is {'checked' if now else 'unchecked'} "
                            f"after setting it {'checked' if want else 'unchecked'}")
            return f"checked={want}"
        if verb == "press":
            target = self.resolve(arg["target"], params) if arg.get("target") else None
            res = self.driver.press(str(arg["key"]), target)
            if commit and not res.verified:
                return f"{res.detail} (outcome must be proven by next step)"
            return res.detail
        if verb == "dialog":
            res = self.driver.answer_dialog(accept=arg == "accept")
            if commit and not res.verified:
                return f"{res.detail} (outcome must be proven by next step)"
            return res.detail
        raise Abort("guide_error", f"unknown step '{verb}'")


# --------------------------------------------------------------------------- CLI / server


def load_guide(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) if path.suffix in (".yaml", ".yml") else json.load(f)


def load_or_create_token(token_file: Path) -> tuple[str, str]:
    """Token from $GUIDE_SERVER_TOKEN, else from token_file (created 0600 with a random token if missing)."""
    env = os.environ.get("GUIDE_SERVER_TOKEN", "").strip()
    if env:
        if len(env) < 16:
            sys.exit("GUIDE_SERVER_TOKEN is too short (need at least 16 characters)")
        return env, "$GUIDE_SERVER_TOKEN"
    if token_file.exists():
        if why := exposure(token_file):
            sys.exit(f"{token_file} is {why}; run: {fix_hint(token_file)}")
        tok = token_file.read_text().strip()
        if len(tok) < 16:
            sys.exit(f"token in {token_file} is too short (need at least 16 characters)")
        return tok, str(token_file)
    token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tok = secrets.token_urlsafe(32)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    return tok, f"{token_file} (newly created)"


def tls_context(cert: Path, key: Path, client_ca: Path | None) -> ssl.SSLContext:
    """Server-side TLS (1.2+). With client_ca, every client must present a certificate signed by it (mTLS)."""
    for f in [cert, key] + ([client_ca] if client_ca else []):
        if not f.is_file():
            sys.exit(f"TLS file not found: {f}")
    if why := exposure(key):
        sys.exit(f"{key} is {why}; run: {fix_hint(key)}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(cert, key)
        if client_ca:
            ctx.load_verify_locations(client_ca)
            ctx.verify_mode = ssl.CERT_REQUIRED
    except (ssl.SSLError, OSError) as e:
        sys.exit(f"cannot load TLS files: {e}")
    return ctx


KEY_RE = re.compile(r"[\x21-\x7e]{1,255}")  # printable ASCII, no spaces


def has_commit_step(action: dict) -> bool:
    return any(isinstance(st, dict) and st.get("commit") for st in action.get("steps", []))


class IdempotencyStore:
    """Persistent Idempotency-Key records (SQLite), so a retried request never repeats an order.

    status: in_progress (a run owns the key) or completed (stored response is replayed).
    A key left in_progress by a previous server process means the run was interrupted and its outcome is
    unknown: it is never re-run automatically; a person checks the app and clears it with --forget-key.
    """

    def __init__(self, path: Path, ttl_days: float):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # stored results are sensitive
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS idem (
            key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, status TEXT NOT NULL, instance TEXT NOT NULL,
            http_status INTEGER, body TEXT, created REAL NOT NULL, updated REAL NOT NULL)""")
        self.db.execute("DELETE FROM idem WHERE status = 'completed' AND updated < ?",
                        (time.time() - ttl_days * 86400,))
        self.instance = uuid.uuid4().hex
        self.mu = threading.Lock()
        self.path = path

    @staticmethod
    def fingerprint(action: str, params: dict, dry_run: bool) -> str:
        canon = json.dumps({"action": action, "params": {k: str(v) for k, v in params.items()},
                            "dry_run": dry_run}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canon.encode()).hexdigest()

    def claim(self, key: str, fp: str) -> tuple[str, dict | None]:
        """Returns ("claimed", None) if this request now owns the key, else (verdict, stored row)."""
        now = time.time()
        with self.mu:
            row = self.db.execute("SELECT fingerprint, status, instance, http_status, body, created FROM idem "
                                  "WHERE key = ?", (key,)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO idem VALUES (?, ?, 'in_progress', ?, NULL, NULL, ?, ?)",
                                (key, fp, self.instance, now, now))
                return "claimed", None
        fingerprint, status, instance, http_status, body, created = row
        info = {"status": status, "http_status": http_status, "body": json.loads(body) if body else None,
                "created": datetime.fromtimestamp(created).isoformat(timespec="seconds")}
        if fingerprint != fp:
            return "mismatch", info
        if status == "completed":
            return "replay", info
        return ("in_progress" if instance == self.instance else "interrupted"), info

    def complete(self, key: str, http_status: int, body: dict) -> None:
        with self.mu:
            self.db.execute("UPDATE idem SET status = 'completed', http_status = ?, body = ?, updated = ? "
                            "WHERE key = ?", (http_status, json.dumps(body, ensure_ascii=False, default=str),
                                              time.time(), key))

    def release(self, key: str) -> None:
        with self.mu:
            self.db.execute("DELETE FROM idem WHERE key = ?", (key,))

    def lookup(self, key: str) -> dict | None:
        row = self.db.execute("SELECT status, instance, http_status, body, created, updated FROM idem "
                              "WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        status, instance, http_status, body, created, updated = row
        if status == "in_progress" and instance != self.instance:
            status = "interrupted"
        return {"key": key, "status": status, "http_status": http_status,
                "result": json.loads(body) if body else None,
                "created": datetime.fromtimestamp(created).isoformat(timespec="seconds"),
                "updated": datetime.fromtimestamp(updated).isoformat(timespec="seconds")}


def serve(runner: Runner, addr: str, token: str, token_source: str, allow_remote: bool,
          idem: IdempotencyStore, tls: ssl.SSLContext | None = None, tls_desc: str = "") -> None:
    """Guide Server: a token-protected HTTP(S) API that runs guide actions for a control system."""
    host, port = addr.rsplit(":", 1)
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        loopback = False
    if not loopback and not tls and not allow_remote:
        sys.exit(f"refusing to bind {host}: plain HTTP would expose the token on the network. "
                 "Use 127.0.0.1, enable TLS (--tls-cert/--tls-key), "
                 "or pass --allow-remote behind a TLS proxy / SSH tunnel.")
    lock = threading.Lock()  # one desktop, one job at a time
    expected = token.encode()

    class H(BaseHTTPRequestHandler):
        timeout = 30  # socket reads/writes (TLS handshake, request headers); not the run itself

        def _send(self, code: int, body: dict, headers: dict | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            auth = self.headers.get("Authorization", "")
            scheme, _, presented = auth.partition(" ")
            ok = scheme.lower() == "bearer" and hmac.compare_digest(presented.strip().encode(), expected)
            if not ok:
                self._send(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Bearer realm="guide-server"'})
            return ok

        def do_GET(self) -> None:
            if not self._authorized():
                return
            if self.path == "/actions":
                acts = {k: {"params": v.get("params", []), "requires_idempotency_key": has_commit_step(v)}
                        for k, v in runner.guide.get("actions", {}).items()}
                info = {"app": runner.guide["app"], "driver": runner.driver.kind}
                if isinstance(runner.driver, BrowserDriver):
                    u = urllib.parse.urlsplit(runner.driver.start_url)
                    info["origin"] = f"{u.scheme}://{u.netloc}"
                return self._send(200, {**info, "actions": acts})
            if self.path.startswith("/runs/"):
                key = urllib.parse.unquote(self.path[len("/runs/"):])
                rec = idem.lookup(key) if KEY_RE.fullmatch(key) else None
                return self._send(200, rec) if rec else self._send(404, {"error": "unknown idempotency key"})
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._authorized():
                return
            if self.path != "/run":
                return self._send(404, {"error": "not found"})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "bad json"})
            action, params, dry_run = req.get("action", ""), req.get("params", {}) or {}, bool(req.get("dry_run"))
            if not isinstance(params, dict):
                return self._send(400, {"error": "params must be an object"})
            key = self.headers.get("Idempotency-Key")
            act = runner.guide.get("actions", {}).get(action)
            if key is None:
                if act and has_commit_step(act) and not dry_run:
                    return self._send(400, {"error": "idempotency_key_required",
                                            "detail": f"'{action}' has a commit step; send an Idempotency-Key header"})
                return self._run_and_send(action, params, dry_run, None)
            if not KEY_RE.fullmatch(key):
                return self._send(400, {"error": "bad idempotency key", "detail": "1-255 printable ASCII, no spaces"})

            verdict, info = idem.claim(key, idem.fingerprint(action, params, dry_run))
            hdr = {"Idempotency-Key": key}
            if verdict == "replay":
                return self._send(info["http_status"], info["body"], {**hdr, "Idempotent-Replayed": "true"})
            if verdict == "mismatch":
                return self._send(422, {"error": "idempotency_key_reused",
                                        "detail": "this key was used for a different request"}, hdr)
            if verdict == "in_progress":
                return self._send(409, {"error": "in_progress", "detail": "a run with this key is still running; "
                                        f"poll GET /runs/{key}"}, hdr)
            if verdict == "interrupted":
                return self._send(409, {"error": "outcome_unknown",
                                        "detail": "a previous attempt with this key was interrupted (server stopped); "
                                        "it will not be re-run. Check the app (e.g. read_orders), then clear the key "
                                        "with --forget-key."}, hdr)
            self._run_and_send(action, params, dry_run, key)

        def _run_and_send(self, action: str, params: dict, dry_run: bool, key: str | None) -> None:
            if not lock.acquire(blocking=False):
                if key:
                    idem.release(key)  # nothing ran; the caller may retry with the same key
                return self._send(409, {"error": "busy: another run is in progress"})
            try:
                res = runner.run(action, params, dry_run)
            except BaseException:
                lock.release()
                raise  # key stays in_progress -> reported as outcome_unknown, never re-run blindly
            lock.release()
            code, body = (200 if res.ok else 422), res.__dict__
            if key:
                if not res.ok and not res.commit_attempted:
                    idem.release(key)  # failed before any irreversible step: safe to retry with the same key
                    body = {**body, "idempotency": "released: failed before commit, retry with the same key is safe"}
                else:
                    idem.complete(key, code, body)
            self._send(code, body, {"Idempotency-Key": key} if key else None)

        def log_message(self, fmt: str, *a: Any) -> None:
            sys.stderr.write(f"[{datetime.now():%H:%M:%S}] {fmt % a}\n")

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self) -> tuple[socket.socket, Any]:
            conn, peer = super().get_request()
            if tls:  # handshake happens lazily in the handler thread, so a slow client can't block accept()
                conn = tls.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)
            return conn, peer

        def handle_error(self, request: Any, client_address: Any) -> None:
            e = sys.exc_info()[1]
            if isinstance(e, (ssl.SSLError, ConnectionError, TimeoutError)):  # bad client, not a server bug
                sys.stderr.write(f"[{datetime.now():%H:%M:%S}] {client_address[0]} connection rejected: "
                                 f"{type(e).__name__}: {getattr(e, 'reason', None) or e}\n")
            else:
                super().handle_error(request, client_address)

    scheme = "https" if tls else "http"
    print(f"Guide Server: serving {runner.guide['app']} guide on {scheme}://{host}:{port}  (POST /run, GET /actions)\n"
          f"auth: Bearer token from {token_source}\n"
          f"tls: {tls_desc if tls else 'off (plain HTTP)'}\nidempotency store: {idem.path}", file=sys.stderr)
    srv = Server((host, int(port)), H)

    def stop(signum: int, frame: Any) -> None:
        # once: under `uv run` (or a shell job) the same signal often arrives twice, and a second one must not
        # cut the shutdown short before the browser is closed
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        # let a run in progress finish rather than pull the browser out from under a commit
        if not lock.acquire(timeout=120):
            print("a run is still in progress after 120 s; closing anyway", file=sys.stderr)
        runner.driver.close()
        print("Guide Server stopped", file=sys.stderr)


def login_browser(guide: dict, headed: bool = True, ask=input, say=print) -> Path | None:
    """A person logs in (SSO, 2FA …) in an unrestricted browser window; the login is saved 0600 for later runs.

    The login session is separate from the one runs use, and has no allowed_domains (an identity provider may live
    on another domain); only the allowed hosts' part is replayed later. Returns the saved path, or None if cancelled.
    """
    b = guide.get("browser") or {}
    run_driver = make_driver(guide)
    if not isinstance(run_driver, BrowserDriver):
        raise Abort("guide_error", "--login-browser needs a browser guide")
    login_guide = {**guide, "browser": {**b, "session": f"{run_driver.session}-login", "allowed_domains": [],
                                        "headed": headed}}
    login_guide["browser"].pop("state", None)
    checker = Runner(login_guide)
    d: BrowserDriver = checker.driver  # type: ignore[assignment]
    d.replay_state = False
    key = guide.get("logged_out_when")
    d.close()  # start from a clean login session
    try:
        d.navigate(run_driver.start_url)
        say(f"Log in to {guide['app']} in the browser window ({run_driver.start_url}).")
        while True:
            try:
                answer = ask("Press Enter when you are logged in (q to cancel): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = "q"
            if answer == "q":
                say("cancelled; nothing saved")
                return None
            d.begin_run()
            if key and checker.logged_out():
                say(f"still logged out ('{key}' is on the page); finish logging in, then press Enter")
                continue
            break
        if not key:
            say("note: the guide has no logged_out_when element, so the login could not be checked")
        counts = d.save_state(run_driver.state_path)
        say(f"saved to {run_driver.state_path} (0600): {counts['cookies']} cookies, {counts['origins']} origins; "
            f"runs will replay {counts['allowed_cookies']} cookies and {counts['allowed_origins']} origins "
            f"within allowed_domains")
        if run_driver.allowed_domains and not (counts["allowed_cookies"] or counts["allowed_origins"]):
            say("warning: nothing in this login is within allowed_domains, so runs will not be logged in")
        return run_driver.state_path
    finally:
        d.close()


def import_login_from_chrome(guide: dict, cdp: str | None = None, say=print) -> Path | None:
    """Copy the guide site's login from a Chrome that is already running (the person's everyday browser), so there
    is no separate --login-browser step. Runs stay in their own isolated browser.

    Attaches with agent-browser (--auto-connect, or --cdp <port|url>), opens start_url in a NEW tab, and reads only
    what that page gets: its cookies (HttpOnly included) and its origin's localStorage. Other sites, other tabs and
    sessionStorage are never read. The tab is closed and the session detached afterwards; Chrome keeps running.
    Refuses to save while `logged_out_when` shows. Returns the saved path, or None if Chrome isn't logged in.
    """
    b = guide.get("browser") or {}
    run_driver = make_driver(guide)
    if not isinstance(run_driver, BrowserDriver):
        raise Abort("guide_error", "--import-login-from-chrome needs a browser guide")
    # no allowed_domains: agent-browser refuses them on an attached browser (they can't be installed into pages
    # that are already open); nothing is navigated except start_url, which the guide check keeps inside them
    imp_guide = {**guide, "browser": {**b, "session": f"{run_driver.session}-import", "allowed_domains": [],
                                      "headed": False}}
    imp_guide["browser"].pop("state", None)
    checker = Runner(imp_guide)
    d: BrowserDriver = checker.driver  # type: ignore[assignment]
    d.replay_state = False
    d.attach = ["--cdp", cdp] if cdp else ["--auto-connect"]
    key = guide.get("logged_out_when")
    tab = None
    try:
        try:
            tab = d.run("tab", "new", run_driver.start_url).get("tabId")
        except Abort as e:
            raise Abort("chrome_attach_failed",
                        f"could not attach to Chrome: {e.detail}. Is Chrome running with remote debugging on "
                        "(chrome://inspect/#remote-debugging, then click Allow)? Or pass --chrome-cdp PORT") from None
        try:
            d.run("wait", "--load", "load")
        except Abort:
            pass  # a slow page: the checks below still decide
        d.begin_run()
        if key and checker.logged_out():
            say(f"Chrome is not logged in to {guide['app']} ('{key}' is on {run_driver.start_url}). Log in there "
                "first, then run this again; nothing saved")
            return None
        if not key:
            say("note: the guide has no logged_out_when element, so the login could not be checked")
        data = d.read_page_login()
        BrowserDriver.write_state(run_driver.state_path, data)
        counts = run_driver.state_counts(data)
        say(f"imported from Chrome to {run_driver.state_path} (0600): {counts['cookies']} cookies, "
            f"{counts['origins']} origins; runs will replay {counts['allowed_cookies']} cookies and "
            f"{counts['allowed_origins']} origins within allowed_domains")
        if run_driver.allowed_domains and not (counts["allowed_cookies"] or counts["allowed_origins"]):
            say("warning: nothing in this login is within allowed_domains, so runs will not be logged in")
        return run_driver.state_path
    finally:
        if tab:
            try:
                d.run("tab", "close", tab)
            except Abort:
                pass
        d.close()  # on an attached browser this only detaches; Chrome keeps running


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("guide", type=Path)
    ap.add_argument("action", nargs="?")
    ap.add_argument("params", nargs="*", help="key=value")
    ap.add_argument("--dry-run", action="store_true", help="stop before any step marked commit: true")
    ap.add_argument("--audit-dir", type=Path, default=Path("runs"), help="screenshots of confirm/abort screens")
    ap.add_argument("--no-audit", action="store_true")
    ap.add_argument("--trace", type=Path, help="agent-desktop trace JSONL")
    ap.add_argument("--serve", metavar="HOST:PORT", help="run the Guide Server (HTTP API) instead (bind to 127.0.0.1)")
    ap.add_argument("--token-file", type=Path, default=Path.home() / ".config" / "guide-server" / "token",
                    help="bearer token for the Guide Server (created 0600 if missing; $GUIDE_SERVER_TOKEN overrides)")
    state = Path.home() / ".local" / "state" / "guide-server"
    ap.add_argument("--idem-db", type=Path, default=state / "idempotency.sqlite3",
                    help="Idempotency-Key store for the Guide Server")
    ap.add_argument("--idem-ttl-days", type=float, default=30, help="forget completed keys after this many days")
    ap.add_argument("--forget-key", metavar="KEY",
                    help="delete one idempotency record (after checking the app by hand) and exit")
    ap.add_argument("--tls-cert", type=Path, help="serve HTTPS with this certificate (PEM, may include the chain)")
    ap.add_argument("--tls-key", type=Path, help="private key for --tls-cert (PEM, must be chmod 600)")
    ap.add_argument("--tls-client-ca", type=Path,
                    help="require client certificates signed by this CA (mutual TLS)")
    ap.add_argument("--login-browser", action="store_true",
                    help="browser guides: open a browser window to log in by hand, then save the login (0600)")
    ap.add_argument("--import-login-from-chrome", action="store_true",
                    help="browser guides: copy the site's login from your running Chrome (remote debugging on) "
                         "and save it (0600)")
    ap.add_argument("--chrome-cdp", metavar="PORT|URL",
                    help="with --import-login-from-chrome: attach to this DevTools endpoint instead of finding "
                         "Chrome automatically")
    ap.add_argument("--allow-remote", action="store_true",
                    help="allow plain-HTTP --serve on a non-loopback address (only behind a TLS proxy / SSH tunnel)")
    a = ap.parse_args()

    if a.forget_key:
        store = IdempotencyStore(a.idem_db, a.idem_ttl_days)
        rec = store.lookup(a.forget_key)
        if not rec:
            sys.exit(f"no record for key {a.forget_key!r} in {a.idem_db}")
        store.release(a.forget_key)
        print(json.dumps({"forgot": a.forget_key, "was": rec["status"]}, ensure_ascii=False))
        return
    if a.login_browser:
        try:
            saved = login_browser(load_guide(a.guide))
        except Abort as e:
            sys.exit(f"{a.guide}: {e.detail}")
        sys.exit(0 if saved else 1)
    if a.import_login_from_chrome:
        try:
            saved = import_login_from_chrome(load_guide(a.guide), a.chrome_cdp)
        except Abort as e:
            sys.exit(f"{a.guide}: {e.detail}")
        sys.exit(0 if saved else 1)
    if a.chrome_cdp:
        ap.error("--chrome-cdp goes with --import-login-from-chrome")
    try:
        runner = Runner(load_guide(a.guide), None if a.no_audit else a.audit_dir)
    except Abort as e:
        sys.exit(f"{a.guide}: {e.detail}")
    runner.driver.trace = a.trace
    if a.serve:
        if bool(a.tls_cert) != bool(a.tls_key):
            ap.error("--tls-cert and --tls-key go together")
        if a.tls_client_ca and not a.tls_cert:
            ap.error("--tls-client-ca needs --tls-cert/--tls-key")
        tls = tls_context(a.tls_cert, a.tls_key, a.tls_client_ca) if a.tls_cert else None
        desc = (f"cert {a.tls_cert}, TLS 1.2+, client certificates "
                + (f"required (CA {a.tls_client_ca})" if a.tls_client_ca else "not required")) if tls else ""
        token, source = load_or_create_token(a.token_file)
        return serve(runner, a.serve, token, source, a.allow_remote, IdempotencyStore(a.idem_db, a.idem_ttl_days),
                     tls, desc)
    if not a.action:
        ap.error("action is required unless --serve")
    params = dict(p.split("=", 1) for p in a.params)
    try:
        res = runner.run(a.action, params, a.dry_run)
    finally:
        runner.driver.close()  # a browser guide's login lives in the saved state file, not in this session
    print(json.dumps(res.__dict__, ensure_ascii=False, indent=2, default=str))
    sys.exit(0 if res.ok else 1)


if __name__ == "__main__":
    main()
