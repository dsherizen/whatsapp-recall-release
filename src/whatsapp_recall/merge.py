"""Fold an older archive into the current one (machine moves, lost history).

The archive's whole value is history the phone no longer has. Rebuilding an
archive from the phone on a new PC therefore loses everything that was only in
the old archive. That happened on 2026-09-14: 2,765 messages were left behind
in the June archive. merge_archive copies from another whatsapp.db every
message, chat, contact and tag the current archive lacks. It uses
INSERT OR IGNORE, so rows already in the current archive always win (the same
semantics as restoring the undo stash).

The source is opened read-only and never modified, and it may be any schema
version (v1 stores have no chat_tags, which is fine). Selection is respected:
in selected mode only included chats are merged, and chats switched off in
mode all are skipped, so a merge can't smuggle excluded chats back into the
attached folder.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from whatsapp_recall.locks import LockBusy, sync_lock
from whatsapp_recall.selection import (
    included_jids,
    left_out_jids,
    load_selection,
)
from whatsapp_recall.store import open_store, store_path
from whatsapp_recall.sync import (
    enforce_selection_locked,
    prune_contacts,
    selection_problem,
)

_MSG_COLS = ("stanza_id, chat_jid, src_pk, sender_jid, sender_name, "
             "is_from_me, ts, message_type, text, media_path, media_size, "
             "reply_to, reply_to_sender")
_N_COLS = 13
_CHAT_COLS = "jid, name, session_type, is_group, archived, last_message_ts"
_BATCH = 5000


class MergeError(Exception):
    """Merge refused or failed; message is user-facing."""


@dataclass
class MergeReport:
    user: str
    source: str
    source_messages: int
    messages_added: int
    chats_added: int
    contacts_added: int
    tags_added: int
    skipped_excluded_chats: int
    store_message_count: int


def _tables(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def merge_archive(store_root: Path, user: str, source_db: Path,
                  progress=None) -> MergeReport:
    say = progress or (lambda msg: None)
    target = store_path(store_root, user)
    source_db = Path(source_db)
    if not target.is_file():
        raise MergeError(f"No archive named {user!r} at {target}. Sync it "
                         "first, then merge the old archive into it.")
    if not source_db.is_file():
        raise MergeError(f"No file at {source_db}.")
    if source_db.resolve() == target.resolve():
        raise MergeError("That is the archive itself; pick the OLD archive "
                         "to merge in.")

    try:
        src = sqlite3.connect(f"file:{source_db.as_posix()}?mode=ro",
                              uri=True)
        src_tables = _tables(src)
    except sqlite3.Error as e:
        raise MergeError(f"Can't read {source_db}: {e}") from e
    try:
        if not {"messages", "chats"} <= src_tables:
            raise MergeError(f"{source_db} is not a WhatsApp Recall archive "
                             "(no messages/chats tables).")
        lock = sync_lock(store_root, user)
        try:
            lock.acquire()
        except LockBusy as e:
            raise MergeError("A sync of this archive is running; try again "
                             "when it finishes.") from e
        try:
            return _merge_locked(src, src_tables, store_root, user, target,
                                 source_db, say)
        finally:
            # Apply any exclusion the app had to defer while we held the lock.
            try:
                enforce_selection_locked(store_root, user, say)
            except Exception:  # noqa: BLE001 — never mask the merge result
                pass
            lock.release()
    finally:
        src.close()


def _merge_locked(src, src_tables, store_root, user, target, source_db,
                  say) -> MergeReport:
    cfg = load_selection(store_root, user)
    include, leave_out = included_jids(cfg), left_out_jids(cfg)
    filtered = include is not None or bool(leave_out)

    def allowed(jid) -> bool:
        # selection.is_allowed with the sets built once: this runs per
        # message row, and rebuilding them each time made a large merge slow.
        return jid in include if include is not None else jid not in leave_out

    dst = open_store(target)   # migrates the target to the current schema
    try:
        problem = selection_problem(dst, store_root, user)
        if problem:
            raise MergeError(problem)
        before = {t: _count(dst, t)
                  for t in ("messages", "chats", "contacts", "chat_tags")}
        source_messages = _count(src, "messages")
        say(f"Merging {source_messages:,} messages from {source_db} "
            "(rows already in the archive are kept as they are)...")

        skipped_chats = set()
        batch = []
        # An old archive (before schema v4) has no reply columns: read NULL.
        have = {r[1] for r in src.execute("PRAGMA table_info(messages)")}
        select = ", ".join(c if c in have else "NULL"
                           for c in _MSG_COLS.split(", "))
        for row in src.execute(f"SELECT {select} FROM messages"):
            if not allowed(row[1]):
                skipped_chats.add(row[1])
                continue
            batch.append(row)
            if len(batch) >= _BATCH:
                dst.executemany(f"INSERT OR IGNORE INTO messages({_MSG_COLS}) "
                                f"VALUES({','.join('?' * _N_COLS)})", batch)
                batch = []
        if batch:
            dst.executemany(f"INSERT OR IGNORE INTO messages({_MSG_COLS}) "
                            f"VALUES({','.join('?' * _N_COLS)})", batch)

        chats = [r for r in src.execute(f"SELECT {_CHAT_COLS} FROM chats")
                 if r[0] is not None]
        skipped_chats |= {r[0] for r in chats if not allowed(r[0])}
        dst.executemany(f"INSERT OR IGNORE INTO chats({_CHAT_COLS}) "
                        "VALUES(?,?,?,?,?,?)",
                        [r for r in chats if allowed(r[0])])

        if "contacts" in src_tables:
            dst.executemany(
                "INSERT OR IGNORE INTO contacts(jid, name) VALUES(?, ?)",
                src.execute("SELECT jid, name FROM contacts "
                            "WHERE jid IS NOT NULL").fetchall())
        if "chat_tags" in src_tables:
            dst.executemany(
                "INSERT OR IGNORE INTO chat_tags(chat_jid, tag) VALUES(?, ?)",
                [r for r in src.execute("SELECT chat_jid, tag FROM chat_tags")
                 if allowed(r[0])])
        if filtered:
            # Chats are kept out: no contact may outlive its visibility.
            prune_contacts(dst)
        dst.commit()

        after = {t: _count(dst, t) for t in before}
        return MergeReport(
            user=user,
            source=str(source_db),
            source_messages=source_messages,
            messages_added=after["messages"] - before["messages"],
            chats_added=after["chats"] - before["chats"],
            contacts_added=after["contacts"] - before["contacts"],
            tags_added=after["chat_tags"] - before["chat_tags"],
            skipped_excluded_chats=len(skipped_chats),
            store_message_count=after["messages"],
        )
    finally:
        dst.close()
