"""Extraction from the backup (verify.materialize_chatstorage) — the two
Phase 20 fixes, driven through a real unencrypted-backup layout:

* WhatsApp **and** WhatsApp Business on one phone used to be a hard failure
  ("Multiple ChatStorage.sqlite candidates"). Now one is picked: regular
  WhatsApp by default, Business on request, and an archive sticks to its app
  (ADR 0009).
* WhatsApp's database is in WAL mode, so the newest messages can sit in
  ChatStorage.sqlite-wal. Copying only the main file missed them.
"""

import datetime
import plistlib
import shutil
import sqlite3

import pytest
from test_sync_export import make_source, no_pass

from whatsapp_recall.store import get_state, open_store, store_path
from whatsapp_recall.sync import SyncError, run_sync
from whatsapp_recall.verify import (
    APP_BUSINESS,
    APP_WHATSAPP,
    VerifyError,
    materialize_chatstorage,
)

WA = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
SMB = "AppDomainGroup-group.net.whatsapp.WhatsAppSMB.shared"


def make_backup(backup_dir, files):
    """files: [(file_id, domain, relativePath, source path)]."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    with (backup_dir / "Manifest.plist").open("wb") as f:
        plistlib.dump({"IsEncrypted": False}, f)
    with (backup_dir / "Status.plist").open("wb") as f:
        plistlib.dump({"SnapshotState": "finished", "BackupState": "new",
                       "Date": datetime.datetime(2026, 10, 1)}, f)
    man = sqlite3.connect(backup_dir / "Manifest.db")
    man.execute("CREATE TABLE IF NOT EXISTS Files (fileID TEXT, domain TEXT, "
                "relativePath TEXT, flags INTEGER, file BLOB)")
    man.execute("DELETE FROM Files")
    for file_id, domain, rel, src in files:
        man.execute("INSERT INTO Files (fileID, domain, relativePath, flags) "
                    "VALUES (?,?,?,1)", (file_id, domain, rel))
        shard = backup_dir / file_id[:2] / file_id
        shard.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, shard)
    man.commit()
    man.close()


def business_source(path):
    """A ChatStorage whose only chat is clearly the Business one."""
    make_source(path)
    src = sqlite3.connect(path)
    src.execute("UPDATE ZWACHATSESSION SET ZPARTNERNAME='Customer Co' "
                "WHERE Z_PK=1")
    src.commit()
    src.close()


def chat_names(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute(
            "SELECT ZPARTNERNAME FROM ZWACHATSESSION WHERE ZSESSIONTYPE=0")}
    finally:
        conn.close()


# ---------- WhatsApp vs WhatsApp Business ----------

def test_both_apps_auto_picks_regular_whatsapp(tmp_path):
    wa, smb = tmp_path / "wa.sqlite", tmp_path / "smb.sqlite"
    make_source(wa)
    business_source(smb)
    backup = tmp_path / "00008101-BOTH"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", wa),
                         ("bb22", SMB, "ChatStorage.sqlite", smb)])
    out = tmp_path / "out.sqlite"
    r = materialize_chatstorage(backup, no_pass, out)
    assert r.whatsapp_app == APP_WHATSAPP
    assert r.available_apps == [APP_BUSINESS, APP_WHATSAPP]
    assert chat_names(out) == {"Alex"}


def test_business_on_request(tmp_path):
    wa, smb = tmp_path / "wa.sqlite", tmp_path / "smb.sqlite"
    make_source(wa)
    business_source(smb)
    backup = tmp_path / "00008101-BOTH"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", wa),
                         ("bb22", SMB, "ChatStorage.sqlite", smb)])
    out = tmp_path / "out.sqlite"
    r = materialize_chatstorage(backup, no_pass, out, APP_BUSINESS)
    assert r.whatsapp_app == APP_BUSINESS
    assert chat_names(out) == {"Customer Co"}


def test_business_only_phone_auto_picks_business(tmp_path):
    smb = tmp_path / "smb.sqlite"
    business_source(smb)
    backup = tmp_path / "00008101-SMB"
    make_backup(backup, [("bb22", SMB, "ChatStorage.sqlite", smb)])
    r = materialize_chatstorage(backup, no_pass, tmp_path / "out.sqlite")
    assert r.whatsapp_app == APP_BUSINESS


def test_missing_requested_app_fails_clearly(tmp_path):
    wa = tmp_path / "wa.sqlite"
    make_source(wa)
    backup = tmp_path / "00008101-WA"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", wa)])
    with pytest.raises(VerifyError, match="no WhatsApp Business chats"):
        materialize_chatstorage(backup, no_pass, tmp_path / "o.sqlite",
                                APP_BUSINESS)


def test_two_candidates_for_the_same_app_still_refuse(tmp_path):
    wa = tmp_path / "wa.sqlite"
    make_source(wa)
    backup = tmp_path / "00008101-DUP"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", wa),
                         ("cc33", WA, "Backup/ChatStorage.sqlite", wa)])
    with pytest.raises(VerifyError, match="Refusing to pick one silently"):
        materialize_chatstorage(backup, no_pass, tmp_path / "o.sqlite")


def test_archive_sticks_to_its_app(tmp_path):
    wa, smb = tmp_path / "wa.sqlite", tmp_path / "smb.sqlite"
    make_source(wa)
    business_source(smb)
    backup = tmp_path / "00008101-BOTH"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", wa),
                         ("bb22", SMB, "ChatStorage.sqlite", smb)])
    store = tmp_path / "store"

    r = run_sync(backup, store, "work", no_pass, app=APP_BUSINESS)
    assert r.whatsapp_app == APP_BUSINESS
    # A later plain sync (the app / daily task pass no app) keeps Business.
    r2 = run_sync(backup, store, "work", no_pass)
    assert r2.whatsapp_app == APP_BUSINESS
    conn = open_store(store_path(store, "work"))
    assert get_state(conn, "source_app") == APP_BUSINESS
    assert {r[0] for r in conn.execute(
        "SELECT name FROM chats WHERE session_type=0")} == {"Customer Co"}
    conn.close()
    # Asking for the other app on this archive is refused, not merged.
    with pytest.raises(SyncError, match="One archive holds one app"):
        run_sync(backup, store, "work", no_pass, app=APP_WHATSAPP)


# ---------- the WAL ----------

def wal_source(tmp_path):
    """A ChatStorage in WAL mode whose newest message exists ONLY in the -wal
    (not yet checkpointed into the main file). Returns (main, wal) copies
    taken while the writer still has it open, the state iOS backs up."""
    live = tmp_path / "live" / "ChatStorage.sqlite"
    live.parent.mkdir()
    make_source(live)
    conn = sqlite3.connect(live)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("INSERT INTO ZWAMESSAGE VALUES (777,'st-777',1,NULL,NULL,0,"
                 "'15551234567@s.whatsapp.net',NULL,'only in the wal',"
                 "800000000,0)")
    conn.commit()
    main_copy, wal_copy = tmp_path / "main.bin", tmp_path / "wal.bin"
    shutil.copyfile(live, main_copy)
    shutil.copyfile(str(live) + "-wal", wal_copy)
    conn.close()
    return main_copy, wal_copy


def test_wal_is_folded_in_so_newest_messages_arrive(tmp_path):
    main_copy, wal_copy = wal_source(tmp_path)
    # Sanity: the main file alone really lacks the message.
    probe = tmp_path / "probe.sqlite"
    shutil.copyfile(main_copy, probe)
    c = sqlite3.connect(probe)
    assert c.execute("SELECT count(*) FROM ZWAMESSAGE WHERE Z_PK=777"
                     ).fetchone()[0] == 0
    c.close()

    backup = tmp_path / "00008101-WAL"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", main_copy),
                         ("dd44", WA, "ChatStorage.sqlite-wal", wal_copy)])
    out = tmp_path / "x" / "ChatStorage.sqlite"
    out.parent.mkdir()
    r = materialize_chatstorage(backup, no_pass, out)
    assert r.wal_bytes > 0 and r.wal_note is None
    c = sqlite3.connect(f"file:{out.as_posix()}?mode=ro", uri=True)
    assert c.execute("SELECT ZTEXT FROM ZWAMESSAGE WHERE Z_PK=777"
                     ).fetchone()[0] == "only in the wal"
    c.close()
    # One self-contained file: no -wal/-shm left beside the extracted copy.
    assert sorted(p.name for p in out.parent.iterdir()) == \
        ["ChatStorage.sqlite"]


def test_sync_imports_messages_that_were_only_in_the_wal(tmp_path):
    main_copy, wal_copy = wal_source(tmp_path)
    backup = tmp_path / "00008101-WAL"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", main_copy),
                         ("dd44", WA, "ChatStorage.sqlite-wal", wal_copy)])
    r = run_sync(backup, tmp_path / "store", "tester", no_pass)
    assert r.wal_bytes > 0
    conn = open_store(store_path(tmp_path / "store", "tester"))
    assert conn.execute("SELECT count(*) FROM messages WHERE "
                        "stanza_id='st-777'").fetchone()[0] == 1
    conn.close()


def test_listed_but_missing_wal_is_a_warning_not_a_failure(tmp_path):
    wa = tmp_path / "wa.sqlite"
    make_source(wa)
    backup = tmp_path / "00008101-NOWAL"
    make_backup(backup, [("aa11", WA, "ChatStorage.sqlite", wa)])
    man = sqlite3.connect(backup / "Manifest.db")
    man.execute("INSERT INTO Files VALUES ('ee55', ?, "
                "'ChatStorage.sqlite-wal', 1, NULL)", (WA,))
    man.commit()
    man.close()
    r = materialize_chatstorage(backup, no_pass, tmp_path / "o.sqlite")
    assert r.wal_note and "missing" in r.wal_note
