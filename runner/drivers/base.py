"""The interface between the guide runner and the tool that actually drives an app.

The runner (params, limits, steps, commit / abort rules, idempotency) never talks to agent-desktop or a browser
directly; it only uses a Driver. A driver must fail closed: anything it cannot do exactly as asked raises Abort.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class Abort(Exception):
    """Stop the run. `reason` is machine-readable, `detail` is for humans."""

    def __init__(self, reason: str, detail: str = "", data: Any = None):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail, self.data = reason, detail, data


@dataclass
class Match:
    """One element found by a driver. `ref` is only valid until the UI changes: use it at once."""
    ref: str
    name: str | None = None
    value: str | None = None
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class ClickResult:
    verified: bool   # the driver saw the expected effect of the click (it may still be False on success)
    detail: str      # short, for the step log, e.g. "delivery=delivered_verified"


# Locator keys every driver understands; drivers add their own in `locator_keys`.
COMMON_LOCATOR_KEYS = frozenset({"role", "name", "exact", "text", "value", "within", "pick"})


class Driver(ABC):
    kind: str = ""                                  # value of `driver:` in a guide
    locator_keys: frozenset[str] = COMMON_LOCATOR_KEYS

    def __init__(self, guide: dict):
        self.app: str = guide["app"]
        self.trace: Path | None = None

    @property
    def headed(self) -> bool:
        return False

    @abstractmethod
    def find(self, loc: dict, within: Match | None = None) -> list[Match]:
        """All elements matching the locator right now. No match is [], not an error."""

    @abstractmethod
    def click(self, m: Match) -> ClickResult:
        """Click; raise Abort("action_failed") if the tool reports failure."""

    @abstractmethod
    def set_value(self, m: Match, value: str) -> None:
        """Replace the element's value; raise Abort("action_failed") on failure."""

    @abstractmethod
    def dialog_text(self, surfaces: list[str] | None) -> str:
        """All text shown by the currently open dialog(s), for verify_dialog_shows."""

    @abstractmethod
    def screenshot(self, path: Path) -> bool | list[Path]:
        """Save a screenshot of the app; False if that wasn't possible. May instead return the files written, when
        one picture isn't enough (the desktop driver adds an open modal dialog that is a window of its own)."""

    def value_of(self, m: Match) -> str | None:
        """Current value (or text) of a found element, for verify / read."""
        return m.value

    def answer_dialog(self, accept: bool, text: str | None = None) -> ClickResult:
        """Accept / dismiss a native dialog the driver can't reach as an element (browser JS dialogs)."""
        raise Abort("guide_error", f"the '{self.kind}' driver has no native dialogs to answer")

    def navigate(self, url: str) -> None:
        raise Abort("guide_error", f"the '{self.kind}' driver cannot navigate")

    def select(self, m: Match, value: str, by: str = "label") -> None:
        raise Abort("guide_error", f"the '{self.kind}' driver has no select step")

    def expand(self, m: Match) -> None:
        """Open a dropdown (or tree item) so its items can be found."""
        raise Abort("guide_error", f"the '{self.kind}' driver can't open dropdowns")

    def select_item(self, item: Match, owner: Match, dropdown: bool) -> str:
        """Select `item` through the list or dropdown `owner` that contains it (a dropdown is left closed).
        Returns the item's label; the runner reads the selection back."""
        raise Abort("guide_error", f"the '{self.kind}' driver can't select items")

    def is_selected(self, m: Match) -> bool | None:
        raise Abort("guide_error", f"the '{self.kind}' driver can't read a selection")

    def set_checked(self, m: Match, checked: bool) -> None:
        """Tick or untick a checkbox; doing it twice is harmless."""
        raise Abort("guide_error", f"the '{self.kind}' driver has no check step")

    def is_checked(self, m: Match) -> bool | None:
        raise Abort("guide_error", f"the '{self.kind}' driver can't read a checkbox")

    def press(self, key: str, m: Match | None = None) -> ClickResult:
        raise Abort("guide_error", f"the '{self.kind}' driver has no press step")

    def current_url(self) -> str | None:
        """The page URL for web drivers; None where it doesn't apply."""
        return None

    def begin_run(self) -> None:
        """Called at the start of every run (the browser driver re-checks its page and saved login)."""

    def close(self) -> None:
        """Release resources (e.g. a browser session) when the server stops."""

