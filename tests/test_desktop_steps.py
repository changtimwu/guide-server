"""W1 of #2: item selection, checkboxes, regex checks, placeholders in elements and window choice, no GUI.

- The draft nursing guide runs end to end against FakeNursing, an in-memory model of the WPF nursing-record mock
  (its AutomationIds, and its UIA tree as agent-desktop 1.4.0 showed it on Windows in W2: labels carry their text
  as name, combo items stay under the box once opened, the MessageBox is a modal child window).
- DesktopDriver's new commands are checked against a scripted agent-desktop (the exact argv it would run).

  uv run --with pyyaml --with pytest pytest tests/
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))

import drivers  # noqa: E402
import rpa_runner as r  # noqa: E402
from drivers import Abort, ClickResult, DesktopDriver, Driver, Match  # noqa: E402

GUIDE = r.load_guide(ROOT / "guides" / "drafts" / "nursingmock.yaml")
SHIFTS = {"D": "白班", "E": "小夜班", "N": "大夜班"}
CATS = {"general": "一般護理", "vitals": "生命徵象", "meds": "給藥", "education": "衛教", "wound": "傷口照護"}


class FakeNursing(Driver):
    """The nursing mock's main window: patient list, record grid, editor, New / Save / Delete, a Yes/No box."""
    kind = "desktop"  # it stands in for the desktop driver, so desktop-only steps are allowed
    locator_keys = DesktopDriver.locator_keys

    def __init__(self, guide: dict):
        super().__init__(guide)
        self.patients = {"1000231": "05A-01  林美玲", "1000457": "05A-02  張志明", "1000892": "05A-03  黃淑芬"}
        self.records: dict[str, list[dict]] = {
            "1000231": [{"id": "NR0001"}, {"id": "NR0002"}], "1000457": [{"id": "NR0003"}],
            "1000892": [{"id": "NR0004"}, {"id": "NR0005"}]}
        self.next_id = 6
        self.patient = "1000231"        # the first patient is selected at start
        self.row: str | None = None
        self.editor = self._blank()
        self.expanded: set[str] = set()
        self.realized: set[str] = set()  # combo boxes opened at least once: WPF keeps their items in the tree
        self.saving = 0                 # lookups left until a save completes (btnSave disabled meanwhile)
        self.box: str | None = None     # record id the delete confirmation asks about
        self.status = "就緒"
        self.clicks: list[str] = []
        self.inject: set[str] = set()   # "db_error", "wrong_combo", "no_check", "box_names_other"

    @staticmethod
    def _blank() -> dict:
        return {"id": "", "time": "2026/12/11 08:00", "shift": "", "cat": "", "handoff": False, "note": ""}

    def _tick(self) -> None:
        if self.saving:
            self.saving -= 1
            if not self.saving:
                self._finish_save()

    def _finish_save(self) -> None:
        if "db_error" in self.inject:
            self.status = "儲存失敗：資料庫錯誤"
            return
        e = self.editor
        if not e["id"]:
            e["id"] = f"NR{self.next_id:04d}"
            self.next_id += 1
            self.records[self.patient].append({"id": e["id"]})
        rec = next(x for x in self.records[self.patient] if x["id"] == e["id"])
        rec.update({k: e[k] for k in ("time", "shift", "cat", "handoff", "note")})
        self.row, self.status = e["id"], f"新增成功：{e['id']}"

    def _elements(self) -> list[dict]:
        e = self.editor
        els = [
            {"ref": "loginUser", "native_id": "loginUser", "name": "N0123 王小明 護理師"},
            {"ref": "patientList", "native_id": "patientList", "role": "list"},
            {"ref": "ptChartNo", "native_id": "ptChartNo", "name": f"病歷號：{self.patient}"},
            {"ref": "recordGrid", "native_id": "recordGrid", "role": "datagrid",
             "value": "\n".join(x["id"] for x in self.records[self.patient])},
            {"ref": "editId", "native_id": "editId", "name": e["id"] or None},
            {"ref": "recordTime", "native_id": "recordTime", "value": e["time"]},
            {"ref": "shiftCombo", "native_id": "shiftCombo", "value": e["shift"] if "wrong_combo" in self.inject else ""},
            {"ref": "categoryCombo", "native_id": "categoryCombo", "value": ""},
            {"ref": "handoffCheck", "native_id": "handoffCheck"},
            {"ref": "noteText", "native_id": "noteText", "value": e["note"]},
            {"ref": "btnNew", "native_id": "btnNew"},
            {"ref": "btnSave", "native_id": "btnSave", "states": ["disabled"] if self.saving else []},
            {"ref": "btnDelete", "native_id": "btnDelete"},
            {"ref": "statusText", "native_id": "statusText", "name": self.status, "text": self.status},
        ]
        els += [{"ref": f"pt:{c}", "native_id": c, "name": n, "in": "patientList"} for c, n in self.patients.items()]
        els += [{"ref": f"row:{x['id']}", "native_id": x["id"], "name": x["id"], "in": "recordGrid"}
                for x in self.records[self.patient]]
        for combo, prefix, items in (("shiftCombo", "shift", SHIFTS), ("categoryCombo", "cat", CATS)):
            if combo in self.realized:  # WPF creates the items when the box is first opened, then keeps them
                els += [{"ref": f"item:{prefix}_{k}", "native_id": f"{prefix}_{k}", "name": v, "in": combo}
                        for k, v in items.items()]
                if combo in self.expanded:  # the open popup shows them a second time, outside the box
                    els += [{"ref": f"popup:{prefix}_{k}", "native_id": f"{prefix}_{k}", "name": v}
                            for k, v in items.items()]
        if self.box:
            asked = "NR9999" if "box_names_other" in self.inject else self.box
            els += [{"ref": "box", "role": "window", "name": "確認刪除", "states": ["modal"]},
                    {"ref": "box:text", "native_id": "65535", "name": f"確定要刪除紀錄 {asked} 嗎？此動作無法復原。"},
                    {"ref": "box:yes", "native_id": "6", "name": "Yes"},
                    {"ref": "box:no", "native_id": "7", "name": "No"}]
        return els

    def find(self, loc: dict, within: Match | None = None) -> list[Match]:
        self._tick()
        out = []
        for el in self._elements():
            if el.get("surface") != loc.get("surface"):
                continue
            if any(k in loc and el.get(k) != loc[k] for k in ("native_id", "role", "name")):
                continue
            if "text" in loc and loc["text"] not in (el.get("text") or ""):
                continue
            states = el.get("states", [])
            if any(("disabled" in states) if st == "enabled" else (st not in states) for st in loc.get("states", [])):
                continue
            if within and el.get("in") != within.ref:
                continue
            out.append(Match(ref=el["ref"], name=el.get("name"), value=el.get("value")))
        return out

    def click(self, m: Match) -> ClickResult:
        self.clicks.append(m.ref)
        if m.ref == "btnNew":
            self.row, self.editor = None, self._blank()
        elif m.ref == "btnSave":
            e = self.editor
            if not (e["shift"] and e["cat"] and e["note"].strip()):
                self.status = "儲存失敗：欄位不完整"
            else:
                self.saving, self.status = 2, "儲存中…"
        elif m.ref == "btnDelete" and self.row:
            self.box = self.row
        elif m.ref == "box:yes":
            self.records[self.patient] = [x for x in self.records[self.patient] if x["id"] != self.box]
            self.box, self.row, self.editor = None, None, self._blank()
        elif m.ref == "box:no":
            self.box = None
        return ClickResult(verified=True, detail="fake")

    def set_value(self, m: Match, value: str) -> None:
        self.editor[{"recordTime": "time", "noteText": "note"}[m.ref]] = value

    def value_of(self, m: Match) -> str | None:
        return m.value if m.value is not None else m.name  # as DesktopDriver: a label's text is its name

    def expand(self, m: Match) -> None:
        self.expanded.add(m.ref)
        self.realized.add(m.ref)

    def select_item(self, item: Match, owner: Match, dropdown: bool) -> str:
        if owner.ref == "patientList":
            chart = item.ref.split(":", 1)[1]
            if chart != self.patient:  # selecting the selected patient again does nothing
                self.patient, self.row, self.editor = chart, None, self._blank()
        elif owner.ref == "recordGrid":
            self.row = item.ref.split(":", 1)[1]
            self.editor = {**self._blank(), "id": self.row}
        else:
            key = {"shiftCombo": "shift", "categoryCombo": "cat"}[owner.ref]
            label = item.name
            if "wrong_combo" in self.inject:
                label = "給藥"
            self.editor[key] = label
            self.expanded.discard(owner.ref)
        return item.name

    def is_selected(self, m: Match) -> bool | None:
        chosen = {self.editor["shift"], self.editor["cat"]}
        return m.ref in (f"pt:{self.patient}", f"row:{self.row}") or (m.ref.startswith("item:") and m.name in chosen)

    def set_checked(self, m: Match, checked: bool) -> None:
        if "no_check" not in self.inject:
            self.editor["handoff"] = checked

    def is_checked(self, m: Match) -> bool | None:
        return self.editor["handoff"]

    def dialog_text(self, surfaces: list[str] | None) -> str:
        return ""  # no alert / sheet surface on Windows: the guide reads the box's text element instead

    def screenshot(self, path: Path) -> bool:
        return False


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.setitem(drivers.DRIVERS, "fake", FakeNursing)
    monkeypatch.setattr(r, "POLL_S", 0.01)
    return r.Runner({**GUIDE, "driver": "fake"})


ADD = {"chart_no": "1000457", "time": "2026/12/11 09:30", "shift": "E", "category": "vitals", "handoff": "yes",
       "note": "T:36.8 P:80，生命徵象穩定。"}


def test_add_record_creates_one_with_every_field(runner):
    res = runner.run("add_record", ADD)
    assert res.ok and res.committed, res.error
    d = runner.driver
    assert d.records["1000457"][-1] == {"id": "NR0006", "time": "2026/12/11 09:30", "shift": "小夜班",
                                        "cat": "生命徵象", "handoff": True, "note": ADD["note"]}
    assert "edit_id='NR0006'" in res.steps[-1]["detail"]
    assert any("selected '小夜班'" == s.get("detail") for s in res.steps)


def test_add_record_for_the_patient_already_selected(runner):
    runner.driver.patient = "1000457"
    runner.driver.row, runner.driver.editor["id"] = "NR0003", "NR0003"  # a record is open in the editor
    res = runner.run("add_record", {**ADD, "handoff": "no"})
    assert res.ok and [x["id"] for x in runner.driver.records["1000457"]] == ["NR0003", "NR0006"]
    assert "btnNew" in runner.driver.clicks  # New cleared the editor, so NR0003 wasn't overwritten


def test_add_record_dry_run_saves_nothing(runner):
    res = runner.run("add_record", ADD, dry_run=True)
    assert res.ok and not res.committed and "btnSave" not in runner.driver.clicks
    assert [x["id"] for x in runner.driver.records["1000457"]] == ["NR0003"]


@pytest.mark.parametrize("params,reason", [
    ({**ADD, "shift": "X"}, "limit"),
    ({**ADD, "category": "暫存"}, "limit"),
    ({**ADD, "chart_no": "12345"}, "bad_params"),
    ({**ADD, "time": "2026-12-11 09:30"}, "bad_params"),
    ({**ADD, "note": "   "}, "bad_params"),
    ({**ADD, "handoff": "maybe"}, "limit"),
])
def test_bad_params_touch_nothing(runner, params, reason):
    res = runner.run("add_record", params)
    assert not res.ok and res.error["reason"] == reason and not runner.driver.clicks


def test_a_dropdown_that_shows_something_else_stops_before_save(runner):
    runner.driver.inject.add("wrong_combo")
    res = runner.run("add_record", ADD)
    assert res.error["reason"] == "verify_failed" and "shows '給藥' after selecting '小夜班'" in res.error["detail"]
    assert not res.commit_attempted and "btnSave" not in runner.driver.clicks


def test_a_checkbox_that_doesnt_change_stops_before_save(runner):
    runner.driver.inject.add("no_check")
    res = runner.run("add_record", ADD)
    assert res.error["reason"] == "verify_failed" and "unchecked after setting it checked" in res.error["detail"]
    assert "btnSave" not in runner.driver.clicks


def test_a_failed_save_is_after_commit(runner):
    runner.driver.inject.add("db_error")
    res = runner.run("add_record", ADD)
    assert not res.ok and res.error["after_commit"]
    assert res.error["reason"] in ("unexpected_state", "verify_failed")


def test_unknown_patient_is_missing_and_nothing_is_clicked(runner):
    res = runner.run("add_record", {**ADD, "chart_no": "9999999"})
    assert res.error["reason"] == "element_missing" and not runner.driver.clicks


def test_delete_record(runner):
    res = runner.run("delete_record", {"chart_no": "1000892", "record_id": "NR0004"})
    assert res.ok and res.committed, res.error
    assert [x["id"] for x in runner.driver.records["1000892"]] == ["NR0005"]


def test_a_real_run_takes_a_confirm_screenshot_just_before_the_commit(runner, tmp_path):
    shots = []
    runner.driver.screenshot = lambda path: shots.append((path.name, runner.driver.box)) or True
    runner.audit_dir = tmp_path
    res = runner.run("delete_record", {"chart_no": "1000892", "record_id": "NR0004"})
    assert res.ok and res.committed, res.error
    assert len(shots) == 1 and shots[0][0].endswith("-delete_record-confirm.png")
    assert shots[0][1] == "NR0004"  # taken while the box asking about NR0004 was open
    assert res.audit == [str(tmp_path / shots[0][0])]


def test_delete_dry_run_answers_no(runner):
    res = runner.run("delete_record", {"chart_no": "1000892", "record_id": "NR0004"}, dry_run=True)
    assert res.ok and not res.committed and runner.driver.box is None
    assert runner.driver.clicks[-1] == "box:no" and len(runner.driver.records["1000892"]) == 2


def test_delete_a_record_of_another_patient_finds_no_row(runner):
    res = runner.run("delete_record", {"chart_no": "1000457", "record_id": "NR0004"})
    assert res.error["reason"] == "element_missing" and "btnDelete" not in runner.driver.clicks
    assert len(runner.driver.records["1000892"]) == 2


def test_delete_box_naming_another_record_is_answered_no(runner):
    runner.driver.inject.add("box_names_other")
    res = runner.run("delete_record", {"chart_no": "1000892", "record_id": "NR0004"})
    assert res.error["reason"] == "verify_failed" and not res.commit_attempted
    assert runner.driver.clicks[-1] == "box:no" and len(runner.driver.records["1000892"]) == 2


def test_read_records(runner):
    res = runner.run("read_records", {"chart_no": "1000892"})
    assert res.ok and "NR0004\\nNR0005" in res.steps[-1]["detail"]


# ---- DesktopDriver: the agent-desktop commands it runs -------------------------------------------------------

class Scripted:
    """Stands in for agent-desktop: records each argv and answers from a function."""

    def __init__(self, answer):
        self.calls: list[list[str]] = []
        self.headed: list[bool | None] = []  # each call's headed override (None: the guide's setting)
        self.answer = answer

    def __call__(self, *args, stdin=None, headed=None, timeout=60):
        self.calls.append(list(args))
        self.headed.append(headed)
        return self.answer(list(args))


def ok(data):
    return {"ok": True, "data": data}


def desktop(guide_extra: dict, answer) -> tuple[DesktopDriver, Scripted]:
    d = DesktopDriver({"app": "powershell", **guide_extra})
    d.run = Scripted(answer)  # type: ignore[method-assign]
    return d, d.run


WINDOWS = [{"id": "w-console", "title": "Windows PowerShell"}, {"id": "w-app", "title": "護理資訊系統 (模擬)"}]


def window_answer(args):
    if args[0] == "list-windows":
        return ok(WINDOWS)
    if args[:2] == ["find", "--window-id"]:
        wid, nid = args[2], args[args.index("--native-id") + 1]
        if wid == "w-app" and nid == "NursingMainWindow":
            return ok({"matches": [{"path": [], "ref_id": None, "role": "window"}]})
        if wid == "w-app" and nid in ("recordGrid", "btnSave"):
            return ok({"matches": [{"path": ["window"], "ref_id": "@s:e1", "name": nid}]})
        return ok({"matches": []})
    raise AssertionError(args)


@pytest.mark.parametrize("spec", [{"native_id": "NursingMainWindow"}, {"contains": "recordGrid"},
                                  {"title": "護理資訊系統 (模擬)"}])
def test_window_is_chosen_once_per_run_and_scopes_lookups(spec):
    d, calls = desktop({"window": spec}, window_answer)
    d.begin_run()
    assert [m.ref for m in d.find({"native_id": "btnSave"})] == ["@s:e1"]
    d.find({"native_id": "btnSave"})
    assert sum(c[0] == "list-windows" for c in calls.calls) == 1
    assert calls.calls[-1][:3] == ["find", "--window-id", "w-app"]
    d.begin_run()
    d.find({"native_id": "btnSave"})
    assert sum(c[0] == "list-windows" for c in calls.calls) == 2  # a new run chooses again


def test_window_lookups_with_a_surface_stay_app_wide():
    d, calls = desktop({"window": {"native_id": "NursingMainWindow"}},
                       lambda a: ok({"matches": []}) if a[0] == "find" else window_answer(a))
    d.find({"surface": "alert", "native_id": "6"})
    assert calls.calls == [["find", "--app", "powershell", "--native-id", "6", "--surface", "alert"]]


@pytest.mark.parametrize("spec,reason", [({"native_id": "Nope"}, "window_missing"),
                                         ({"title": "Nope"}, "window_missing")])
def test_no_matching_window_aborts_before_anything_is_done(spec, reason):
    d, _ = desktop({"window": spec}, window_answer)
    with pytest.raises(Abort) as e:
        d.find({"native_id": "btnSave"})
    assert e.value.reason == reason and e.value.data == {"dispatched": False}


def test_two_matching_windows_are_ambiguous():
    def answer(args):
        if args[0] == "list-windows":
            return ok([{"id": "w-1", "title": "x"}, {"id": "w-2", "title": "x"}])
        return ok({"matches": [{"path": ["window"], "ref_id": "@s:e1"}]})
    d, _ = desktop({"window": {"contains": "recordGrid"}}, answer)
    with pytest.raises(Abort) as e:
        d.find({"native_id": "btnSave"})
    assert e.value.reason == "window_ambiguous"


def test_select_item_check_and_read_back_commands():
    def answer(args):
        if args[0] == "is":
            return ok({"applicable": True, "property": args[3], "result": True})
        return ok({})
    d, calls = desktop({}, answer)
    assert d.select_item(Match(ref="@s:e7", name="小夜班"), Match(ref="@s:e3"), dropdown=True) == "小夜班"
    d.expand(Match(ref="@s:e3"))
    d.set_checked(Match(ref="@s:e9"), True)
    d.set_checked(Match(ref="@s:e9"), False)
    assert d.is_checked(Match(ref="@s:e9")) is True and d.is_selected(Match(ref="@s:e7")) is True
    assert calls.calls == [["select", "@s:e3", "小夜班"], ["collapse", "@s:e3"], ["expand", "@s:e3"],
                           ["check", "@s:e9"], ["uncheck", "@s:e9"],
                           ["is", "@s:e9", "--property", "checked"], ["is", "@s:e7", "--property", "selected"]]


def test_select_item_without_a_name_is_not_sent():
    d, calls = desktop({}, lambda a: ok({}))
    with pytest.raises(Abort) as e:
        d.select_item(Match(ref="@s:e7"), Match(ref="@s:e3"), dropdown=False)
    assert e.value.data == {"dispatched": False} and not calls.calls


def test_a_failed_select_is_an_action_failure():
    d, _ = desktop({}, lambda a: {"ok": False, "error": {"code": "ACTION_FAILED", "message": "no such option"}})
    with pytest.raises(Abort) as e:
        d.select_item(Match(ref="@s:e7", name="x"), Match(ref="@s:e3"), dropdown=False)
    assert e.value.reason == "action_failed"


# ---- DesktopDriver: what W2 found on Windows (agent-desktop 1.4.0, the WPF nursing mock) ---------------------

NOT_SUPPORTED = {"ok": False, "error": {"code": "ACTION_NOT_SUPPORTED", "message": "Select or Click is not available",
                                        "disposition": {"delivery": "not_delivered", "retry": "safe"}}}


def test_a_screenshot_adds_an_open_modal_dialog_window(tmp_path):
    def answer(args):
        if args[0] == "list-windows":
            return ok([{"id": "w-app", "pid": 7, "title": "護理資訊系統 (模擬)"},
                       {"id": "w-box", "pid": 7, "title": "確認刪除"},
                       {"id": "w-console", "pid": 7, "title": "Windows PowerShell 5.1"}])
        if args[:2] == ["find", "--window-id"] and "--state" in args:
            return ok({"matches": [{"name": "確認刪除", "role": "window", "states": ["modal"]}]})
        if args[0] == "find":
            return ok({"matches": [{"path": []}] if args[2] == "w-app" else []})
        return ok({})
    d, calls = desktop({"window": {"native_id": "NursingMainWindow"}}, answer)
    d.window_id()
    shot = tmp_path / "x-delete_record-confirm.png"
    assert d.screenshot(shot) == [shot, tmp_path / "x-delete_record-confirm-dialog.png"]
    assert ["screenshot", "--window-id", "w-app", str(shot)] in calls.calls
    assert ["screenshot", "--window-id", "w-box", str(tmp_path / "x-delete_record-confirm-dialog.png")] in calls.calls


def test_a_screenshot_without_a_dialog_is_one_file(tmp_path):
    def answer(args):
        if args[0] == "list-windows":
            return ok([{"id": "w-app", "pid": 7, "title": "護理資訊系統 (模擬)"}])
        if "--state" in args:
            return ok({"matches": []})
        if args[0] == "find":
            return ok({"matches": [{"path": []}]})
        return ok({})
    d, calls = desktop({"window": {"native_id": "NursingMainWindow"}}, answer)
    d.window_id()
    assert d.screenshot(tmp_path / "a.png") == [tmp_path / "a.png"]


def test_a_list_without_select_selects_its_item_by_clicking_it():
    d, calls = desktop({}, lambda a: NOT_SUPPORTED if a[0] == "select" else ok({}))
    item = Match(ref="@s:e14", name="1000457", raw={"role": "option"})
    assert d.select_item(item, Match(ref="@s:e12"), dropdown=False) == "1000457"
    assert calls.calls == [["select", "@s:e12", "1000457"], ["click", "@s:e14"]]


def test_a_grid_row_is_selected_through_one_of_its_cells():
    def answer(args):
        if args[0] == "select":
            return NOT_SUPPORTED
        if args[0] == "find":
            return ok({"matches": [{"ref_id": "@s:e27", "role": "cell"}, {"ref_id": "@s:e28", "role": "cell"}]})
        return ok({})
    d, calls = desktop({}, answer)
    d.select_item(Match(ref="@s:e25", name="NR0001", raw={"role": "row"}), Match(ref="@s:e17"), dropdown=False)
    assert calls.calls[1] == ["find", "--app", "powershell", "--root", "@s:e25", "--role", "cell"]
    assert calls.calls[2] == ["click", "@s:e27"]


def test_a_dropdown_that_refuses_select_is_not_clicked_instead():
    d, calls = desktop({}, lambda a: NOT_SUPPORTED)
    with pytest.raises(Abort):
        d.select_item(Match(ref="@s:e7", name="小夜班"), Match(ref="@s:e3"), dropdown=True)
    assert calls.calls == [["select", "@s:e3", "小夜班"]]


def test_enabled_is_checked_as_not_disabled():
    d, calls = desktop({}, lambda a: ok({"matches": [{"ref_id": "@s:e1", "states": ["disabled"]},
                                                     {"ref_id": "@s:e2", "states": ["focused"]}]}))
    assert [m.ref for m in d.find({"native_id": "btnSave", "states": ["enabled", "focused"]})] == ["@s:e2"]
    assert calls.calls == [["find", "--app", "powershell", "--native-id", "btnSave", "--state", "focused"]]


def test_a_label_reads_as_its_name_and_a_field_as_its_value():
    d, _ = desktop({}, lambda a: ok({}))
    assert d.value_of(Match(ref="", name="病歷號：1000231", raw={"role": "statictext"})) == "病歷號：1000231"
    assert d.value_of(Match(ref="@s:e45", name="yyyy/MM/dd HH:mm", value="", raw={"role": "textfield"})) == ""


def test_a_grid_reads_as_rows_of_column_values():
    tree = {"role": "grid", "children": [
        {"role": "group", "children": [{"role": "column", "name": "編號"}, {"role": "column", "name": "班別"}]},
        {"role": "row", "name": "NR0001", "children": [
            {"role": "column"},  # the row header: no name
            {"role": "cell", "name": "NR0001", "value": "NR0001"}, {"role": "cell", "name": "白班", "value": "白班"}]},
        {"role": "row", "name": "NR0002", "children": [
            {"role": "cell", "name": "NR0002", "value": "NR0002"}, {"role": "cell", "name": "給藥", "value": None}]}]}
    d, calls = desktop({}, lambda a: ok({"tree": tree}))
    got = d.value_of(Match(ref="@s:e17", raw={"role": "grid"}))
    assert calls.calls == [["snapshot", "--app", "powershell", "--root", "@s:e17"]]
    assert json.loads(got) == [{"_row": "NR0001", "編號": "NR0001", "班別": "白班"},
                               {"_row": "NR0002", "編號": "NR0002", "班別": "給藥"}]


BOX_BUTTON = Match(ref="@s:e3", name="Yes", raw={"path": ["window:護理資訊系統 (模擬)", "window:確認刪除"]})
MAIN_BUTTON = Match(ref="@s:e52", name="新增", raw={"path": ["window:護理資訊系統 (模擬)", "tablist", "tab:護理紀錄"]})


def test_headed_a_button_in_a_child_window_is_focused_then_clicked_headless():
    d, calls = desktop({"requires": {"headed": True}}, lambda a: ok({"disposition": {"delivery": "delivered_verified"}}))
    d.click(BOX_BUTTON)
    d.click(MAIN_BUTTON)
    assert calls.calls == [["focus", "@s:e3"], ["click", "@s:e3"], ["click", "@s:e52"]]
    assert calls.headed == [None, False, None]  # focus headed, then the box's button clicked headless


def test_headless_nothing_is_focused_first():
    d, calls = desktop({}, lambda a: ok({"disposition": {"delivery": "delivered_verified"}}))
    d.click(BOX_BUTTON)
    assert calls.calls == [["click", "@s:e3"]]


@pytest.mark.parametrize("requires,verb", [({}, "set-value"), ({"headed": True}, "type"),
                                           ({"headed": True, "text_input": "semantic"}, "set-value")])
def test_how_text_is_entered(requires, verb):
    d, calls = desktop({"requires": requires}, lambda a: ok({}))
    d.set_value(Match(ref="@s:e45"), "2026/12/14 09:30")
    assert calls.calls == [[verb, "@s:e45", "--stdin"]]


def test_an_unknown_text_input_is_a_guide_error():
    with pytest.raises(Abort) as e:
        r.Runner({**GUIDE, "requires": {"headed": True, "text_input": "paste"}})
    assert "requires.text_input" in e.value.detail
