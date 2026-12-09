"""merge_archive: folding an older archive (e.g. from a previous PC) into the
current one. The 2026-09 machine move left 2,765 messages behind in the June
archive; this is how they come back."""

import hashlib
import sqlite3

import pytest
from test_store import make_v1_store

from whatsapp_recall.locks import sync_lock
from whatsapp_recall.merge import MergeError, merge_archive
from whatsapp_recall.selection import load_selection, save_selection
from whatsapp_recall.store import SCHEMA_VERSION, get_state, open_store, store_path


def _current(store_root, user="u"):
    conn = open_store(store_path(store_root, user))
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('X@s','Xavier (current)',0,0,0,200)")
    conn.execute("INSERT INTO messages(chat_jid,stanza_id,is_from_me,ts,text) "
                 "VALUES('X@s','m1',0,100,'current wins')")
    conn.execute("INSERT INTO contacts(jid,name) VALUES('X@s','Xavier now')")
    conn.commit()
    conn.close()


def _old_v1(path):
    """An old v1 archive: shares m1 with the current one, plus history the
    phone has since lost (m-old, and a whole chat the phone no longer has)."""
    make_v1_store(path)          # chats X@s 'Xavier', message m1 'hello world'
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO messages(chat_jid,stanza_id,is_from_me,ts,text) "
                 "VALUES('X@s','m-old',1,50,'deleted from the phone')")
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('G@g.us','Old group',1,1,0,40)")
    conn.execute("INSERT INTO messages(chat_jid,stanza_id,is_from_me,ts,text) "
                 "VALUES('G@g.us','g1',0,40,'a whole chat the phone lost')")
    conn.execute("INSERT INTO contacts(jid,name) VALUES('Y@s','Sam')")
    conn.commit()
    conn.close()


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_merge_adds_only_whats_missing_and_never_touches_the_source(
        tmp_path):
    store_root = tmp_path / "store"
    _current(store_root)
    old = tmp_path / "old" / "whatsapp.db"
    _old_v1(old)
    before = _sha(old)

    r = merge_archive(store_root, "u", old)
    assert r.messages_added == 2          # m-old and g1; m1 already there
    assert r.chats_added == 1             # the lost group
    assert r.contacts_added == 1          # Sam; Xavier kept current name
    assert _sha(old) == before            # source untouched

    conn = open_store(store_path(store_root, "u"))
    try:
        assert conn.execute("SELECT text FROM messages WHERE stanza_id='m1'"
                            ).fetchone()[0] == "current wins"
        assert conn.execute("SELECT name FROM chats WHERE jid='X@s'"
                            ).fetchone()[0] == "Xavier (current)"
        assert conn.execute("SELECT name FROM contacts WHERE jid='X@s'"
                            ).fetchone()[0] == "Xavier now"
        # merged rows are searchable (FTS via the insert trigger)
        assert conn.execute("SELECT count(*) FROM messages_fts WHERE "
                            "messages_fts MATCH 'phone'").fetchone()[0] == 2
    finally:
        conn.close()
    # idempotent
    assert merge_archive(store_root, "u", old).messages_added == 0


def test_merge_migrates_an_old_target(tmp_path):
    store_root = tmp_path / "store"
    make_v1_store(store_path(store_root, "u"))
    old = tmp_path / "old.db"
    _old_v1(old)
    merge_archive(store_root, "u", old)
    conn = open_store(store_path(store_root, "u"))
    assert get_state(conn, "schema_version") == SCHEMA_VERSION
    conn.close()


def test_merge_respects_selected_mode(tmp_path):
    store_root = tmp_path / "store"
    _current(store_root)
    cfg = load_selection(store_root, "u")
    cfg["mode"] = "selected"
    cfg["decisions"] = {"X@s": True, "G@g.us": False}
    save_selection(store_root, "u", cfg)
    old = tmp_path / "old.db"
    _old_v1(old)
    r = merge_archive(store_root, "u", old)
    assert r.skipped_excluded_chats == 1
    conn = open_store(store_path(store_root, "u"))
    try:
        assert conn.execute("SELECT count(*) FROM chats WHERE jid='G@g.us'"
                            ).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM messages WHERE "
                            "chat_jid='G@g.us'").fetchone()[0] == 0
        # Sam only ever appeared in the old contacts list; in selected
        # mode a contact who isn't visible in the archive is pruned.
        assert conn.execute("SELECT count(*) FROM contacts WHERE jid='Y@s'"
                            ).fetchone()[0] == 0
    finally:
        conn.close()


def test_merge_refusals(tmp_path):
    store_root = tmp_path / "store"
    old = tmp_path / "old.db"
    _old_v1(old)
    with pytest.raises(MergeError, match="Sync it first"):
        merge_archive(store_root, "u", old)
    _current(store_root)
    with pytest.raises(MergeError, match="archive itself"):
        merge_archive(store_root, "u", store_path(store_root, "u"))
    junk = tmp_path / "junk.db"
    c = sqlite3.connect(junk)
    c.execute("CREATE TABLE something(x)")
    c.commit()
    c.close()
    with pytest.raises(MergeError, match="not a WhatsApp Recall archive"):
        merge_archive(store_root, "u", junk)
    with sync_lock(store_root, "u"):
        with pytest.raises(MergeError, match="sync of this archive"):
            merge_archive(store_root, "u", old)
