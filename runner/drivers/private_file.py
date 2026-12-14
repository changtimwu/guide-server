"""Is a secret file (token, TLS key, saved login) readable by anyone but its owner?

POSIX: any group or other permission bit (`mode & 0o077`).

Windows: `st_mode` only reflects the read-only attribute (a file always looks 0o666), so the file's DACL is read
instead. Only the current user, SYSTEM (S-1-5-18) and Administrators (S-1-5-32-544) may have read access; any
other allow entry granting read (e.g. Users, Authenticated Users, Everyone) is reported. A file under the user's
own profile (C:\\Users\\<me>) inherits exactly those three and passes as is. OWNER RIGHTS (S-1-3-4) grants rights to
the file's owner only, so it is trusted when the owner is one of those three; Python 3.13+ `os.mkdir(p, 0o700)` on
Windows writes a protected DACL of SYSTEM, Administrators and OWNER RIGHTS (W3 of #2). A file owned by anyone else
is refused: an owner can always change the DACL. Deny entries are ignored, which can only make the check stricter.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ALLOWED_WELL_KNOWN = {"S-1-5-18": "SYSTEM", "S-1-5-32-544": "Administrators"}
OWNER_RIGHTS = "S-1-3-4"
WELL_KNOWN_NAMES = {"S-1-1-0": "Everyone", "S-1-5-11": "Authenticated Users", "S-1-5-32-545": "Users",
                    "S-1-5-32-546": "Guests", "S-1-3-0": "CREATOR OWNER", "S-1-5-4": "INTERACTIVE"}

ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
INHERIT_ONLY_ACE = 0x08
# FILE_READ_DATA | GENERIC_ALL | GENERIC_READ | MAXIMUM_ALLOWED (FILE_GENERIC_READ includes FILE_READ_DATA)
READ_BITS = 0x00000001 | 0x10000000 | 0x80000000 | 0x02000000


def readers_besides_owner(entries: list[tuple[int, int, int, str]] | None, user_sid: str,
                          owner_sid: str | None = None) -> list[str]:
    """Which SIDs other than the user, SYSTEM and Administrators can read, given the file's owner and its DACL
    entries as (ace_type, ace_flags, access_mask, sid). None is a NULL DACL: everyone has full access."""
    trusted = {user_sid, *ALLOWED_WELL_KNOWN}
    out: list[str] = []
    if owner_sid is not None and owner_sid not in trusted:
        out.append(f"its owner {WELL_KNOWN_NAMES.get(owner_sid, owner_sid)}")
    if owner_sid in trusted:
        trusted.add(OWNER_RIGHTS)
    if entries is None:
        return out + ["Everyone (no DACL)"]
    for ace_type, flags, mask, sid in entries:
        if flags & INHERIT_ONLY_ACE or ace_type == ACCESS_DENIED_ACE_TYPE:
            continue  # applies only to children / can only take access away
        if ace_type != ACCESS_ALLOWED_ACE_TYPE:
            out.append(f"{sid} (ACE type {ace_type})")  # callback / object ACEs: not understood, so not trusted
            continue
        if mask & READ_BITS and sid not in trusted:
            out.append(f"{WELL_KNOWN_NAMES[sid]} ({sid})" if sid in WELL_KNOWN_NAMES else sid)
    return out


def exposure(path: Path) -> str | None:
    """None if only the owner (and, on Windows, SYSTEM and Administrators) can read `path`; else who else can."""
    if sys.platform == "win32":
        owner, entries = _security(path)
        others = readers_besides_owner(entries, _current_user_sid(), owner)
        return ("readable by " + ", ".join(others)) if others else None
    return "readable by other users" if os.stat(path).st_mode & 0o077 else None


def fix_hint(path: Path) -> str:
    if sys.platform == "win32":
        # cmd syntax; in PowerShell use $env:USERNAME, and in Git Bash write //inheritance:r //grant:r
        return f'icacls "{path}" /inheritance:r /grant:r "%USERNAME%:F" (in cmd)'
    return f"chmod 600 {path}"


# ---- Windows: the file's DACL through advapi32 ---------------------------------------------------------------
# Every call gets explicit argtypes/restype: without them ctypes passes Python ints as 32-bit C ints, and a 64-bit
# handle or pointer (e.g. GetCurrentProcess's pseudo-handle -1) overflows (found on Windows in W3 of #2).

_WIN = None


def _win():
    global _WIN
    if _WIN is None:
        import ctypes
        from ctypes import wintypes as w
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        P = ctypes.POINTER
        for fn, res, args in [
            (k.GetCurrentProcess, w.HANDLE, []),
            (k.CloseHandle, w.BOOL, [w.HANDLE]),
            (k.LocalFree, ctypes.c_void_p, [ctypes.c_void_p]),
            (a.OpenProcessToken, w.BOOL, [w.HANDLE, w.DWORD, P(w.HANDLE)]),
            (a.GetTokenInformation, w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, P(w.DWORD)]),
            (a.ConvertSidToStringSidW, w.BOOL, [ctypes.c_void_p, P(ctypes.c_void_p)]),
            # path, SE_OBJECT_TYPE, SECURITY_INFORMATION, owner, group, dacl, sacl, security descriptor
            (a.GetNamedSecurityInfoW, w.DWORD, [w.LPCWSTR, ctypes.c_int, w.DWORD, P(ctypes.c_void_p), ctypes.c_void_p,
                                                P(ctypes.c_void_p), ctypes.c_void_p, P(ctypes.c_void_p)]),
            (a.GetAce, w.BOOL, [ctypes.c_void_p, w.DWORD, P(ctypes.c_void_p)]),
        ]:
            fn.restype, fn.argtypes = res, args
        _WIN = (ctypes, w, a, k)
    return _WIN


def _sid_string(psid: int) -> str:
    ctypes, _, a, k = _win()
    s = ctypes.c_void_p()
    if not a.ConvertSidToStringSidW(psid, ctypes.byref(s)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(s.value)
    finally:
        k.LocalFree(s)


def _current_user_sid() -> str:
    ctypes, w, a, k = _win()
    token = w.HANDLE()
    if not a.OpenProcessToken(k.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        n = w.DWORD()
        a.GetTokenInformation(token, 1, None, 0, ctypes.byref(n))  # TokenUser: size query (fails by design)
        buf = ctypes.create_string_buffer(n.value)
        if not a.GetTokenInformation(token, 1, ctypes.cast(buf, ctypes.c_void_p), n, ctypes.byref(n)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _sid_string(ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0])  # TOKEN_USER.User.Sid
    finally:
        k.CloseHandle(token)


def _security(path: Path) -> tuple[str, list[tuple[int, int, int, str]] | None]:
    """The file's owner SID and its DACL entries (None for a NULL DACL)."""
    ctypes, w, a, k = _win()

    class ACL(ctypes.Structure):
        _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte), ("AclSize", w.WORD),
                    ("AceCount", w.WORD), ("Sbz2", w.WORD)]

    class ACE(ctypes.Structure):  # ACE_HEADER + ACCESS_MASK; the SID follows at offset 8
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", w.WORD),
                    ("Mask", w.DWORD)]

    owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT = 1; OWNER_SECURITY_INFORMATION = 1 | DACL_SECURITY_INFORMATION = 4
    err = a.GetNamedSecurityInfoW(str(path), 1, 1 | 4, ctypes.byref(owner), None, ctypes.byref(dacl), None,
                                  ctypes.byref(sd))
    if err:
        raise ctypes.WinError(err)
    try:
        owner_sid = _sid_string(owner.value)
        if not dacl.value:
            return owner_sid, None
        acl = ctypes.cast(dacl, ctypes.POINTER(ACL)).contents
        entries = []
        for i in range(acl.AceCount):
            pace = ctypes.c_void_p()
            if not a.GetAce(dacl, i, ctypes.byref(pace)):
                raise ctypes.WinError(ctypes.get_last_error())
            ace = ctypes.cast(pace, ctypes.POINTER(ACE)).contents
            sid = _sid_string(pace.value + 8) if ace.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE) \
                else "?"
            entries.append((ace.AceType, ace.AceFlags, ace.Mask, sid))
        return owner_sid, entries
    finally:
        k.LocalFree(sd)
