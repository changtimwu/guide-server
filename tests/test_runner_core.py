"""Runner core against an in-memory fake driver: no GUI, no agent-desktop.

  uv run --with pyyaml --with pytest pytest tests/
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runner"))

import drivers  # noqa: E402
import rpa_runner as r  # noqa: E402
from drivers import Abort, ClickResult, Driver, Match  # noqa: E402

GUIDE = r.load_guide(Path(__file__).resolve().parents[1] / "guides" / "mocktrader.yaml")


class FakeTrader(Driver):
    """Models MockTrader's order screen: fields, a confirm sheet, a market-closed alert."""
    kind = "fake"
    locator_keys = drivers.DesktopDriver.locator_keys

    def __init__(self, guide: dict):
        super().__init__(guide)
        self.fields = {"order_symbol": "", "order_qty": "", "order_price": ""}
        self.sheet: str | None = None          # None | "confirm" | "closed"
        self.market_closed = False
        self.orders: list[str] = []
        self.result = ""
        self.fail_commit = None                # None | "before" | "after"
        self.clicks: list[str] = []

    def _elements(self) -> list[dict]:
        els = [{"ref": "login", "native_id": "login_status", "name": "已登入"},
               {"ref": "buy", "native_id": "buy_button", "role": "button", "name": "買進"},
               {"ref": "result", "native_id": "order_result", "text": self.result, "value": self.result},
               {"ref": "history", "native_id": "order_history", "value": "\n".join(self.orders)}]
        els += [{"ref": k, "native_id": k, "role": "textfield", "value": v} for k, v in self.fields.items()]
        if self.sheet == "confirm":
            els += [{"ref": "ok", "surface": "sheet", "role": "button", "name": "確認送出"},
                    {"ref": "cancel", "surface": "sheet", "role": "button", "name": "取消"}]
        if self.sheet == "closed":
            els += [{"ref": "closed", "surface": "sheet", "text": "目前休市"},
                    {"ref": "closed_ok", "surface": "sheet", "role": "button", "name": "好"}]
        return els

    def find(self, loc: dict, within: Match | None = None) -> list[Match]:
        out = []
        for e in self._elements():
            if any(k in loc and e.get(k) != loc[k] for k in ("native_id", "role", "name", "surface")):
                continue
            if "text" in loc and loc["text"] not in (e.get("text") or ""):
                continue
            out.append(Match(ref=e["ref"], name=e.get("name"), value=e.get("value")))
        return out

    def click(self, m: Match) -> ClickResult:
        self.clicks.append(m.ref)
        if m.ref == "buy":
            self.sheet = "closed" if self.market_closed else "confirm"
        elif m.ref == "ok":
            if self.fail_commit == "before":
                raise Abort("action_failed", "injected")
            if self.fail_commit == "not_sent":  # e.g. a browser ref went stale and couldn't be found again
                raise Abort("element_missing", "injected", {"dispatched": False})
            self.orders.append(f"#{len(self.orders) + 1} 買進 {self.fields['order_symbol']}")
            self.result, self.sheet = f"委託成功 #{len(self.orders)}", None
            if self.fail_commit == "after":
                raise Abort("action_failed", "injected")
        elif m.ref in ("cancel", "closed_ok"):
            self.sheet = None
        return ClickResult(verified=True, detail="fake")

    def set_value(self, m: Match, value: str) -> None:
        self.fields[m.ref] = value

    def dialog_text(self, surfaces: list[str] | None) -> str:
        if self.sheet != "confirm":
            return ""
        f = self.fields
        return f"確認委託\n買進 {f['order_symbol']} 數量 {f['order_qty']} 價格 {f['order_price']}"

    def screenshot(self, path: Path) -> bool:
        return False


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.setitem(drivers.DRIVERS, "fake", FakeTrader)
    monkeypatch.setattr(r, "POLL_S", 0.01)
    return r.Runner({**GUIDE, "driver": "fake"})


BUY = {"symbol": "2330", "qty": "10", "price": "100"}


def test_real_buy(runner):
    res = runner.run("buy", BUY)
    assert res.ok and res.committed and runner.driver.orders == ["#1 買進 2330"]
    assert any("委託成功 #1" in (s.get("detail") or "") for s in res.steps)


def test_dry_run_cancels(runner):
    res = runner.run("buy", BUY, dry_run=True)
    assert res.ok and not res.committed and not runner.driver.orders
    assert runner.driver.clicks[-1] == "cancel" and runner.driver.sheet is None


@pytest.mark.parametrize("params,reason", [
    ({**BUY, "qty": "9999"}, "limit"),
    ({**BUY, "qty": "4000", "price": "1000"}, "limit"),
    ({**BUY, "symbol": "bad!"}, "bad_params"),
    ({"symbol": "2330", "qty": "1"}, "bad_params"),
])
def test_param_guards_touch_nothing(runner, params, reason):
    res = runner.run("buy", params)
    assert not res.ok and res.error["reason"] == reason and not runner.driver.clicks


def test_market_closed_aborts_and_cleans_up(runner):
    runner.driver.market_closed = True
    res = runner.run("buy", BUY)
    assert res.error["reason"] == "unexpected_state" and not res.error["after_commit"]
    assert runner.driver.clicks[-1] == "closed_ok" and not runner.driver.orders


@pytest.mark.parametrize("when,orders", [("after", 1), ("before", 0)])
def test_commit_error_counts_as_attempted_and_skips_cleanup(runner, when, orders):
    runner.driver.fail_commit = when
    res = runner.run("buy", BUY)
    assert not res.ok and res.commit_attempted and res.error["after_commit"]
    assert "cancel" not in runner.driver.clicks and len(runner.driver.orders) == orders


def test_commit_the_driver_knows_was_not_sent_is_not_attempted(runner):
    runner.driver.fail_commit = "not_sent"
    res = runner.run("buy", BUY)
    assert not res.ok and not res.commit_attempted and not res.error["after_commit"]
    assert "cancel" in runner.driver.clicks and runner.driver.orders == []   # normal cleanup ran


def test_unknown_driver_is_rejected():
    with pytest.raises(Abort, match="unknown driver 'nope'"):
        r.Runner({**GUIDE, "driver": "nope"})


def test_unsupported_locator_key_is_rejected_at_load():
    guide = {**GUIDE, "elements": {**GUIDE["elements"], "x": {"css": "#x"}}}
    with pytest.raises(Abort, match=r"element 'x': \['css'\] not supported by the 'desktop' driver"):
        r.Runner(guide)


def test_within_must_name_an_element():
    guide = {**GUIDE, "elements": {**GUIDE["elements"], "x": {"role": "button", "within": "nope"}}}
    with pytest.raises(Abort, match="within 'nope' is not an element"):
        r.Runner(guide)


def test_default_driver_is_desktop():
    assert isinstance(r.Runner(GUIDE).driver, drivers.DesktopDriver)
