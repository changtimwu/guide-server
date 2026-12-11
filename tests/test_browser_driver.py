"""BrowserDriver and the browser guide against mock-web/ in a real headless Chrome (agent-browser).

  uv run --with pyyaml --with pytest pytest tests/test_browser_driver.py
Skipped when agent-browser is not installed. Uses its own agent-browser session and a loopback HTTP server.
"""
from __future__ import annotations

import functools
import json
import os
import http.server
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))

import rpa_runner as r  # noqa: E402
from drivers import Abort, BrowserDriver  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("agent-browser") is None, reason="agent-browser not installed")
BUY = {"symbol": "2330", "qty": "10", "price": "100", "order_type": "限價"}


@pytest.fixture(scope="module")
def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / "mock-web"))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()


def web_guide(site: str, state: Path) -> dict:
    g = r.load_guide(ROOT / "guides" / "mockwebtrader.yaml")
    g["browser"] = {**g["browser"], "start_url": site, "session": f"gs-test-{uuid.uuid4().hex[:8]}",
                    "state": str(state)}
    return g


@pytest.fixture(scope="module")
def guide(site, tmp_path_factory):
    return web_guide(site, tmp_path_factory.mktemp("state") / "none.json")  # logged in by the drv fixture


@pytest.fixture(scope="module")
def runner(guide):
    run = r.Runner(guide)
    yield run
    run.driver.close()


@pytest.fixture()
def drv(runner, site):
    """Fresh, logged-in page for each test (?reset clears orders, login and test switches)."""
    d: BrowserDriver = runner.driver
    d.run("open", site + "?reset")
    d.click(d.find({"role": "button", "name": "登入", "exact": True})[0])
    return d


def toggle(d: BrowserDriver, testid: str) -> None:
    d.click(d.find({"testid": testid})[0])


def order_count(runner) -> int:
    res = runner.run("read_orders", {})
    return len(re.findall(r"#\d+", res.steps[-1]["detail"]))


# ---- driver --------------------------------------------------------------------------------------------------

def test_find_by_testid_and_role_name(drv):
    sym = drv.find({"testid": "order-symbol"})
    assert len(sym) == 1 and sym[0].ref.startswith("@e")
    qty = drv.find({"role": "textbox", "name": "數量", "exact": True})
    assert len(qty) == 1 and qty[0].name == "數量"


def test_substring_name_is_ambiguous_exact_is_not(drv):
    assert len(drv.find({"role": "button", "name": "買進"})) == 2          # 買進 and 買進說明
    assert [m.name for m in drv.find({"role": "button", "name": "買進", "exact": True})] == ["買進"]


def test_hidden_element_counts_as_absent(drv):
    assert drv.find({"css": "form#login"}) == []                           # in the DOM, but hidden
    assert len(drv.find({"testid": "account-badge"})) == 1


def test_css_with_several_matches_is_never_actionable(drv):
    found = drv.find({"css": "button"})
    assert len(found) > 1
    with pytest.raises(Abort, match="presence check"):
        drv.click(found[0])


def test_set_value_and_read_back(drv):
    box = drv.find({"testid": "order-symbol"})[0]
    drv.set_value(box, "--json")                                            # flag-shaped text stays literal
    assert drv.value_of(drv.find({"testid": "order-symbol"})[0]) == "--json"


def test_modal_dialog_scope_and_text(drv):
    assert drv.find({"surface": "dialog", "role": "button", "name": "確認送出", "exact": True}) == []
    for testid, value in (("order-symbol", "2330"), ("order-qty", "5"), ("order-price", "99")):
        drv.set_value(drv.find({"testid": testid})[0], value)
    drv.click(drv.find({"role": "button", "name": "買進", "exact": True})[0])
    ok = drv.find({"surface": "dialog", "role": "button", "name": "確認送出", "exact": True})
    assert len(ok) == 1
    assert "買進 2330 數量 5 價格 99" in drv.dialog_text(None)
    assert drv.find({"role": "button", "name": "買進", "exact": True}) == []  # page behind the modal is inert
    drv.click(drv.find({"surface": "dialog", "role": "button", "name": "取消", "exact": True})[0])
    assert drv.find({"testid": "order-result", "text": "已取消"})


def test_js_confirm_is_a_surface_and_blocks_other_lookups(drv):
    toggle(drv, "sim-native-confirm")
    drv.set_value(drv.find({"testid": "order-symbol"})[0], "2330")
    res = drv.click(drv.find({"role": "button", "name": "買進", "exact": True})[0])
    assert "JavaScript dialog opened" in res.detail
    js = drv.find({"surface": "js_dialog"})
    assert len(js) == 1 and js[0].name == "confirm" and "買進 2330" in drv.dialog_text(None)
    with pytest.raises(Abort) as e:
        drv.find({"testid": "order-symbol"})
    assert e.value.reason == "unexpected_state"
    assert "dismissed confirm" in drv.answer_dialog(accept=False).detail
    assert drv.find({"testid": "order-result", "text": "已取消"})


def test_text_locator_is_presence_only(drv):
    found = drv.find({"text": "模擬環境"})
    assert len(found) == 1
    with pytest.raises(Abort, match="presence check"):
        drv.click(found[0])


def test_browser_locator_keys_are_checked():
    with pytest.raises(Abort, match=r"\['native_id'\] not supported by the 'browser' driver"):
        r.Runner({"app": "X", "driver": "browser", "browser": {"start_url": "http://127.0.0.1/"},
                  "elements": {"x": {"native_id": "a"}}, "actions": {}})


def test_start_url_is_required():
    with pytest.raises(Abort, match="start_url"):
        r.Runner({"app": "X", "driver": "browser", "elements": {}, "actions": {}})


# ---- the guide, end to end ---------------------------------------------------------------------------------

def test_guide_dry_run(runner, drv):
    res = runner.run("buy", BUY, dry_run=True)
    assert res.ok and not res.committed and order_count(runner) == 0
    assert [s.get("clicked") for s in res.steps if s.get("clicked")] == ["cancel_button"]


def test_guide_real_buy(runner, drv):
    res = runner.run("buy", BUY)
    assert res.ok and res.committed, res.error
    assert "委託成功 #1" in res.steps[-1]["detail"] and order_count(runner) == 1


def test_guide_market_closed(runner, drv):
    toggle(drv, "sim-market-closed")
    res = runner.run("buy", BUY)
    assert res.error["reason"] == "unexpected_state" and "closed_alert" in res.error["detail"]
    assert not res.error["after_commit"] and order_count(runner) == 0
    assert [s.get("clicked") for s in res.steps if s.get("clicked")] == ["closed_ok"]


def test_guide_session_expired(runner, drv):
    drv.click(drv.find({"role": "button", "name": "登出 (模擬逾時)", "exact": True})[0])
    res = runner.run("buy", BUY)
    assert res.error["reason"] == "auth_expired" and not res.error["after_commit"]
    assert "precheck_failed" in res.error["detail"] and not runner.driver.find({"testid": "order-result"})


def test_guide_unexpected_alert_aborts(runner, drv):
    toggle(drv, "sim-alert")
    res = runner.run("buy", BUY)
    assert not res.ok and res.error["reason"] == "unexpected_state" and not res.error["after_commit"]
    # cleanup dismissed the alert, then cancelled the confirm modal the page opened after it
    cleanup = [s.get("dialog") or s.get("clicked") for s in res.steps if s["step"] == "cleanup"]
    assert cleanup == ["dismissed alert", "cancel_button"]
    toggle(runner.driver, "sim-alert")
    assert order_count(runner) == 0


def test_guide_slow_page_is_waited_for(runner, drv):
    toggle(drv, "sim-slow")
    res = runner.run("buy", BUY)
    assert res.ok, res.error
    assert order_count(runner) == 1



# ---- version 2 steps -------------------------------------------------------------------------------------

def test_select_step_reaches_the_order(runner, drv):
    res = runner.run("buy", {**BUY, "order_type": "市價"})
    assert res.ok, res.error
    assert "市價" in runner.run("read_orders", {}).steps[-1]["detail"]


def test_order_type_outside_allowed_list_is_rejected(runner, drv):
    res = runner.run("buy", {**BUY, "order_type": "停損"})
    assert res.error["reason"] == "limit" and not res.steps[:-1]


def test_native_confirm_as_commit(runner, drv):
    toggle(drv, "sim-native-confirm")
    dry = runner.run("buy_native_confirm", BUY, dry_run=True)
    assert dry.ok and not dry.committed
    assert [s.get("dialog") for s in dry.steps if s["step"] == "cleanup"] == ["dismissed confirm"]
    res = runner.run("buy_native_confirm", BUY)
    assert res.ok and res.committed, res.error
    assert any("accepted confirm" in (s.get("detail") or "") for s in res.steps)
    assert order_count(runner) == 1


def test_native_confirm_flow_refuses_the_modal_variant(runner, drv):
    # switch off: the page shows its own <dialog>, the guide waits for a JS confirm that never comes
    res = runner.run("buy_native_confirm", BUY)
    assert res.error["reason"] == "timeout" and order_count(runner) == 0


def test_navigate_outside_allowed_domains_is_blocked_at_runtime(guide, drv):
    g = {**guide, "actions": {"go": {"params": ["url"], "steps": [{"navigate": "{url}"}]}}}
    run = r.Runner(g)
    res = run.run("go", {"url": "https://example.com/"})
    assert res.error["reason"] == "navigation_blocked"
    assert run.run("go", {"url": "/?x=1"}).ok                  # relative URLs resolve against start_url


def test_url_matches(guide, drv):
    g = {**guide, "actions": {"chk": {"steps": [{"navigate": "start"}, {"verify": {"url_matches": "^https://bank\\."}}]}}}
    res = r.Runner(g).run("chk", {})
    assert res.error["reason"] == "verify_failed" and "expected to match" in res.error["detail"]


def test_press_enter_submits(drv):
    drv.click(drv.find({"role": "button", "name": "登出 (模擬逾時)", "exact": True})[0])
    box = drv.find({"role": "textbox", "name": "帳號", "exact": True})[0]
    drv.set_value(box, "demo")
    assert drv.press("Enter", box).detail == "pressed Enter"
    assert drv.find({"testid": "account-badge"})



# ---- re-rendering pages and decoys (M5) -------------------------------------------------------------------------

def wait_rebuilds(d: BrowserDriver, at_least: int) -> None:
    for _ in range(50):
        if int(d.run("eval", "Number(document.body.dataset.rebuilds || 0)").get("result") or 0) >= at_least:
            return
        time.sleep(0.05)
    raise AssertionError("the form was not rebuilt")


def test_stale_ref_is_found_again(drv):
    toggle(drv, "sim-rerender")
    buy = drv.find({"role": "button", "name": "買進", "exact": True})[0]
    qty = drv.find({"testid": "order-qty"})[0]
    drv.set_value(qty, "5")
    wait_rebuilds(drv, 1)                               # both refs above now point at removed elements
    drv.find({"testid": "order-symbol"})                # a newer snapshot: the old refs are now unknown
    assert drv.value_of(qty) == "5"
    res = drv.click(buy)
    assert "re-found after a re-render" in res.detail
    assert drv.find({"surface": "dialog", "role": "button", "name": "取消", "exact": True})


def test_replaced_element_from_the_latest_snapshot_is_clicked_by_role_and_name(drv):
    toggle(drv, "sim-rerender")
    qty = drv.find({"testid": "order-qty"})[0]
    buy = drv.find({"role": "button", "name": "買進", "exact": True})[0]   # latest snapshot
    drv.set_value(qty, "5")
    wait_rebuilds(drv, 1)
    drv.click(buy)                                      # agent-browser's own same role + name fallback
    assert drv.find({"surface": "dialog", "role": "button", "name": "取消", "exact": True})


def test_stale_ref_that_is_gone_aborts_as_not_sent(drv):
    toggle(drv, "sim-rerender")
    helpbtn = drv.find({"role": "button", "name": "買進說明", "exact": True})[0]
    drv.set_value(drv.find({"testid": "order-qty"})[0], "5")
    wait_rebuilds(drv, 1)
    drv.run("eval", "document.getElementById('help').remove(); 1")
    with pytest.raises(Abort) as e:
        drv.click(helpbtn)
    assert e.value.reason == "element_missing" and e.value.data == {"dispatched": False}


def test_guide_buy_on_a_form_that_keeps_re_rendering(runner, drv):
    toggle(drv, "sim-rerender")
    res = runner.run("buy", BUY)
    assert res.ok, res.error
    assert int(drv.run("eval", "Number(document.body.dataset.rebuilds || 0)")["result"]) >= 1
    assert order_count(runner) == 1                     # (read_orders reloads the page)


def test_decoy_without_exact_is_ambiguous(guide, drv):
    g = {**guide, "elements": {**guide["elements"], "buy_button": {"role": "button", "name": "買進"}}}
    res = r.Runner(g).run("buy", BUY)                   # same session as the fixture runner
    assert res.error["reason"] == "element_ambiguous" and len(res.error["data"]) == 2
    assert not res.error["after_commit"]
    assert not drv.find({"surface": "dialog", "role": "button", "name": "取消", "exact": True})

# ---- saved login (M4) ------------------------------------------------------------------------------------------

def write_state(path: Path, site: str, logged_in: bool = True) -> None:
    origin = site.rstrip("/")
    state = {
        "cookies": [
            {"name": "sid", "value": "SECRET-sid", "domain": "127.0.0.1", "path": "/", "expires": -1,
             "httpOnly": True, "secure": False, "session": True, "sameSite": "Lax"},
            {"name": "pref", "value": "-dash", "domain": "127.0.0.1", "path": "/", "expires": 4102444800,
             "httpOnly": False, "secure": False, "session": False},
            {"name": "idp", "value": "SECRET-idp", "domain": ".idp.example", "path": "/", "expires": -1,
             "httpOnly": True, "secure": True, "session": True},
        ],
        "origins": [
            {"origin": origin, "localStorage": [{"name": "mwt.loggedIn", "value": json.dumps(logged_in)}]},
            {"origin": "https://idp.example", "localStorage": [{"name": "t", "value": "SECRET-idp-ls"}]},
        ],
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@pytest.fixture()
def fresh(site, tmp_path):
    """A runner with its own, new browser session and a saved-login path under tmp_path."""
    runners = []

    def make(logged_in: bool | None = True) -> r.Runner:
        state = tmp_path / "login.json"
        if logged_in is not None:
            write_state(state, site, logged_in)
        run = r.Runner(web_guide(site, state))
        runners.append(run)
        return run
    yield make
    for run in runners:
        run.driver.close()


def test_saved_login_is_replayed_for_allowed_hosts_only(fresh):
    run = fresh()
    res = run.run("read_orders", {})
    assert res.ok, res.error
    cookies = {c["name"]: c for c in run.driver.run("cookies", "get")["cookies"]}
    assert set(cookies) == {"sid", "pref"}                       # nothing for idp.example
    assert cookies["sid"]["httpOnly"] and cookies["sid"]["sameSite"] == "Lax"
    assert cookies["pref"]["value"] == "-dash" and not cookies["pref"]["session"]
    assert "SECRET" not in json.dumps(res.__dict__, default=str)


def test_no_saved_login_is_auth_expired_and_nothing_is_committed(fresh):
    run = fresh(logged_in=None)
    res = run.run("buy", BUY)
    assert res.error["reason"] == "auth_expired" and not res.error["after_commit"]
    assert "login_form" in res.error["detail"] and not res.committed


def test_a_new_saved_login_is_picked_up_by_the_running_browser(fresh, site):
    run = fresh(logged_in=False)
    assert run.run("read_orders", {}).error["reason"] == "auth_expired"
    write_state(Path(run.driver.state_path), site, logged_in=True)  # e.g. --login-browser while serving
    assert run.run("read_orders", {}).ok


def test_saved_login_readable_by_others_is_refused(fresh):
    run = fresh()
    os.chmod(run.driver.state_path, 0o644)
    res = run.run("read_orders", {})
    assert res.error["reason"] == "auth_state_error" and "chmod 600" in res.error["detail"]


def test_closed_browser_gets_the_login_again(fresh):
    run = fresh()
    assert run.run("read_orders", {}).ok
    run.driver.close()                                            # e.g. Chrome crashed or was closed
    assert run.run("read_orders", {}).ok


def test_login_browser_saves_a_checked_login(site, tmp_path):
    g = web_guide(site, tmp_path / "saved" / "login.json")
    said, asked = [], []
    login_session = f"{g['browser']['session']}-login"

    def ask(prompt: str) -> str:
        asked.append(prompt)
        if len(asked) == 2:  # the person logs in after the first, premature Enter
            d = BrowserDriver({**g, "browser": {**g["browser"], "session": login_session, "allowed_domains": []}})
            d.click(d.find({"role": "button", "name": "登入", "exact": True})[0])
        return ""

    path = r.login_browser(g, headed=False, ask=ask, say=said.append)
    assert path == tmp_path / "saved" / "login.json" and len(asked) == 2
    assert any("still logged out" in m for m in said) and any("runs will replay" in m for m in said)
    assert oct(path.stat().st_mode & 0o777) == "0o600" and oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert "mwt.loggedIn" in path.read_text()
    assert login_session not in BrowserDriver(g).run("session", "list")["sessions"]
    run = r.Runner(g)
    try:
        assert run.run("read_orders", {}).ok
    finally:
        run.driver.close()


def test_login_browser_cancel_saves_nothing(site, tmp_path):
    g = web_guide(site, tmp_path / "login.json")
    assert r.login_browser(g, headed=False, ask=lambda p: "q", say=lambda m: None) is None
    assert not (tmp_path / "login.json").exists()


def test_login_browser_end_of_input_cancels(site, tmp_path):
    g = web_guide(site, tmp_path / "login.json")

    def eof(prompt):
        raise EOFError
    assert r.login_browser(g, headed=False, ask=eof, say=lambda m: None) is None
    assert not (tmp_path / "login.json").exists()


# ---- --import-login-from-chrome: a throwaway Chrome stands in for the person's everyday browser ----------------

@pytest.fixture()
def own_chrome(tmp_path):
    """A Chrome for Testing with remote debugging on a free port, as a person's running Chrome would be."""
    import glob
    import socket
    import subprocess
    import urllib.request
    found = sorted(glob.glob(os.path.expanduser(
        "~/.agent-browser/browsers/chrome-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")))
    if not found:
        pytest.skip("no Chrome for Testing from `agent-browser install`")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([found[-1], "--headless=new", f"--remote-debugging-port={port}",
                             f"--user-data-dir={tmp_path / 'profile'}", "--no-first-run", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    person = f"gs-person-{uuid.uuid4().hex[:6]}"  # the "person" using that Chrome

    def use(*args):
        d = BrowserDriver({"app": "x", "browser": {"start_url": "about:blank", "session": person}})
        d.attach = ["--cdp", str(port)]
        return d.run(*args)
    yield port, proc, use
    try:
        use("close")
    finally:
        proc.terminate()
        proc.wait(10)


def _tabs(use) -> list[str]:
    d = use("tab", "list")
    return sorted(t.get("url") for t in d.get("tabs", d))


def test_import_from_chrome_refuses_while_logged_out(site, tmp_path, own_chrome):
    port, proc, use = own_chrome
    g = web_guide(site, tmp_path / "login.json")
    said = []
    assert r.import_login_from_chrome(g, str(port), say=said.append) is None
    assert not (tmp_path / "login.json").exists() and "not logged in" in said[-1]
    assert proc.poll() is None and _tabs(use) == ["about:blank"]  # its tab is closed, Chrome keeps running


def test_import_from_chrome_copies_only_the_sites_login(site, tmp_path, own_chrome):
    port, proc, use = own_chrome
    use("tab", "new", site)  # the person logs in to the site in their own Chrome
    use("fill", "input[name=user]", "demo")
    use("click", "form#login button")
    use("cookies", "set", "sid", "s3cret", "--domain", "127.0.0.1", "--path", "/", "--http-only",
        "--same-site", "Strict")
    use("cookies", "set", "bank", "other-site", "--domain", "example.com", "--path", "/")
    use("tab", "new", "about:blank")  # and keeps another tab open
    before = _tabs(use)

    g = web_guide(site, tmp_path / "saved" / "login.json")
    said = []
    path = r.import_login_from_chrome(g, str(port), say=said.append)
    assert path == tmp_path / "saved" / "login.json" and "runs will replay 1 cookies and 1 origins" in said[-1]
    assert oct(path.stat().st_mode & 0o777) == "0o600" and oct(path.parent.stat().st_mode & 0o777) == "0o700"
    data = json.loads(path.read_text())
    assert [(c["name"], c["httpOnly"], c.get("sameSite")) for c in data["cookies"]] == [("sid", True, "Strict")]
    assert "other-site" not in path.read_text()  # another site's cookie is never read
    assert [i["name"] for i in data["origins"][0]["localStorage"]] == ["mwt.loggedIn"]
    assert proc.poll() is None and _tabs(use) == before  # the person's tabs are as they were
    assert f"{g['browser']['session']}-import" not in BrowserDriver(g).run("session", "list")["sessions"]

    run = r.Runner(g)  # a run, in its own isolated browser, is logged in
    try:
        res = run.run("buy", BUY, dry_run=True)
        assert res.ok, res.error
    finally:
        run.driver.close()


def test_import_from_chrome_explains_a_missing_chrome(site, tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here
    g = web_guide(site, tmp_path / "login.json")
    with pytest.raises(Abort) as e:
        r.import_login_from_chrome(g, str(port), say=lambda m: None)
    assert e.value.reason == "chrome_attach_failed" and "remote debugging" in e.value.detail
    assert not (tmp_path / "login.json").exists()
