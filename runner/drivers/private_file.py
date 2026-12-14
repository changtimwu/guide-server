"""Is a secret file (token, TLS key, saved login) readable by anyone but its owner?

POSIX: any group or other permission bit (`mode & 0o077`).

Windows: `st_mode` only reflects the read-only attribute (a file always looks 0o666), so the file's DACL is read
instead. Only the current user, SYSTEM (S-1-5-18) and Administrators (S-1-5-32-544) may have read access; any
other allow entry granting read (e.g. Users, Authenticated Users, Everyone) is reported. A file under the user's
own profile (C:\\Users\\<me>) inherits exactly those three and passes as is. Deny entries are ignored, which can
only make the check stricter.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ALLOWED_WELL_KNOWN = {"S-1-5-18": "SYSTEM", "S-1-5-32-544": "Administrators"}
WELL_KNOWN_NAMES = {"S-1-1-0": "Everyone", "S-1-5-11": "Authenticated Users", "S-1-5-32-545": "Users",
                    "S-1-5-32-546": "Guests", "S-1-3-0": "CREATOR OWNER", "S-1-5-4": "INTERACTIVE"}

ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
INHERIT_ONLY_ACE = 0x08
# FILE_READ_DATA | GENERIC_ALL | GENERIC_READ | MAXIMUM_ALLOWED (FILE_GENERIC_READ includes FILE_READ_DATA)
READ_BITS = 0x00000001 | 0x10000000 | 0x80000000 | 0x02000000


def readers_besides_owner(entries: list[tuple[int, int, int, str]] | None, user_sid: str) -> list[str]:
    """Which SIDs other than the user, SYSTEM and Administrators can read, given DACL entries as
    (ace_type, ace_flags, access_mask, sid). None is a NULL DACL: everyone has full access."""
    if entries is None:
        return ["Everyone (no DACL)"]
    out: list[str] = []
    for ace_type, flags, mask, sid in entries:
        if flags & INHERIT_ONLY_ACE or ace_type == ACCESS_DENIED_ACE_TYPE:
            continue  # applies only to children / can only take access away
        if ace_type != ACCESS_ALLOWED_ACE_TYPE:
            out.append(f"{sid} (ACE type {ace_type})")  # callback / object ACEs: not understood, so not trusted
            continue
        if mask & READ_BITS and sid != user_sid and sid not in ALLOWED_WELL_KNOWN:
            out.append(f"{WELL_KNOWN_NAMES[sid]} ({sid})" if sid in WELL_KNOWN_NAMES else sid)
    return out


def exposure(path: Path) -> str | None:
    """None if only the owner (and, on Windows, SYSTEM and Administrators) can read `path`; else who else can."""
    if sys.platform == "win32":
        user = _current_user_sid()
        others = readers_besides_owner(_dacl_entries(path), user)
        return ("readable by " + ", ".join(others)) if others else None
    return "readable by other users" if os.stat(path).st_mode & 0o077 else None


def fix_hint(path: Path) -> str:
    if sys.platform == "win32":
        return f'icacls "{path}" /inheritance:r /grant:r "%USERNAME%:F"'
    return f"chmod 600 {path}"


# ---- Windows: the file's DACL through advapi32 ---------------------------------------------------------------

def _sid_string(psid) -> str:
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    s = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(psid), ctypes.byref(s)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return s.value
    finally:
        kernel32.LocalFree(s)


def _current_user_sid() -> str:
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        n = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(n))  # TokenUser: size query
        buf = ctypes.create_string_buffer(n.value)
        if not advapi32.GetTokenInformation(token, 1, buf, n, ctypes.byref(n)):
            raise ctypes.WinError(ctypes.get_last_error())
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
        return _sid_string(psid)
    finally:
        kernel32.CloseHandle(token)


def _dacl_entries(path: Path) -> list[tuple[int, int, int, str]] | None:
    import ctypes
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class ACL(ctypes.Structure):
        _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte), ("AclSize", wintypes.WORD),
                    ("AceCount", wintypes.WORD), ("Sbz2", wintypes.WORD)]

    class ACE(ctypes.Structure):  # ACE_HEADER + ACCESS_MASK; the SID follows at offset 8
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD),
                    ("Mask", wintypes.DWORD)]

    advapi32.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                               ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                               ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    dacl, sd = ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT = 1, DACL_SECURITY_INFORMATION = 4
    err = advapi32.GetNamedSecurityInfoW(str(path), 1, 4, None, None, ctypes.byref(dacl), None, ctypes.byref(sd))
    if err:
        raise ctypes.WinError(err)
    try:
        if not dacl.value:
            return None
        acl = ctypes.cast(dacl, ctypes.POINTER(ACL)).contents
        entries = []
        for i in range(acl.AceCount):
            pace = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, i, ctypes.byref(pace)):
                raise ctypes.WinError(ctypes.get_last_error())
            ace = ctypes.cast(pace, ctypes.POINTER(ACE)).contents
            sid = _sid_string(pace.value + 8) if ace.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE) \
                else "?"
            entries.append((ace.AceType, ace.AceFlags, ace.Mask, sid))
        return entries
    finally:
        kernel32.LocalFree(sd)
