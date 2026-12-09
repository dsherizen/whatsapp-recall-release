"""Optional CSV export (on demand since Phase 20, ADR 0008).

Writes exports/<user>/whatsapp-recent.csv by default (the CLI), or wherever
the user saves it from the app. Individual and group chats only
(session_type 0/1); no media blobs, just a [media] placeholder where media
was. Times are the owner's local time, and the column header names the zone.

Claude Cowork reads whatsapp.db directly and doesn't need this file. It's a
second plaintext copy of the archive, so it's written only when asked for,
and deleted whenever a purge would leave it holding an excluded chat
(remove_stale_csv). A copy saved somewhere else, a cloud-synced folder like
Google Drive included (ADR 0012), is remembered in
exports/<user>/locations.json for exactly that reason.

Opt-in (ADR 0015): the user picks a folder once, and after every sync the
copy there is rewritten (update_auto_csv), split into one file per month,
none over 5 MB, plus an index (ADR 0019). The folder is kept in
exports/<user>/auto-csv.json so the daily task sees it too.

Which chats go in (ADR 0016): every chat, until the user chooses. Then only
the chosen ones, in every CSV copy; the archive itself keeps them all. The
choice is kept in exports/<user>/csv-chats.json. A chat that turns up later
isn't in it: it stays out of the CSV until the user answers (the app asks),
unless they said new chats go in by themselves.
"""

import csv
import datetime
import io
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from whatsapp_recall import localtz
from whatsapp_recall.store import (
    connect_readonly,
    get_state,
    set_state,
    store_path,
)

EXPORT_FILENAME = "whatsapp-recent.csv"

_WINDOW_RE = re.compile(r"^(\d+)([dwmy])$")
_WINDOW_DAYS = {"d": 1, "w": 7, "m": 30, "y": 365}

# Individual + group chats only (session_type 0/1); status/broadcast excluded.
_KIND_FILTER = "c.session_type IN (0, 1)"

# A message with no text is media if it references a media item, otherwise a
# system/call/group event -- don't label those "[media]".
# A captioned photo, video, GIF or document (schema v4 keeps the caption or
# file name in `text`) says what it is: "[photo] Sunset at the lake".
_TEXT_EXPR = ("CASE WHEN m.text IS NOT NULL AND m.message_type IN "
              "(1, 2, 8, 11) THEN '[' || CASE m.message_type WHEN 1 THEN "
              "'photo' WHEN 2 THEN 'video' WHEN 8 THEN 'document' "
              "ELSE 'GIF' END || '] ' || m.text "
              "ELSE COALESCE(m.text, CASE WHEN m.media_path IS NOT NULL "
              "OR m.media_size IS NOT NULL THEN '[media]' "
              "ELSE '[no text]' END) END")

# The message a reply answers, as "Sender: first words" (the CSV's last
# column; empty for a message that isn't a reply).
REPLY_HEADER = "in reply to"
REPLY_CHARS = 100
_REPLY_EXPR = (
    "CASE WHEN m.reply_to IS NULL THEN '' ELSE COALESCE((SELECT "
    "CASE WHEN q.is_from_me THEN 'Me' ELSE COALESCE(q.sender_name, "
    "qc.name, q.sender_jid, 'Unknown') END || ': ' || "
    f"substr(COALESCE(q.text, '[media]'), 1, {REPLY_CHARS}) "
    "FROM messages q LEFT JOIN contacts qc ON qc.jid = q.sender_jid "
    "WHERE q.chat_jid = m.chat_jid AND q.stanza_id = m.reply_to LIMIT 1), "
    "'[a message not in the archive]') END")

# Cells beginning with any of these are treated as a formula by Excel/Sheets,
# so a message like "=cmd|'/c calc'!A1" could execute on open. Prefix such
# cells with a single quote (the text-force marker) before writing. Content is
# preserved for Claude/pandas, which read the file as data, not spreadsheets.
_CSV_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(cell):
    if isinstance(cell, str) and cell[:1] in _CSV_FORMULA_LEADS:
        return "'" + cell
    return cell


def _fmt_ts(ts, tz=None) -> str:
    """Local 'YYYY-MM-DD HH:MM' (tz, else the OS local zone), or '' for NULL
    or implausible Core Data values. fromtimestamp raises OSError or
    OverflowError on Windows for out-of-range inputs; a single bad row must
    not abort the whole export."""
    if ts is None:
        return ""
    try:
        return localtz.to_local(ts, tz).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""


def export_path(exports_root: Path, user: str) -> Path:
    return exports_root / user / EXPORT_FILENAME


def _auto_setting_path(exports_root: Path, user: str) -> Path:
    return exports_root / user / "auto-csv.json"


def auto_csv_folder(exports_root: Path, user: str) -> Path | None:
    """The folder the user picked for a CSV copy kept up to date after every
    sync (ADR 0015), or None when that's off."""
    try:
        raw = json.loads(_auto_setting_path(exports_root, user).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    folder = raw.get("folder") if isinstance(raw, dict) else None
    return Path(folder) if isinstance(folder, str) and folder else None


def set_auto_csv_folder(exports_root: Path, user: str,
                        folder: Path | None) -> None:
    """Turn the after-every-sync copy on (into `folder`) or off (None).
    Turning it off leaves the file there; it's still a remembered copy."""
    target = _auto_setting_path(exports_root, user)
    if folder is None:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"folder": str(folder)}, indent=1),
                      encoding="utf-8")


def auto_csv_dir(exports_root: Path, user: str) -> Path | None:
    """The folder the after-every-sync copy is written to: a "WhatsApp
    <user>" folder inside the one the user picked, holding one CSV per month
    (ADR 0019), none over SPLIT_LIMIT bytes, plus an index."""
    folder = auto_csv_folder(exports_root, user)
    return folder / f"WhatsApp {user}" if folder else None


def _old_single_file(exports_root: Path, user: str) -> Path | None:
    """Where the after-every-sync copy was one big file (before ADR 0019)."""
    folder = auto_csv_folder(exports_root, user)
    return folder / f"WhatsApp {user}.csv" if folder else None


# --------------------------------------------------------------------------
# which chats go in the CSV (ADR 0016)
# --------------------------------------------------------------------------

def _chats_setting_path(exports_root: Path, user: str) -> Path:
    return exports_root / user / "csv-chats.json"


def load_csv_chats(exports_root: Path, user: str) -> dict:
    """{'chosen': bool, 'include_new': bool, 'chats': {jid: bool}}. Not
    chosen (no file, or one that can't be read) means every chat."""
    blank = {"chosen": False, "include_new": False, "chats": {}}
    try:
        raw = json.loads(_chats_setting_path(exports_root, user).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return blank
    chats = raw.get("chats") if isinstance(raw, dict) else None
    if not isinstance(chats, dict):
        return blank
    return {"chosen": True, "include_new": bool(raw.get("include_new")),
            "chats": {str(j): bool(v) for j, v in chats.items()}}


def save_csv_chats(exports_root: Path, user: str, chats: dict | None,
                   include_new: bool = False) -> None:
    """Remember which chats go in the CSV ({jid: in or out}); None goes back
    to every chat."""
    target = _chats_setting_path(exports_root, user)
    if chats is None:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(
        {"include_new": bool(include_new),
         "chats": {str(j): bool(v) for j, v in chats.items()}}, indent=1),
        encoding="utf-8")
    os.replace(tmp, target)


def csv_chat_filter(exports_root: Path, user: str):
    """None when every chat goes in, else a function: chat jid -> in or
    out."""
    cfg = load_csv_chats(exports_root, user)
    if not cfg["chosen"]:
        return None
    chats, default = cfg["chats"], cfg["include_new"]
    return lambda jid: chats.get(jid, default)


def csv_chat_catalog(store_root: Path, exports_root: Path,
                     user: str) -> dict:
    """The chats a CSV can hold (people and groups with messages), newest
    first, each with whether it goes in: {'chosen', 'include_new', 'chats':
    [{'jid', 'name', 'is_group', 'messages', 'last_ts', 'tags', 'included',
    'new'}], 'total', 'included', 'new'}. 'new' marks a chat the user hasn't
    answered about; it counts only when they are asked about new chats."""
    cfg = load_csv_chats(exports_root, user)
    out = {"chosen": cfg["chosen"], "include_new": cfg["include_new"],
           "chats": [], "total": 0, "included": 0, "new": 0}
    master_path = store_path(store_root, user)
    if not master_path.is_file():
        return out
    master = connect_readonly(master_path)
    try:
        rows = master.execute(f"""
            SELECT c.jid, c.name, c.is_group, COUNT(*), MAX(m.ts)
            FROM chats c JOIN messages m ON m.chat_jid = c.jid
            WHERE {_KIND_FILTER}
            GROUP BY c.jid
            ORDER BY MAX(m.ts) IS NULL, MAX(m.ts) DESC, c.name
        """).fetchall()
        tags: dict[str, list[str]] = {}
        try:
            for jid, tag in master.execute(
                    "SELECT chat_jid, tag FROM chat_tags ORDER BY tag"):
                tags.setdefault(jid, []).append(tag)
        except sqlite3.Error:
            pass                    # an archive from before tags
    finally:
        master.close()
    for jid, name, is_group, n, last_ts in rows:
        decided = cfg["chats"].get(jid)
        new = cfg["chosen"] and decided is None
        included = True if not cfg["chosen"] else (
            cfg["include_new"] if decided is None else decided)
        out["chats"].append({
            "jid": jid, "name": name or "", "is_group": bool(is_group),
            "messages": n, "last_ts": last_ts, "tags": tags.get(jid, []),
            "included": included, "new": new})
    out["total"] = len(out["chats"])
    out["included"] = sum(c["included"] for c in out["chats"])
    if not cfg["include_new"]:
        out["new"] = sum(c["new"] for c in out["chats"])
    return out


def _locations_path(exports_root: Path, user: str) -> Path:
    return exports_root / user / "locations.json"


def _remembered(exports_root: Path, user: str) -> list[Path]:
    """The places the user saved a copy (locations.json)."""
    try:
        raw = json.loads(_locations_path(exports_root, user).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [Path(p) for p in raw if isinstance(p, str)] \
        if isinstance(raw, list) else []


def _save_remembered(exports_root: Path, user: str, paths: list) -> None:
    target = _locations_path(exports_root, user)
    if not paths:
        try:
            target.unlink()
        except OSError:
            pass
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps([str(p) for p in paths], indent=1),
                      encoding="utf-8")


def saved_exports(exports_root: Path, user: str) -> list[Path]:
    """Every CSV copy this archive knows it wrote: the default file plus the
    places the user saved one, whether or not each still exists."""
    paths = [export_path(exports_root, user)]
    for p in _remembered(exports_root, user):
        if p not in paths:
            paths.append(p)
    return paths


def _gone(path: Path) -> bool:
    """Positively not there: its folder is reachable and the file isn't in
    it. A copy on a drive that isn't connected right now isn't gone."""
    try:
        return path.parent.is_dir() and not path.exists()
    except OSError:
        return False


def _remember_location(exports_root: Path, user: str, path: Path) -> None:
    known = [p for p in _remembered(exports_root, user) if not _gone(p)]
    if path != export_path(exports_root, user) and path not in known:
        known.append(path)
    _save_remembered(exports_root, user, known)


def _looks_like_our_csv(path: Path) -> bool | None:
    """Whether a file at a remembered place is still one of ours (the user
    may have saved something else under that name since). None when it
    can't be read right now (locked, or on a drive that isn't connected).
    Excel re-saving it as "CSV UTF-8" adds a byte order mark: still ours."""
    try:
        with path.open("rb") as f:
            first = f.readline(4096)
    except OSError:
        return None
    line = first.removeprefix(b"\xef\xbb\xbf").decode("utf-8", "replace")
    try:
        header = next(csv.reader([line]), [])
    except csv.Error:
        return False
    # Four columns before replies were exported (schema v4), five since.
    return (len(header) in (4, 5) and header[0].startswith("datetime (")
            and header[1:4] == ["chat", "sender", "message"]
            and header[4:] in ([], [REPLY_HEADER]))


def _split_name_re(user: str) -> re.Pattern:
    return re.compile(r"^WhatsApp " + re.escape(user) +
                      r" (\d{4}(-\d{2})?( part \d+)?|undated)\.csv$")


def _index_name(user: str) -> str:
    return f"WhatsApp {user} index.md"


def _our_split_files(folder: Path, user: str) -> list[Path]:
    """The files in a split folder this app wrote (by name, then checked):
    anything else the user put there is left alone."""
    pat, index = _split_name_re(user), _index_name(user)
    out = []
    for f in folder.iterdir():
        if pat.match(f.name):
            if _looks_like_our_csv(f) is not False:
                out.append(f)
        elif f.name == index:
            out.append(f)
    return out


def _remove_split_dir(folder: Path, user: str) -> bool | None:
    """Delete a split copy's files (see remove_export for the result)."""
    removed = stuck = False
    try:
        files = _our_split_files(folder, user)
    except OSError:
        return None
    for f in files:
        try:
            f.unlink()
            removed = True
        except FileNotFoundError:
            pass
        except OSError:
            stuck = True
    try:
        folder.rmdir()                         # only if now empty
    except OSError:
        pass
    return None if stuck else removed


def remove_export(exports_root: Path, user: str) -> bool | None:
    """Delete every CSV copy of the user's archive (see saved_exports).
    Called after a purge: a copy would otherwise keep the excluded chat's
    messages in plaintext. True if any was removed, False if there were
    none, None if one may remain: it couldn't be deleted (open in Excel) or
    checked (on a drive that isn't connected). Those stay remembered for the
    next try. Never raises: the purge it follows has already committed and
    must not be reported as a failure."""
    removed = stuck = False
    keep: list = []
    default = export_path(exports_root, user)
    for path in saved_exports(exports_root, user):
        # The default file sits in the app's own folder, so it is ours
        # whatever it holds; a remembered place is checked first.
        if path != default:
            if _gone(path):
                continue                       # deleted already: forget it
            if path.is_dir():
                res = _remove_split_dir(path, user)
                if res is None:
                    stuck = True
                    keep.append(path)
                elif res:
                    removed = True
                continue
            ours = _looks_like_our_csv(path)
            if ours is False:
                continue                       # something else now
            if ours is None:
                stuck = True
                keep.append(path)
                continue
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
        except OSError:
            stuck = True
            if path != default:
                keep.append(path)
    _save_remembered(exports_root, user, keep)
    return None if stuck else removed


def remove_stale_csv(store_root: Path, exports_root: Path,
                     user: str) -> bool | None:
    """Delete the CSV copies a purge left holding chats that are now out
    (ADR 0008). Every purge counts itself in the archive, in the same
    transaction (purge_gen, see sync.stash_and_purge); this deletes the
    copies and records the count it caught up with (csv_clean_gen). So the
    copies go whichever path purged, a failed sync's clean-up or a merge
    included, and a purge landing meanwhile is still counted. True if copies
    were deleted, False if there was nothing to do, None if one may remain
    (see remove_export): the next run tries again. Never raises."""
    db = store_path(store_root, user)
    if not db.is_file():
        return False
    try:
        conn = connect_readonly(db)
        try:
            gen = int(get_state(conn, "purge_gen") or 0)
            clean = int(get_state(conn, "csv_clean_gen") or 0)
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        return False
    if gen <= clean:
        return False
    result = remove_export(exports_root, user)
    if result is not None:
        try:
            conn = sqlite3.connect(db)
            try:
                conn.execute("PRAGMA busy_timeout=15000")
                set_state(conn, "csv_clean_gen", str(gen))
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            pass          # still counted as stale: the next run clears it
    return result


CSV_LOCKED_NOTE = ("Couldn't delete an old CSV copy: is it open (in Excel?) "
                   "or on a drive that isn't connected? It still holds the "
                   "chats you left out. It's deleted at the next sync, or "
                   "delete it yourself.")


class ExportError(Exception):
    """Export failed; message is user-facing."""


@dataclass
class ExportReport:
    user: str
    export_file: str
    window: str
    cutoff_utc: str
    chats: int
    messages: int
    size_bytes: int
    timezone: str = "UTC"
    left_out_chats: int = 0     # chats the user keeps out of the CSV
    files: int = 1              # more for a copy split by month


def parse_window(window: str) -> int | None:
    """'90d' / '12w' / '6m' / '1y' -> days; 'all' -> None (no cutoff)."""
    cleaned = window.strip().lower()
    if cleaned == "all":
        return None
    m = _WINDOW_RE.match(cleaned)
    if not m:
        raise ExportError(
            f"Bad --window {window!r}; use forms like 90d, 12w, 6m, 1y, "
            "or 'all' for full history.")
    return int(m.group(1)) * _WINDOW_DAYS[m.group(2)]


def run_export(store_root: Path, exports_root: Path, user: str,
               window: str, out_path: Path | None = None) -> ExportReport:
    """Write the CSV: to out_path if given (remembered, see saved_exports),
    else to the default exports/<user>/ file. Copies a purge left stale go
    first, so the new one isn't counted with them."""
    days = parse_window(window)
    master_path = store_path(store_root, user)
    if not master_path.is_file():
        raise ExportError(
            f"No master store for user {user!r} at {master_path}. "
            "Run sync first.")
    remove_stale_csv(store_root, exports_root, user)

    now = datetime.datetime.now(datetime.timezone.utc)
    # For a bounded window, exclude everything before the cutoff. For 'all',
    # apply no time bound at all -- otherwise messages whose timestamp is NULL
    # (WhatsApp stores some with no ZMESSAGEDATE) fail an `m.ts >= 0` test
    # (NULL comparisons are never true) and vanish from "full history".
    if days is None:
        where = _KIND_FILTER
        params: tuple = ()
        cutoff = 0
    else:
        cutoff = int(now.timestamp()) - days * 86400
        where = f"{_KIND_FILTER} AND m.ts >= ?"
        params = (cutoff,)

    out_path = Path(out_path) if out_path else export_path(exports_root, user)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Written beside it, then swapped in: a cloud folder never syncs a half
    # file, and a copy open in Excel is left whole instead of truncated.
    part = out_path.with_name(out_path.name + ".partial")
    _remember_location(exports_root, user, out_path)
    tz_name = localtz.iana_name()
    tz = localtz.zone(tz_name)
    tz_label = localtz.label(tz_name, localtz.utc_offset_minutes())

    # Only the chats the user chose, once they have (ADR 0016).
    wanted = csv_chat_filter(exports_root, user)
    kept: set[str] = set()
    left_out: set[str] = set()
    msgs_n = 0

    master = connect_readonly(master_path)
    try:
        rows = master.execute(f"""
            SELECT m.ts,
                   COALESCE(c.name, m.chat_jid),
                   m.is_from_me,
                   COALESCE(m.sender_name, ct.name, m.sender_jid),
                   {_TEXT_EXPR},
                   m.chat_jid,
                   {_REPLY_EXPR}
            FROM messages m
            JOIN chats c ON c.jid = m.chat_jid
            LEFT JOIN contacts ct ON ct.jid = m.sender_jid
            WHERE {where}
            ORDER BY m.ts IS NULL, m.ts
        """, params)

        try:
            with part.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([f"datetime ({tz_label})", "chat", "sender",
                                 "message", REPLY_HEADER])
                for ts, chat_name, is_from_me, sender_name, text, jid, \
                        reply in rows:
                    if wanted is not None and not wanted(jid):
                        left_out.add(jid)
                        continue
                    kept.add(jid)
                    msgs_n += 1
                    dt = _fmt_ts(ts, tz)
                    sender = "Me" if is_from_me else (sender_name or "Unknown")
                    writer.writerow([dt, _csv_safe(chat_name),
                                     _csv_safe(sender), _csv_safe(text),
                                     _csv_safe(reply)])
            os.replace(part, out_path)
        except PermissionError as e:
            raise ExportError(
                f"Couldn't write {out_path}: is it open (in Excel?)") from e
        finally:
            try:
                part.unlink()
            except OSError:
                pass
    finally:
        master.close()

    return ExportReport(
        user=user,
        export_file=str(out_path),
        window=window,
        cutoff_utc=("beginning of history" if days is None else
                    datetime.datetime.fromtimestamp(
                        cutoff, tz=datetime.timezone.utc)
                    .strftime("%Y-%m-%d %H:%M UTC")),
        chats=len(kept),
        messages=msgs_n,
        size_bytes=out_path.stat().st_size,
        timezone=tz_label,
        left_out_chats=len(left_out),
    )


# --------------------------------------------------------------------------
# the copy kept up to date, split by month (ADR 0019)
# --------------------------------------------------------------------------

# Cloud connectors (Google Drive and the like) won't read a file much bigger
# than this, so no file of the split copy is over it.
SPLIT_LIMIT = 5_000_000


def _csv_line(row: list) -> bytes:
    buf = io.StringIO()
    csv.writer(buf).writerow(row)
    return buf.getvalue().encode("utf-8")


def _write_if_changed(path: Path, data: bytes) -> bool:
    """Write `data` to `path` unless it already holds exactly that, so a
    synced folder only re-uploads the months that changed. Written beside
    it, then swapped in (see run_export). True if written."""
    try:
        if path.stat().st_size == len(data) and path.read_bytes() == data:
            return False
    except OSError:
        pass
    part = path.with_name(path.name + ".partial")
    try:
        part.write_bytes(data)
        os.replace(part, path)
    except PermissionError as e:
        raise ExportError(f"Couldn't write {path}: is it open (in Excel?)") \
            from e
    finally:
        try:
            part.unlink()
        except OSError:
            pass
    return True


def run_split_export(store_root: Path, exports_root: Path, user: str,
                     out_dir: Path) -> ExportReport:
    """Write full history into out_dir as one CSV per month (a past year
    that fits in SPLIT_LIMIT is one file; a month over it is split into
    parts), each with the header, plus an index saying which file holds
    which dates and chats. Files of ours no longer produced are deleted;
    unchanged ones aren't rewritten. Remembered like any copy, so a purge
    deletes them (see remove_export)."""
    master_path = store_path(store_root, user)
    if not master_path.is_file():
        raise ExportError(
            f"No master store for user {user!r} at {master_path}. "
            "Run sync first.")
    remove_stale_csv(store_root, exports_root, user)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _remember_location(exports_root, user, out_dir)
    tz_name = localtz.iana_name()
    tz = localtz.zone(tz_name)
    tz_label = localtz.label(tz_name, localtz.utc_offset_minutes())
    header = _csv_line([f"datetime ({tz_label})", "chat", "sender",
                        "message", REPLY_HEADER])
    wanted = csv_chat_filter(exports_root, user)
    left_out: set[str] = set()
    kept: set[str] = set()
    # month ("2026-11", or "" when undated) -> [(line, chat name, dt)]
    months: dict[str, list] = {}

    master = connect_readonly(master_path)
    try:
        rows = master.execute(f"""
            SELECT m.ts,
                   COALESCE(c.name, m.chat_jid),
                   m.is_from_me,
                   COALESCE(m.sender_name, ct.name, m.sender_jid),
                   {_TEXT_EXPR},
                   m.chat_jid,
                   {_REPLY_EXPR}
            FROM messages m
            JOIN chats c ON c.jid = m.chat_jid
            LEFT JOIN contacts ct ON ct.jid = m.sender_jid
            WHERE {_KIND_FILTER}
            ORDER BY m.ts IS NULL, m.ts
        """)
        for ts, chat_name, is_from_me, sender_name, text, jid, reply                 in rows:
            if wanted is not None and not wanted(jid):
                left_out.add(jid)
                continue
            kept.add(jid)
            dt = _fmt_ts(ts, tz)
            sender = "Me" if is_from_me else (sender_name or "Unknown")
            line = _csv_line([dt, _csv_safe(chat_name), _csv_safe(sender),
                              _csv_safe(text), _csv_safe(reply)])
            months.setdefault(dt[:7], []).append((line, chat_name, dt))
    finally:
        master.close()

    # Group months into files: a past year that fits is one file.
    this_year = datetime.datetime.now(tz).year
    groups: list[tuple[str, list]] = []
    years: dict[str, list[str]] = {}
    for month in sorted(k for k in months if k):
        years.setdefault(month[:4], []).append(month)
    for year, ms in years.items():
        size = len(header) + sum(len(r[0]) for m in ms for r in months[m])
        if int(year) < this_year and size <= SPLIT_LIMIT:
            groups.append((year, [r for m in ms for r in months[m]]))
        else:
            groups.extend((m, months[m]) for m in ms)
    if "" in months:
        groups.append(("undated", months[""]))

    # Split any group over the limit into parts; write each file. Within a
    # file, rows go chat by chat (each in time order), so a reader, Claude
    # through a connector included, sees each conversation whole instead of
    # interleaved with every other chat that month.
    written: list[dict] = []
    for label, rows_ in groups:
        first: dict[str, int] = {}
        for i, r in enumerate(rows_):
            first.setdefault(r[1], i)
        rows_ = sorted(rows_, key=lambda r: first[r[1]])   # stable: time kept
        parts: list[list] = [[]]
        size = len(header)
        for r in rows_:
            if parts[-1] and size + len(r[0]) > SPLIT_LIMIT:
                parts.append([])
                size = len(header)
            parts[-1].append(r)
            size += len(r[0])
        for i, part_rows in enumerate(parts, 1):
            name = f"WhatsApp {user} {label}" + (
                f" part {i}" if len(parts) > 1 else "") + ".csv"
            data = header + b"".join(r[0] for r in part_rows)
            _write_if_changed(out_dir / name, data)
            chats: dict[str, int] = {}
            for r in part_rows:
                chats[r[1]] = chats.get(r[1], 0) + 1
            dated = sorted(r[2] for r in part_rows if r[2])
            written.append({"name": name, "size": len(data),
                            "messages": len(part_rows),
                            "from": dated[0] if dated else "",
                            "to": dated[-1] if dated else "",
                            "chats": sorted(chats, key=lambda c: -chats[c])})

    # Old files of ours this run didn't produce (a chat left out, a year
    # folded into one file) go.
    names = {w["name"] for w in written} | {_index_name(user)}
    for f in _our_split_files(out_dir, user):
        if f.name not in names:
            try:
                f.unlink()
            except OSError:
                pass
    _write_if_changed(out_dir / _index_name(user),
                      _split_index(user, tz_label, written, len(kept))
                      .encode("utf-8"))

    # The one big file this copy used to be (before ADR 0019) goes too.
    old = _old_single_file(exports_root, user)
    if old and old.parent == out_dir.parent and old.is_file() \
            and _looks_like_our_csv(old):
        try:
            old.unlink()
            _save_remembered(exports_root, user, [
                p for p in _remembered(exports_root, user) if p != old])
        except OSError:
            pass

    return ExportReport(
        user=user, export_file=str(out_dir), window="all",
        cutoff_utc="beginning of history", chats=len(kept),
        messages=sum(w["messages"] for w in written),
        size_bytes=sum(w["size"] for w in written), timezone=tz_label,
        left_out_chats=len(left_out), files=len(written))


def _split_index(user: str, tz_label: str, files: list[dict],
                 chats: int) -> str:
    """The index of a split copy, in Markdown: which file holds which dates
    and chats, so a search (or Claude through a connector) opens the right
    one."""
    def cell(s: str) -> str:
        return str(s).replace("|", "/").replace("\n", " ")
    total = sum(f["messages"] for f in files)
    out = [f"# WhatsApp {user}: index", "",
           f"{total:,} WhatsApp messages from {chats:,} chats in "
           f"{len(files)} CSV files, oldest file first. One file per month "
           "(a quiet past year is one file; a month over 5 MB is split into "
           "parts). Inside a file the rows go chat by chat, each chat's "
           "messages in time order. Columns: "
           f"datetime ({tz_label}), chat, sender (\"Me\" is {user}), "
           "message, in reply to (the message a reply answers). "
           "\"[media]\" marks a photo, video or file. To find "
           "something, look up the chat or the dates below and open that "
           "file.", "",
           "| File | From | To | Messages | Chats (busiest first) |",
           "|---|---|---|---|---|"]
    for f in files:
        out.append(f"| {cell(f['name'])} | {f['from'][:10]} | "
                   f"{f['to'][:10]} | {f['messages']:,} | "
                   f"{cell('; '.join(f['chats']))} |")
    return "\n".join(out) + "\n"


def update_auto_csv(store_root: Path, exports_root: Path,
                    user: str) -> tuple[Path | None, str | None]:
    """After a sync: rewrite the copy in the folder the user picked (ADR
    0015). Returns (file written, None), (None, None) when that's off or
    there's no archive yet, or (None, why) when it failed. Never raises: the
    sync it follows has already committed."""
    path = auto_csv_dir(exports_root, user)
    if path is None or not store_path(store_root, user).is_file():
        return None, None
    try:
        if not path.parent.is_dir():
            return None, (f"the folder {path.parent} isn't there (a drive "
                          "that isn't connected?)")
        run_split_export(store_root, exports_root, user, path)
    except (ExportError, OSError, sqlite3.Error) as e:
        return None, str(e)
    return path, None
