"""Load-time guide checks (runner/guide_schema.py). No GUI.

  uv run --with pyyaml --with pytest pytest tests/test_guide_schema.py
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))

import rpa_runner as r  # noqa: E402
from drivers import Abort  # noqa: E402

DESKTOP = r.load_guide(ROOT / "guides" / "mocktrader.yaml")
WEB = r.load_guide(ROOT / "guides" / "mockwebtrader.yaml")


def problems(guide) -> list[str]:
    with pytest.raises(Abort) as e:
        r.Runner(guide)
    assert e.value.reason == "guide_error"
    return e.value.data or [e.value.detail]


def with_steps(guide, steps, on_abort=None, params=None):
    g = copy.deepcopy(guide)
    g["actions"] = {"a": {"params": params or [], "steps": steps, **({"on_abort": on_abort} if on_abort else {})}}
    return g


def test_shipped_guides_are_valid():
    r.Runner(DESKTOP)
    r.Runner(WEB)


@pytest.mark.parametrize("change,expect", [
    (lambda g: g.update(colour="red"), "unknown top-level keys ['colour']"),
    (lambda g: g.update(version=3), "version must be 1 or 2"),
    (lambda g: g["elements"].update(x={"css": "#x"}), "element 'x': ['css'] not supported by the 'desktop' driver"),
    (lambda g: g["elements"].update(x={"role": "button", "within": "nope"}), "within 'nope' is not an element"),
    (lambda g: g["elements"].update(x={"role": "button", "pick": "middle"}), "pick must be first or last"),
    (lambda g: g.update(browser={"start_url": "http://x/"}), "'browser' block given but driver is 'desktop'"),
])
def test_desktop_guide_problems(change, expect):
    g = copy.deepcopy(DESKTOP)
    change(g)
    assert any(expect in p for p in problems(g)), problems(g)


@pytest.mark.parametrize("steps,expect", [
    ([{"clik": {"target": "buy_button"}}], "unknown step"),
    ([{"click": "nope"}], "'nope' is not an element"),
    ([{"set_value": {"target": "symbol_box", "value": "{sym}"}}], "placeholder {sym} is not a parameter"),
    ([{"wait": {"appears": "buy_button", "gone": "buy_button"}}], "exactly one of appears / gone"),
    ([{"verify": {"target": "symbol_box"}}], "needs value_equals, value_contains, value_matches or url_matches"),
    ([{"precheck": {}}], "needs exists and/or absent"),
    ([{"precheck": ["buy_button"]}], "expected a mapping"),
    ([{"wait": {}}], "exactly one of appears / gone"),
    ([{"click": "buy_button", "commit": True}, {"click": "confirm_button", "commit": True}], "at most one irreversible step"),
    ([{"read": {"target": "history"}, "commit": True}], "commit: true only goes on"),
    ([{"click": "buy_button", "read": {"target": "history"}}], "exactly one verb"),
    ([{"navigate": "start"}], "not available with the 'desktop' driver"),
    ([{"verify": {"url_matches": "x"}}], "url_matches needs the browser driver"),
    ([{"dialog": "accept"}], "not available with the 'desktop' driver"),
])
def test_desktop_step_problems(steps, expect):
    assert any(expect in p for p in problems(with_steps(DESKTOP, steps))), problems(with_steps(DESKTOP, steps))


@pytest.mark.parametrize("steps,expect", [
    ([{"navigate": "https://evil.example/"}], "is not within allowed_domains"),
    ([{"press": {"key": "Enter; rm -rf"}}], "is not a key name"),
    ([{"select": {"target": "type_select", "value": "x", "by": "index"}}], "by must be label or value"),
    ([{"dialog": "maybe"}], "must be accept or dismiss"),
    ([{"verify": {"url_matches": "("}}], "not a valid regex"),
])
def test_web_step_problems(steps, expect):
    assert any(expect in p for p in problems(with_steps(WEB, steps))), problems(with_steps(WEB, steps))


def test_web_navigate_placeholder_and_relative_urls_are_fine():
    r.Runner(with_steps(WEB, [{"navigate": "/orders"}, {"navigate": {"url": "{u}"}}], params=["u"]))


def test_cleanup_steps_are_checked():
    p = problems(with_steps(DESKTOP, [{"click": "buy_button"}],
                            on_abort=[{"dismiss_dialog_if_present": True}, {"click_if_present": "nope"}, {"undo": 1}]))
    assert any("not available with the 'desktop' driver" in x for x in p)
    assert any("'nope' is not an element" in x for x in p)
    assert any("unknown cleanup step 'undo'" in x for x in p)


def test_start_url_must_be_allowed():
    g = copy.deepcopy(WEB)
    g["browser"]["allowed_domains"] = ["trade.example.com"]
    assert any("start_url" in p and "not within allowed_domains" in p for p in problems(g))


def test_wildcard_domains():
    from guide_schema import host_allowed
    assert host_allowed("https://a.b.example.com/x", ["*.example.com"])
    assert host_allowed("https://example.com/", ["*.example.com"])
    assert not host_allowed("https://badexample.com/", ["*.example.com"])
    assert not host_allowed("https://example.com.evil.io/", ["example.com"])


def test_all_problems_are_reported_together():
    g = with_steps(DESKTOP, [{"clik": 1}, {"click": "nope"}, {"navigate": "start"}])
    g["elements"]["x"] = {"css": "#x"}
    assert len(problems(g)) == 4


@pytest.mark.parametrize("change,expect", [
    (lambda g: g.update(logged_out_when="nope"), "logged_out_when: 'nope' is not an element"),
    (lambda g: g.update(logged_out_when=["login_form"]), "logged_out_when must name one element"),
    (lambda g: g["browser"].update(state=""), "browser.state must be a file path"),
    (lambda g: g["browser"].update(cookies="x"), "browser: unknown keys ['cookies']"),
])
def test_login_settings_are_checked(change, expect):
    g = copy.deepcopy(WEB)
    change(g)
    assert any(expect in p for p in problems(g)), problems(g)


def test_desktop_guides_may_name_a_logged_out_element():
    g = copy.deepcopy(DESKTOP)
    g["logged_out_when"] = next(iter(g["elements"]))
    r.Runner(g)


# ---- W1 of #2: select items, check, value_matches, placeholders in elements, window ---------------------------

NURSING = r.load_guide(ROOT / "guides" / "drafts" / "nursingmock.yaml")


def test_the_nursing_draft_guide_is_valid():
    r.Runner(NURSING)


def with_elements(guide, **els):
    g = copy.deepcopy(guide)
    g["elements"].update(els)
    return g


@pytest.mark.parametrize("steps,expect", [
    ([{"select": {"target": "buy_button"}}], "needs `within: <list>` or the step needs `open: <dropdown>`"),
    ([{"select": {"target": "buy_button", "open": "nope"}}], "'nope' is not an element"),
    ([{"select": {"target": "buy_button", "value": "x", "open": "symbol_box"}}], "open goes with the item form"),
    ([{"select": {"target": "buy_button", "open": "symbol_box", "by": "label"}}], "by goes with value"),
    ([{"check": {"target": "buy_button"}}], "missing 'checked'"),
    ([{"check": {"target": "buy_button", "checked": "maybe"}}], "checked must be one of"),
    ([{"verify": {"target": "symbol_box", "value_matches": "(["}}], "value_matches is not a valid regex"),
])
def test_new_desktop_step_problems(steps, expect):
    assert any(expect in p for p in problems(with_steps(DESKTOP, steps))), problems(with_steps(DESKTOP, steps))


def test_new_desktop_steps_are_fine():
    g = with_elements(DESKTOP, lst={"native_id": "l"}, item={"native_id": "{chart}", "within": "lst"},
                      combo={"native_id": "c"}, opt={"native_id": "o_{opt}"}, box={"native_id": "b"})
    r.Runner(with_steps(g, [
        {"select": {"target": "item"}}, {"select": {"target": "opt", "open": "combo"}},
        {"check": {"target": "box", "checked": "{flag}"}}, {"check": {"target": "box", "checked": "no"}},
        {"verify": {"target": "symbol_box", "value_matches": "^NR[0-9]{4}$"}},   # {4} is not a placeholder
        {"select": {"target": "lst", "value": "05A-02"}},                          # the option-label form too
    ], params=["chart", "opt", "flag"]))


def test_browser_select_still_needs_a_value_and_check_is_desktop_only():
    ps = problems(with_steps(WEB, [{"select": {"target": "type_select"}}, {"check": {"target": "symbol_box",
                                                                                     "checked": "yes"}}]))
    assert any("missing 'value'" in p for p in ps) and any("(check): not available" in p for p in ps)


def test_element_placeholders_must_be_parameters_of_the_action_that_uses_them():
    g = with_elements(DESKTOP, lst={"native_id": "l_{ward}"}, item={"native_id": "{chart}", "within": "lst"})
    ps = problems(with_steps(g, [{"select": {"target": "item"}}], on_abort=[{"click_if_present": "item"}],
                             params=["chart"]))
    assert ps == ["action 'a': element 'lst' uses placeholder {ward}, which is not a parameter of 'a'"]


def test_logged_out_element_has_no_placeholders():
    g = with_elements(DESKTOP, gone={"native_id": "{x}"})
    g["logged_out_when"] = "gone"
    assert any("logged_out_when: element 'gone' has placeholders" in p for p in problems(g))


@pytest.mark.parametrize("window,expect", [
    ({"native_id": "W", "class": "x"}, "window: unknown keys ['class']"),
    ({}, "window must be a mapping"),
    ("W", "window must be a mapping"),
    ({"native_id": "{w}"}, "without placeholders"),
])
def test_window_is_checked(window, expect):
    g = copy.deepcopy(DESKTOP)
    g["window"] = window
    assert any(expect in p for p in problems(g)), problems(g)


def test_window_is_for_desktop_guides():
    g = copy.deepcopy(WEB)
    g["window"] = {"native_id": "W"}
    assert any("'window' is for desktop guides" in p for p in problems(g))
