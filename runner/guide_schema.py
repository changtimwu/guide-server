"""Guide format (version 1 and 2) and the load-time check.

A guide that passes `validate_guide` can still fail at runtime (the app may look different), but it can no longer
fail because of a typo, an unknown step, an element that doesn't exist, a placeholder that isn't a parameter, or a
step the chosen driver can't do. Every problem is reported at once, before the server starts.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

from drivers import Abort, Driver
from drivers.browser import host_allowed

TOP_KEYS = {"version", "app", "driver", "browser", "window", "requires", "elements", "actions", "logged_out_when"}
WINDOW_KEYS = {"native_id", "title", "contains"}   # desktop: which of the app's windows to drive
# desktop, headed: how set_value enters text: typed keys (the default; e.g. Teams' compose box needs them) or the
# accessibility value (a WPF TextBox: headed `type` there fails with "lost focus before physical input delivery")
TEXT_INPUT_VALUES = ("typed", "semantic")
BROWSER_KEYS = {"start_url", "allowed_domains", "session", "headed", "state"}
ACTION_KEYS = {"params", "limits", "steps", "on_abort"}
PARAM_KEYS = {"name", "pattern", "type", "min", "max", "allowed"}

# step verb -> drivers that can run it (None: every driver)
STEPS: dict[str, set[str] | None] = {
    "precheck": None, "set_value": None, "verify": None, "click": None, "wait": None,
    "verify_dialog_shows": None, "read": None,
    "select": None, "check": {"desktop"},
    "navigate": {"browser"}, "press": {"browser"}, "dialog": {"browser"},
}
COMMIT_STEPS = {"click", "dialog", "press"}
CLEANUP_STEPS: dict[str, set[str] | None] = {"click_if_present": None, "dismiss_dialog_if_present": {"browser"}}
KEY_RE = re.compile(r"[A-Za-z0-9]+(\+[A-Za-z0-9]+)*")      # Enter, Tab, Control+a …
# {name} with a name that starts with a letter: regex counts such as {4} or {1,500} are left alone
PLACEHOLDER = re.compile(r"\{([A-Za-z_]\w*)\}")
CHECKED_VALUES = ("yes", "no", "true", "false")
# step keys whose values name elements
ELEMENT_KEYS = ("target", "exists", "absent", "appears", "gone", "fail_if", "open")


def step_verb(raw: Any) -> tuple[str, Any]:
    """('verb', arg) of a step written as {verb: arg} or {verb: arg, commit: true}."""
    if not isinstance(raw, dict):
        raise ValueError(f"a step must be a mapping, got {raw!r}")
    items = [(k, v) for k, v in raw.items() if k != "commit"]
    if len(items) != 1:
        raise ValueError(f"a step needs exactly one verb (plus optional commit), got {sorted(raw)}")
    return items[0]


def checked_value(v: Any) -> bool:
    """yes / true → True, no / false → False (a check step's `checked`)."""
    s = str(v).strip().lower()
    if s not in CHECKED_VALUES:
        raise ValueError(f"checked must be one of {list(CHECKED_VALUES)}, got {v!r}")
    return s in ("yes", "true")


def elements_named(verb: str, arg: Any) -> list[str]:
    """The element keys a step or cleanup step refers to."""
    if verb in ("click", "click_if_present") and isinstance(arg, str):
        return [arg]
    out: list[str] = []
    if isinstance(arg, dict):
        for k in ELEMENT_KEYS:
            v = arg.get(k)
            out += [v] if isinstance(v, str) else [x for x in (v or []) if isinstance(x, str)]
    return out


def resolve_url(start_url: str, url: str | None) -> str:
    return start_url if url in (None, "", "start") else urljoin(start_url, url)


def validate_guide(guide: Any, driver: Driver) -> None:
    errs: list[str] = []
    if not isinstance(guide, dict):
        raise Abort("guide_error", "a guide must be a mapping")
    if unknown := set(guide) - TOP_KEYS:
        errs.append(f"unknown top-level keys {sorted(unknown)}")
    if guide.get("version", 1) not in (1, 2):
        errs.append(f"version must be 1 or 2, got {guide.get('version')!r}")
    if not guide.get("app"):
        errs.append("'app' is required")

    if driver.kind == "browser":
        b = guide.get("browser") or {}
        if unknown := set(b) - BROWSER_KEYS:
            errs.append(f"browser: unknown keys {sorted(unknown)}")
        allowed = b.get("allowed_domains") or []
        if not isinstance(allowed, list) or not all(isinstance(d, str) and d for d in allowed):
            errs.append("browser.allowed_domains must be a list of host names")
        elif allowed and not host_allowed(b.get("start_url", ""), allowed):
            errs.append(f"browser.start_url {b.get('start_url')!r} is not within allowed_domains {allowed}")
        if "state" in b and not (isinstance(b["state"], str) and b["state"].strip()):
            errs.append("browser.state must be a file path")
    elif "browser" in guide:
        errs.append(f"'browser' block given but driver is '{driver.kind}'")
    if "window" in guide:
        w = guide["window"]
        if driver.kind == "browser":
            errs.append("'window' is for desktop guides (a browser guide has its own session)")
        elif not isinstance(w, dict) or not w:
            errs.append(f"window must be a mapping with any of {sorted(WINDOW_KEYS)}")
        else:
            if unknown := set(w) - WINDOW_KEYS:
                errs.append(f"window: unknown keys {sorted(unknown)} (known: {sorted(WINDOW_KEYS)})")
            if any(not isinstance(v, str) or not v or PLACEHOLDER.search(v) for v in w.values()):
                errs.append("window: values must be non-empty strings without placeholders")
    text_input = (guide.get("requires") or {}).get("text_input")
    if text_input is not None and text_input not in TEXT_INPUT_VALUES:
        errs.append(f"requires.text_input must be one of {list(TEXT_INPUT_VALUES)}, got {text_input!r}")

    elements: dict = guide.get("elements") or {}
    for key, loc in elements.items():
        if not isinstance(loc, dict):
            errs.append(f"element '{key}' must be a mapping")
            continue
        if unknown := set(loc) - driver.locator_keys:
            errs.append(f"element '{key}': {sorted(unknown)} not supported by the '{driver.kind}' driver "
                        f"(allowed: {sorted(driver.locator_keys)})")
        if loc.get("within") and loc["within"] not in elements:
            errs.append(f"element '{key}': within '{loc['within']}' is not an element")
        if loc.get("pick") not in (None, "first", "last"):
            errs.append(f"element '{key}': pick must be first or last")

    def need_element(where: str, key: Any) -> None:
        for k in ([key] if isinstance(key, str) else key or []):
            if k not in elements:
                errs.append(f"{where}: '{k}' is not an element")

    def with_parents(keys: list[str]) -> list[str]:
        """The elements and every element they are `within`, outermost last."""
        out, todo = [], list(keys)
        while todo:
            k = todo.pop()
            if k in out or k not in elements or not isinstance(elements[k], dict):
                continue
            out.append(k)
            if isinstance(elements[k].get("within"), str):
                todo.append(elements[k]["within"])
        return out

    def element_placeholders(key: str) -> set[str]:
        return set(PLACEHOLDER.findall(repr(elements.get(key))))

    if "logged_out_when" in guide:
        if isinstance(guide["logged_out_when"], str):
            need_element("logged_out_when", guide["logged_out_when"])
            for k in with_parents([guide["logged_out_when"]]):
                if element_placeholders(k):
                    errs.append(f"logged_out_when: element '{k}' has placeholders, but it is checked outside any "
                                "action")
        else:
            errs.append("logged_out_when must name one element")

    actions = guide.get("actions") or {}
    if not actions:
        errs.append("no actions")
    for name, action in actions.items():
        if not isinstance(action, dict):
            errs.append(f"action '{name}' must be a mapping")
            continue
        if unknown := set(action) - ACTION_KEYS:
            errs.append(f"action '{name}': unknown keys {sorted(unknown)}")
        pnames = set()
        for p in action.get("params") or []:
            if isinstance(p, str):
                pnames.add(p)
            elif isinstance(p, dict) and p.get("name"):
                pnames.add(p["name"])
                if unknown := set(p) - PARAM_KEYS:
                    errs.append(f"action '{name}' param '{p['name']}': unknown keys {sorted(unknown)}")
                if p.get("type") not in (None, "int", "number"):
                    errs.append(f"action '{name}' param '{p['name']}': type must be int or number")
            else:
                errs.append(f"action '{name}': bad param {p!r}")

        def check_placeholders(where: str, obj: Any) -> None:
            text = repr(obj)
            for ph in PLACEHOLDER.findall(text):
                if ph not in pnames:
                    errs.append(f"{where}: placeholder {{{ph}}} is not a parameter of '{name}'")

        for lim in action.get("limits") or []:
            check_placeholders(f"action '{name}' limits", lim)

        used: list[str] = []
        commits = 0
        for i, raw in enumerate(action.get("steps") or []):
            where = f"action '{name}' step {i + 1}"
            try:
                verb, arg = step_verb(raw)
            except ValueError as e:
                errs.append(f"{where}: {e}")
                continue
            where += f" ({verb})"
            if verb not in STEPS:
                errs.append(f"{where}: unknown step (known: {sorted(STEPS)})")
                continue
            if STEPS[verb] is not None and driver.kind not in STEPS[verb]:
                errs.append(f"{where}: not available with the '{driver.kind}' driver")
            if raw.get("commit"):
                commits += 1
                if verb not in COMMIT_STEPS:
                    errs.append(f"{where}: commit: true only goes on {sorted(COMMIT_STEPS)}")
            check_placeholders(where, arg)
            used += elements_named(verb, arg)
            _check_step(where, verb, arg, driver, guide, need_element, errs)
        if commits > 1:
            errs.append(f"action '{name}': {commits} steps marked commit: true (at most one irreversible step)")
        if not action.get("steps"):
            errs.append(f"action '{name}': no steps")

        for i, raw in enumerate(action.get("on_abort") or []):
            where = f"action '{name}' on_abort {i + 1}"
            try:
                verb, arg = step_verb(raw)
            except ValueError as e:
                errs.append(f"{where}: {e}")
                continue
            if verb not in CLEANUP_STEPS:
                errs.append(f"{where}: unknown cleanup step '{verb}' (known: {sorted(CLEANUP_STEPS)})")
            elif CLEANUP_STEPS[verb] is not None and driver.kind not in CLEANUP_STEPS[verb]:
                errs.append(f"{where}: '{verb}' not available with the '{driver.kind}' driver")
            elif verb == "click_if_present":
                need_element(where, arg)
                used += elements_named(verb, arg)

        # elements are filled in with the action's parameters when they are looked up
        for k in sorted(set(with_parents(used))):
            for ph in sorted(element_placeholders(k) - pnames):
                errs.append(f"action '{name}': element '{k}' uses placeholder {{{ph}}}, which is not a parameter "
                            f"of '{name}'")

    if errs:
        raise Abort("guide_error", f"{len(errs)} problem(s):\n  - " + "\n  - ".join(errs), errs)


def _check_step(where: str, verb: str, arg: Any, driver: Driver, guide: dict, need_element, errs: list[str]) -> None:
    def mapping(*required: str) -> dict:
        if not isinstance(arg, dict):
            errs.append(f"{where}: expected a mapping with {list(required)}")
            return {}
        for r in required:
            if r not in arg:
                errs.append(f"{where}: missing '{r}'")
        return arg

    if verb == "precheck":
        a = mapping()
        if isinstance(arg, dict) and not (a.get("exists") or a.get("absent")):
            errs.append(f"{where}: needs exists and/or absent")
        need_element(where, a.get("exists"))
        need_element(where, a.get("absent"))
    elif verb == "set_value":
        a = mapping("target", "value")
        need_element(where, a.get("target"))
    elif verb == "verify":
        a = mapping()
        if "url_matches" in a:
            if driver.kind != "browser":
                errs.append(f"{where}: url_matches needs the browser driver")
            try:
                re.compile(str(a["url_matches"]))
            except re.error as e:
                errs.append(f"{where}: url_matches is not a valid regex: {e}")
        else:
            need_element(where, a.get("target"))
            if isinstance(arg, dict) and not ({"value_equals", "value_contains", "value_matches"} & set(a)):
                errs.append(f"{where}: needs value_equals, value_contains, value_matches or url_matches")
            if "value_matches" in a and not PLACEHOLDER.search(str(a["value_matches"])):
                try:
                    re.compile(str(a["value_matches"]))
                except re.error as e:
                    errs.append(f"{where}: value_matches is not a valid regex: {e}")
    elif verb == "click":
        need_element(where, arg["target"] if isinstance(arg, dict) else arg)
    elif verb == "wait":
        a = mapping()
        if isinstance(arg, dict) and ("appears" in a) == ("gone" in a):
            errs.append(f"{where}: needs exactly one of appears / gone")
        need_element(where, a.get("appears") or a.get("gone"))
        need_element(where, a.get("fail_if"))
    elif verb == "verify_dialog_shows":
        if not isinstance(arg, (list, dict)):
            errs.append(f"{where}: expected a list of texts")
    elif verb == "read":
        need_element(where, mapping("target").get("target"))
    elif verb == "navigate":
        url = arg.get("url") if isinstance(arg, dict) else arg
        b = guide.get("browser") or {}
        full = resolve_url(b.get("start_url", ""), url)
        if "{" not in full and b.get("allowed_domains") and not host_allowed(full, b["allowed_domains"]):
            errs.append(f"{where}: {full!r} is not within allowed_domains")
    elif verb == "select":
        # two forms: {target: <list or dropdown>, value: <option label>, by?} picks an option by its text;
        # {target: <item>, open?: <dropdown>} (desktop) selects an element found by its own lookup, e.g. by id
        a = mapping("target")
        need_element(where, a.get("target"))
        if "value" in a:
            if "open" in a:
                errs.append(f"{where}: open goes with the item form (target: <item>, no value)")
            if a.get("by", "label") not in ("label", "value"):
                errs.append(f"{where}: by must be label or value")
        elif driver.kind == "browser":
            errs.append(f"{where}: missing 'value' (the browser selects an option of a <select> by its label or "
                        "value)")
        else:
            if "by" in a:
                errs.append(f"{where}: by goes with value")
            if a.get("open"):
                need_element(where, a["open"])
            target = (guide.get("elements") or {}).get(a.get("target"))
            if isinstance(target, dict) and not a.get("open") and not target.get("within"):
                errs.append(f"{where}: the item '{a.get('target')}' needs `within: <list>` or the step needs "
                            "`open: <dropdown>`, so the driver knows which control selects it")
    elif verb == "check":
        a = mapping("target", "checked")
        need_element(where, a.get("target"))
        v = a.get("checked")
        if v is not None and not PLACEHOLDER.search(str(v)) and str(v).strip().lower() not in CHECKED_VALUES:
            errs.append(f"{where}: checked must be one of {list(CHECKED_VALUES)} or a placeholder")
    elif verb == "press":
        a = mapping("key")
        if a.get("key") and not KEY_RE.fullmatch(str(a["key"])):
            errs.append(f"{where}: key {a['key']!r} is not a key name like Enter or Control+a")
        if a.get("target"):
            need_element(where, a["target"])
    elif verb == "dialog":
        if arg not in ("accept", "dismiss"):
            errs.append(f"{where}: must be accept or dismiss")
