"""Regression tests for the purge-recovery stash (recovery.py).

The load-bearing invariant: excluding a chat must be *reversible* even when
the same chat is excluded more than once without a sync in between. A purge
deletes the chat from the store, so a second exclude finds the store empty;
if the stash were wiped-and-recopied it would then hold nothing and the
archive-only history would be gone for good. This is the exact data-loss
incident recovery.py exists to prevent, so it gets its own test.
"""

from whatsapp_recall.recovery import open_recovery, restore_chats, stash_chats
from whatsapp_recall.store import open_store, store_path
from whatsapp_recall.sync import purge_chats

JID = "A@s.whatsapp.net"


def _store_with_chat(store_root, user="tester"):
    conn = open_store(store_path(store_root, user))
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES(?,?,0,0,0,10)", (JID, "Al"))
    # Two messages that live ONLY in the archive (imagine an old backup that
    # the current phone no longer has) plus a user tag no backup ever carried.
    conn.executemany(
        "INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, text) "
        "VALUES(?,?,?,?,?)",
        [("s1", JID, 0, 100, "archive-only one"),
         ("s2", JID, 1, 101, "archive-only two")])
    conn.execute("INSERT INTO chat_tags(chat_jid, tag) VALUES(?, 'family')",
                 (JID,))
    conn.commit()
    return conn


def _exclude(conn, rec):
    """Simulate the app's exclude flip: stash, then purge."""
    stash_chats(conn, rec, [JID])
    purge_chats(conn, [JID])
    conn.commit()


def test_double_exclude_without_sync_preserves_stash(tmp_path):
    store_root = tmp_path / "store"
    conn = _store_with_chat(store_root)
    rec = open_recovery(store_root, "tester")
    try:
        _exclude(conn, rec)                      # exclude #1
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0

        # "Include" the chat again in the UI — this does NOT restore into the
        # store (that only happens on the next sync's backfill), so the store
        # is still empty when the user changes their mind and excludes again.
        _exclude(conn, rec)                      # exclude #2, store empty

        stashed = rec.execute(
            "SELECT text FROM messages WHERE chat_jid=? ORDER BY stanza_id",
            (JID,)).fetchall()
        assert [r[0] for r in stashed] == ["archive-only one",
                                           "archive-only two"]
        assert rec.execute("SELECT tag FROM chat_tags WHERE chat_jid=?",
                           (JID,)).fetchone()[0] == "family"
    finally:
        conn.close()
        rec.close()


def test_restore_brings_back_archive_only_history_and_tags(tmp_path):
    store_root = tmp_path / "store"
    conn = _store_with_chat(store_root)
    rec = open_recovery(store_root, "tester")
    try:
        _exclude(conn, rec)
        restored = restore_chats(conn, rec, {JID})
        conn.commit()
        assert restored == 2
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        # FTS reindexed via the insert trigger, so search still finds them.
        hit = conn.execute(
            "SELECT count(*) FROM messages_fts WHERE messages_fts "
            "MATCH 'archive'").fetchone()[0]
        assert hit == 2
        assert conn.execute("SELECT tag FROM chat_tags WHERE chat_jid=?",
                           (JID,)).fetchone()[0] == "family"
    finally:
        conn.close()
        rec.close()


# ---------- the undo window (ADR 0008) ----------

def test_stash_expires_after_the_window(tmp_path):
    from whatsapp_recall.recovery import STASH_DAYS, expire_stash
    store_root = tmp_path / "store"
    conn = _store_with_chat(store_root)
    rec = open_recovery(store_root, "tester")
    try:
        now = 1_800_000_000
        stash_chats(conn, rec, [JID], now=now)
        purge_chats(conn, [JID])
        conn.commit()
        # Inside the window: kept.
        assert expire_stash(rec, now=now + (STASH_DAYS - 1) * 86400) == 0
        assert rec.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        # Past it: gone, all of it.
        assert expire_stash(rec, now=now + (STASH_DAYS + 1) * 86400) == 1
        for table in ("messages", "chats", "chat_tags", "stash_meta"):
            assert rec.execute(f"SELECT count(*) FROM {table}"
                               ).fetchone()[0] == 0
    finally:
        conn.close()
        rec.close()


def test_legacy_stash_without_timestamps_gets_a_full_window(tmp_path):
    """Stashes written before the window existed have no stash_meta rows.
    They must not be deleted on upgrade; they get a fresh window instead."""
    from whatsapp_recall.recovery import STASH_DAYS, expire_stash
    store_root = tmp_path / "store"
    conn = _store_with_chat(store_root)
    rec = open_recovery(store_root, "tester")
    try:
        stash_chats(conn, rec, [JID])
        rec.execute("DELETE FROM stash_meta")      # simulate a pre-0008 stash
        rec.commit()
        now = 1_900_000_000
        assert expire_stash(rec, now=now) == 0
        assert expire_stash(rec, now=now + (STASH_DAYS - 1) * 86400) == 0
        assert expire_stash(rec, now=now + (STASH_DAYS + 1) * 86400) == 1
    finally:
        conn.close()
        rec.close()


def test_stash_summary_reports_without_creating_the_file(tmp_path):
    from whatsapp_recall.recovery import (
        STASH_DAYS,
        recovery_path,
        stash_summary,
    )
    store_root = tmp_path / "store"
    assert stash_summary(store_root, "tester") == {
        "chats": 0, "messages": 0, "next_expiry": None}
    assert not recovery_path(store_root, "tester").exists()
    conn = _store_with_chat(store_root)
    rec = open_recovery(store_root, "tester")
    try:
        stash_chats(conn, rec, [JID], now=1_800_000_000)
    finally:
        conn.close()
        rec.close()
    s = stash_summary(store_root, "tester")
    assert s["chats"] == 1 and s["messages"] == 2
    assert s["next_expiry"] == 1_800_000_000 + STASH_DAYS * 86400
