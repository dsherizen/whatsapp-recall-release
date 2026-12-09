"""Master store: one SQLite file per user with FTS5. Schema per ADR 0002.

Schema history:
  1 -- initial layout; messages PK was (chat_jid, stanza_id).
  2 -- messages PK is (chat_jid, stanza_id, is_from_me). WhatsApp's real
       message identity includes direction, so an outgoing and an incoming
       message in the same chat can legitimately share a stanza id; the old
       key silently overwrote one with the other. See migrate_v1_to_v2.
  3 -- chat_tags: the user's own labels (work/family/...) on chats. Written
       only by the app, never by sync, so tags survive every re-sync. See
       migrate_v2_to_v3.
  4 -- messages.reply_to / reply_to_sender: the stanza id and sender of the
       message a reply quotes (ZWAMEDIAITEM.ZMETADATA, protobuf fields 5 and
       6). Photo, video and document captions go into `text`, so search,
       the CSV and the Messages page see them with no other change. The
       migration asks the next sync to re-read the whole history once, so
       messages archived before v4 get their captions and replies too. See
       migrate_v3_to_v4.
"""

import sqlite3
from pathlib import Path

SCHEMA_VERSION = "4"

# The messages table and its FTS index are defined separately so the v1->v2
# migration can recreate them without re-running the whole DDL.
MESSAGES_DDL = """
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
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_jid, ts);
"""

FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, content='messages', content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text)
    VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text)
    VALUES ('delete', old.rowid, old.text);
    INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
"""

# User chat labels. A chat may carry many tags; a tag may span many chats.
# Populated only by the app (never by sync), keyed by the stable chat jid, so
# tags persist across every re-sync. Kept in its own DDL block so the v2->v3
# migration can create it on existing stores.
TAGS_DDL = """
CREATE TABLE IF NOT EXISTS chat_tags (
    chat_jid TEXT NOT NULL,
    tag TEXT NOT NULL,
    PRIMARY KEY (chat_jid, tag)
);
CREATE INDEX IF NOT EXISTS idx_chat_tags_tag ON chat_tags(tag);
"""

DDL = """
CREATE TABLE IF NOT EXISTS chats (
    jid TEXT PRIMARY KEY,
    name TEXT,
    session_type INTEGER,
    is_group INTEGER,
    archived INTEGER,
    last_message_ts INTEGER
);
CREATE TABLE IF NOT EXISTS contacts (
    jid TEXT PRIMARY KEY,
    name TEXT
);
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
""" + MESSAGES_DDL + FTS_DDL + TAGS_DDL


def store_path(store_root: Path, user: str) -> Path:
    return store_root / "users" / user / "whatsapp.db"


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """WAL so a reader (the app, or a Cowork query) never blocks on the long
    first-sync writer. A generous busy timeout, so residual contention waits
    instead of raising 'database is locked'. secure_delete, so deleted rows
    are zeroed on disk rather than left in free pages. Without it, a chat
    purged by selective sync stayed readable in the very file attached to
    Claude (ADR 0008)."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA secure_delete=ON")


def scrub(conn: sqlite3.Connection) -> bool:
    """Make rows deleted from this store unrecoverable from its files. Call
    after a purge, with no transaction open (it commits first).

    Deleting rows is not enough on its own. FTS5 keeps a deleted document's
    tokens in older index segments until they are merged ('optimize'). Freed
    pages keep their old bytes unless secure_delete zeroed them, and VACUUM
    rewrites the file with no free pages at all. The WAL can still hold page
    images until it is checkpointed and truncated. All four steps are needed
    for "excluded chats leave no trace in the attached folder" to be true
    (ADR 0008).

    Returns False if a concurrent reader (Cowork mid-query, say) kept part of
    it from finishing. Callers set sync_state 'scrub_pending' first, so the
    next sync retries; it is always safe to rerun."""
    conn.commit()
    try:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("INSERT INTO messages_fts(messages_fts) "
                     "VALUES('optimize')")
        conn.commit()
        conn.execute("VACUUM")
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.OperationalError:
        return False
    if busy:
        return False
    set_state(conn, "scrub_pending", "0")
    conn.commit()
    return True


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Open a store read-only with the same busy-timeout discipline as the
    writer. Used by status, export and the app's dashboard."""
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Rebuild `messages` with the direction-aware primary key, then bump the
    schema version -- all in ONE transaction.

    v1's key (chat_jid, stanza_id) is strictly broader than v2's
    (chat_jid, stanza_id, is_from_me), so every existing row is already
    unique under the new key -- the copy cannot collide. Messages that v1
    already overwrote are gone; a later `sync --full` re-ingests them.

    The schema DDL is pinned inline here (not shared with the live DDL) so a
    future schema change can't retroactively alter what "v2" means. Atomicity
    matters: a crash anywhere below rolls the whole thing back and leaves the
    v1 store exactly as it was, so re-opening simply retries the migration --
    no half-migrated, unrecoverable state. (SQLite DDL is transactional;
    isolation_level=None hands us manual BEGIN/COMMIT control so Python's
    legacy auto-commit-before-DDL does not break the atomicity.)
    """
    old_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN")
        # Defensive: a messages_v1 can only exist if a prior migration was
        # interrupted -- but that never commits (this is atomic), so it should
        # never be here. Dropping it is safe because the live data is always
        # in `messages` at the start of a fresh, atomic attempt.
        conn.execute("DROP TABLE IF EXISTS messages_v1")
        conn.execute("DROP TRIGGER IF EXISTS messages_ai")
        conn.execute("DROP TRIGGER IF EXISTS messages_ad")
        conn.execute("DROP TRIGGER IF EXISTS messages_au")
        conn.execute("DROP TABLE IF EXISTS messages_fts")
        # Index names are database-global; if left on the renamed table they
        # would block CREATE and then vanish with it. Drop explicitly.
        conn.execute("DROP INDEX IF EXISTS idx_messages_ts")
        conn.execute("DROP INDEX IF EXISTS idx_messages_chat_ts")
        conn.execute("ALTER TABLE messages RENAME TO messages_v1")
        conn.execute("""
            CREATE TABLE messages (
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
                PRIMARY KEY (chat_jid, stanza_id, is_from_me)
            )""")
        conn.execute("CREATE INDEX idx_messages_ts ON messages(ts)")
        conn.execute("CREATE INDEX idx_messages_chat_ts "
                     "ON messages(chat_jid, ts)")
        conn.execute("""
            INSERT INTO messages
                (stanza_id, chat_jid, src_pk, sender_jid, sender_name,
                 is_from_me, ts, message_type, text, media_path, media_size)
            SELECT
                stanza_id, chat_jid, src_pk, sender_jid, sender_name,
                is_from_me, ts, message_type, text, media_path, media_size
            FROM messages_v1""")
        conn.execute("DROP TABLE messages_v1")
        conn.execute("CREATE VIRTUAL TABLE messages_fts USING fts5("
                     "text, content='messages', content_rowid='rowid')")
        conn.execute("""
            CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, text)
                VALUES (new.rowid, new.text);
            END""")
        conn.execute("""
            CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                VALUES ('delete', old.rowid, old.text);
            END""")
        conn.execute("""
            CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                VALUES ('delete', old.rowid, old.text);
                INSERT INTO messages_fts(rowid, text)
                VALUES (new.rowid, new.text);
            END""")
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        conn.execute("INSERT INTO sync_state(key, value) VALUES('schema_version'"
                     ", '2') ON CONFLICT(key) DO UPDATE SET value='2'")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.isolation_level = old_iso


def migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """Add the user chat-tags table, then bump the version -- in ONE
    transaction.

    Purely additive: creating an empty table can't touch or lose any existing
    row, and the whole thing is atomic (a crash rolls back to a clean v2 store
    that simply retries). The DDL is pinned inline here rather than reusing
    TAGS_DDL so a future schema change to that constant can't retroactively
    alter what "v3" meant. Individual execute() calls (not executescript,
    which would COMMIT the manual transaction out from under us) preserve
    atomicity."""
    old_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_tags (
                chat_jid TEXT NOT NULL,
                tag TEXT NOT NULL,
                PRIMARY KEY (chat_jid, tag)
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_tags_tag "
                     "ON chat_tags(tag)")
        conn.execute("INSERT INTO sync_state(key, value) "
                     "VALUES('schema_version', '3') "
                     "ON CONFLICT(key) DO UPDATE SET value='3'")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.isolation_level = old_iso


def migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Add the reply columns, ask for one full re-read, bump the version --
    in ONE transaction.

    Additive: ALTER TABLE ADD COLUMN keeps every row and leaves the new
    columns NULL. The FTS index and its triggers only read `text`, so they
    are untouched. 'reread_pending' makes the next sync re-read the whole
    backup once (an upsert, never a duplicate) so captions and replies reach
    the messages archived before v4."""
    old_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN")
        have = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
        for col in ("reply_to", "reply_to_sender"):
            if col not in have:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
        conn.execute("INSERT INTO sync_state(key, value) "
                     "VALUES('reread_pending', '1') "
                     "ON CONFLICT(key) DO UPDATE SET value='1'")
        conn.execute("INSERT INTO sync_state(key, value) "
                     "VALUES('schema_version', '4') "
                     "ON CONFLICT(key) DO UPDATE SET value='4'")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.isolation_level = old_iso


# key = schema_version to migrate FROM; each migration bumps to the next. The
# open_store loop chains them (v1 store -> v2 -> v3 -> v4 in one open).
_MIGRATIONS = {"1": migrate_v1_to_v2, "2": migrate_v2_to_v3,
               "3": migrate_v3_to_v4}


def open_store(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) a master store, apply pragmas, and bring the
    schema up to SCHEMA_VERSION, migrating in place if it is older."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    _apply_pragmas(conn)

    is_new = conn.execute(
        "SELECT count(*) FROM sqlite_master "
        "WHERE type='table' AND name='sync_state'").fetchone()[0] == 0
    if is_new:
        # Fresh store: create everything at the current version. (Never run the
        # current DDL over an OLDER store -- that would build v-current tables
        # before the migration and mask the real state.)
        conn.executescript(DDL)
        conn.execute(
            "INSERT INTO sync_state(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,))
        conn.commit()
        return conn

    existing = get_state(conn, "schema_version") or "1"
    while existing != SCHEMA_VERSION:
        migrate = _MIGRATIONS.get(existing)
        if migrate is None:
            conn.close()
            raise RuntimeError(
                f"Master store at {path} has schema_version={existing!r}, this "
                f"code expects {SCHEMA_VERSION!r} and has no migration from "
                f"{existing!r}. Refusing to touch it.")
        try:
            migrate(conn)  # atomic: rebuilds schema and bumps the version
        except Exception:
            conn.close()
            raise
        existing = get_state(conn, "schema_version")
    return conn


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM sync_state WHERE key=?",
                       (key,)).fetchone()
    return row[0] if row else None


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO sync_state(key, value) VALUES(?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


# --------------------------------------------------------------------------
# chat tags (user labels; written by the app, read by the query engine)
# --------------------------------------------------------------------------

def list_chats_with_tags(conn: sqlite3.Connection) -> list[dict]:
    """Every individual/group chat with its message count and the user's tags,
    most-recent first. One pass (LEFT JOIN + GROUP BY), so it stays fast even
    with a thousand-plus chats. Drives the app's tagging UI."""
    rows = conn.execute("""
        SELECT c.jid, c.name, c.is_group, c.last_message_ts,
               count(m.rowid)
        FROM chats c
        LEFT JOIN messages m ON m.chat_jid = c.jid
        WHERE c.session_type IN (0, 1)
        GROUP BY c.jid, c.name, c.is_group, c.last_message_ts
        ORDER BY c.last_message_ts IS NULL, c.last_message_ts DESC""").fetchall()
    tagmap: dict[str, list[str]] = {}
    for jid, tag in conn.execute("SELECT chat_jid, tag FROM chat_tags"):
        tagmap.setdefault(jid, []).append(tag)
    return [{"chat_jid": r[0], "name": r[1] or r[0], "is_group": bool(r[2]),
             "last_message_ts": r[3], "message_count": r[4],
             "tags": sorted(tagmap.get(r[0], []))} for r in rows]


def other_session_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    """(chats, messages) that list_chats_with_tags leaves out: status
    updates, channels and broadcast lists."""
    return conn.execute(
        "SELECT count(DISTINCT c.jid), count(m.rowid) FROM chats c "
        "LEFT JOIN messages m ON m.chat_jid = c.jid WHERE "
        "c.session_type IS NULL OR c.session_type NOT IN (0, 1)").fetchone()


def add_chat_tag(conn: sqlite3.Connection, chat_jid: str, tag: str) -> None:
    conn.execute("INSERT OR IGNORE INTO chat_tags(chat_jid, tag) VALUES(?, ?)",
                 (chat_jid, tag))
    conn.commit()


def remove_chat_tag(conn: sqlite3.Connection, chat_jid: str, tag: str) -> None:
    conn.execute("DELETE FROM chat_tags WHERE chat_jid=? AND tag=?",
                 (chat_jid, tag))
    conn.commit()
