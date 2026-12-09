#!/usr/bin/env python3
"""Deterministic, read-only query engine for a WhatsApp Recall archive.

Bundled with the Cowork skills plugin. Stdlib only (sqlite3) so it runs in
Cowork's sandbox with nothing to install. Every subcommand prints a JSON
object to stdout and touches the database READ-ONLY (mode=ro). It never
uploads or dumps the whole archive -- each command returns a small, capped
slice, so the model only ever sees what a specific question needs.

Usage:
    whatsapp_query.py <command> [--db PATH | --root DIR] [options]

Commands: status, tags, list-chats, search, thread, around, chat-info,
          resolve, activity, callback   (see --help).

Tag filtering: chats can carry user labels (work/family/...) set in the app
and stored in the archive. `tags` lists them; `--tag work` on search/
list-chats/callback/activity scopes a question to those chats.

Times: every timestamp printed (and every --since/--until read) is in the
archive owner's local time zone, which each sync records in the archive. The
zone is reported as `freshness.timezone`. This sandbox's own clock is UTC,
which is the wrong day for an evening message in New York.
"""

import argparse
import datetime
import json
import sqlite3
import sys
from pathlib import Path

# The archive is "stale" when its data is more than this many days old,
# judged by the iPhone backup it came from (a nightly sync of an old backup
# doesn't make the data new), else by the last sync. Time-sensitive answers
# (who to call back) should then say so. (Was: newest message older than
# 35 days, which called a 3-week-old archive fresh.)
STALE_DAYS = 3
MAX_LIMIT = 200

# Message types that are app events, not conversation. Derived from a real
# archive (2026-10): 6 = group/system notices; 10 = system notices such as
# "security code changed" (always from the other side, never with text);
# 14 = "This message was deleted" placeholders. "Who's waiting on me"
# ignores them, or a security notice would put someone on the call-back list.
SYSTEM_TYPES = (6, 10, 14)
TEXT_TYPES = (0, 7)                      # text, link
MEDIA_TYPES = (1, 2, 3, 4, 5, 8, 11, 15)  # photo, video, audio, contact,
#                                          location, document, GIF, sticker

# Display zone; set from the archive by setup_tz() before any command runs.
TZ = datetime.timezone.utc
TZ_LABEL = "UTC"


# --------------------------------------------------------------------------
# db location + connection (read-only)
# --------------------------------------------------------------------------

def find_db(db: str | None, root: str | None) -> Path:
    if db:
        p = Path(db)
        if not p.is_file():
            fail(f"No database at {p}")
        return p
    search_root = Path(root) if root else Path.cwd()
    matches = sorted(search_root.rglob("whatsapp.db"))
    if len(matches) == 1:
        return matches[0]
    if not matches:
        fail(f"No whatsapp.db found under {search_root}. Attach the WhatsApp "
             "Recall folder, or pass --db with the full path.")
    fail(f"Multiple whatsapp.db files found under {search_root}: "
         f"{[str(m) for m in matches]}. Pass --db to pick one.")


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def fail(msg: str) -> None:
    print(json.dumps({"error": msg}))
    sys.exit(1)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def setup_tz(conn):
    """Show times in the archive owner's zone (tz_name / tz_offset_minutes,
    recorded by each sync). Falls back to the recorded fixed offset if this
    Python has no tz database, else stays on UTC (older archives)."""
    global TZ, TZ_LABEL
    st = dict(conn.execute(
        "SELECT key, value FROM sync_state "
        "WHERE key IN ('tz_name', 'tz_offset_minutes')").fetchall())
    name = st.get("tz_name") or None
    try:
        offset = int(st["tz_offset_minutes"]) if st.get(
            "tz_offset_minutes") not in (None, "") else None
    except ValueError:
        offset = None
    if name:
        try:
            from zoneinfo import ZoneInfo
            TZ, TZ_LABEL = ZoneInfo(name), name
            return
        except Exception:  # noqa: BLE001 — no tz database here
            pass
    if offset is not None:
        TZ = datetime.timezone(datetime.timedelta(minutes=offset))
        sign = "+" if offset >= 0 else "-"
        h, m = divmod(abs(offset), 60)
        TZ_LABEL = f"UTC{sign}{h:02d}:{m:02d}"


def ts_to_iso(ts):
    if ts is None:
        return None
    try:
        return datetime.datetime.fromtimestamp(
            ts, tz=TZ).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        # WhatsApp/Core Data occasionally stores an implausible date; on
        # Windows fromtimestamp raises OSError for out-of-range values.
        return None


def iso_to_ts(s):
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        # Keep the JSON error contract instead of dumping a Python traceback
        # into Cowork when a date filter is mistyped.
        fail(f"Bad date {s!r}; use forms like 2026-07-01 or "
             "2026-07-01T14:30.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)   # a bare date means local midnight
    return int(dt.timestamp())


def add_date_filters(where, params, args, col):
    """--since/--until as SQL on `col`. A bare --until date includes that
    whole local day (users say "until July 1st" meaning through it)."""
    since = iso_to_ts(args.since)
    if since is not None:
        where.append(f"{col} >= ?")
        params.append(since)
    until = (args.until or "").strip()
    if until:
        if len(until) == 10:                       # YYYY-MM-DD
            iso_to_ts(until)                       # validates (JSON error)
            day = datetime.datetime.fromisoformat(until)
            nxt = (day + datetime.timedelta(days=1)).date().isoformat()
            where.append(f"{col} < ?")
            params.append(iso_to_ts(nxt))
        else:
            where.append(f"{col} <= ?")
            params.append(iso_to_ts(until))


def fts_match(q):
    tokens = [t for t in (q or "").split() if t.strip()]
    if not tokens:
        return None
    return " ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def clamp(n, lo, hi):
    return max(lo, min(int(n), hi))


def has_tags_table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='chat_tags'").fetchone() is not None


def norm_tags(tags):
    """Lowercase + trim the requested tags (the app stores them lowercased),
    dropping blanks. Returns a de-duplicated list preserving order."""
    seen, out = set(), []
    for t in tags or []:
        t = " ".join(str(t).split()).lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def tag_filter(conn, tags, jid_col):
    """SQL fragment + params restricting `jid_col` to chats carrying ANY of the
    requested tags (OR). Empty -> no restriction. Fails clearly if tags were
    asked for but this archive predates tagging."""
    tags = norm_tags(tags)
    if not tags:
        return "", []
    if not has_tags_table(conn):
        fail("This archive has no tags yet. Open the WhatsApp Recall app, tag "
             "some chats, then re-attach the folder.")
    ph = ",".join("?" * len(tags))
    return (f"{jid_col} IN (SELECT chat_jid FROM chat_tags WHERE tag IN ({ph}))",
            tags)


def _utc(iso):
    """Parse a stored ISO time (naive = UTC, as plist dates are)."""
    if not iso:
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def freshness(conn):
    """How current the archive is. `stale` means the data is more than
    STALE_DAYS old: the iPhone backup it came from (backup_taken_at), or the
    last sync if that's unknown. Then recent messages may be missing, and
    answers should say what they're current as of."""
    st = dict(conn.execute(
        "SELECT key, value FROM sync_state "
        "WHERE key IN ('last_sync_at', 'backup_date')").fetchall())
    last_sync, backup = _utc(st.get("last_sync_at")), _utc(st.get("backup_date"))
    newest = conn.execute("SELECT max(ts) FROM messages").fetchone()[0]
    now = datetime.datetime.now(datetime.timezone.utc)

    def age(dt):
        return round((now - dt).total_seconds() / 86400, 1) if dt else None

    def shown(dt):
        return dt.astimezone(TZ).strftime("%Y-%m-%d %H:%M") if dt else None

    as_of = backup or last_sync
    return {"last_sync_at": shown(last_sync),
            "days_since_sync": age(last_sync),
            "backup_taken_at": shown(backup),
            "days_since_backup": age(backup),
            "newest_message_at": ts_to_iso(newest),
            "stale": as_of is None or age(as_of) > STALE_DAYS,
            "timezone": TZ_LABEL}


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_status(conn, args):
    msgs = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    chats = conn.execute(
        "SELECT count(*) FROM chats WHERE session_type IN (0,1)").fetchone()[0]
    oldest = conn.execute(
        "SELECT min(ts) FROM messages WHERE ts IS NOT NULL").fetchone()[0]
    emit({"messages": msgs, "chats": chats,
          "oldest_message_at": ts_to_iso(oldest), **freshness(conn)})


def cmd_list_chats(conn, args):
    limit = clamp(args.limit, 1, MAX_LIMIT)
    where, params = ["c.session_type IN (0,1)"], []
    if args.kind == "individual":
        where = ["c.session_type = 0"]
    elif args.kind == "group":
        where = ["c.session_type = 1"]
    if args.query:
        where.append("c.name LIKE ?")
        params.append(f"%{args.query}%")
    frag, tp = tag_filter(conn, args.tag, "c.jid")
    if frag:
        where.append(frag)
        params += tp
    order = {"recent": "last_message_ts DESC", "name": "c.name COLLATE NOCASE",
             "count": "message_count DESC"}.get(args.order, "last_message_ts DESC")
    rows = conn.execute(f"""
        SELECT c.jid, c.name, c.is_group, c.archived, c.last_message_ts,
               (SELECT count(*) FROM messages m WHERE m.chat_jid=c.jid) message_count
        FROM chats c WHERE {" AND ".join(where)}
        ORDER BY {order} LIMIT ?""", params + [limit]).fetchall()
    tagmap = {}
    if has_tags_table(conn):
        for jid, tag in conn.execute("SELECT chat_jid, tag FROM chat_tags"):
            tagmap.setdefault(jid, []).append(tag)
    emit({"chats": [{"chat_jid": r[0], "name": r[1] or r[0],
                     "is_group": bool(r[2]), "archived": bool(r[3]),
                     "last_message_at": ts_to_iso(r[4]), "message_count": r[5],
                     "tags": sorted(tagmap.get(r[0], []))}
                    for r in rows], "freshness": freshness(conn)})


def cmd_search(conn, args):
    limit = clamp(args.limit, 1, MAX_LIMIT)
    match = fts_match(args.query)
    if not match:
        fail("empty search query")
    where, params = ["messages_fts MATCH ?"], [match]
    if args.chat:
        where.append("m.chat_jid = ?")
        params.append(args.chat)
    if args.from_me:
        where.append("m.is_from_me = 1")
    if args.to_me:
        where.append("m.is_from_me = 0")
    add_date_filters(where, params, args, "m.ts")
    if args.sender:
        where.append("(m.sender_name LIKE ? OR ct.name LIKE ?)")
        params += [f"%{args.sender}%", f"%{args.sender}%"]
    frag, tp = tag_filter(conn, args.tag, "m.chat_jid")
    if frag:
        where.append(frag)
        params += tp
    order = "bm25(messages_fts)" if args.order == "relevance" else "m.ts DESC"
    rows = conn.execute(f"""
        SELECT m.chat_jid, m.stanza_id, m.ts, m.is_from_me,
               COALESCE(c.name, m.chat_jid),
               COALESCE(m.sender_name, ct.name, m.sender_jid),
               snippet(messages_fts, 0, '<<', '>>', ' … ', 12), m.text
        FROM messages_fts
        JOIN messages m ON m.rowid = messages_fts.rowid
        JOIN chats c ON c.jid = m.chat_jid
        LEFT JOIN contacts ct ON ct.jid = m.sender_jid
        WHERE {" AND ".join(where)}
        ORDER BY {order} LIMIT ?""", params + [limit]).fetchall()
    emit({"messages": [{"chat_jid": r[0], "stanza_id": r[1], "chat": r[4],
                        "at": ts_to_iso(r[2]),
                        "sender": "Me" if r[3] else (r[5] or "Unknown"),
                        "snippet": r[6], "text": r[7]} for r in rows],
          "count": len(rows), "freshness": freshness(conn)})


def cmd_thread(conn, args):
    if not args.chat:
        fail("thread requires --chat")
    limit = clamp(args.limit, 1, MAX_LIMIT)
    where, params = ["m.chat_jid = ?"], [args.chat]
    add_date_filters(where, params, args, "m.ts")
    rows = conn.execute(f"""
        SELECT m.ts, m.is_from_me,
               COALESCE(m.sender_name, ct.name, m.sender_jid), m.text, m.stanza_id
        FROM messages m LEFT JOIN contacts ct ON ct.jid = m.sender_jid
        WHERE {" AND ".join(where)}
        ORDER BY m.ts IS NULL, m.ts ASC, m.rowid ASC LIMIT ?""",
        params + [limit]).fetchall()
    emit({"chat_jid": args.chat,
          "messages": [{"at": ts_to_iso(r[0]),
                        "sender": "Me" if r[1] else (r[2] or "Unknown"),
                        "text": r[3], "stanza_id": r[4]} for r in rows],
          "count": len(rows), "truncated": len(rows) == limit,
          "freshness": freshness(conn)})


def cmd_around(conn, args):
    if not (args.chat and args.stanza):
        fail("around requires --chat and --stanza")
    before, after = clamp(args.before, 0, 100), clamp(args.after, 0, 100)
    anchor = conn.execute("SELECT ts, rowid FROM messages WHERE chat_jid=? "
                          "AND stanza_id=? LIMIT 1",
                          (args.chat, args.stanza)).fetchone()
    if not anchor:
        fail("message not found")
    ats, arow = anchor
    pre = conn.execute("""
        SELECT m.ts, m.is_from_me,
               COALESCE(m.sender_name, ct.name, m.sender_jid), m.text, m.stanza_id
        FROM messages m LEFT JOIN contacts ct ON ct.jid=m.sender_jid
        WHERE m.chat_jid=? AND (m.ts < ? OR (m.ts IS ? AND m.rowid <= ?))
        ORDER BY m.ts DESC, m.rowid DESC LIMIT ?""",
        (args.chat, ats, ats, arow, before + 1)).fetchall()
    post = conn.execute("""
        SELECT m.ts, m.is_from_me,
               COALESCE(m.sender_name, ct.name, m.sender_jid), m.text, m.stanza_id
        FROM messages m LEFT JOIN contacts ct ON ct.jid=m.sender_jid
        WHERE m.chat_jid=? AND (m.ts > ? OR (m.ts IS ? AND m.rowid > ?))
        ORDER BY m.ts ASC, m.rowid ASC LIMIT ?""",
        (args.chat, ats, ats, arow, after)).fetchall()
    window = list(reversed(pre)) + list(post)
    emit({"chat_jid": args.chat,
          "messages": [{"at": ts_to_iso(r[0]),
                        "sender": "Me" if r[1] else (r[2] or "Unknown"),
                        "text": r[3], "stanza_id": r[4]} for r in window],
          "count": len(window), "freshness": freshness(conn)})


def cmd_chat_info(conn, args):
    if not args.chat:
        fail("chat-info requires --chat")
    chat = conn.execute("SELECT jid, name, is_group, archived FROM chats "
                        "WHERE jid=?", (args.chat,)).fetchone()
    if not chat:
        fail("chat not found")
    stats = conn.execute("SELECT count(*), min(ts), max(ts) FROM messages "
                         "WHERE chat_jid=?", (args.chat,)).fetchone()
    parts = conn.execute("""
        SELECT COALESCE(m.sender_name, ct.name, m.sender_jid) who, count(*) n
        FROM messages m LEFT JOIN contacts ct ON ct.jid=m.sender_jid
        WHERE m.chat_jid=? AND m.is_from_me=0 AND who IS NOT NULL
        GROUP BY who ORDER BY n DESC LIMIT 100""", (args.chat,)).fetchall()
    emit({"chat_jid": chat[0], "name": chat[1] or chat[0],
          "is_group": bool(chat[2]), "archived": bool(chat[3]),
          "message_count": stats[0], "first_message_at": ts_to_iso(stats[1]),
          "last_message_at": ts_to_iso(stats[2]),
          "participants": [{"name": p[0], "message_count": p[1]} for p in parts],
          "freshness": freshness(conn)})


def cmd_resolve(conn, args):
    limit = clamp(args.limit, 1, 50)
    like = f"%{args.name}%"
    chats = conn.execute("SELECT jid, name FROM chats WHERE session_type=0 AND "
                         "name LIKE ? ORDER BY last_message_ts DESC LIMIT ?",
                         (like, limit)).fetchall()
    contacts = conn.execute("SELECT jid, name FROM contacts WHERE name LIKE ? "
                            "LIMIT ?", (like, limit)).fetchall()
    senders = conn.execute("""
        SELECT sender_jid, sender_name, count(*) n FROM messages
        WHERE sender_name LIKE ? AND sender_jid IS NOT NULL
        GROUP BY sender_jid, sender_name ORDER BY n DESC LIMIT ?""",
        (like, limit)).fetchall()
    emit({"direct_chats": [{"chat_jid": c[0], "name": c[1]} for c in chats],
          "contacts": [{"jid": c[0], "name": c[1]} for c in contacts],
          "seen_as_sender": [{"jid": s[0], "name": s[1], "message_count": s[2]}
                             for s in senders], "freshness": freshness(conn)})


def cmd_activity(conn, args):
    # Bucketed in Python, in the owner's zone: SQLite's strftime only knows
    # UTC, which shifts evening messages into the next day (and sometimes the
    # next week or month).
    fmt = "%Y-%W" if args.granularity == "week" else "%Y-%m"
    where, params = ["ts IS NOT NULL"], []
    if args.chat:
        where.append("chat_jid = ?")
        params.append(args.chat)
    add_date_filters(where, params, args, "ts")
    frag, tp = tag_filter(conn, args.tag, "chat_jid")
    if frag:
        where.append(frag)
        params += tp
    counts: dict = {}
    for (ts,) in conn.execute(
            f"SELECT ts FROM messages WHERE {' AND '.join(where)}", params):
        try:
            key = datetime.datetime.fromtimestamp(ts, tz=TZ).strftime(fmt)
        except (OverflowError, OSError, ValueError):
            continue
        counts[key] = counts.get(key, 0) + 1
    emit({"granularity": args.granularity,
          "buckets": [{"period": k, "message_count": counts[k]}
                      for k in sorted(counts)],
          "freshness": freshness(conn)})


def kind_of(message_type, has_text) -> str:
    if message_type in TEXT_TYPES or (message_type is None and has_text):
        return "text"
    if message_type in MEDIA_TYPES:
        return "media"
    return "other"   # calls and other app events


def cmd_callback(conn, args):
    """Who to call back: chats where the OTHER side sent the last message
    (the ball is in my court), most recent first, within a window. System
    notices (SYSTEM_TYPES) don't count as anyone's last word."""
    limit = clamp(args.limit, 1, MAX_LIMIT)
    kind_filter = ("c.session_type = 0" if args.kind == "individual"
                   else "c.session_type IN (0,1)")
    frag, tp = tag_filter(conn, args.tag, "c.jid")
    tag_clause = f" AND {frag}" if frag else ""
    system = ",".join(str(t) for t in SYSTEM_TYPES)
    rows = conn.execute(f"""
        WITH last AS (
            SELECT m.chat_jid, m.is_from_me, m.ts, m.message_type,
                   m.text IS NOT NULL has_text,
                   ROW_NUMBER() OVER (PARTITION BY m.chat_jid
                       ORDER BY m.ts DESC, m.rowid DESC) rn
            FROM messages m WHERE m.ts IS NOT NULL
              AND (m.message_type IS NULL
                   OR m.message_type NOT IN ({system})))
        SELECT COALESCE(c.name, c.jid), c.jid, l.ts, l.message_type,
               l.has_text
        FROM last l JOIN chats c ON c.jid = l.chat_jid
        WHERE l.rn = 1 AND l.is_from_me = 0 AND {kind_filter}{tag_clause}
        ORDER BY l.ts DESC""", tp).fetchall()
    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = int((now - datetime.timedelta(days=args.days)).timestamp())
    out = []
    for name, jid, ts, mtype, has_text in rows:
        if ts < cutoff:
            continue
        try:
            days = (now - datetime.datetime.fromtimestamp(
                ts, tz=datetime.timezone.utc)).days
        except (OverflowError, OSError, ValueError):
            continue
        out.append({"name": name, "chat_jid": jid,
                    "their_last_message_at": ts_to_iso(ts),
                    "days_waiting": max(days, 0),
                    "last_kind": kind_of(mtype, has_text)})
        if len(out) >= limit:
            break
    emit({"waiting_on_you": out, "count": len(out),
          "total_unanswered": len(rows), "window_days": args.days,
          "freshness": freshness(conn)})


def cmd_tags(conn, args):
    """List the tags the user has defined, with how many chats each covers.
    Use these values with `--tag` on search/list-chats/callback/activity to
    scope a question to, say, only work chats."""
    if not has_tags_table(conn):
        emit({"tags": [], "note": "No tags defined yet. Tag chats in the "
              "WhatsApp Recall app, then re-attach the folder.",
              "freshness": freshness(conn)})
        return
    rows = conn.execute("SELECT tag, count(*) FROM chat_tags "
                        "GROUP BY tag ORDER BY tag COLLATE NOCASE").fetchall()
    emit({"tags": [{"tag": r[0], "chat_count": r[1]} for r in rows],
          "freshness": freshness(conn)})


# --------------------------------------------------------------------------
# dispatch
# --------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description="Read-only WhatsApp Recall queries.")
    p.add_argument("--db", help="Path to whatsapp.db")
    p.add_argument("--root", help="Folder to search for whatsapp.db")
    # --db/--root are accepted BOTH before and after the subcommand (the
    # docs and --help usage show them after). `loc` re-declares them on each
    # subparser; default=SUPPRESS means an absent flag leaves the top-level
    # value untouched instead of clobbering it back to None.
    loc = argparse.ArgumentParser(add_help=False)
    loc.add_argument("--db", default=argparse.SUPPRESS,
                     help="Path to whatsapp.db")
    loc.add_argument("--root", default=argparse.SUPPRESS,
                     help="Folder to search for whatsapp.db")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[loc])
    sub.add_parser("tags", parents=[loc])

    lc = sub.add_parser("list-chats", parents=[loc])
    lc.add_argument("--kind", choices=["individual", "group", "all"], default="all")
    lc.add_argument("--query")
    lc.add_argument("--tag", action="append",
                    help="Only chats carrying this tag (repeatable = OR).")
    lc.add_argument("--order", choices=["recent", "name", "count"], default="recent")
    lc.add_argument("--limit", type=int, default=30)

    s = sub.add_parser("search", parents=[loc])
    s.add_argument("query")
    s.add_argument("--chat")
    s.add_argument("--sender")
    s.add_argument("--tag", action="append",
                   help="Only chats carrying this tag (repeatable = OR).")
    s.add_argument("--from-me", action="store_true", dest="from_me")
    s.add_argument("--to-me", action="store_true", dest="to_me")
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--order", choices=["relevance", "newest"], default="relevance")
    s.add_argument("--limit", type=int, default=20)

    th = sub.add_parser("thread", parents=[loc])
    th.add_argument("--chat", required=True)
    th.add_argument("--since")
    th.add_argument("--until")
    th.add_argument("--limit", type=int, default=100)

    ar = sub.add_parser("around", parents=[loc])
    ar.add_argument("--chat", required=True)
    ar.add_argument("--stanza", required=True)
    ar.add_argument("--before", type=int, default=10)
    ar.add_argument("--after", type=int, default=10)

    ci = sub.add_parser("chat-info", parents=[loc])
    ci.add_argument("--chat", required=True)

    rs = sub.add_parser("resolve", parents=[loc])
    rs.add_argument("name")
    rs.add_argument("--limit", type=int, default=10)

    ac = sub.add_parser("activity", parents=[loc])
    ac.add_argument("--chat")
    ac.add_argument("--tag", action="append",
                    help="Only chats carrying this tag (repeatable = OR).")
    ac.add_argument("--granularity", choices=["month", "week"], default="month")
    ac.add_argument("--since")
    ac.add_argument("--until")

    cb = sub.add_parser("callback", parents=[loc])
    cb.add_argument("--kind", choices=["individual", "all"], default="individual")
    cb.add_argument("--tag", action="append",
                    help="Only chats carrying this tag (repeatable = OR).")
    cb.add_argument("--days", type=int, default=60)
    cb.add_argument("--limit", type=int, default=30)
    return p


COMMANDS = {
    "status": cmd_status, "tags": cmd_tags, "list-chats": cmd_list_chats,
    "search": cmd_search, "thread": cmd_thread, "around": cmd_around,
    "chat-info": cmd_chat_info, "resolve": cmd_resolve,
    "activity": cmd_activity, "callback": cmd_callback,
}


def main():
    # WhatsApp names/messages contain characters (e.g. U+200E, Hebrew, emoji)
    # a legacy Windows console (cp1252) can't encode; force UTF-8 so JSON
    # output never crashes. The Cowork sandbox is already UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args()
    conn = connect(find_db(args.db, args.root))
    try:
        setup_tz(conn)
        COMMANDS[args.command](conn, args)
    except sqlite3.Error as e:
        fail(f"database error: {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
