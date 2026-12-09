"""Purge recovery stash: excluding a chat must be reversible (ADR 0005
follow-up, 2026-07-17) — for a while (ADR 0008).

Lesson learned the hard way: the archive accumulates messages across many
backups, so it can hold history the *current* backup no longer has (deleted
on the phone since). A purge that just deletes therefore destroys data that
no re-scan can bring back — which happened to ~2,600 of the owner's messages.

Fix: before any purge, the chat's rows (messages, chat row, tags) are copied
into a per-user recovery database at store/config/<user>-recovery.db —
OUTSIDE the attached folder, same privacy rationale as the selection
sidecar. Re-including the chat restores the stash on the next sync (backup
backfill wins on conflicts; the stash only fills what the backup lost).

The stash *accumulates* per chat (INSERT OR REPLACE, never a wholesale
delete-then-recopy). This is deliberate and load-bearing: excluding a chat
purges it from the store, so a second exclude of the same chat (after a
re-include with no intervening sync) would find the store empty. A
delete-then-recopy would then wipe the stash and re-copy nothing —
permanently destroying archive-only history, the exact bug this module
exists to prevent. Accumulating keeps the union of everything the archive
ever held; restore is INSERT OR IGNORE so a fresh backup row always wins
over a stale stashed one.

The stash is an *undo window*, not a second archive (ADR 0008): each chat's
entry records when it was stashed and is deleted STASH_DAYS later, and an
entry is dropped as soon as its chat is back in the archive. Otherwise the
personal chats a colleague excluded would sit on a work PC forever.
"""

import sqlite3
import time
from pathlib import Path

STASH_DAYS = 30

_RECOVERY_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    stanza_id TEXT NOT NULL,
    chat_jid TEXT NOT NULL,
    src_pk INTEGER,
    sender_jid TEXT,
    sender_name TEXT,
    is_from_me INTEGER,
    ts INTEGER,
    message_type INTEGER,
    text TEXT,
    media_path TEXT,
    media_size INTEGER,
    reply_to TEXT,
    reply_to_sender TEXT,
    PRIMARY KEY (chat_jid, stanza_id, is_from_me)
);
CREATE TABLE IF NOT EXISTS chats (
    jid TEXT PRIMARY KEY,
    name TEXT,
    session_type INTEGER,
    is_group INTEGER,
    archived INTEGER,
    last_message_ts INTEGER
);
CREATE TABLE IF NOT EXISTS chat_tags (
    chat_jid TEXT NOT NULL,
    tag TEXT NOT NULL,
    PRIMARY KEY (chat_jid, tag)
);
CREATE TABLE IF NOT EXISTS stash_meta (
    chat_jid TEXT PRIMARY KEY,
    stashed_at INTEGER NOT NULL
);
"""

_MSG_COLS = ("stanza_id, chat_jid, src_pk, sender_jid, sender_name, "
             "is_from_me, ts, message_type, text, media_path, media_size, "
             "reply_to, reply_to_sender")
_N_COLS = 13


def recovery_path(store_root: Path, user: str) -> Path:
    return store_root / "config" / f"{user}-recovery.db"


def open_recovery(store_root: Path, user: str) -> sqlite3.Connection:
    path = recovery_path(store_root, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA secure_delete=ON")
    conn.executescript(_RECOVERY_DDL)
    # Stashes made before schema v4 lack the reply columns; add them.
    have = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    for col in ("reply_to", "reply_to_sender"):
        if col not in have:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
    conn.commit()
    return conn


def _has_stash(rec: sqlite3.Connection, jid: str) -> bool:
    return rec.execute(
        "SELECT 1 FROM messages WHERE chat_jid=? UNION ALL "
        "SELECT 1 FROM chats WHERE jid=? UNION ALL "
        "SELECT 1 FROM chat_tags WHERE chat_jid=? LIMIT 1",
        (jid, jid, jid)).fetchone() is not None


def stash_chats(dst: sqlite3.Connection, rec: sqlite3.Connection,
                jids, now: int | None = None) -> int:
    """Merge the given chats' rows from the store into the recovery db. Call
    BEFORE purging. The stash accumulates (INSERT OR REPLACE, no prior
    delete) so re-stashing an already-purged chat cannot erase history that
    only the stash still holds — see the module docstring. Each stashed chat
    (re)starts its STASH_DAYS undo window. Returns the number of messages
    read from the store this call."""
    now = int(time.time()) if now is None else now
    n = 0
    for jid in jids:
        rows = dst.execute(
            f"SELECT {_MSG_COLS} FROM messages WHERE chat_jid=?",
            (jid,)).fetchall()
        rec.executemany(
            f"INSERT OR REPLACE INTO messages({_MSG_COLS}) "
            f"VALUES({','.join('?' * _N_COLS)})", rows)
        n += len(rows)
        chat = dst.execute(
            "SELECT jid, name, session_type, is_group, archived, "
            "last_message_ts FROM chats WHERE jid=?", (jid,)).fetchone()
        if chat:
            rec.execute("INSERT OR REPLACE INTO chats VALUES(?,?,?,?,?,?)",
                        chat)
        rec.executemany(
            "INSERT OR REPLACE INTO chat_tags(chat_jid, tag) VALUES(?,?)",
            dst.execute("SELECT chat_jid, tag FROM chat_tags "
                        "WHERE chat_jid=?", (jid,)).fetchall())
        if _has_stash(rec, jid):
            rec.execute("INSERT OR REPLACE INTO stash_meta(chat_jid, "
                        "stashed_at) VALUES(?, ?)", (jid, now))
    rec.commit()
    return n


def restore_chats(dst: sqlite3.Connection, rec: sqlite3.Connection,
                  jids) -> int:
    """Copy stashed rows for the given chats back into the store. INSERT OR
    IGNORE everywhere: rows freshly backfilled from the backup win; the
    stash only fills in what the backup no longer has (messages deleted on
    the phone since) — plus the chat's tags, which no backup ever had.
    Returns the number of messages restored.

    This does not remove the stash entries. Once the store has committed,
    the caller drops them with drop_stashed(). If the store's transaction
    rolled back instead, the stash is still the only copy."""
    n = 0
    for jid in jids:
        rows = rec.execute(
            f"SELECT {_MSG_COLS} FROM messages WHERE chat_jid=?",
            (jid,)).fetchall()
        for row in rows:
            cur = dst.execute(
                f"INSERT OR IGNORE INTO messages({_MSG_COLS}) "
                f"VALUES({','.join('?' * _N_COLS)})", row)
            n += cur.rowcount
        chat = rec.execute(
            "SELECT jid, name, session_type, is_group, archived, "
            "last_message_ts FROM chats WHERE jid=?", (jid,)).fetchone()
        if chat:
            dst.execute("INSERT OR IGNORE INTO chats VALUES(?,?,?,?,?,?)",
                        chat)
        dst.executemany(
            "INSERT OR IGNORE INTO chat_tags(chat_jid, tag) VALUES(?,?)",
            rec.execute("SELECT chat_jid, tag FROM chat_tags "
                        "WHERE chat_jid=?", (jid,)).fetchall())
    return n


def stashed_jids(rec: sqlite3.Connection) -> set:
    """Every chat with anything in the stash."""
    return {r[0] for r in rec.execute(
        "SELECT chat_jid FROM messages UNION SELECT jid FROM chats "
        "UNION SELECT chat_jid FROM chat_tags UNION "
        "SELECT chat_jid FROM stash_meta")}


def unofferable_jids(rec: sqlite3.Connection) -> set:
    """Stashed chats the picker can never offer: status updates, broadcast
    lists and other non-chat sessions, plus messages with no chat row. They
    can't be included, so their undo copies must expire like explicit
    exclusions instead of sitting in the stash forever."""
    offerable = {jid for jid, st in rec.execute(
        "SELECT jid, session_type FROM chats") if st in (0, 1)}
    return stashed_jids(rec) - offerable


def drop_stashed(rec: sqlite3.Connection, jids) -> int:
    """Permanently delete the given chats from the stash, then VACUUM so the
    bytes are gone from the file too. Returns how many chats had entries."""
    n = 0
    for jid in jids:
        if not _has_stash(rec, jid) and not rec.execute(
                "SELECT 1 FROM stash_meta WHERE chat_jid=?",
                (jid,)).fetchone():
            continue
        rec.execute("DELETE FROM messages WHERE chat_jid=?", (jid,))
        rec.execute("DELETE FROM chats WHERE jid=?", (jid,))
        rec.execute("DELETE FROM chat_tags WHERE chat_jid=?", (jid,))
        rec.execute("DELETE FROM stash_meta WHERE chat_jid=?", (jid,))
        n += 1
    rec.commit()
    if n:
        rec.execute("VACUUM")
    return n


def expire_stash(rec: sqlite3.Connection, max_age_days: int = STASH_DAYS,
                 now: int | None = None, only=None) -> int:
    """Delete stash entries older than max_age_days. Returns how many chats
    expired.

    `only`, when given, limits expiry to those chats: the caller passes the
    chats the user *explicitly* excluded. A chat that is undecided (e.g. one
    that only exists in the archive and never appeared in the picker) or
    included again must never run out of undo time behind the user's back.

    Entries stashed before this window existed have no timestamp. They get
    `now`, so they expire one full window after the upgrade, never on the
    spot."""
    now = int(time.time()) if now is None else now
    rec.executemany(
        "INSERT OR IGNORE INTO stash_meta(chat_jid, stashed_at) VALUES(?, ?)",
        [(jid, now) for jid in stashed_jids(rec)])
    rec.commit()
    cutoff = now - max_age_days * 86400
    old = [r[0] for r in rec.execute(
        "SELECT chat_jid FROM stash_meta WHERE stashed_at < ?", (cutoff,))]
    if only is not None:
        old = [j for j in old if j in only]
    return drop_stashed(rec, old)


def stash_summary(store_root: Path, user: str,
                  max_age_days: int = STASH_DAYS, expiring=None) -> dict:
    """{'chats', 'messages', 'next_expiry'} for the UI, without creating the
    stash file. next_expiry is a unix time, or None if nothing is due to
    expire. `expiring` limits it to the chats that can expire (the explicitly
    excluded ones, see expire_stash)."""
    path = recovery_path(store_root, user)
    if not path.is_file():
        return {"chats": 0, "messages": 0, "next_expiry": None}
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "messages" not in tables:
            return {"chats": 0, "messages": 0, "next_expiry": None}
        jids = {r[0] for r in conn.execute(
            "SELECT chat_jid FROM messages UNION SELECT jid FROM chats")}
        msgs = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        oldest = None
        if "stash_meta" in tables:
            stamps = [t for j, t in conn.execute(
                "SELECT chat_jid, stashed_at FROM stash_meta")
                if j in jids and (expiring is None or j in expiring)]
            oldest = min(stamps) if stamps else None
        return {"chats": len(jids), "messages": msgs,
                "next_expiry": (oldest + max_age_days * 86400
                                if oldest is not None and jids else None)}
    except sqlite3.Error:
        return {"chats": 0, "messages": 0, "next_expiry": None}
    finally:
        conn.close()
