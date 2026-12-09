"""Find iPhone backups in the standard Windows MobileSync locations.

Read-only: only plist files are opened, nothing is touched. Not even that
while Apple's tool is visibly writing a backup: a file held open at the
moment it replaces Status.plist would make that fail, so a busy backup is
judged from the folder listing alone.
"""

import datetime
import os
import plistlib
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class BackupInfo:
    path: str
    udid: str
    device_name: str | None = None
    product_name: str | None = None
    last_backup_date: str | None = None
    last_backup_iso: str | None = None  # machine-comparable, UTC isoformat
    encrypted: bool | None = None
    complete: bool = False
    state_note: str = ""
    # When the backup last showed signs of life (UTC isoformat): the newest of
    # Status.plist, Status.plist.upload and the Snapshot folder. A backup
    # "in progress" that has been quiet for long was stopped part-way.
    activity_iso: str | None = None


def backup_roots() -> list[Path]:
    """Both standard MobileSync locations: Microsoft Store Apple Devices /
    iTunes (user profile) and legacy installer iTunes (roaming AppData)."""
    roots = []
    profile = os.environ.get("USERPROFILE")
    if profile:
        roots.append(Path(profile) / "Apple" / "MobileSync" / "Backup")
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(Path(appdata) / "Apple Computer" / "MobileSync" / "Backup")
    return [r for r in roots if r.is_dir()]


def _load_plist(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            data = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Apple's tool touches these every few seconds while it copies or moves a
# backup into place; this recent, it's still at work.
WRITING_S = 120


def _activity(backup_dir: Path, names=("Status.plist", "Status.plist.upload",
                                       "Snapshot")) -> float | None:
    times = []
    for name in names:
        try:
            times.append((backup_dir / name).stat().st_mtime)
        except OSError:
            pass
    return max(times) if times else None


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.datetime.fromtimestamp(
        ts, datetime.timezone.utc).isoformat()


def inspect_backup(backup_dir: Path) -> BackupInfo:
    info = BackupInfo(path=str(backup_dir), udid=backup_dir.name)
    info.activity_iso = _iso(_activity(backup_dir))
    writing = _activity(backup_dir, ("Status.plist.upload", "Snapshot"))
    if writing is not None and time.time() - writing < WRITING_S:
        info.state_note = "backup in progress"
        return info

    meta = _load_plist(backup_dir / "Info.plist")
    info.device_name = meta.get("Device Name")
    info.product_name = meta.get("Product Name")
    status = _load_plist(backup_dir / "Status.plist")
    snapshot_state = status.get("SnapshotState")
    # The newer of Info.plist's date and a finished snapshot's: Apple's
    # command-line backup tool, which the app runs (ADR 0011), updates only
    # Status.plist.
    dates = [d for d in (meta.get("Last Backup Date"),
                         status.get("Date") if snapshot_state in (
                             None, "finished") else None)
             if isinstance(d, datetime.datetime)]
    last = max(dates, key=lambda d: d.replace(tzinfo=None)) if dates else None
    if isinstance(last, datetime.datetime):
        info.last_backup_date = last.strftime("%Y-%m-%d %H:%M UTC")
        # plist dates are UTC; plistlib returns them naive. Make it aware so
        # it compares cleanly against the store's last_sync_at (also UTC).
        if last.tzinfo is None:
            last = last.replace(tzinfo=datetime.timezone.utc)
        info.last_backup_iso = last.astimezone(
            datetime.timezone.utc).isoformat()

    manifest = _load_plist(backup_dir / "Manifest.plist")
    if manifest:
        info.encrypted = bool(manifest.get("IsEncrypted"))

    has_manifest_db = (backup_dir / "Manifest.db").is_file()
    if has_manifest_db and snapshot_state in (None, "finished"):
        info.complete = True
        info.state_note = "ready"
    elif snapshot_state and snapshot_state != "finished":
        info.state_note = f"backup in progress or aborted ({snapshot_state})"
    elif not has_manifest_db:
        info.state_note = "incomplete (no Manifest.db)"
    return info


def discover_backups() -> list[BackupInfo]:
    """Every device backup folder under every known root, newest first."""
    found = []
    for root in backup_roots():
        for child in root.iterdir():
            if not child.is_dir():
                continue
            # Device folders are hex UDIDs: 40 hex chars (older devices) or
            # 8-16 with a dash (newer). Skip non-device dirs like
            # iMazing.Versions.
            bare = child.name.replace("-", "")
            if len(bare) < 24 or not all(c in "0123456789abcdefABCDEF"
                                         for c in bare):
                continue
            found.append(inspect_backup(child))
    found.sort(key=lambda b: b.last_backup_date or "", reverse=True)
    return found
