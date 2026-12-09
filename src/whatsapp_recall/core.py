"""UI-agnostic application logic for the desktop app.

Everything the native GUI (`qtapp.py`) needs, with no Qt and no HTTP in
sight — just plain functions over the sync/export/selection/recovery
machinery. This is the layer that replaced the old localhost web API: the
GUI calls these directly in-process, so there is no server, no port, and
therefore none of the cross-origin attack surface a localhost HTTP server
carries.
"""

import datetime
import getpass
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from whatsapp_recall import credentials
from whatsapp_recall.devicebackup import (
    BackupTool,
    DeviceBackupError,
    find_backup_tool,
    run_backup,
)
from whatsapp_recall.discover import discover_backups
from whatsapp_recall.export import (
    CSV_LOCKED_NOTE,
    EXPORT_FILENAME,
    ExportError,
    auto_csv_dir as _auto_csv_dir,
    auto_csv_folder,
    csv_chat_catalog,
    load_csv_chats,
    remove_export,
    remove_stale_csv,
    run_export,
    save_csv_chats,
    saved_exports,
    set_auto_csv_folder,
    update_auto_csv,
)
from whatsapp_recall.locks import LockBusy, sync_lock
from whatsapp_recall.recovery import (
    recovery_path,
    stash_summary,
)
from whatsapp_recall.scheduler import (
    read_daily_status,
    schedule_daily,
    schedule_info,
    unschedule,
)
from whatsapp_recall.selection import (
    MODE_ALL,
    MODE_SELECTED,
    included_jids,
    left_out_jids,
    load_selection,
    selection_status,
    update_selection,
)
from whatsapp_recall.store import (
    add_chat_tag,
    connect_readonly,
    get_state,
    list_chats_with_tags,
    open_store,
    other_session_counts,
    remove_chat_tag,
    store_path,
)
from whatsapp_recall.sync import (
    enforce_selection_locked,
    list_source_chats,
    run_sync,
    selection_problem,
)
from whatsapp_recall.verify import (
    APP_AUTO,
    PasswordError,
    check_password,
    materialize_chatstorage,
    new_extract_dir,
)

MAX_TAG_LEN = 40


def logs_root_for(store_root: Path) -> Path:
    """Logs live next to the store (data_root/logs), as in paths.py."""
    return store_root.parent / "logs"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def clean_tag(raw) -> str | None:
    """Normalize a user tag: collapse whitespace, drop control chars,
    lowercase, cap length. None if empty/too long (the caller rejects it)."""
    if raw is None:
        return None
    tag = " ".join(str(raw).split()).lower()
    if not tag or len(tag) > MAX_TAG_LEN:
        return None
    return tag


def backup_is_newer(last_sync_at: str | None, backup_iso: str | None) -> bool:
    """True when the backup finished after the archive's last sync — i.e. new
    data is (probably) waiting. Anything missing/unparseable is not-newer, so
    a weird plist can never wedge the UI into a sync loop."""
    if not last_sync_at or not backup_iso:
        return False
    try:
        return (datetime.datetime.fromisoformat(backup_iso)
                > datetime.datetime.fromisoformat(last_sync_at))
    except (ValueError, TypeError):
        return False


def default_user_name() -> str | None:
    """A sensible name for a NEW archive, from the Windows username, cleaned
    to the simple-identifier rule. None if it can't be made valid."""
    try:
        name = getpass.getuser()
    except Exception:
        return None
    name = re.sub(r"[^a-z0-9_]", "",
                  name.lower().replace(" ", "_").replace("-", "_"))
    return name if name and name.isidentifier() else None


def pick_default_user(summaries: list[dict]) -> str | None:
    """The archive the app should open on: the most recently synced existing
    archive, else a name for a new one from the Windows username. Before,
    it always used the Windows username, so a machine whose archive is
    'dana' but whose login is 'JaneDoe' opened on an empty
    'janedoe' archive and auto-sync never fired."""
    existing = [s for s in summaries if s.get("store_exists")]
    if existing:
        return max(existing, key=lambda s: s.get("last_sync_at") or "")["user"]
    return default_user_name()


def valid_user(user: str) -> bool:
    """The name indexes into store/exports/<user> and a scheduled-task name,
    so it must be a simple identifier (per-user isolation, hard rule)."""
    return bool(user) and user.isidentifier()


def _passphrase(user: str, password: str | None):
    """Passphrase provider for an app action: the password just typed, else
    the one saved in Windows Credential Manager. With neither, a
    PasswordError the app answers by asking for it."""
    resolved = password or credentials.load_password(user)

    def provider():
        if resolved:
            return resolved
        raise PasswordError("This backup is encrypted. Enter its password "
                            "to continue.")
    return provider


def check_backup_password(backup_path: str, password: str) -> None:
    """Raise PasswordError unless the password opens the backup. Slow: call
    it off the UI thread."""
    check_password(Path(backup_path), password)


def backup_iphone(store_root: Path, udid: str, progress=None, cancelled=None,
                  tool: BackupTool | None = None) -> dict:
    """Back up one iPhone with Apple's own tool and wait for it (ADR 0011):
    the phone asks for its passcode first. Raises DeviceBackupError, or
    BackupCancelled when `cancelled()` turns true. Blocking for minutes:
    call it off the UI thread."""
    tool = tool or find_backup_tool()
    if tool is None:
        raise DeviceBackupError(
            "Apple's backup tool wasn't found. Install Apple Devices from the "
            "Microsoft Store (free), then try again.")
    return run_backup(tool, udid, logs_root_for(store_root) / "iphone-backup",
                      progress=progress, cancelled=cancelled)


APPLE_DEVICES_APP_ID = "AppleInc.AppleDevices_nzyj5cx40ttqa!App"
# The Claude part (the plugin, "Ask Claude about your messages", installing
# Claude) is set aside for now: the app is about the backup and the CSV copy
# (Dana, 2026-11-10, ADR 0016). The code stays; this switch shows it again.
CLAUDE_ENABLED = False


def desktop_apps() -> dict:
    """{'apple_devices': AppID or None, 'claude': AppID or None} for the two
    apps the window can open, from the Start menu's app list. Blocking
    (spawns PowerShell): call it off the UI thread."""
    found = {"apple_devices": None, "claude": None}
    if sys.platform != "win32":
        return found
    script = ("Get-StartApps | Where-Object { $_.Name -eq 'Apple Devices' "
              "-or $_.Name -eq 'Claude' } | ForEach-Object { $_.Name + "
              "[char]9 + $_.AppID }")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             script], capture_output=True, text=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        proc = None
    for line in (proc.stdout if proc else "").splitlines():
        name, _, app_id = line.partition("\t")
        key = {"Apple Devices": "apple_devices",
               "Claude": "claude"}.get(name.strip())
        if key and app_id.strip():
            found[key] = app_id.strip()
    if not found["apple_devices"] and apple_devices_installed():
        found["apple_devices"] = APPLE_DEVICES_APP_ID
    return found


def launch_start_app(app_id: str | None) -> bool:
    """Open an installed app by its Start-menu AppID. False if it can't."""
    if not app_id or sys.platform != "win32" or not re.fullmatch(
            r"[\w.!{}\-]+", app_id):
        return False
    try:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                         creationflags=subprocess.CREATE_NO_WINDOW)
        return True
    except OSError:
        return False


def plugin_dir() -> Path | None:
    """The Claude skills plugin's files: bundled next to the frozen app, or
    the repo's cowork-plugin/ in a dev checkout."""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        cand = base / "cowork-plugin"
    else:
        cand = Path(__file__).resolve().parents[2] / "cowork-plugin"
    return cand if (cand / ".claude-plugin" / "plugin.json").is_file() \
        else None


def write_plugin_zip(dest: Path) -> Path:
    """Write the plugin as the zip Claude Desktop uploads (Customize ->
    Plugins): .claude-plugin/ at the zip's root, no caches."""
    import zipfile
    src = plugin_dir()
    if src is None:
        raise FileNotFoundError("The Claude plugin files aren't bundled "
                                "with this copy of WhatsApp Recall.")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(src.rglob("*")):
            rel = f.relative_to(src)
            if f.is_dir() or "__pycache__" in rel.parts \
                    or f.suffix == ".pyc":
                continue
            z.write(f, rel.as_posix())
    os.replace(tmp, dest)
    return dest


def apple_devices_installed() -> bool:
    """Whether Apple's 'Apple Devices' app is registered for this user.
    Blocking (spawns PowerShell) — call it off the UI thread."""
    if sys.platform != "win32":
        return False
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "if (Get-AppxPackage *AppleDevices*) { exit 0 } else { exit 1 }"],
            capture_output=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# --------------------------------------------------------------------------
# state assembly
# --------------------------------------------------------------------------

def list_users(store_root: Path) -> list[str]:
    users_dir = store_root / "users"
    if not users_dir.is_dir():
        return []
    return sorted(p.name for p in users_dir.iterdir()
                  if (p / "whatsapp.db").is_file())


def user_summary(store_root: Path, exports_root: Path, user: str) -> dict:
    db_path = store_path(store_root, user)
    summary = {"user": user, "store_exists": db_path.is_file(),
               "data_dir": str(db_path.parent)}
    if summary["store_exists"]:
        try:
            conn = connect_readonly(db_path)
            try:
                # "Chats" are what the Chats page lists: people and groups.
                # Status updates, channels and broadcast lists are counted
                # apart, so Home, Settings and Chats show the same number.
                total = conn.execute(
                    "SELECT count(*) FROM messages").fetchone()[0]
                n_other, other_msgs = other_session_counts(conn)
                summary["chats"] = conn.execute(
                    "SELECT count(*) FROM chats "
                    "WHERE session_type IN (0, 1)").fetchone()[0]
                summary["messages"] = total - other_msgs
                summary["other_chats"] = n_other
                summary["other_messages"] = other_msgs
                summary["selection_problem"] = selection_problem(
                    conn, store_root, user)
                summary["last_sync_at"] = get_state(conn, "last_sync_at")
                summary["backup_udid"] = get_state(conn, "backup_udid")
                summary["source_app"] = get_state(conn, "source_app")
                summary["newest_message_ts"] = conn.execute(
                    "SELECT max(ts) FROM messages").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error as e:
            summary["busy"] = True
            summary["busy_detail"] = str(e)
    export_file = exports_root / user / EXPORT_FILENAME
    if export_file.is_file():
        st = export_file.stat()
        summary["export"] = {
            "path": str(export_file), "size_bytes": st.st_size,
            "modified": datetime.datetime.fromtimestamp(
                st.st_mtime).strftime("%Y-%m-%d %H:%M")}
    summary["csv_auto"] = str(auto_csv_folder(exports_root, user) or "") \
        or None
    summary["csv_chats"] = csv_chats_summary(store_root, exports_root, user)
    summary["schedule"] = schedule_info(user)
    summary["daily"] = read_daily_status(logs_root_for(store_root), user)
    cfg = load_selection(store_root, user)
    summary["stash"] = stash_summary(
        store_root, user,
        expiring={j for j, inc in cfg["decisions"].items() if not inc})
    return summary


def build_state(store_root: Path, exports_root: Path) -> dict:
    """The whole dashboard's data in one call: backups, per-user summaries
    (with staleness + selection), and the archive to open on."""
    users = list_users(store_root)
    backups = [asdict(b) for b in discover_backups()]
    by_udid = {b["udid"]: b for b in backups}
    summaries = []
    for u in users:
        s = user_summary(store_root, exports_root, u)
        b = by_udid.get(s.get("backup_udid"))
        s["stale"] = backup_is_newer(
            s.get("last_sync_at"),
            b.get("last_backup_iso") if b else None)
        cfg = load_selection(store_root, u)
        s["selection"] = {"mode": cfg["mode"],
                          "pending": len(cfg["pending"]),
                          "included": len(included_jids(cfg) or ()),
                          "left_out": len(left_out_jids(cfg)),
                          "palette": cfg["palette"]}
        summaries.append(s)
    return {"backups": backups, "users": summaries,
            "default_user": pick_default_user(summaries)}


# --------------------------------------------------------------------------
# selection (ADR 0005)
# --------------------------------------------------------------------------

def peek_chats(store_root: Path, user: str, backup_path: str,
               password: str | None, app: str | None = None) -> dict:
    """Pre-sync chat list straight from the backup: extract ChatStorage once,
    list chats + counts, throw the plaintext away. Merges any existing
    include/exclude decisions. Raises VerifyError/SyncError on failure."""
    passphrase_provider = _passphrase(user, password)
    db_path = store_path(store_root, user)
    if app in (None, APP_AUTO) and db_path.is_file():
        conn = connect_readonly(db_path)
        try:
            app = get_state(conn, "source_app") or APP_AUTO
        finally:
            conn.close()
    temp_dir = new_extract_dir("peek")
    try:
        chatstorage = temp_dir / "ChatStorage.sqlite"
        materialize_chatstorage(Path(backup_path), passphrase_provider,
                                chatstorage, app or APP_AUTO)
        src = sqlite3.connect(
            f"file:{chatstorage.as_posix()}?mode=ro", uri=True)
        try:
            chats = list_source_chats(src)
        finally:
            src.close()
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    # Chats the phone no longer has but the archive (or its undo copy) does.
    # They must be in the picker: a chat that can't be ticked can't be kept.
    seen = {c["jid"] for c in chats}
    extra = []
    sources = [(store_path(store_root, user), "archive"),
               (recovery_path(store_root, user), "undo copy")]
    for path, where in sources:
        if not path.is_file():
            continue
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro",
                                   uri=True)
            try:
                rows = conn.execute(
                    "SELECT c.jid, c.name, c.is_group, (SELECT count(*) FROM "
                    "messages m WHERE m.chat_jid = c.jid) FROM chats c "
                    "WHERE c.session_type IN (0, 1)").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        for jid, name, is_group, n in rows:
            if jid and jid not in seen:
                seen.add(jid)
                extra.append({"jid": jid, "name": name or jid,
                              "is_group": 1 if is_group else 0,
                              "message_count": n, "archive_only": where})
    chats += sorted(extra, key=lambda c: -c["message_count"])
    cfg = load_selection(store_root, user)
    for c in chats:
        c["decision"] = cfg["decisions"].get(c["jid"])
    return {"chats": chats, "mode": cfg["mode"]}


def apply_selection(store_root: Path, user: str, *, mode=None,
                    decisions=None, palette=None,
                    sync_running: bool = False,
                    exports_root: Path | None = None) -> dict:
    """Merge selection changes into the sidecar (under the config lock, so a
    running sync can't overwrite them). When a decision flips to excluded,
    stash-then-purge that chat right away and scrub the file. If a sync holds
    the archive, the purge is deferred: that sync's end-of-run reconcile
    applies it (ADR 0008). This is the one writer that may replace a missing
    or damaged sidecar: it records what the user just chose on the Chats
    page, so it always writes, even with nothing changed."""
    newly_excluded: list = []
    lost = selection_status(store_root, user) != "ok"

    def change(cfg: dict) -> bool:
        changed = lost
        if mode in (MODE_ALL, MODE_SELECTED) and mode != cfg["mode"]:
            cfg["mode"] = mode
            changed = True
            if mode == MODE_ALL and cfg["pending"]:
                # Nothing waits in mode all: undecided chats just come in.
                # Their names needn't linger in the sidecar.
                cfg["pending"] = []
        if isinstance(decisions, dict):
            for jid, inc in decisions.items():
                jid = str(jid).strip()
                if not jid:
                    continue
                val = bool(inc)
                if cfg["decisions"].get(jid) != val:
                    cfg["decisions"][jid] = val
                    changed = True
                    if not val:
                        newly_excluded.append(jid)
            before = len(cfg["pending"])
            cfg["pending"] = [p for p in cfg["pending"]
                              if p["jid"] not in cfg["decisions"]]
            changed = changed or len(cfg["pending"]) != before
        if isinstance(palette, list):
            cleaned = []
            for t in palette:
                ct = clean_tag(t)
                if ct and ct not in cleaned:
                    cleaned.append(ct)
            if cleaned != cfg["palette"]:
                cfg["palette"] = cleaned
                changed = True
        return changed

    cfg = update_selection(store_root, user, change)
    result = {"purged": 0, "deferred": False, "csv_removed": False,
              "csv_locked": False}
    touched = mode is not None or decisions is not None
    filtered = cfg["mode"] == MODE_SELECTED or bool(left_out_jids(cfg))
    if (touched and filtered
            and store_path(store_root, user).is_file()):
        if sync_running:
            result["deferred"] = True   # that sync applies it before it ends
        else:
            result = enforce_selection(store_root, user, exports_root)
    return {"mode": cfg["mode"], "decisions": cfg["decisions"],
            "pending": cfg["pending"], "palette": cfg["palette"],
            "newly_excluded": newly_excluded, **result}


def enforce_selection(store_root: Path, user: str,
                      exports_root: Path | None = None) -> dict:
    """Make the archive match its selection now: purge (with undo copy) every
    chat that isn't included, then scrub the file. That covers chats
    excluded just now and any whose purge was deferred. If another process
    is syncing this archive, returns deferred=True: that holder applies it
    before releasing the lock, and the app retries."""
    lock = sync_lock(store_root, user)
    try:
        lock.acquire()
    except LockBusy:
        return {"purged": 0, "deferred": True, "csv_removed": False,
                "csv_locked": False}
    try:
        purged = enforce_selection_locked(store_root, user)
    finally:
        lock.release()
    csv = (remove_stale_csv(store_root, exports_root, user)
           if exports_root is not None else False)
    return {"purged": purged, "deferred": False,
            "csv_removed": csv is True, "csv_locked": csv is None}


# --------------------------------------------------------------------------
# the Chats page: one list of every chat, without reading the backup
# --------------------------------------------------------------------------

def display_name_for_jid(jid: str) -> str:
    """What to call a chat whose name this PC doesn't keep (left out more
    than STASH_DAYS ago, say): its phone number, else just what it is."""
    local, _, server = (jid or "").partition("@")
    if server == "s.whatsapp.net" and local.isdigit():
        return "+" + local
    if server == "g.us":
        return "Group chat"
    return "Unknown chat"


def _stashed_chats(store_root: Path, user: str) -> list[dict]:
    """Chats in the undo copy (left out within the last STASH_DAYS), with
    their names, counts and tags. Read-only; [] if there is none."""
    path = recovery_path(store_root, user)
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"chats", "messages"} <= tables:
            return []
        counts = dict(conn.execute(
            "SELECT chat_jid, count(*) FROM messages GROUP BY chat_jid"))
        tags: dict = {}
        if "chat_tags" in tables:
            for jid, tag in conn.execute("SELECT chat_jid, tag FROM chat_tags"):
                tags.setdefault(jid, []).append(tag)
        stamps = (dict(conn.execute("SELECT chat_jid, stashed_at FROM "
                                    "stash_meta"))
                  if "stash_meta" in tables else {})
        rows = conn.execute("SELECT jid, name, session_type, is_group, "
                            "last_message_ts FROM chats").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [{"jid": jid, "name": name, "is_group": bool(is_group),
             "last_ts": last_ts, "message_count": counts.get(jid, 0),
             "tags": sorted(tags.get(jid, [])),
             "stashed_at": stamps.get(jid)}
            for jid, name, st, is_group, last_ts in rows
            if jid and st in (0, 1)]


def _entry(jid: str, name=None, **kw) -> dict:
    entry = {"jid": jid, "name": name or display_name_for_jid(jid),
             "name_known": bool(name), "is_group": jid.endswith("@g.us"),
             "message_count": None, "last_ts": None, "tags": [],
             "in_archive": False, "pending": False, "undo_copy": False,
             "in_backup": False}
    entry.update(kw)
    return entry


def chat_catalog(store_root: Path, user: str) -> dict:
    """Every chat the Chats page lists, without touching the backup:

    * chats in the archive, with message counts, last activity and tags;
    * chats left out recently (their undo copy still has the name);
    * chats waiting for a decision (selected mode; names in the sidecar);
    * any other chat with a recorded decision, by number only.

    `decision` is the user's explicit choice (True, False or None) and
    `in_archive` whether the chat is in whatsapp.db now. merge_peek() adds
    what the backup knows. `other_sessions` counts the status updates,
    broadcast lists and channels in the archive. "Only chats I choose"
    never keeps those, since they can't be picked."""
    cfg = load_selection(store_root, user)
    chats: dict = {}
    other = {"chats": 0, "messages": 0}
    db = store_path(store_root, user)
    if db.is_file():
        conn = connect_readonly(db)
        try:
            for c in list_chats_with_tags(conn):
                chats[c["chat_jid"]] = _entry(
                    c["chat_jid"], c["name"], is_group=bool(c["is_group"]),
                    message_count=c["message_count"],
                    last_ts=c["last_message_ts"], tags=c["tags"],
                    in_archive=True)
            n_chats, n_msgs = other_session_counts(conn)
            other = {"chats": n_chats, "messages": n_msgs}
        finally:
            conn.close()
    for c in _stashed_chats(store_root, user):
        if c["jid"] not in chats:
            chats[c["jid"]] = _entry(
                c["jid"], c["name"], is_group=c["is_group"],
                message_count=c["message_count"], last_ts=c["last_ts"],
                tags=c["tags"], undo_copy=True, stashed_at=c["stashed_at"])
    for p in cfg["pending"]:
        jid = p["jid"]
        if jid in chats:
            chats[jid]["pending"] = True
        else:
            chats[jid] = _entry(jid, p.get("name"),
                                is_group=bool(p.get("is_group")),
                                message_count=p.get("message_count"),
                                last_ts=p.get("last_ts"), pending=True)
    for jid in cfg["decisions"]:
        if jid not in chats:
            chats[jid] = _entry(jid)
    for jid, c in chats.items():
        c["decision"] = cfg["decisions"].get(jid)
    return {"mode": cfg["mode"], "palette": list(cfg["palette"]),
            "chats": list(chats.values()), "other_sessions": other}


def merge_peek(catalog: dict, peek: list[dict]) -> dict:
    """Fold peek_chats()["chats"] (straight from the backup) into a catalog:
    real names and counts for chats this PC knew only by number, and the
    chats the archive doesn't hold (new since the last sync, or never
    included). Archive counts win for chats in the archive: they can hold
    history the phone no longer has. Updates the catalog in place."""
    by_jid = {c["jid"]: c for c in catalog["chats"]}
    for p in peek:
        jid = p.get("jid")
        if not jid:
            continue
        c = by_jid.get(jid)
        if c is None:
            c = _entry(jid, p.get("name"), is_group=bool(p.get("is_group")),
                       message_count=p.get("message_count"),
                       last_ts=p.get("last_ts"), decision=p.get("decision"))
            catalog["chats"].append(c)
            by_jid[jid] = c
        else:
            name = p.get("name")
            if not c["name_known"] and name and name != jid:
                c["name"] = name
                c["name_known"] = True
            if not c["in_archive"]:
                if p.get("message_count") is not None:
                    c["message_count"] = p["message_count"]
                c["last_ts"] = c.get("last_ts") or p.get("last_ts")
        if not p.get("archive_only"):
            c["in_backup"] = True
    return catalog


def effective_include(mode: str, decision) -> bool:
    """Whether a chat belongs in the archive (ADR 0010): an explicit decision
    wins; an undecided chat is in under mode all, out under selected."""
    if decision is not None:
        return bool(decision)
    return mode != MODE_SELECTED


def keep_current_chats(catalog: dict) -> dict:
    """Decisions that make a switch to "only chats I choose" change nothing
    by itself: every chat now in the archive becomes an explicit yes.
    Without them the switch would purge every undecided chat, which for an
    archive that never used selection is all of them."""
    return {c["jid"]: True for c in catalog["chats"]
            if c["in_archive"] and c.get("decision") is None}


def preview_changes(catalog: dict, mode: str, decisions: dict) -> dict:
    """What saving `mode` plus `decisions` (jid -> bool, over the saved
    ones) would do, for the Chats page's summary and confirm step:
    `removed` chats leave the archive (purged, undo copy kept), `added`
    ones come in at the next sync, and `other_sessions` is what "only chats
    I choose" drops on top (status updates, channels)."""
    removed, added = [], []
    for c in catalog["chats"]:
        new = decisions.get(c["jid"], c.get("decision"))
        after = effective_include(mode, new)
        if c["in_archive"]:
            if not after:
                removed.append(c)
        elif after and not effective_include(catalog["mode"],
                                             c.get("decision")):
            added.append(c)
    other = catalog.get("other_sessions") or {"chats": 0, "messages": 0}
    if mode != MODE_SELECTED or not other.get("chats"):
        other = {"chats": 0, "messages": 0}
    return {"removed": removed, "added": added,
            "removed_messages": sum(c.get("message_count") or 0
                                    for c in removed),
            "other_sessions": other}


# --------------------------------------------------------------------------
# tags
# --------------------------------------------------------------------------

def list_chats(store_root: Path, user: str) -> list[dict]:
    conn = open_store(store_path(store_root, user))
    try:
        return list_chats_with_tags(conn)
    finally:
        conn.close()


def set_tag(store_root: Path, user: str, chat_jid: str, tag: str,
            add: bool) -> None:
    conn = open_store(store_path(store_root, user))
    try:
        known = conn.execute("SELECT 1 FROM chats WHERE jid=?",
                             (chat_jid,)).fetchone()
        if not known:
            raise ValueError("unknown chat")
        if add:
            add_chat_tag(conn, chat_jid, tag)
        else:
            remove_chat_tag(conn, chat_jid, tag)
    finally:
        conn.close()


def selection_file_lost(store_root: Path, user: str) -> str | None:
    """Why this archive can't be changed, if it depends on a selection file
    that is missing or damaged (sync.selection_problem), else None."""
    db = store_path(store_root, user)
    if not db.is_file():
        return None
    try:
        conn = connect_readonly(db)
        try:
            return selection_problem(conn, store_root, user)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _update_palette(store_root: Path, user: str, change) -> None:
    """Change the tag palette, which lives in the selection file. While the
    archive depends on that file and it's missing or damaged, skip it:
    saving would write the defaults, which read as "every chat", and the
    next sync would bring back every chat left out (ADR 0008). Tags on chats
    still work meanwhile; only the palette isn't updated."""
    if selection_file_lost(store_root, user):
        return
    update_selection(store_root, user, change)


def _palette_add(store_root: Path, user: str, tag: str) -> None:
    def change(cfg: dict) -> bool:
        if tag in cfg["palette"]:
            return False
        cfg["palette"].append(tag)
        return True
    _update_palette(store_root, user, change)


def add_palette_tag(store_root: Path, user: str, raw_tag: str) -> str:
    """Add a tag to the palette (offered in every chat's tag menu) without
    putting it on any chat yet. Returns the cleaned tag."""
    tag = clean_tag(raw_tag)
    if not tag:
        raise ValueError(f"A tag is 1 to {MAX_TAG_LEN} characters.")
    _palette_add(store_root, user, tag)
    return tag


def set_tags(store_root: Path, user: str, chat_jids, raw_tag: str,
             add: bool) -> int:
    """Add or remove one tag on several chats at once. Only chats in the
    archive can carry tags (the others have no row). A new tag joins the
    palette. Returns how many chats were changed."""
    tag = clean_tag(raw_tag)
    if not tag:
        raise ValueError(f"A tag is 1 to {MAX_TAG_LEN} characters.")
    conn = open_store(store_path(store_root, user))
    try:
        known = {r[0] for r in conn.execute("SELECT jid FROM chats")}
        n = 0
        for jid in dict.fromkeys(chat_jids):
            if jid not in known:
                continue
            if add:
                # Checked again in the statement itself: a sync may purge
                # the chat between the read above and this write, and a
                # tag row must not outlive its chat.
                conn.execute("INSERT OR IGNORE INTO chat_tags(chat_jid, tag) "
                             "SELECT ?, ? WHERE EXISTS (SELECT 1 FROM chats "
                             "WHERE jid=?)", (jid, tag, jid))
            else:
                conn.execute("DELETE FROM chat_tags WHERE chat_jid=? AND "
                             "tag=?", (jid, tag))
            n += 1
        conn.commit()
    finally:
        conn.close()
    if add:
        _palette_add(store_root, user, tag)
    return n


def _retag(conn: sqlite3.Connection, old: str, new: str | None) -> None:
    if new:
        conn.execute("INSERT OR IGNORE INTO chat_tags(chat_jid, tag) "
                     "SELECT chat_jid, ? FROM chat_tags WHERE tag=?",
                     (new, old))
    conn.execute("DELETE FROM chat_tags WHERE tag=?", (old,))
    conn.commit()


def _retag_everywhere(store_root: Path, user: str, old: str,
                      new: str | None) -> None:
    """Rename (new) or delete (None) a tag in the archive, in the undo copy
    (so a chat that comes back carries the current name), and in the
    palette."""
    db = store_path(store_root, user)
    if db.is_file():
        conn = open_store(db)
        try:
            _retag(conn, old, new)
        finally:
            conn.close()
    rec = recovery_path(store_root, user)
    if rec.is_file():
        try:
            conn = sqlite3.connect(rec)
            try:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE "
                                "name='chat_tags'").fetchone():
                    _retag(conn, old, new)
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    def change(cfg: dict) -> bool:
        palette = []
        for t in cfg["palette"]:
            t = new if t == old else t
            if t and t not in palette:
                palette.append(t)
        if palette == cfg["palette"]:
            return False
        cfg["palette"] = palette
        return True
    _update_palette(store_root, user, change)


def rename_tag(store_root: Path, user: str, old: str, new: str) -> str:
    """Rename a tag on every chat. Renaming onto an existing tag merges the
    two. Returns the cleaned new name."""
    tag = clean_tag(new)
    if not tag:
        raise ValueError(f"A tag is 1 to {MAX_TAG_LEN} characters.")
    if tag != old:
        _retag_everywhere(store_root, user, old, tag)
    return tag


def delete_tag(store_root: Path, user: str, tag: str) -> None:
    """Remove a tag from every chat and from the palette."""
    _retag_everywhere(store_root, user, tag, None)


def tag_counts(store_root: Path, user: str) -> dict:
    """{tag: number of chats carrying it}, palette tags included at 0."""
    counts = {t: 0 for t in load_selection(store_root, user)["palette"]}
    db = store_path(store_root, user)
    if db.is_file():
        conn = connect_readonly(db)
        try:
            for tag, n in conn.execute("SELECT tag, count(*) FROM chat_tags "
                                       "GROUP BY tag"):
                counts[tag] = n
        finally:
            conn.close()
    return counts


# --------------------------------------------------------------------------
# sync + on-demand CSV
# --------------------------------------------------------------------------

def sync_archive(store_root: Path, exports_root: Path, user: str,
                 backup_path: str, password: str | None, full: bool,
                 progress, remember: bool = False,
                 app: str | None = None) -> dict:
    """Run a sync, reporting phases via `progress`. Returns
    {'sync': ..., 'csv_removed': bool}; raises on failure.

    A CSV is written only if the user picked a folder for one kept up to
    date (ADR 0015); otherwise that's on demand (export_csv). If a purge
    left CSV copies holding chats that are now out, they're deleted first,
    even when the sync itself failed (its clean-up can still purge).

    Password resolution: the one passed in, else the saved Credential Manager
    one for this user (so an encrypted backup can sync without re-typing). If
    `remember` is set and a password was supplied, it's saved to the OS
    credential store, but only after the sync succeeds, so a wrong password
    is never persisted."""
    passphrase_provider = _passphrase(user, password)
    try:
        report = run_sync(Path(backup_path), store_root, user,
                          passphrase_provider, progress=progress,
                          force_full=full, app=app)
    except BaseException:
        remove_stale_csv(store_root, exports_root, user)
        raise
    if remember and password:
        credentials.save_password(user, password)
    csv = remove_stale_csv(store_root, exports_root, user)
    if csv is True:
        progress("Deleted the old CSV copies: they still held the chats "
                 "you left out.")
    elif csv is None:
        progress(CSV_LOCKED_NOTE)
    auto, auto_error = update_auto_csv(store_root, exports_root, user)
    if auto:
        progress(f"Updated the CSV copy: {auto}")
    elif auto_error:
        progress(f"The CSV copy wasn't updated: {auto_error}")
    progress("All done.")
    return {"sync": asdict(report), "csv_removed": csv is True,
            "csv_locked": csv is None,
            "csv_auto": str(auto) if auto else None,
            "csv_auto_error": auto_error}


def export_csv(store_root: Path, exports_root: Path, user: str,
               dest: str | None = None) -> dict:
    """Write the optional CSV copy (full history) now, to `dest` or the
    default file; returns its report. Any folder the user picks will do, a
    cloud-synced one like Google Drive included (ADR 0012)."""
    return asdict(run_export(store_root, exports_root, user, "all",
                             Path(dest) if dest else None))


def auto_csv(exports_root: Path, user: str) -> Path | None:
    """The folder a CSV copy is kept up to date in after every sync, or None
    (ADR 0015)."""
    return auto_csv_folder(exports_root, user)


def set_auto_csv(store_root: Path, exports_root: Path, user: str,
                 folder: str | None) -> dict | None:
    """Turn the after-every-sync CSV copy on (into `folder`, written right
    away so the user sees it) or off (None). Returns the first copy's
    report, or None when turned off or there's no archive yet."""
    set_auto_csv_folder(exports_root, user, Path(folder) if folder else None)
    if not folder or not store_path(store_root, user).is_file():
        return None
    path, error = update_auto_csv(store_root, exports_root, user)
    if error:
        raise ExportError(error)
    return {"export_file": str(path)}


def auto_csv_dir(exports_root: Path, user: str) -> Path | None:
    """The folder the kept-up-to-date CSV copy (one file per month) is
    written to, or None."""
    return _auto_csv_dir(exports_root, user)


def csv_chats(store_root: Path, exports_root: Path, user: str) -> dict:
    """The chats a CSV copy can hold and which go in (ADR 0016): see
    export.csv_chat_catalog. Chats without a name get one from their
    number."""
    catalog = csv_chat_catalog(store_root, exports_root, user)
    for c in catalog["chats"]:
        c["name"] = c["name"] or display_name_for_jid(c["jid"])
    return catalog


def csv_chats_summary(store_root: Path, exports_root: Path,
                      user: str) -> dict:
    """{'chosen', 'include_new', 'total', 'included', 'new'} for Home and
    Settings. Until the user chooses, every chat goes in and nothing is
    counted."""
    if not load_csv_chats(exports_root, user)["chosen"]:
        return {"chosen": False, "include_new": False, "total": 0,
                "included": 0, "new": 0}
    try:
        catalog = csv_chat_catalog(store_root, exports_root, user)
    except sqlite3.Error:
        return {"chosen": True, "include_new": False, "total": 0,
                "included": 0, "new": 0}
    return {k: catalog[k] for k in ("chosen", "include_new", "total",
                                    "included", "new")}


def choose_csv_chats(store_root: Path, exports_root: Path, user: str,
                     chats: dict | None, include_new: bool = False) -> dict:
    """Save which chats go in the CSV ({jid: in or out}; None for every
    chat), then rewrite the copy kept up to date, if there is one. Returns
    {'csv_auto': the file or None, 'csv_auto_error': why not or None}."""
    save_csv_chats(exports_root, user, chats, include_new)
    auto, error = update_auto_csv(store_root, exports_root, user)
    return {"csv_auto": str(auto) if auto else None, "csv_auto_error": error}


def csv_copies(exports_root: Path, user: str) -> list[Path]:
    """The CSV copies of this archive that still exist."""
    return [p for p in saved_exports(exports_root, user) if p.exists()]


def delete_csv_copies(exports_root: Path, user: str) -> bool | None:
    """Delete every CSV copy (see export.remove_export)."""
    return remove_export(exports_root, user)


# --------------------------------------------------------------------------
# backup password (Credential Manager) + privacy forget
# --------------------------------------------------------------------------

def remember_backup_password(user: str, password: str) -> bool:
    return credentials.save_password(user, password)


def forget_backup_password(user: str) -> bool:
    return credentials.delete_password(user)


def has_saved_password(user: str) -> bool:
    return credentials.has_password(user)


def purge_recovery(store_root: Path, user: str) -> bool:
    """Permanently delete the purge-recovery stash for `user` — the sidecar db
    that can hold the content of chats excluded from a selected-mode archive.
    Privacy 'forget': after this, excluded chats leave no trace on disk (an
    exclude flip can no longer be undone for those chats). True if a file was
    removed."""
    path = recovery_path(store_root, user)
    if path.is_file():
        path.unlink()
        return True
    return False


def data_folder(store_root: Path, user: str) -> Path | None:
    folder = store_path(store_root, user).parent
    return folder if folder.is_dir() else None


def export_file(exports_root: Path, user: str) -> Path | None:
    f = exports_root / user / EXPORT_FILENAME
    return f if f.is_file() else None


# --------------------------------------------------------------------------
# daily schedule
# --------------------------------------------------------------------------

def schedule(user: str, backup_path: str, start_time: str) -> str:
    return schedule_daily(user, backup_path, start_time)


def unschedule_daily(user: str) -> bool:
    return unschedule(user)
