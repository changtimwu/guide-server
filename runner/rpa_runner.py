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

The guide stores *lookups* (role / name / native_id / text / surface), never refs. Every step finds its
element fresh, acts, and verifies. Anything unexpected aborts; nothing is ever improvised.
"""
from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

AGENT_DESKTOP = os.environ.get("AGENT_DESKTOP", "agent-desktop")
POLL_S = 0.3


class Abort(Exception):
    """Stop the run. `reason` is machine-readable, `detail` is for humans."""

    def __init__(self, reason: str, detail: str = "", data: Any = None):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail, self.data = reason, detail, data


# --------------------------------------------------------------------------- agent-desktop wrapper


class AgentDesktop:
    def __init__(self, app: str, headed: bool, trace: Path | None):
        self.app, self.headed, self.trace = app, headed, trace

    def run(self, *args: str, stdin: str | None = None, headed: bool | None = None, timeout: float = 60) -> dict:
        cmd = [AGENT_DESKTOP]
        if self.headed if headed is None else headed:
            cmd.append("--headed")
        cmd += list(args)
        if self.trace:
            cmd += ["--trace", str(self.trace)]
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError:
            raise Abort("agent_desktop_bad_output", f"{' '.join(cmd[:3])}…: {p.stdout[:200]} {p.stderr[:200]}")

    def find(self, loc: dict, root_ref: str | None = None) -> list[dict]:
        args = ["find"]
        if loc.get("window_id"):
            args += ["--window-id", loc["window_id"]]
        else:
            args += ["--app", self.app]
        for key, flag in (("role", "--role"), ("name", "--name"), ("native_id", "--native-id"),
                          ("text", "--text"), ("value", "--value"), ("surface", "--surface")):
            if loc.get(key) is not None:
                args += [flag, str(loc[key])]
        if loc.get("exact"):
            args.append("--exact")
        for st in loc.get("states", []):
            args += ["--state", st]
        if root_ref:
            args += ["--root", root_ref]
        env = self.run(*args, headed=False)
        if not env.get("ok"):
            code = env.get("error", {}).get("code")
            # No matching window/surface yet counts as "not found" for polling purposes.
            if code in ("NOT_FOUND", "ELEMENT_NOT_FOUND", "WINDOW_NOT_FOUND", "SURFACE_NOT_FOUND",
                        "APP_NOT_FOUND", "ACTION_NOT_SUPPORTED"):
                return []
            raise Abort("find_failed", json.dumps(env.get("error"), ensure_ascii=False)[:400])
        return env["data"].get("matches", [])

    def snapshot_text(self, surface: str) -> str:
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


# --------------------------------------------------------------------------- runner


def fill(obj: Any, params: dict) -> Any:
    """Substitute {param} placeholders in strings, recursively."""
    if isinstance(obj, str):
        return re.sub(r"\{(\w+)\}", lambda m: str(params[m.group(1)]) if m.group(1) in params else m.group(0), obj)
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
    audit: list[str] = field(default_factory=list)


class Runner:
    def __init__(self, guide: dict, audit_dir: Path | None = None):
        self.guide = guide
        self.elements: dict[str, dict] = guide.get("elements", {})
        req = guide.get("requires", {}) or {}
        self.audit_dir = audit_dir
        self.ad = AgentDesktop(guide["app"], bool(req.get("headed")), None)

    # ---- element resolution -------------------------------------------------

    def locator(self, key: str, params: dict) -> dict:
        if key not in self.elements:
            raise Abort("guide_error", f"unknown element '{key}'")
        return fill(self.elements[key], params)

    def matches(self, key: str, params: dict) -> list[dict]:
        loc = self.locator(key, params)
        root_ref = None
        if loc.get("within"):
            root_ref = self.resolve(loc["within"], params)
        return self.ad.find(loc, root_ref)

    def resolve(self, key: str, params: dict) -> str:
        """Return a fresh ref for exactly one element; fail closed on zero or many."""
        loc = self.locator(key, params)
        found = self.matches(key, params)
        pick = loc.get("pick")  # "first" / "last" only if the guide author says duplicates are expected
        if not found:
            raise Abort("element_missing", f"'{key}' not found", loc)
        if len(found) > 1 and pick not in ("first", "last"):
            raise Abort("element_ambiguous", f"'{key}' matched {len(found)} elements", [m.get("ref_id") for m in found])
        return (found[-1] if pick == "last" else found[0])["ref_id"]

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

    def act(self, verb: str, ref: str, value: str | None = None) -> dict:
        args = [verb, ref] + (["--stdin"] if value is not None else [])
        env = self.ad.run(*args, stdin=value)
        if not env.get("ok"):
            err = env.get("error", {})
            raise Abort("action_failed", f"{verb} {ref}: {err.get('code')} {err.get('message', '')[:200]}",
                        {"retry": err.get("disposition", {}).get("retry")})
        return env.get("data", {})

    def screenshot(self, label: str, result: RunResult) -> None:
        if not self.audit_dir:
            return
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        path = self.audit_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{result.action}-{label}.png"
        env = self.ad.run("screenshot", "--app", self.ad.app, str(path), headed=False)
        if env.get("ok"):
            result.audit.append(str(path))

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
            for i, raw in enumerate(action["steps"]):
                step = fill(raw, params)
                (verb, arg), = step.items() if len(step) == 1 else [(k, v) for k, v in step.items() if k != "commit"]
                commit = bool(raw.get("commit")) if isinstance(raw, dict) else False
                if commit and dry_run:
                    result.steps.append({"i": i, "step": verb, "ok": True, "skipped": "dry_run (commit step)"})
                    self.screenshot("dryrun-before-commit", result)
                    self._abort_cleanup(action, params, result)
                    result.ok = True
                    return result
                t0 = time.monotonic()
                detail = self.step(verb, arg, params, result, commit)
                result.steps.append({"i": i, "step": verb, "ok": True,
                                     "ms": int((time.monotonic() - t0) * 1000), **({"detail": detail} if detail else {})})
                if commit:
                    result.committed = True
            result.ok = True
        except Abort as e:
            result.error = {"reason": e.reason, "detail": e.detail, "data": e.data,
                            "after_commit": result.committed}
            touched_ui = bool(result.steps)
            result.steps.append({"step": "ABORT", "ok": False, "reason": e.reason, "detail": e.detail})
            if touched_ui:
                self.screenshot("abort", result)
                if not result.committed:
                    self._abort_cleanup(action, params, result)
        return result

    def _abort_cleanup(self, action: dict, params: dict, result: RunResult) -> None:
        """Best-effort steps to leave the app in a neutral state (e.g. cancel an open dialog)."""
        for raw in action.get("on_abort", []):
            step = fill(raw, params)
            (verb, arg), = step.items()
            try:
                if verb == "click_if_present":
                    if self.matches(arg, params):
                        self.act("click", self.resolve(arg, params))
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
            ref = self.resolve(arg["target"], params)
            verb_ad = "type" if self.ad.headed else "set-value"
            self.act(verb_ad, ref, str(arg["value"]))
            return None
        if verb == "verify":
            loc_matches = self.matches(arg["target"], params)
            if len(loc_matches) != 1:
                raise Abort("verify_failed", f"'{arg['target']}' matched {len(loc_matches)}")
            actual = (loc_matches[0].get("value") or "").strip()
            if "value_equals" in arg and actual != str(arg["value_equals"]):
                raise Abort("verify_failed", f"'{arg['target']}' value {actual!r} != {arg['value_equals']!r}")
            if "value_contains" in arg and str(arg["value_contains"]) not in actual:
                raise Abort("verify_failed", f"'{arg['target']}' value {actual!r} lacks {arg['value_contains']!r}")
            return f"value={actual!r}"
        if verb == "click":
            target = arg["target"] if isinstance(arg, dict) else arg
            data = self.act("click", self.resolve(target, params))
            delivery = data.get("disposition", {}).get("delivery")
            if commit and delivery != "delivered_verified":
                # Not an error by itself; the following wait must prove the outcome. Never retry a commit.
                return f"delivery={delivery} (outcome must be proven by next step)"
            return f"delivery={delivery}"
        if verb == "wait":
            key = arg.get("appears") or arg.get("gone")
            self.wait_for(key, params, int(arg.get("timeout_ms", 5000)), gone="gone" in arg,
                          fail_if=arg.get("fail_if"))
            return None
        if verb == "verify_dialog_shows":
            texts = arg if isinstance(arg, list) else arg["contains"]
            surfaces = ["sheet", "alert"] if isinstance(arg, list) else arg.get("surfaces", ["sheet", "alert"])
            blob = "\n".join(self.ad.snapshot_text(s) for s in surfaces)
            missing = [t for t in texts if str(t) not in blob]
            if missing:
                raise Abort("verify_failed", f"dialog does not show {missing}", blob[:400])
            self.screenshot("confirm", result)
            return f"dialog shows {texts}"
        if verb == "read":
            found = self.matches(arg["target"], params)
            val = (found[0].get("value") or found[0].get("name")) if found else None
            return f"{arg['target']}={val!r}"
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
        if token_file.stat().st_mode & 0o077:
            sys.exit(f"{token_file} is readable by other users; run: chmod 600 {token_file}")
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


def serve(runner: Runner, addr: str, token: str, token_source: str, allow_remote: bool) -> None:
    """Guide Server: a token-protected local HTTP API that runs guide actions for a control system."""
    host, port = addr.rsplit(":", 1)
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        loopback = False
    if not loopback and not allow_remote:
        sys.exit(f"refusing to bind {host}: plain HTTP would expose the token on the network. "
                 "Use 127.0.0.1, or pass --allow-remote behind a TLS proxy / SSH tunnel.")
    lock = threading.Lock()  # one desktop, one job at a time
    expected = token.encode()

    class H(BaseHTTPRequestHandler):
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
                acts = {k: v.get("params", []) for k, v in runner.guide.get("actions", {}).items()}
                return self._send(200, {"app": runner.guide["app"], "actions": acts})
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
            if not lock.acquire(blocking=False):
                return self._send(409, {"error": "busy: another run is in progress"})
            try:
                res = runner.run(req.get("action", ""), req.get("params", {}), bool(req.get("dry_run")))
            finally:
                lock.release()
            self._send(200 if res.ok else 422, res.__dict__)

        def log_message(self, fmt: str, *a: Any) -> None:
            sys.stderr.write(f"[{datetime.now():%H:%M:%S}] {fmt % a}\n")

    print(f"Guide Server: serving {runner.guide['app']} guide on http://{host}:{port}  (POST /run, GET /actions)\n"
          f"auth: Bearer token from {token_source}", file=sys.stderr)
    ThreadingHTTPServer((host, int(port)), H).serve_forever()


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
    ap.add_argument("--allow-remote", action="store_true",
                    help="allow --serve on a non-loopback address (only behind TLS / an SSH tunnel)")
    a = ap.parse_args()

    runner = Runner(load_guide(a.guide), None if a.no_audit else a.audit_dir)
    runner.ad.trace = a.trace
    if a.serve:
        token, source = load_or_create_token(a.token_file)
        return serve(runner, a.serve, token, source, a.allow_remote)
    if not a.action:
        ap.error("action is required unless --serve")
    params = dict(p.split("=", 1) for p in a.params)
    res = runner.run(a.action, params, a.dry_run)
    print(json.dumps(res.__dict__, ensure_ascii=False, indent=2, default=str))
    sys.exit(0 if res.ok else 1)


if __name__ == "__main__":
    main()
