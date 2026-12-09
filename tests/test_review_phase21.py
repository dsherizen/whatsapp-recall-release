"""Regression tests for the independent review of Phase 21 (2026-10-21).
Each test is named after the defect it pins; all of them failed before the
fixes (the reviewer's probes asserted the broken behavior)."""

import ctypes
import json
import sqlite3
import sys
import threading
import time

import pytest
from test_privacy import _source_with_secret
from test_selection import GROUP, ALEX, _patch_extract, _run
from test_sync_export import make_source

from whatsapp_recall import core
from whatsapp_recall import sync as sync_mod
from whatsapp_recall.export import saved_exports
from whatsapp_recall.selection import (
    load_selection,
    save_selection,
    selection_path,
    selection_status,
)
from whatsapp_recall.store import store_path
from whatsapp_recall.sync import SyncError
from whatsapp_recall.verify import VerifyError


def _setup(tmp_path, monkeypatch, secret=False):
    src = tmp_path / "ChatStorage.sqlite"
    (_source_with_secret if secret else make_source)(src)
    _patch_extract(monkeypatch, src)
    (tmp_path / "backup").mkdir()
    return src


def _count(tmp_path, jid):
    c = sqlite3.connect(store_path(tmp_path / "store", "tester"))
    try:
        return c.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                         (jid,)).fetchone()[0]
    finally:
        c.close()


def _select(tmp_path, mode, decisions):
    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"], cfg["decisions"] = mode, decisions
    save_selection(tmp_path / "store", "tester", cfg)


def _legacy_sidecar(tmp_path, mode, decisions):
    """What the pre-Phase-21 app wrote: no "format" key."""
    path = selection_path(tmp_path / "store", "tester")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mode": mode, "decisions": decisions,
                                "pending": [], "palette": []}),
                    encoding="utf-8")


# --- 1: stale "no" decisions from the old picker ------------------------------

def test_old_pickers_unticked_chats_are_not_purged_after_upgrade(
        tmp_path, monkeypatch):
    """The old picker saved every unticked chat as false, even with "All
    chats" picked, where false meant nothing. Read with the new rules, the
    first sync after the upgrade purged them."""
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    _legacy_sidecar(tmp_path, "all", {ALEX: True, GROUP: False})
    report = _run(tmp_path)
    assert report.purged_chats == 0 and _count(tmp_path, GROUP) == 2
    # The next save writes the current format, without the stale "no".
    core.set_tags(tmp_path / "store", "tester", [ALEX], "work", add=True)
    raw = json.loads(selection_path(tmp_path / "store", "tester").read_text(
        encoding="utf-8"))
    assert raw["format"] == 2 and raw["decisions"] == {ALEX: True}


def test_old_selected_mode_choices_still_count(tmp_path, monkeypatch):
    """In "only chats I choose" the old rules were the same: keep them."""
    _setup(tmp_path, monkeypatch)
    _legacy_sidecar(tmp_path, "selected", {ALEX: True, GROUP: False})
    _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0 and _count(tmp_path, ALEX) == 4


def test_a_chat_switched_off_now_stays_out(tmp_path, monkeypatch):
    """The other side of the format check: a current file's "no" counts."""
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    _select(tmp_path, "all", {GROUP: False})
    assert _run(tmp_path).purged_chats == 1
    assert _count(tmp_path, GROUP) == 0


# --- 2: a tag action re-armed a lost selection file ----------------------------

@pytest.mark.parametrize("damage", ["missing", "corrupt"])
@pytest.mark.parametrize("mode", ["all", "selected"])
def test_tagging_never_replaces_a_lost_selection_file(tmp_path, monkeypatch,
                                                      damage, mode):
    """Tagging wrote the defaults over a lost file, which read as "every
    chat", so the next sync brought every left-out chat back."""
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, mode, {GROUP: False} if mode == "all" else {ALEX: True})
    _run(tmp_path)
    side = selection_path(tmp_path / "store", "tester")
    if damage == "missing":
        side.unlink()
    else:
        side.write_text("{not json", encoding="utf-8")
    store = tmp_path / "store"
    assert core.selection_file_lost(store, "tester")
    core.set_tags(store, "tester", [ALEX], "work", add=True)
    assert selection_status(store, "tester") == damage   # left alone
    assert core.list_chats(store, "tester")[0]["tags"] == ["work"]
    with pytest.raises(SyncError, match="selection file"):
        _run(tmp_path)                                   # still guarded
    assert _count(tmp_path, GROUP) == 0
    # Saving a choice on the Chats page is what repairs it, even unchanged.
    core.apply_selection(store, "tester", mode=mode)
    assert selection_status(store, "tester") == "ok"
    assert not core.selection_file_lost(store, "tester")


# --- 3 and 4: CSV copies that outlived a purge ----------------------------------

def test_csv_copies_go_even_when_a_failed_sync_did_the_purge(tmp_path,
                                                             monkeypatch):
    """A chat switched off during a sync is purged by that sync's clean-up,
    even when the sync fails. The copies were only deleted by the call that
    purged, so they survived."""
    _setup(tmp_path, monkeypatch, secret=True)
    store, exports = tmp_path / "store", tmp_path / "exports"
    _run(tmp_path)
    dest = tmp_path / "Downloads" / "WhatsApp tester.csv"
    core.export_csv(store, exports, "tester", str(dest))

    def failing_sync(*a, **kw):
        res = core.apply_selection(store, "tester", decisions={GROUP: False},
                                   exports_root=exports)
        assert res["deferred"] is True
        raise VerifyError("backup is still being written")
    monkeypatch.setattr(sync_mod, "_sync_into", failing_sync)
    with pytest.raises(SyncError):
        _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0
    retry = core.enforce_selection(store, "tester", exports)  # nothing to purge
    assert retry["purged"] == 0 and retry["csv_removed"] is True
    assert not dest.exists()


def test_excel_resaved_copy_is_still_ours(tmp_path, monkeypatch):
    """Excel's "CSV UTF-8" adds a byte order mark; the copy wasn't
    recognised, survived the purge, and was forgotten."""
    _setup(tmp_path, monkeypatch, secret=True)
    store, exports = tmp_path / "store", tmp_path / "exports"
    _run(tmp_path)
    dest = tmp_path / "Downloads" / "copy.csv"
    core.export_csv(store, exports, "tester", str(dest))
    dest.write_bytes(b"\xef\xbb\xbf" + dest.read_bytes())
    res = core.apply_selection(store, "tester", decisions={GROUP: False},
                               exports_root=exports)
    assert res["purged"] == 1 and res["csv_removed"] is True
    assert not dest.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows share modes")
def test_unreadable_copy_is_reported_and_kept_for_later(tmp_path,
                                                        monkeypatch):
    """A copy open without read sharing was taken for "not ours": no
    warning, and its place was forgotten for good."""
    _setup(tmp_path, monkeypatch, secret=True)
    store, exports = tmp_path / "store", tmp_path / "exports"
    _run(tmp_path)
    dest = tmp_path / "Downloads" / "copy.csv"
    core.export_csv(store, exports, "tester", str(dest))
    k = ctypes.windll.kernel32
    k.CreateFileW.restype = ctypes.c_void_p
    h = k.CreateFileW(str(dest), 0x80000000, 0, None, 3, 0x80, None)
    assert h not in (None, ctypes.c_void_p(-1).value)
    try:
        res = core.apply_selection(store, "tester", decisions={GROUP: False},
                                   exports_root=exports)
    finally:
        k.CloseHandle(ctypes.c_void_p(h))
    assert res["purged"] == 1 and res["csv_locked"] is True
    assert dest in saved_exports(exports, "tester")
    # Once it's closed, the next sync's clean-up deletes it.
    from whatsapp_recall.export import remove_stale_csv
    assert remove_stale_csv(store, exports, "tester") is True
    assert not dest.exists()


def test_copy_on_an_unplugged_drive_is_remembered(tmp_path, monkeypatch):
    """Saving another copy while a USB drive was out dropped the drive's
    copy from the list, so a later purge never deleted it."""
    _setup(tmp_path, monkeypatch, secret=True)
    store, exports = tmp_path / "store", tmp_path / "exports"
    _run(tmp_path)
    usb = tmp_path / "USB" / "copy.csv"
    core.export_csv(store, exports, "tester", str(usb))
    (tmp_path / "USB").rename(tmp_path / "USB-out")
    core.export_csv(store, exports, "tester",
                    str(tmp_path / "Downloads" / "other.csv"))
    (tmp_path / "USB-out").rename(tmp_path / "USB")
    res = core.apply_selection(store, "tester", decisions={GROUP: False},
                               exports_root=exports)
    assert res["csv_removed"] is True
    assert not usb.exists()


# --- 5: Google Drive outside "My Drive" -------------------------------------------
# Retired with the cloud-folder check itself: the CSV may go to any folder
# now, Google Drive included (ADR 0012).


# --- 7: a tag row outliving its chat ----------------------------------------------

def test_a_tag_added_during_a_purge_does_not_outlive_the_chat(tmp_path,
                                                              monkeypatch):
    """set_tags checked the chat, then inserted; a sync purging the chat in
    between left its id and tag in the archive for good."""
    _setup(tmp_path, monkeypatch)
    store = tmp_path / "store"
    _run(tmp_path)
    real = sync_mod.sync_messages
    errors = []

    def tag_later():
        try:
            core.set_tags(store, "tester", [GROUP], "family", add=True)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    t = threading.Thread(target=tag_later)

    def during_sync(*a, **kw):
        out = real(*a, **kw)       # the sync now holds the write lock
        res = core.apply_selection(store, "tester", decisions={GROUP: False})
        assert res["deferred"] is True
        t.start()                  # the user tags the (still listed) group
        time.sleep(0.5)            # set_tags has read the chat list; waits
        return out
    monkeypatch.setattr(sync_mod, "sync_messages", during_sync)
    assert _run(tmp_path).purged_chats == 1
    t.join(30)
    assert not errors, errors
    db = sqlite3.connect(store_path(store, "tester"))
    tags = db.execute("SELECT chat_jid FROM chat_tags").fetchall()
    db.close()
    assert (GROUP,) not in tags
