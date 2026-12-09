"""Unit tests for the verify logic that don't need a real backup.

The real Milestone 1 gate is running `verify` against the owner's actual backup;
these tests only pin down the failure diagnostics and parsing helpers.
"""

import plistlib
import sqlite3

import pytest

from whatsapp_recall.verify import (
    APPLE_EPOCH_OFFSET,
    VerifyError,
    VerifyReport,
    check_backup_dir,
    core_data_ts_to_iso,
    inspect_chatstorage,
)


def write_status_plist(backup_dir, backup_state, snapshot_state):
    with (backup_dir / "Status.plist").open("wb") as f:
        plistlib.dump({"BackupState": backup_state,
                       "SnapshotState": snapshot_state}, f)


def test_missing_dir_fails(tmp_path):
    with pytest.raises(VerifyError, match="does not exist"):
        check_backup_dir(tmp_path / "nope")


def test_in_progress_backup_fails_with_diagnosis(tmp_path):
    write_status_plist(tmp_path, "empty", "uploading")
    with pytest.raises(VerifyError, match="incomplete or still in progress"):
        check_backup_dir(tmp_path)


def test_manifest_present_but_unfinished_snapshot_fails(tmp_path):
    (tmp_path / "Manifest.db").touch()
    (tmp_path / "Manifest.plist").touch()
    write_status_plist(tmp_path, "new", "uploading")
    with pytest.raises(VerifyError, match="didn't finish.*SnapshotState='uploading'"):
        check_backup_dir(tmp_path)


def test_complete_backup_passes(tmp_path):
    (tmp_path / "Manifest.db").touch()
    (tmp_path / "Manifest.plist").touch()
    write_status_plist(tmp_path, "new", "finished")
    backup_state, snapshot_state, _ = check_backup_dir(tmp_path)
    assert backup_state == "new"
    assert snapshot_state == "finished"


def test_core_data_timestamp_plausible():
    # 2026-01-01 00:00:00 UTC in Core Data seconds:
    ts = 1767225600 - APPLE_EPOCH_OFFSET
    assert core_data_ts_to_iso(ts) == "2026-01-01 00:00:00 UTC"


def test_core_data_timestamp_implausible_is_flagged():
    assert core_data_ts_to_iso(0).startswith("IMPLAUSIBLE")  # year 2001


def make_chatstorage(path, n_chats, n_messages):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, "
                 "ZMESSAGEDATE REAL)")
    conn.executemany("INSERT INTO ZWACHATSESSION (Z_PK) VALUES (?)",
                     [(i,) for i in range(1, n_chats + 1)])
    base = 1767225600 - APPLE_EPOCH_OFFSET  # 2026-01-01 UTC
    conn.executemany("INSERT INTO ZWAMESSAGE (Z_PK, ZMESSAGEDATE) VALUES (?, ?)",
                     [(i, base + i * 60) for i in range(1, n_messages + 1)])
    conn.commit()
    conn.close()


def test_inspect_chatstorage_counts(tmp_path):
    db = tmp_path / "ChatStorage.sqlite"
    make_chatstorage(db, n_chats=3, n_messages=10)
    report = VerifyReport(backup_path="x")
    inspect_chatstorage(db, report)
    assert report.chat_count == 3
    assert report.message_count == 10
    assert report.first_message == "2026-01-01 00:01:00 UTC"
    assert report.last_message == "2026-01-01 00:10:00 UTC"


def test_inspect_chatstorage_unknown_schema_fails_loudly(tmp_path):
    db = tmp_path / "weird.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE something_else (id INTEGER)")
    conn.commit()
    conn.close()
    report = VerifyReport(backup_path="x")
    with pytest.raises(VerifyError, match="schema is not the expected"):
        inspect_chatstorage(db, report)


def test_a_killed_runs_decrypted_copy_is_swept(tmp_path, monkeypatch):
    """A run deletes its decrypted copy on the way out; one that was killed
    (the app quit mid-sync) can't. The next run removes copies older than a
    few hours, which no live run owns, and keeps a fresh one."""
    import os
    import tempfile
    import time

    from whatsapp_recall.verify import STALE_EXTRACT_HOURS, new_extract_dir
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    stale = tmp_path / "whatsapp-recall-sync-killed"
    live = tmp_path / "whatsapp-recall-peek-running"
    other = tmp_path / "someone-elses-folder"
    for d in (stale, live, other):
        d.mkdir()
        (d / "ChatStorage.sqlite").write_text("plaintext")
    old = time.time() - (STALE_EXTRACT_HOURS + 1) * 3600
    for d in (stale, other):
        os.utime(d, (old, old))
    fresh = new_extract_dir("verify")
    assert not stale.exists()
    assert live.exists() and other.exists()
    assert fresh.is_dir() and fresh.name.startswith("whatsapp-recall-verify-")
