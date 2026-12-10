"""Run rpa_runner.main() (e.g. the Guide Server) with a fault injected at the commit step, for tests.

  FAULT=before   the commit step errors without doing anything (the app is left as it was)
  FAULT=after    the commit step runs, then reports an error anyway
  FAULT=hang     before the commit step: touch $FAULT_MARKER and hang (so a test can SIGKILL the server there)
  (unset)        no fault
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runner"))

import rpa_runner as r  # noqa: E402

FAULT = os.environ.get("FAULT", "")
_step = r.Runner.step


def step(self, verb, arg, params, result, commit):
    if commit and FAULT == "hang":
        Path(os.environ["FAULT_MARKER"]).touch()
        time.sleep(3600)
    if commit and FAULT == "before":
        raise r.Abort("action_failed", "injected: the click errored, it may not have gone through")
    out = _step(self, verb, arg, params, result, commit)
    if commit and FAULT == "after":
        raise r.Abort("action_failed", "injected: the click went through but reported an error")
    return out


r.Runner.step = step
if __name__ == "__main__":
    r.main()
