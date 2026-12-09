"""Tests for sync (parsing/upsert) and export (windowing) against a
synthetic ChatStorage.sqlite with the real WhatsApp column layout."""

import datetime
import plistlib
import shutil
import sqlite3
import time

import pytest

from whatsapp_recall.export import ExportError, parse_window, run_export
from whatsapp_recall.store import get_state, open_store, set_state, store_path
from whatsapp_recall.sync import (
    APPLE_EPOCH_OFFSET,
    SyncError,
    assert_source_schema,
    build_name_maps,
    run_sync,
    sync_chats,
    sync_contacts,
    sync_messages,
)

NOW_UNIX = int(time.time())


def cd(ts_unix):
    """Unix seconds -> Core Data seconds."""
    return ts_unix - APPLE_EPOCH_OFFSET


def make_source(path):
    """Synthetic ChatStorage with the columns sync actually reads."""
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE ZWACHATSESSION (
        Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT,
        ZSESSIONTYPE INTEGER, ZARCHIVED INTEGER, ZLASTMESSAGEDATE REAL);
    CREATE TABLE ZWAMESSAGE (
        Z_PK INTEGER PRIMARY KEY, ZSTANZAID TEXT, ZCHATSESSION INTEGER,
        ZGROUPMEMBER INTEGER, ZMEDIAITEM INTEGER, ZISFROMME INTEGER,
        ZFROMJID TEXT, ZPUSHNAME TEXT, ZTEXT TEXT, ZMESSAGEDATE REAL,
        ZMESSAGETYPE INTEGER);
    CREATE TABLE ZWAGROUPMEMBER (
        Z_PK INTEGER PRIMARY KEY, ZMEMBERJID TEXT, ZCONTACTNAME TEXT,
        ZFIRSTNAME TEXT);
    CREATE TABLE ZWAPROFILEPUSHNAME (
        Z_PK INTEGER PRIMARY KEY, ZJID TEXT, ZPUSHNAME TEXT);
    CREATE TABLE ZWAMEDIAITEM (
        Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZFILESIZE INTEGER);
    """)
    # Chats: 1 = 1:1 with Alex, 2 = group, 3 = status (excluded from export)
    conn.executemany(
        "INSERT INTO ZWACHATSESSION VALUES (?,?,?,?,?,?)", [
            (1, "15551234567@s.whatsapp.net", "Alex", 0, 0, cd(NOW_UNIX)),
            (2, "1203630-163@g.us", "Deal Group", 1, 0, cd(NOW_UNIX)),
            (3, "status@broadcast", None, 3, 0, cd(NOW_UNIX)),
        ])
    conn.executemany(
        "INSERT INTO ZWAGROUPMEMBER VALUES (?,?,?,?)", [
            (10, "15559876543@s.whatsapp.net", "Sam", None),
        ])
    conn.executemany(
        "INSERT INTO ZWAPROFILEPUSHNAME VALUES (?,?,?)", [
            (1, "15550001111@s.whatsapp.net", "Push-Only Person"),
        ])
    conn.executemany(
        "INSERT INTO ZWAMEDIAITEM VALUES (?,?,?)", [
            (50, "Message/Media/x/photo.jpg", 12345),
        ])
    old = NOW_UNIX - 200 * 86400  # outside a 90d window
    new = NOW_UNIX - 1 * 86400    # inside
    conn.executemany(
        "INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            # pk, stanza, chat, gm, media, fromme, fromjid, push, text, date, type
            (101, "st-101", 1, None, None, 0, "15551234567@s.whatsapp.net",
             None, "old message about the lake house", cd(old), 0),
            (102, "st-102", 1, None, None, 1, None, None,
             "my old reply", cd(old), 0),
            (103, "st-103", 1, None, None, 0, "15551234567@s.whatsapp.net",
             None, "recent question about the deal", cd(new), 0),
            (104, "st-104", 2, 10, None, 0, "15559876543@s.whatsapp.net",
             "yech-push", "group update from Sam", cd(new), 0),
            (105, "st-105", 2, None, 50, 0, "15550001111@s.whatsapp.net",
             "Push-Only Person", None, cd(new), 1),  # media, no text
            (106, "st-106", 3, None, None, 0, None, None,
             "a status post", cd(new), 0),
            (107, None, 1, None, None, 1, None, None,
             "no stanza id edge case", cd(new), 0),
        ])
    conn.commit()
    conn.close()


def do_sync(src_path, store_root, user="tester"):
    src = sqlite3.connect(f"file:{src_path.as_posix()}?mode=ro", uri=True)
    dst = open_store(store_path(store_root, user))
    try:
        assert_source_schema(src)
        high_water = int(get_state(dst, "high_water_pk") or 0)
        partner, push = build_name_maps(src)
        chats_n = sync_chats(src, dst)
        upserted, skipped, new_hw, per_chat, _still = sync_messages(
            src, dst, high_water, partner, push)
        sync_contacts(dst, partner, push)
        set_state(dst, "high_water_pk", str(new_hw))
        set_state(dst, "last_sync_at",
                  datetime.datetime.now(datetime.timezone.utc).isoformat())
        dst.commit()
        return chats_n, upserted, skipped, new_hw, dst
    finally:
        src.close()
        dst.close()


def test_full_sync_counts_and_names(tmp_path):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    chats_n, upserted, skipped, new_hw, _ = do_sync(src_path, tmp_path / "store")

    assert chats_n == 3
    assert upserted == 7
    assert skipped == 0
    assert new_hw == 107

    db = sqlite3.connect(store_path(tmp_path / "store", "tester"))
    # 1:1 incoming message gets the partner name:
    name = db.execute("SELECT sender_name FROM messages WHERE stanza_id='st-103'").fetchone()[0]
    assert name == "Alex"
    # Group sender resolved via ZWAGROUPMEMBER:
    name = db.execute("SELECT sender_name FROM messages WHERE stanza_id='st-104'").fetchone()[0]
    assert name == "Sam"
    # No group-member row -> falls through to push-name map:
    name = db.execute("SELECT sender_name FROM messages WHERE stanza_id='st-105'").fetchone()[0]
    assert name == "Push-Only Person"
    # NULL stanza id gets a synthetic one:
    assert db.execute("SELECT count(*) FROM messages WHERE stanza_id='pk:107'").fetchone()[0] == 1
    # FTS works through the triggers:
    hits = db.execute("SELECT count(*) FROM messages_fts WHERE messages_fts "
                      "MATCH 'the lake house'").fetchone()[0]
    assert hits == 1
    db.close()


def test_incremental_sync_only_new_rows(tmp_path):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    do_sync(src_path, tmp_path / "store")

    src = sqlite3.connect(src_path)
    src.execute("INSERT INTO ZWAMESSAGE VALUES (200, 'st-200', 1, NULL, NULL, "
                "0, '15551234567@s.whatsapp.net', NULL, 'brand new', ?, 0)",
                (cd(NOW_UNIX),))
    src.commit()
    src.close()

    _, upserted, _, new_hw, _ = do_sync(src_path, tmp_path / "store")
    assert upserted == 1          # only the new row
    assert new_hw == 200

    db = sqlite3.connect(store_path(tmp_path / "store", "tester"))
    assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 8
    db.close()


def test_schema_drift_fails_loudly(tmp_path):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    src = sqlite3.connect(src_path)
    src.execute("ALTER TABLE ZWAMESSAGE DROP COLUMN ZSTANZAID")
    src.commit()
    with pytest.raises(SyncError, match="ZSTANZAID"):
        assert_source_schema(src)
    src.close()


def test_parse_window():
    assert parse_window("90d") == 90
    assert parse_window("12w") == 84
    assert parse_window("6m") == 180
    assert parse_window("1y") == 365
    assert parse_window("all") is None
    assert parse_window(" ALL ") is None
    with pytest.raises(ExportError):
        parse_window("ninety days")


def read_csv(path):
    import csv as _csv
    with open(path, encoding="utf-8", newline="") as f:
        return list(_csv.DictReader(f))


def test_export_window_and_filters(tmp_path):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    do_sync(src_path, tmp_path / "store")

    report = run_export(tmp_path / "store", tmp_path / "exports", "tester", "90d")

    rows = read_csv(report.export_file)
    texts = {r["message"] for r in rows}
    chats = {r["chat"] for r in rows}
    senders = {r["sender"] for r in rows}

    # Status chat (session_type 3) excluded; both real chats present by name:
    assert "Alex" in chats
    assert "Deal Group" in chats
    # Old messages (200d ago) excluded, status message excluded:
    assert "old message about the lake house" not in texts
    assert "a status post" not in texts
    assert "recent question about the deal" in texts
    # Media row becomes a placeholder:
    assert "[media]" in texts
    # is_from_me rows show "Me" as sender:
    assert "Me" in senders
    # Report fields:
    assert report.window == "90d"
    assert report.chats == 2


def test_export_all_window_includes_full_history(tmp_path):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    do_sync(src_path, tmp_path / "store")

    report = run_export(tmp_path / "store", tmp_path / "exports", "tester", "all")

    rows = read_csv(report.export_file)
    texts = {r["message"] for r in rows}
    # The 200-day-old message is in; status chat still excluded:
    assert "old message about the lake house" in texts
    assert "a status post" not in texts
    assert report.window == "all"
    assert report.cutoff_utc == "beginning of history"


def test_export_without_store_fails(tmp_path):
    with pytest.raises(ExportError, match="Run sync first"):
        run_export(tmp_path / "store", tmp_path / "exports", "ghost", "90d")


# --------------------------------------------------------------------------
# Backup fixture: a minimal *unencrypted* iPhone backup dir that run_sync can
# extract from, so the orchestration (not a reimplementation) is under test.
# --------------------------------------------------------------------------

WHATSAPP_DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"


def make_backup(backup_dir, chatstorage_src, file_id="a1b2c3d4e5f60718"):
    backup_dir.mkdir(parents=True, exist_ok=True)
    with (backup_dir / "Manifest.plist").open("wb") as f:
        plistlib.dump({"IsEncrypted": False}, f)
    with (backup_dir / "Status.plist").open("wb") as f:
        plistlib.dump({"SnapshotState": "finished", "BackupState": "new",
                       "Date": datetime.datetime(2026, 6, 1)}, f)
    man = sqlite3.connect(backup_dir / "Manifest.db")
    man.execute("CREATE TABLE IF NOT EXISTS Files (fileID TEXT, domain TEXT, "
                "relativePath TEXT, flags INTEGER, file BLOB)")
    man.execute("DELETE FROM Files")
    man.execute("INSERT INTO Files (fileID, domain, relativePath, flags) "
                "VALUES (?,?,?,1)", (file_id, WHATSAPP_DOMAIN,
                                     "ChatStorage.sqlite"))
    man.commit()
    man.close()
    shard = backup_dir / file_id[:2] / file_id
    shard.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(chatstorage_src, shard)


def no_pass():
    raise AssertionError("passphrase should not be requested for unencrypted")


def test_run_sync_full_then_incremental_end_to_end(tmp_path):
    """Drive run_sync itself (extraction + orchestration), not do_sync."""
    cs = tmp_path / "cs.sqlite"
    make_source(cs)
    backup = tmp_path / "00008101-DEVICEA"
    make_backup(backup, cs)
    store = tmp_path / "store"

    r1 = run_sync(backup, store, "tester", no_pass)
    assert r1.full_sync is True
    assert r1.messages_upserted == 7
    assert r1.reset_reason is None

    # A later backup of the SAME device with one more message -> incremental.
    src = sqlite3.connect(cs)
    src.execute("INSERT INTO ZWAMESSAGE VALUES (108,'st-108',1,NULL,NULL,1,"
                "NULL,NULL,'a newer message',?,0)", (cd(NOW_UNIX),))
    src.commit()
    src.close()
    make_backup(backup, cs)  # rewrite the shard in place

    r2 = run_sync(backup, store, "tester", no_pass)
    assert r2.full_sync is False
    assert r2.messages_upserted == 1
    assert r2.reset_reason is None


def test_reset_detected_on_new_device_udid(tmp_path):
    """New phone (different backup UDID) whose Z_PKs restart low must trigger
    a full re-sync, not silently sync zero messages."""
    store = tmp_path / "store"
    cs_a = tmp_path / "csA.sqlite"
    make_source(cs_a)
    make_backup(tmp_path / "00008101-DEVICEA", cs_a)
    run_sync(tmp_path / "00008101-DEVICEA", store, "tester", no_pass)

    # New device: fresh ChatStorage with a low-Z_PK message the old mark
    # (107) would have filtered out.
    cs_b = tmp_path / "csB.sqlite"
    make_source(cs_b)
    src = sqlite3.connect(cs_b)
    src.execute("INSERT INTO ZWAMESSAGE VALUES (50,'st-newphone',1,NULL,NULL,"
                "1,NULL,NULL,'from the new phone',?,0)", (cd(NOW_UNIX),))
    src.commit()
    src.close()
    make_backup(tmp_path / "00008101-DEVICEB", cs_b)

    r = run_sync(tmp_path / "00008101-DEVICEB", store, "tester", no_pass)
    assert r.full_sync is True
    assert r.reset_reason and "backup source changed" in r.reset_reason

    db = sqlite3.connect(store_path(store, "tester"))
    assert db.execute("SELECT count(*) FROM messages WHERE "
                      "stanza_id='st-newphone'").fetchone()[0] == 1
    db.close()


def test_reset_detected_on_pk_regression_same_udid(tmp_path):
    """Same device name but a regenerated DB (reinstall/restore) whose max
    Z_PK is below the stored mark must also force a full re-sync."""
    store = tmp_path / "store"
    cs_a = tmp_path / "csA.sqlite"
    make_source(cs_a)
    make_backup(tmp_path / "one" / "00008101-SAME", cs_a)
    run_sync(tmp_path / "one" / "00008101-SAME", store, "tester", no_pass)

    # Regenerated ChatStorage: only 3 messages, max Z_PK 3 << stored 107.
    cs_b = tmp_path / "csB.sqlite"
    make_source(cs_b)
    src = sqlite3.connect(cs_b)
    src.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK > 3")
    src.execute("UPDATE ZWAMESSAGE SET ZTEXT='rebuilt db message' WHERE Z_PK=1")
    src.commit()
    src.close()
    make_backup(tmp_path / "two" / "00008101-SAME", cs_b)

    r = run_sync(tmp_path / "two" / "00008101-SAME", store, "tester", no_pass)
    assert r.full_sync is True
    assert r.reset_reason and "regenerated" in r.reset_reason


def test_outgoing_and_incoming_same_stanza_both_kept(tmp_path):
    """WhatsApp message identity includes direction: an outgoing and incoming
    message sharing a stanza id in one chat must not overwrite each other."""
    cs = tmp_path / "cs.sqlite"
    make_source(cs)
    src = sqlite3.connect(cs)
    src.executemany(
        "INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            (300, "dup", 1, None, None, 0, "15551234567@s.whatsapp.net",
             None, "what you said", cd(NOW_UNIX), 0),
            (301, "dup", 1, None, None, 1, None, None,
             "what I said", cd(NOW_UNIX), 0),
        ])
    src.commit()
    src.close()

    do_sync(cs, tmp_path / "store")
    db = sqlite3.connect(store_path(tmp_path / "store", "tester"))
    rows = db.execute(
        "SELECT is_from_me, text FROM messages WHERE stanza_id='dup' "
        "AND chat_jid='15551234567@s.whatsapp.net' ORDER BY is_from_me"
    ).fetchall()
    db.close()
    assert rows == [(0, "what you said"), (1, "what I said")]


def test_orphan_row_retried_when_chat_session_appears(tmp_path):
    """A message skipped because its chat session was missing must be retried
    on a later sync (and not lost even though the high-water mark advanced)."""
    store = tmp_path / "store"
    cs = tmp_path / "cs.sqlite"
    make_source(cs)
    # pk 500 points at chat session 99 which does not exist yet -> orphan.
    src = sqlite3.connect(cs)
    src.execute("INSERT INTO ZWAMESSAGE VALUES (500,'st-orphan',99,NULL,NULL,"
                "0,'15551234567@s.whatsapp.net',NULL,'orphaned msg',?,0)",
                (cd(NOW_UNIX),))
    src.commit()
    src.close()
    make_backup(tmp_path / "00008101-DEVICEA", cs)

    r1 = run_sync(tmp_path / "00008101-DEVICEA", store, "tester", no_pass)
    assert r1.messages_skipped_no_chat == 1
    assert r1.pending_retry == 1
    db = sqlite3.connect(store_path(store, "tester"))
    assert db.execute("SELECT count(*) FROM messages WHERE "
                      "stanza_id='st-orphan'").fetchone()[0] == 0
    db.close()

    # The missing session now exists (same device, same max pk -> incremental).
    src = sqlite3.connect(cs)
    src.execute("INSERT INTO ZWACHATSESSION VALUES "
                "(99,'99999@s.whatsapp.net','Late Chat',0,0,?)", (cd(NOW_UNIX),))
    src.commit()
    src.close()
    make_backup(tmp_path / "00008101-DEVICEA", cs)

    r2 = run_sync(tmp_path / "00008101-DEVICEA", store, "tester", no_pass)
    assert r2.reset_reason is None          # not mistaken for a reset
    assert r2.pending_retry == 0
    db = sqlite3.connect(store_path(store, "tester"))
    assert db.execute("SELECT count(*) FROM messages WHERE "
                      "stanza_id='st-orphan'").fetchone()[0] == 1
    db.close()


def test_export_all_includes_null_timestamp_messages(tmp_path):
    """Messages with no timestamp must still appear in the 'all' export
    (an `m.ts >= 0` filter silently dropped them)."""
    cs = tmp_path / "cs.sqlite"
    make_source(cs)
    src = sqlite3.connect(cs)
    src.execute("INSERT INTO ZWAMESSAGE VALUES (400,'st-nodate',1,NULL,NULL,"
                "1,NULL,NULL,'message with no date',NULL,0)")
    src.commit()
    src.close()
    do_sync(cs, tmp_path / "store")

    report = run_export(tmp_path / "store", tmp_path / "exports", "tester",
                        "all")
    rows = read_csv(report.export_file)
    match = [r for r in rows if r["message"] == "message with no date"]
    assert len(match) == 1
    dt_col = next(k for k in match[0] if k.startswith("datetime"))
    assert match[0][dt_col] == ""   # blank, not a crash


def test_migration_v1_to_v2_preserves_data_and_rekeys(tmp_path):
    """Opening a v1 store migrates it: data preserved, FTS rebuilt, and the
    direction-aware key active so same-stanza opposite-direction rows coexist."""
    path = store_path(tmp_path / "store", "tester")
    path.parent.mkdir(parents=True, exist_ok=True)
    v1 = sqlite3.connect(path)
    v1.executescript("""
        CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT,
            session_type INTEGER, is_group INTEGER, archived INTEGER,
            last_message_ts INTEGER);
        CREATE TABLE contacts (jid TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE sync_state (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE messages (
            stanza_id TEXT NOT NULL, chat_jid TEXT NOT NULL, src_pk INTEGER,
            sender_jid TEXT, sender_name TEXT, is_from_me INTEGER, ts INTEGER,
            message_type INTEGER, text TEXT, media_path TEXT, media_size INTEGER,
            PRIMARY KEY (chat_jid, stanza_id));
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            text, content='messages', content_rowid='rowid');
        CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
        END;
        CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, text)
            VALUES ('delete', old.rowid, old.text);
        END;
        CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, text)
            VALUES ('delete', old.rowid, old.text);
            INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
        END;
        INSERT INTO sync_state VALUES ('schema_version', '1');
    """)
    v1.execute("INSERT INTO messages (stanza_id, chat_jid, is_from_me, text) "
               "VALUES ('m1','c1',0,'hello lakeside')")
    v1.execute("INSERT INTO messages (stanza_id, chat_jid, is_from_me, text) "
               "VALUES ('m2','c1',1,'a reply')")
    v1.commit()
    v1.close()

    conn = open_store(path)
    try:
        # Opening a v1 store now chains all the way to the current version
        # (v1 -> v2 rekey -> v3 chat_tags) in one open.
        assert get_state(conn, "schema_version") == "4"
        assert conn.execute("SELECT count(*) FROM chat_tags").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        # Secondary indexes must survive the rebuild (they don't automatically:
        # index names are database-global, so the migration must recreate them).
        idx = {r[1] for r in conn.execute("PRAGMA index_list(messages)")}
        assert "idx_messages_ts" in idx
        assert "idx_messages_chat_ts" in idx
        # FTS was dropped and rebuilt on the new rowids:
        assert conn.execute("SELECT count(*) FROM messages_fts WHERE "
                            "messages_fts MATCH 'lakeside'").fetchone()[0] == 1
        # New composite key: same (chat, stanza), other direction, coexists.
        conn.execute("INSERT INTO messages (stanza_id, chat_jid, is_from_me, "
                     "text) VALUES ('m1','c1',1,'my duplicate')")
        conn.commit()
        assert conn.execute("SELECT count(*) FROM messages WHERE chat_jid='c1' "
                            "AND stanza_id='m1'").fetchone()[0] == 2
    finally:
        conn.close()


# ---------- export robustness ----------

def _export_store(store_root, ts, text, user="tester"):
    conn = open_store(store_path(store_root, user))
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('A@s','Al',0,0,0,10)")
    conn.execute("INSERT INTO messages(stanza_id,chat_jid,is_from_me,ts,text) "
                 "VALUES('s1','A@s',0,?,?)", (ts, text))
    conn.commit()
    conn.close()


def test_export_tolerates_out_of_range_timestamp(tmp_path):
    """WhatsApp/Core Data occasionally stores an implausible date; on Windows
    fromtimestamp raises OSError/OverflowError. One bad row must not abort the
    whole export — it just gets a blank datetime."""
    store_root = tmp_path / "store"
    _export_store(store_root, 99_999_999_999_999, "still here")
    report = run_export(store_root, tmp_path / "exports", "tester", "all")
    assert report.messages == 1
    import csv as _csv
    with (tmp_path / "exports" / "tester" / "whatsapp-recent.csv").open(
            encoding="utf-8") as f:
        rows = list(_csv.reader(f))
    assert rows[1][0] == ""            # datetime blanked, not a crash
    assert rows[1][3] == "still here"


def test_export_neutralizes_csv_formula_injection(tmp_path):
    """A message beginning with '=' must not be a live formula when the CSV is
    opened in Excel/Sheets."""
    store_root = tmp_path / "store"
    _export_store(store_root, NOW_UNIX, "=cmd|'/c calc'!A1")
    run_export(store_root, tmp_path / "exports", "tester", "all")
    import csv as _csv
    with (tmp_path / "exports" / "tester" / "whatsapp-recent.csv").open(
            encoding="utf-8") as f:
        rows = list(_csv.reader(f))
    assert rows[1][3].startswith("'=")   # text-forced, formula neutralized


# ---------- Phase 20: what a sync records; local-time CSV ----------

def test_sync_records_app_mode_and_time_zone(tmp_path, monkeypatch):
    from whatsapp_recall import localtz
    monkeypatch.setattr(localtz, "iana_name", lambda: "America/New_York")
    cs = tmp_path / "cs.sqlite"
    make_source(cs)
    make_backup(tmp_path / "00008101-DEVICEA", cs)
    run_sync(tmp_path / "00008101-DEVICEA", tmp_path / "store", "tester",
             no_pass)
    conn = open_store(store_path(tmp_path / "store", "tester"))
    try:
        assert get_state(conn, "source_app") == "whatsapp"
        assert get_state(conn, "import_mode") == "all"
        assert get_state(conn, "tz_name") == "America/New_York"
        int(get_state(conn, "tz_offset_minutes"))   # an integer
    finally:
        conn.close()


def test_csv_is_in_local_time_and_names_the_zone(tmp_path, monkeypatch):
    from whatsapp_recall import localtz
    monkeypatch.setattr(localtz, "iana_name", lambda: "America/New_York")
    ts = int(datetime.datetime(2026, 7, 2, 3, 30,
                               tzinfo=datetime.timezone.utc).timestamp())
    _export_store(tmp_path / "store", ts, "late evening")
    report = run_export(tmp_path / "store", tmp_path / "exports", "tester",
                        "all")
    assert report.timezone == "America/New_York"
    rows = read_csv(report.export_file)
    assert list(rows[0])[0] == "datetime (America/New_York)"
    assert rows[0]["datetime (America/New_York)"] == "2026-07-01 23:30"
