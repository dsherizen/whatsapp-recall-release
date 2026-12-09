"""Secure backup-password storage via the Windows Credential Manager.

Encrypted iPhone backups need a password to sync. To let an encrypted backup
**auto-sync** (a scheduled task cannot prompt), the password is stored in the
Windows Credential Manager — encrypted at rest by the OS (DPAPI, tied to the
user's Windows account), per-user. It is never written to this repo, a config
file, a log, or any plaintext file. This is the deliberate, documented, and
**opt-in** exception to the "password is never persisted" rule, for the
corporate / auto-sync scenario (ADR 0007) — the user ticks "remember".

On non-Windows, or on any API failure, every function degrades quietly
(returns None/False). Stored passwords are a convenience; a manual sync always
falls back to prompting, so this module is never load-bearing.
"""

import ctypes
import sys

_TARGET_PREFIX = "WhatsAppRecall:backup:"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2

_ON_WINDOWS = sys.platform == "win32"

if _ON_WINDOWS:
    from ctypes import wintypes

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _CredWrite = _advapi.CredWriteW
    _CredWrite.argtypes = [ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
    _CredWrite.restype = wintypes.BOOL
    _CredRead = _advapi.CredReadW
    _CredRead.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
    _CredRead.restype = wintypes.BOOL
    _CredDelete = _advapi.CredDeleteW
    _CredDelete.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _CredDelete.restype = wintypes.BOOL
    _CredFree = _advapi.CredFree
    _CredFree.argtypes = [ctypes.c_void_p]
    _CredFree.restype = None
    _CredEnumerate = _advapi.CredEnumerateW
    _CredEnumerate.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(_CREDENTIAL)))]
    _CredEnumerate.restype = wintypes.BOOL


def _target(user: str) -> str:
    return f"{_TARGET_PREFIX}{user}"


def save_password(user: str, password: str) -> bool:
    """Store (or replace) the backup password for `user`. Returns success."""
    if not _ON_WINDOWS or not password:
        return False
    try:
        blob = password.encode("utf-16-le")
        buf = ctypes.create_string_buffer(blob, len(blob))  # keep alive
        cred = _CREDENTIAL()
        cred.Type = CRED_TYPE_GENERIC
        cred.TargetName = _target(user)
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        cred.Persist = CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = user
        ok = bool(_CredWrite(ctypes.byref(cred), 0))
        del buf
        return ok
    except OSError:
        return False


def load_password(user: str) -> str | None:
    """The stored backup password for `user`, or None if none/unavailable."""
    if not _ON_WINDOWS:
        return None
    try:
        ptr = ctypes.POINTER(_CREDENTIAL)()
        if not _CredRead(_target(user), CRED_TYPE_GENERIC, 0,
                         ctypes.byref(ptr)):
            return None
        try:
            cred = ptr.contents
            size = cred.CredentialBlobSize
            if not size:
                return ""
            raw = ctypes.string_at(cred.CredentialBlob, size)
            return raw.decode("utf-16-le")
        finally:
            _CredFree(ptr)
    except OSError:
        return None


def delete_password(user: str) -> bool:
    """Forget the stored backup password for `user`. True if one was removed."""
    if not _ON_WINDOWS:
        return False
    try:
        return bool(_CredDelete(_target(user), CRED_TYPE_GENERIC, 0))
    except OSError:
        return False


def has_password(user: str) -> bool:
    return load_password(user) is not None


def saved_users() -> list[str]:
    """Archive names that have a saved backup password, used by the
    uninstaller to forget them all. Empty on non-Windows or on any error."""
    if not _ON_WINDOWS:
        return []
    count = wintypes.DWORD(0)
    arr = ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))()
    try:
        if not _CredEnumerate(f"{_TARGET_PREFIX}*", 0, ctypes.byref(count),
                              ctypes.byref(arr)):
            return []
        try:
            names = []
            for i in range(count.value):
                target = arr[i].contents.TargetName or ""
                if target.startswith(_TARGET_PREFIX):
                    names.append(target[len(_TARGET_PREFIX):])
            return sorted(names)
        finally:
            _CredFree(arr)
    except OSError:
        return []
