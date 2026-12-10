"""The Guide Server end to end with the browser guide: real server processes, real headless Chrome.

  uv run --with pyyaml --with pytest pytest tests/test_guide_server_web.py
The same matrix that was run by hand against MockTrader (desktop): guards, dry run, idempotent replay, key reuse,
concurrent requests, market closed, expired login, commit-step errors, a server killed mid-run, HTTPS and mTLS.
Skipped when agent-browser or openssl is missing.
"""
from __future__ import annotations

import functools
import http.client
import http.server
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))

from drivers import BrowserDriver  # noqa: E402

pytestmark = pytest.mark.skipif(not (shutil.which("agent-browser") and shutil.which("openssl")),
                                reason="needs agent-browser and openssl")
TOKEN = "test-token-" + uuid.uuid4().hex
BUY = {"action": "buy", "params": {"symbol": "2454", "qty": "50", "price": "1200", "order_type": "限價"}}
DIALOG_CANCEL = {"surface": "dialog", "role": "button", "name": "取消", "exact": True}


# ---- fixtures ------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / "mock-web"))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()


@pytest.fixture(scope="module")
def work(tmp_path_factory):
    return tmp_path_factory.mktemp("guide-server")


@pytest.fixture(scope="module")
def certs(work):
    out = work / "tls"
    subprocess.run(["sh", str(ROOT / "scripts" / "make-dev-certs.sh"), str(out)], check=True, capture_output=True)
    return out


def save_login(path: Path, site: str) -> None:
    """What --login-browser would save for the mock page (logged in)."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"cookies": [], "origins": [
        {"origin": site.rstrip("/"), "localStorage": [{"name": "mwt.loggedIn", "value": "true"}]}]}))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@pytest.fixture(scope="module")
def guide(site, work):
    g = yaml.safe_load((ROOT / "guides" / "mockwebtrader.yaml").read_text(encoding="utf-8"))
    g["browser"].update(start_url=site, session=f"gs-srv-{uuid.uuid4().hex[:8]}", state=str(work / "login.json"))
    save_login(work / "login.json", site)
    path = work / "guide.yaml"
    path.write_text(yaml.safe_dump(g, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return g, path


@pytest.fixture(scope="module")
def page(guide):
    """The server's own browser session, for flipping the mock's test switches (same launch flags: no relaunch)."""
    d = BrowserDriver(guide[0])
    d.replay_state = False
    yield d
    d.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, guide_path: Path, work: Path, idem: str, fault: str = "", tls: str = "", certs: Path | None = None):
        self.port, self.work, self.tls, self.certs = free_port(), work, tls, certs
        self.idem = work / f"{idem}.sqlite3"
        self.marker = work / f"{idem}.hang"
        args = [sys.executable, str(ROOT / "tests" / "fault_serve.py"), str(guide_path), "--serve",
                f"127.0.0.1:{self.port}", "--idem-db", str(self.idem), "--no-audit"]
        if tls:
            args += ["--tls-cert", str(certs / "server.crt"), "--tls-key", str(certs / "server.key")]
        if tls == "mtls":
            args += ["--tls-client-ca", str(certs / "ca.crt")]
        self.log = work / f"{idem}-{self.port}.log"
        self.proc = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=open(self.log, "w"),
                                     env={**os.environ, "GUIDE_SERVER_TOKEN": TOKEN, "FAULT": fault,
                                          "FAULT_MARKER": str(self.marker)})
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError(f"server did not start: {self.log.read_text()}")

    def conn(self, client_cert: bool = False) -> http.client.HTTPConnection:
        if not self.tls:
            return http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        ctx = ssl.create_default_context(cafile=str(self.certs / "ca.crt"))
        if client_cert:
            ctx.load_cert_chain(self.certs / "client.crt", self.certs / "client.key")
        return http.client.HTTPSConnection("127.0.0.1", self.port, context=ctx, timeout=60)

    def call(self, method: str, path: str, body: dict | None = None, key: str | None = None,
             token: str | None = TOKEN, client_cert: bool = False) -> tuple[int, dict, dict]:
        c = self.conn(client_cert)
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        if key:
            h["Idempotency-Key"] = key
        c.request(method, path, json.dumps(body, ensure_ascii=False).encode() if body else None, h)
        resp = c.getresponse()
        return resp.status, json.loads(resp.read()), dict(resp.getheaders())

    def orders(self, **kw) -> int:
        st, b, _ = self.call("POST", "/run", {"action": "read_orders"}, **kw)
        assert st == 200, b
        return len(re.findall(r"#\d+", b["steps"][-1]["detail"]))

    def stop(self, sig: int = signal.SIGTERM) -> int:
        if self.proc.poll() is None:
            self.proc.send_signal(sig)
        return self.proc.wait(30)


@pytest.fixture(scope="module")
def srv(guide, work):
    s = Server(guide[1], work, "main")
    yield s
    s.stop()


def switch(page: BrowserDriver, testid: str, on: bool) -> None:
    box = page.find({"testid": testid})[0]
    if (page.run("is", "checked", f"[data-testid={testid}]").get("checked")) != on:
        page.click(box)


# ---- the matrix ----------------------------------------------------------------------------------------------

def test_auth_and_actions(srv):
    assert srv.call("GET", "/actions", token=None)[0] == 401
    assert srv.call("GET", "/actions", token="wrong-" + TOKEN)[0] == 401
    st, b, _ = srv.call("GET", "/actions")
    assert st == 200 and b["driver"] == "browser" and b["origin"] == srv_origin(b)
    assert b["actions"]["buy"]["requires_idempotency_key"] and not b["actions"]["read_orders"]["requires_idempotency_key"]


def srv_origin(b: dict) -> str:
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+", b["origin"])
    return b["origin"]


def test_guards_reject_before_touching_the_page(srv):
    n = srv.orders()
    assert srv.call("POST", "/run", BUY)[0] == 400                                    # no key
    assert srv.call("POST", "/run", BUY, key="has space")[0] == 400                   # malformed key
    for params, reason in [({"qty": "9999"}, "limit"), ({"symbol": "x;y"}, "bad_params"),
                           ({"order_type": "停損"}, "limit"), ({"qty": "50", "price": "99999"}, "limit")]:
        st, b, _ = srv.call("POST", "/run", {**BUY, "params": {**BUY["params"], **params}}, key="G1")
        assert st == 422 and b["error"]["reason"] == reason and b["steps"][0]["step"] == "ABORT"
        assert "released" in b["idempotency"]
    assert srv.call("GET", "/runs/G1")[0] == 404
    assert srv.orders() == n


def test_dry_run(srv):
    n = srv.orders()
    st, b, _ = srv.call("POST", "/run", {**BUY, "dry_run": True})
    assert st == 200 and b["ok"] and not b["committed"]
    assert any(s.get("skipped") for s in b["steps"]) and any(s.get("clicked") == "cancel_button" for s in b["steps"])
    assert srv.orders() == n


def test_idempotent_replay_and_key_reuse(srv):
    n = srv.orders()
    st, b, h = srv.call("POST", "/run", BUY, key="K1")
    assert st == 200 and b["committed"] and srv.orders() == n + 1
    st2, b2, h2 = srv.call("POST", "/run", BUY, key="K1")
    assert st2 == 200 and h2.get("Idempotent-Replayed") == "true" and b2 == b and srv.orders() == n + 1
    st3, b3, _ = srv.call("POST", "/run", {**BUY, "params": {**BUY["params"], "qty": "51"}}, key="K1")
    assert st3 == 422 and b3["error"] == "idempotency_key_reused"
    st4, b4, _ = srv.call("GET", "/runs/K1")
    assert st4 == 200 and b4["status"] == "completed"


def test_concurrent_requests(srv, page):
    n = srv.orders()
    switch(page, "sim-slow", True)
    try:
        first = {}
        t = threading.Thread(target=lambda: first.update(r=srv.call("POST", "/run", BUY, key="K3")))
        t.start()
        time.sleep(0.8)                                                                # K3 is waiting for the modal
        st, b, _ = srv.call("POST", "/run", BUY, key="K3")
        assert st == 409 and b["error"] == "in_progress"
        st, b, _ = srv.call("POST", "/run", BUY, key="K4")
        assert st == 409 and b["error"].startswith("busy")
        assert srv.call("GET", "/runs/K4")[0] == 404                                  # released: retry is safe
        t.join(60)
        assert first["r"][0] == 200 and first["r"][1]["committed"]
    finally:
        switch(page, "sim-slow", False)
    assert srv.orders() == n + 1


def test_market_closed_then_retry(srv, page):
    n = srv.orders()
    switch(page, "sim-market-closed", True)
    try:
        st, b, _ = srv.call("POST", "/run", BUY, key="K2")
        assert st == 422 and b["error"]["reason"] == "unexpected_state" and "released" in b["idempotency"]
    finally:
        switch(page, "sim-market-closed", False)
    st, b, _ = srv.call("POST", "/run", BUY, key="K2")
    assert st == 200 and srv.orders() == n + 1


def test_expired_login_then_retry(srv, page, guide, site):
    n = srv.orders()
    page.click(page.find({"role": "button", "name": "登出 (模擬逾時)", "exact": True})[0])
    st, b, _ = srv.call("POST", "/run", BUY, key="K5")
    assert st == 422 and b["error"]["reason"] == "auth_expired" and "released" in b["idempotency"]
    time.sleep(0.01)
    save_login(Path(guide[0]["browser"]["state"]), site)                               # a person logs in again
    st, b, _ = srv.call("POST", "/run", BUY, key="K5")
    assert st == 200 and srv.orders() == n + 1


@pytest.mark.parametrize("fault,placed", [("after", 1), ("before", 0)])
def test_commit_step_errors_are_never_retried(guide, work, page, fault, placed):
    s = Server(guide[1], work, f"fault-{fault}", fault=fault)
    try:
        n = s.orders()
        st, b, _ = s.call("POST", "/run", BUY, key="K6")
        assert st == 422 and b["error"]["after_commit"] and b["commit_attempted"]
        assert not any(x.get("step") == "cleanup" for x in b["steps"])                 # a person checks the app
        if fault == "before":
            assert page.find(DIALOG_CANCEL)                                            # left open for that person
            page.click(page.find(DIALOG_CANCEL)[0])
        st2, b2, h2 = s.call("POST", "/run", BUY, key="K6")
        assert st2 == 422 and h2.get("Idempotent-Replayed") == "true"
        assert s.orders() == n + placed
    finally:
        s.stop()


def test_server_killed_mid_run(guide, work, page):
    s = Server(guide[1], work, "killed", fault="hang")
    n = s.orders()
    t = threading.Thread(target=lambda: pytest.raises(Exception, s.call, "POST", "/run", BUY, key="K8"))
    t.start()
    for _ in range(200):
        if s.marker.exists():
            break
        time.sleep(0.05)
    assert s.marker.exists(), "the run never reached the commit step"
    s.stop(signal.SIGKILL)
    t.join(30)
    assert page.find(DIALOG_CANCEL)                                                    # stopped at the confirmation

    s2 = Server(guide[1], work, "killed")                                              # same idempotency store
    try:
        st, b, _ = s2.call("POST", "/run", BUY, key="K8")
        assert st == 409 and b["error"] == "outcome_unknown"
        assert s2.call("GET", "/runs/K8")[1]["status"] == "interrupted"
        assert s2.orders() == n                                                        # a person checks: no order
        forget = subprocess.run([sys.executable, "runner/rpa_runner.py", str(guide[1]), "--forget-key", "K8",
                                 "--idem-db", str(s2.idem)], cwd=ROOT, capture_output=True, text=True)
        assert forget.returncode == 0 and json.loads(forget.stdout)["was"] == "interrupted"
        st, b, _ = s2.call("POST", "/run", BUY, key="K8")
        assert st == 200 and s2.orders() == n + 1
    finally:
        s2.stop()


def test_https(guide, work, certs):
    s = Server(guide[1], work, "https", tls="tls", certs=certs)
    try:
        assert s.call("GET", "/actions")[0] == 200
        with pytest.raises((ConnectionError, http.client.HTTPException, OSError)):     # plain HTTP to the TLS port
            c = http.client.HTTPConnection("127.0.0.1", s.port, timeout=10)
            c.request("GET", "/actions", headers={"Authorization": f"Bearer {TOKEN}"})
            c.getresponse().read()
        n = s.orders()
        st, b, _ = s.call("POST", "/run", BUY, key="H1")
        assert st == 200 and s.orders() == n + 1
    finally:
        s.stop()


def test_mtls(guide, work, certs):
    s = Server(guide[1], work, "mtls", tls="mtls", certs=certs)
    try:
        with pytest.raises((ssl.SSLError, ConnectionError, OSError)):
            s.call("GET", "/actions")                                                  # no client certificate
        n = s.orders(client_cert=True)
        st, b, _ = s.call("POST", "/run", BUY, key="H2", client_cert=True)
        assert st == 200 and s.orders(client_cert=True) == n + 1
    finally:
        s.stop()


def test_shutdown_closes_the_browser_and_logs_no_token(guide, work):
    s = Server(guide[1], work, "shutdown")
    s.orders()                                                                         # the browser starts now
    assert s.stop() == 0
    sessions = subprocess.run(["agent-browser", "session", "list"], capture_output=True, text=True).stdout
    assert guide[0]["browser"]["session"] not in sessions
    log = s.log.read_text()
    assert "Guide Server stopped" in log and TOKEN not in log
