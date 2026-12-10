"""BrowserDriver and the browser guide against mock-web/ in a real headless Chrome (agent-browser).

  uv run --with pyyaml --with pytest pytest tests/test_browser_driver.py
Skipped when agent-browser is not installed. Uses its own agent-browser session and a loopback HTTP server.
"""
from __future__ import annotations

import functools
import http.server
import re
import shutil
import sys
import threading
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))

import rpa_runner as r  # noqa: E402
from drivers import Abort, BrowserDriver  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("agent-browser") is None, reason="agent-browser not installed")
BUY = {"symbol": "2330", "qty": "10", "price": "100"}


@pytest.fixture(scope="module")
def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / "mock-web"))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()


@pytest.fixture(scope="module")
def guide(site):
    g = r.load_guide(ROOT / "guides" / "mockwebtrader.yaml")
    g["browser"] = {**g["browser"], "start_url": site + "?reset", "session": f"gs-test-{uuid.uuid4().hex[:8]}"}
    return g


@pytest.fixture(scope="module")
def runner(guide):
    run = r.Runner(guide)
    yield run
    run.driver.close()


@pytest.fixture()
def drv(runner, site):
    """Fresh, logged-in page for each test."""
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
    assert res.error["reason"] == "precheck_failed" and not runner.driver.find({"testid": "order-result"})


def test_guide_unexpected_alert_aborts(runner, drv):
    toggle(drv, "sim-alert")
    res = runner.run("buy", BUY)
    assert not res.ok and res.error["reason"] == "unexpected_state" and not res.error["after_commit"]
    runner.driver.answer_dialog(accept=True)          # the page then opens its own confirm modal: cancel it
    d = runner.driver
    d.click(d.find({"surface": "dialog", "role": "button", "name": "取消", "exact": True})[0])
    assert order_count(runner) == 0


def test_guide_slow_page_is_waited_for(runner, drv):
    toggle(drv, "sim-slow")
    res = runner.run("buy", BUY)
    assert res.ok, res.error
    assert order_count(runner) == 1

