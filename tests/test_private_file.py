"""Secret-file checks (token, TLS key, saved login): POSIX mode bits, and the Windows DACL policy (W3 of #2).

The DACL policy is a pure function, so it is tested here on any OS; reading a real DACL runs only on Windows.

  uv run --with pyyaml --with pytest pytest tests/
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))

from drivers.private_file import (ACCESS_ALLOWED_ACE_TYPE as ALLOW, ACCESS_DENIED_ACE_TYPE as DENY,  # noqa: E402
                                  INHERIT_ONLY_ACE, exposure, readers_besides_owner)

ME = "S-1-5-21-1111111111-2222222222-3333333333-1001"
FULL, READ, WRITE_ONLY = 0x001F01FF, 0x00120089, 0x00000002
# what a file under C:\Users\<me> inherits (icacls on the test PC: SYSTEM, Administrators, the user; all (I)(F))
PROFILE = [(ALLOW, 0x10, FULL, "S-1-5-18"), (ALLOW, 0x10, FULL, "S-1-5-32-544"), (ALLOW, 0x10, FULL, ME)]


def test_a_file_in_the_users_profile_is_private():
    assert readers_besides_owner(PROFILE, ME) == []


@pytest.mark.parametrize("sid,name", [("S-1-5-32-545", "Users"), ("S-1-5-11", "Authenticated Users"),
                                      ("S-1-1-0", "Everyone"), ("S-1-5-21-1-2-3-1002", "S-1-5-21-1-2-3-1002")])
def test_anyone_else_who_can_read_is_reported(sid, name):
    assert readers_besides_owner(PROFILE + [(ALLOW, 0, READ, sid)], ME) == [
        name if name.startswith("S-") else f"{name} ({sid})"]


def test_generic_read_counts_as_read():
    assert readers_besides_owner([(ALLOW, 0, 0x80000000, "S-1-1-0")], ME) == ["Everyone (S-1-1-0)"]


def test_write_only_deny_and_inherit_only_entries_dont_expose_it():
    entries = PROFILE + [(ALLOW, 0, WRITE_ONLY, "S-1-5-32-545"), (DENY, 0, READ, "S-1-1-0"),
                         (ALLOW, INHERIT_ONLY_ACE, READ, "S-1-5-32-545")]
    assert readers_besides_owner(entries, ME) == []


def test_a_null_dacl_or_an_unknown_ace_type_is_not_trusted():
    assert readers_besides_owner(None, ME) == ["Everyone (no DACL)"]
    assert readers_besides_owner(PROFILE + [(9, 0, READ, "?")], ME) == ["? (ACE type 9)"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
def test_posix_mode_bits(tmp_path):
    f = tmp_path / "token"
    f.write_text("x")
    os.chmod(f, 0o600)
    assert exposure(f) is None
    os.chmod(f, 0o640)
    assert exposure(f) == "readable by other users"


@pytest.mark.skipif(sys.platform != "win32", reason="reads a real DACL")
def test_windows_a_new_file_in_the_temp_dir_under_the_profile(tmp_path):
    f = tmp_path / "token"
    f.write_text("x")
    # tmp_path is under %LOCALAPPDATA%\Temp, which inherits the profile's private ACL
    assert exposure(f) is None, exposure(f)
