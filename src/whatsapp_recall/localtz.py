"""The machine's local time zone, recorded with the archive.

Message times are stored as UTC unix seconds, which is right for storage and
wrong for people. "What did Alex say Tuesday evening?" means Tuesday evening
where Dana lives, and a New York 8 pm message is already "Wednesday" in
UTC. Every sync therefore records the owner's IANA zone (e.g.
America/New_York) and its current UTC offset in sync_state. Readers convert
for display: the CSV export here, and the Cowork query script, which runs in
a sandbox whose own clock is UTC.

Windows names zones differently ("Eastern Standard Time"). The mapping to
IANA comes from the ICU library that ships with Windows 10 1903+ (icu.dll).
If that's unavailable, readers fall back to the recorded fixed offset.
"""

import datetime
import os
import sys


def _windows_iana() -> str | None:
    try:
        import ctypes
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as k:
            win_id = winreg.QueryValueEx(k, "TimeZoneKeyName")[0]
        if not win_id:
            return None
        icu = ctypes.WinDLL("icu.dll")
        fn = icu.ucal_getTimeZoneIDForWindowsID
        fn.restype = ctypes.c_int32
        fn.argtypes = [ctypes.c_wchar_p, ctypes.c_int32, ctypes.c_char_p,
                       ctypes.c_wchar_p, ctypes.c_int32,
                       ctypes.POINTER(ctypes.c_int)]
        buf = ctypes.create_unicode_buffer(128)
        status = ctypes.c_int(0)
        n = fn(win_id, -1, None, buf, 128, ctypes.byref(status))
        if status.value > 0 or n <= 0:  # ICU: >0 is an error code
            return None
        return buf.value[:n] or None
    except Exception:  # noqa: BLE001 — best effort; the offset is the fallback
        return None


def _posix_iana() -> str | None:
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo" + os.sep
        if marker in target:
            return target.split(marker, 1)[1]
    except OSError:
        pass
    return None


def iana_name() -> str | None:
    """The machine's IANA time zone name, or None if it can't be determined."""
    env = os.environ.get("TZ", "")
    if "/" in env and not env.startswith(("/", ":")):
        return env
    if sys.platform == "win32":
        return _windows_iana()
    return _posix_iana()


def utc_offset_minutes(now: datetime.datetime | None = None) -> int:
    """The machine's current offset from UTC, in minutes (EDT = -240)."""
    now = now or datetime.datetime.now()
    off = now.astimezone().utcoffset()
    return int(off.total_seconds() // 60) if off is not None else 0


def zone(name: str | None, offset_minutes: int | None = None):
    """A tzinfo for `name` (IANA). If the name can't be loaded, use a fixed
    `offset_minutes`, and if that's missing too, return None."""
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 — unknown name / no tz database
            pass
    if offset_minutes is not None:
        return datetime.timezone(datetime.timedelta(minutes=offset_minutes))
    return None


def local_zone():
    """tzinfo for this machine, or None (callers then use the OS local
    conversion via datetime.fromtimestamp(ts).astimezone())."""
    return zone(iana_name())


def to_local(ts: float, tz=None) -> datetime.datetime:
    """UTC unix seconds -> aware local datetime. Raises OverflowError,
    OSError or ValueError for implausible timestamps, so callers can guard."""
    if tz is not None:
        return datetime.datetime.fromtimestamp(ts, tz)
    return datetime.datetime.fromtimestamp(ts).astimezone()


def label(name: str | None, offset_minutes: int | None) -> str:
    """Human label for a zone: the IANA name, else 'UTC-04:00'."""
    if name:
        return name
    if offset_minutes is None:
        return "UTC"
    sign = "+" if offset_minutes >= 0 else "-"
    h, m = divmod(abs(offset_minutes), 60)
    return f"UTC{sign}{h:02d}:{m:02d}"

