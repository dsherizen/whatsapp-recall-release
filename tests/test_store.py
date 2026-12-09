"""Tests for the master store schema, the v2->v3 (chat_tags) migration, and
the tag helpers.

The migration must be additive and lossless: adding the user's chat-tags table
can never drop or alter existing messages/chats, and an older store must chain
all the way up to the current version in one open. Tags are user metadata that
sync never touches, so they have to survive on their own table.
"""

import sqlite3

from whatsapp_recall import store
from whatsapp_recall.store import (
    add_chat_tag,
    get_state,
    list_chats_with_tags,
    open_store,
    remove_chat_tag,
    store_path,
)


def _base_tables(conn):
    conn.executescript("""
        CREATE TABLE chats(jid TEXT PRIMARY KEY, name TEXT, session_type INTEGER,
            is_group INTEGER, archived INTEGER, last_message_ts INTEGER);
        CREATE TABLE contacts(jid TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE sync_state(key TEXT PRIMARY KEY, value TEXT);
    """)


def _seed(conn):
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('X@s','Xavier',0,0,0,100)")
    conn.execute("INSERT INTO messages(chat_jid,stanza_id,is_from_me,ts,text) "
                 "VALUES('X@s','m1',0,100,'hello world')")


def make_v2_store(path):
    """A pre-tags (v2) store: everything except chat_tags, version pinned to 2."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    _base_tables(conn)
    conn.executescript(store.MESSAGES_DDL)
    conn.executescript(store.FTS_DDL)
    conn.execute("INSERT INTO sync_state(key,value) VALUES('schema_version','2')")
    _seed(conn)
    conn.commit()
    conn.close()


def make_v1_store(path):
    """A v1 store: messages PK is (chat_jid, stanza_id), no chat_tags."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    _base_tables(conn)
    conn.executescript("""
        CREATE TABLE messages(
            stanza_id TEXT NOT NULL, chat_jid TEXT NOT NULL, src_pk INTEGER,
            sender_jid TEXT, sender_name TEXT, is_from_me INTEGER, ts INTEGER,
            message_type INTEGER, text TEXT, media_path TEXT, media_size INTEGER,
            PRIMARY KEY (chat_jid, stanza_id));
        CREATE INDEX idx_messages_ts ON messages(ts);
        CREATE INDEX idx_messages_chat_ts ON messages(chat_jid, ts);
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            text, content='messages', content_rowid='rowid');
        CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
        END;
    """)
    conn.execute("INSERT INTO sync_state(key,value) VALUES('schema_version','1')")
    _seed(conn)
    conn.commit()
    conn.close()


def test_fresh_store_is_v3_with_tags(tmp_path):
    conn = open_store(store_path(tmp_path / "store", "u"))
    try:
        assert get_state(conn, "schema_version") == "4"
        # chat_tags is present and empty; querying it doesn't raise.
        assert conn.execute("SELECT count(*) FROM chat_tags").fetchone()[0] == 0
    finally:
        conn.close()


def test_migrate_v2_to_v3_adds_tags_and_preserves_data(tmp_path):
    db = tmp_path / "store" / "users" / "u" / "whatsapp.db"
    make_v2_store(db)
    conn = open_store(db)
    try:
        assert get_state(conn, "schema_version") == "4"
        assert conn.execute("SELECT count(*) FROM chat_tags").fetchone()[0] == 0
        # existing rows untouched
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        assert conn.execute("SELECT name FROM chats WHERE jid='X@s'"
                            ).fetchone()[0] == "Xavier"
        # FTS index still functions
        assert conn.execute("SELECT count(*) FROM messages_fts "
                            "WHERE messages_fts MATCH 'hello'").fetchone()[0] == 1
    finally:
        conn.close()


def test_v1_store_chains_all_the_way_to_v3(tmp_path):
    db = tmp_path / "store" / "users" / "u" / "whatsapp.db"
    make_v1_store(db)
    conn = open_store(db)
    try:
        assert get_state(conn, "schema_version") == "4"
        assert conn.execute("SELECT count(*) FROM chat_tags").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    finally:
        conn.close()


def test_tag_helpers_add_list_remove(tmp_path):
    conn = open_store(store_path(tmp_path / "store", "u"))
    try:
        conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                     "last_message_ts) VALUES('A@s','Al',0,0,0,10)")
        conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                     "last_message_ts) VALUES('B@s','Bo',1,1,0,20)")
        conn.commit()

        add_chat_tag(conn, "A@s", "work")
        add_chat_tag(conn, "A@s", "work")     # idempotent (INSERT OR IGNORE)
        add_chat_tag(conn, "B@s", "family")

        by = {c["chat_jid"]: c for c in list_chats_with_tags(conn)}
        assert by["A@s"]["tags"] == ["work"]
        assert by["B@s"]["tags"] == ["family"]
        assert by["A@s"]["message_count"] == 0
        assert by["B@s"]["is_group"] is True

        remove_chat_tag(conn, "A@s", "work")
        by = {c["chat_jid"]: c for c in list_chats_with_tags(conn)}
        assert by["A@s"]["tags"] == []
    finally:
        conn.close()
