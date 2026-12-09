"""Regression tests for the independent review of Phase 20 (2026-10-06).
Each test is named after the defect it pins; all of them failed before the
fixes."""

import ctypes
import shutil
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest
from test_privacy import SECRET, _file_bytes, _source_with_secret
from test_selection import GROUP, ALEX, _patch_extract, _run, _store_conn
from test_sync_export import cd, make_source

from whatsapp_recall import core, scheduler
from whatsapp_recall import merge as merge_mod
from whatsapp_recall import sync as sync_mod
from whatsapp_recall.export import EXPORT_FILENAME
from whatsapp_recall.recovery import STASH_DAYS, open_recovery, stashed_jids
from whatsapp_recall.selection import (
    load_selection,
    save_selection,
    selection_path,
)
from whatsapp_recall.store import open_store, set_state, store_path
from whatsapp_recall.sync import SyncError
from whatsapp_recall.verify import VerifyError

LOST = "lost@s.whatsapp.net"   # a chat the phone deleted; only the archive has it


def _select(tmp_path, decisions, mode="selected"):
    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = mode
    cfg["decisions"] = decisions
    save_selection(tmp_path / "store", "tester", cfg)


def _setup(tmp_path, monkeypatch, secret=False):
    src = tmp_path / "ChatStorage.sqlite"
    (_source_with_secret if secret else make_source)(src)
    _patch_extract(monkeypatch, src)
    (tmp_path / "backup").mkdir()
    return src


def _add_lost_chat(tmp_path):
    conn = _store_conn(tmp_path)
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES(?, 'Lost Friend', 0, 0, 0, 5)",
                 (LOST,))
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
                 "text) VALUES('l1', ?, 0, 5, 'only the archive has this')",
                 (LOST,))
    conn.commit()
    conn.close()


def _age_stash(tmp_path, days):
    rec = open_recovery(tmp_path / "store", "tester")
    rec.execute("UPDATE stash_meta SET stashed_at = ?",
                (int(time.time()) - days * 86400,))
    rec.commit()
    rec.close()


def _count(tmp_path, jid):
    conn = _store_conn(tmp_path)
    try:
        return conn.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                            (jid,)).fetchone()[0]
    finally:
        conn.close()


# --- 1: archive-only chats --------------------------------------------------

def test_undecided_archive_only_chat_never_runs_out_of_undo_time(
        tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    _add_lost_chat(tmp_path)
    _select(tmp_path, {ALEX: True, GROUP: True})   # LOST gets no decision
    _run(tmp_path)
    assert _count(tmp_path, LOST) == 0              # purged, with undo copy
    _age_stash(tmp_path, STASH_DAYS + 10)
    _run(tmp_path)
    rec = open_recovery(tmp_path / "store", "tester")
    assert LOST in stashed_jids(rec)                # undecided: kept
    rec.close()


def test_picker_lists_chats_only_the_archive_or_undo_copy_has(tmp_path,
                                                             monkeypatch):
    src = _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    _add_lost_chat(tmp_path)

    def fake_materialize(backup_dir, pp, out_path, app=None):
        shutil.copy(src, out_path)
    monkeypatch.setattr(core, "materialize_chatstorage", fake_materialize)
    chats = {c["jid"]: c for c in core.peek_chats(
        tmp_path / "store", "tester", "X", None)["chats"]}
    assert chats[LOST]["archive_only"] == "archive"
    # Excluded and purged, it's only in the undo copy, and still listed.
    core.apply_selection(tmp_path / "store", "tester", mode="selected",
                         decisions={ALEX: True, GROUP: True, LOST: False})
    chats = {c["jid"]: c for c in core.peek_chats(
        tmp_path / "store", "tester", "X", None)["chats"]}
    assert chats[LOST]["archive_only"] == "undo copy"
    assert chats[LOST]["decision"] is False


# --- 3: a deferred exclusion is always applied ------------------------------

def test_exclusion_after_the_reconcile_point_is_still_applied(tmp_path,
                                                              monkeypatch):
    _setup(tmp_path, monkeypatch, secret=True)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)
    real = sync_mod.localtz.iana_name   # called after the in-run reconcile

    def late_exclusion():
        res = core.apply_selection(tmp_path / "store", "tester",
                                   decisions={GROUP: False})
        assert res["deferred"] is True
        return real()
    monkeypatch.setattr(sync_mod.localtz, "iana_name", late_exclusion)
    report = _run(tmp_path)
    assert report.purged_chats == 1
    assert _count(tmp_path, GROUP) == 0
    assert SECRET.encode() not in _file_bytes(
        store_path(tmp_path / "store", "tester"))


def test_exclusion_during_a_failed_sync_is_still_applied(tmp_path,
                                                         monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)

    def failing(backup_dir, pp, out_path, app=None):
        core.apply_selection(tmp_path / "store", "tester",
                             decisions={GROUP: False})
        raise VerifyError("Could not decrypt backup: wrong password")
    monkeypatch.setattr(sync_mod, "materialize_chatstorage", failing)
    with pytest.raises(SyncError, match="wrong password"):
        _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0


def test_exclusion_during_a_merge_is_applied(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)
    old = tmp_path / "old.db"
    shutil.copy(store_path(tmp_path / "store", "tester"), old)
    real = merge_mod._merge_locked

    def merging(*a, **kw):
        res = core.apply_selection(tmp_path / "store", "tester",
                                   decisions={GROUP: False})
        assert res["deferred"] is True
        return real(*a, **kw)
    monkeypatch.setattr(merge_mod, "_merge_locked", merging)
    merge_mod.merge_archive(tmp_path / "store", "tester", old)
    assert _count(tmp_path, GROUP) == 0


# --- 4: expiry never beats a re-include ---------------------------------------

def test_reinclude_after_the_window_still_restores(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)
    conn = _store_conn(tmp_path)
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
                 "text) VALUES('gone', ?, 0, 5, 'deleted from the phone')",
                 (GROUP,))
    conn.commit()
    conn.close()
    _select(tmp_path, {ALEX: True, GROUP: False})
    _run(tmp_path)
    _age_stash(tmp_path, STASH_DAYS - 1)   # re-included on day 29...
    _select(tmp_path, {ALEX: True, GROUP: True})
    _age_stash(tmp_path, STASH_DAYS + 2)   # ...synced on day 32
    _run(tmp_path)
    assert _count(tmp_path, GROUP) == 3    # 2 from backup + the archive-only


# --- 6 and 7: the sidecar and the "widen" re-read ---------------------------

def test_lost_sidecar_does_not_pull_excluded_chats_back(tmp_path,
                                                        monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True})
    _run(tmp_path)
    selection_path(tmp_path / "store", "tester").unlink()
    with pytest.raises(SyncError, match="selection file is missing"):
        _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0
    selection_path(tmp_path / "store", "tester").write_text(
        "{broken", encoding="utf-8")
    with pytest.raises(SyncError, match="missing or damaged"):
        _run(tmp_path)


def test_legacy_selected_archive_widens_on_switch_to_all(tmp_path,
                                                         monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True})
    _run(tmp_path)
    conn = _store_conn(tmp_path)
    conn.execute("DELETE FROM sync_state WHERE key='import_mode'")  # legacy
    conn.commit()
    conn.close()
    _select(tmp_path, {ALEX: True}, mode="all")
    report = _run(tmp_path)
    assert report.full_sync is True
    assert _count(tmp_path, GROUP) == 2


# --- 8: an open CSV never fails committed work ------------------------------

@pytest.mark.skipif(sys.platform != "win32", reason="Windows file locking")
def test_open_csv_does_not_fail_the_purge(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)
    exports = tmp_path / "exports"
    core.export_csv(tmp_path / "store", exports, "tester")
    with open(exports / "tester" / EXPORT_FILENAME, encoding="utf-8"):
        res = core.apply_selection(tmp_path / "store", "tester",
                                   decisions={GROUP: False},
                                   exports_root=exports)
    assert res["purged"] == 1 and res["csv_locked"] is True
    assert _count(tmp_path, GROUP) == 0


# --- 9: re-reads keep archived text -----------------------------------------

def test_full_resync_keeps_text_the_phone_cleared(tmp_path, monkeypatch):
    src = _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    s = sqlite3.connect(src)        # "deleted for everyone" on the phone
    s.execute("UPDATE ZWAMESSAGE SET ZTEXT=NULL, ZMESSAGETYPE=14 "
              "WHERE Z_PK=103")
    s.commit()
    s.close()
    sync_mod.run_sync(tmp_path / "backup", tmp_path / "store", "tester",
                      lambda: None, force_full=True)
    conn = _store_conn(tmp_path)
    row = conn.execute("SELECT text, message_type FROM messages "
                       "WHERE stanza_id='st-103'").fetchone()
    conn.close()
    assert row == ("recent question about the deal", 14)


# --- 10: switching to selected removes everything not chosen, now ------------

def test_switch_to_selected_purges_undecided_chats_now(tmp_path,
                                                       monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)          # all mode: Alex, the group, status
    res = core.apply_selection(tmp_path / "store", "tester", mode="selected",
                               decisions={ALEX: True})
    assert res["purged"] >= 1
    conn = _store_conn(tmp_path)
    assert {r[0] for r in conn.execute("SELECT jid FROM chats")} == {ALEX}
    conn.close()


# --- 11 and 12: the scheduled task's command line, unreadable paths ----------

@pytest.mark.skipif(sys.platform != "win32", reason="Windows argv rules")
def test_task_arguments_survive_a_trailing_backslash(monkeypatch, tmp_path):
    seen = {}

    def capture(*args):
        if "/XML" in args:
            xml = open(args[args.index("/XML") + 1],
                       encoding="utf-16").read()
            seen["args"] = xml.split("<Arguments>")[1].split("</Arguments>")[0]
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(scheduler, "_schtasks", capture)
    monkeypatch.setattr(scheduler, "cli_exe",
                        lambda: tmp_path / "WhatsApp Recall" / "w.exe")
    scheduler.schedule_daily("dana", "C:\\Users\\x y\\Backup\\UDID\\",
                             "21:00")
    import html
    cmdline = "w.exe " + html.unescape(seen["args"])
    argc = ctypes.c_int()
    shell32 = ctypes.windll.shell32
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argv = shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
    assert [argv[i] for i in range(argc.value)] == [
        "w.exe", "daily", "--backup", "C:\\Users\\x y\\Backup\\UDID",
        "--user", "dana"]


def test_unreadable_program_path_is_unknown_not_missing(monkeypatch):
    xml = "<Task><Exec><Command>C:\\???\\w.exe</Command></Exec></Task>"
    row = '"PC","t","N/A","Ready","x","N/A","0","me","C:\\???\\w.exe daily"\n'
    monkeypatch.setattr(
        scheduler, "_schtasks",
        lambda *a: SimpleNamespace(returncode=0, stderr="",
                                   stdout=xml if "/XML" in a else row))
    info = scheduler.schedule_info("dana")
    assert info["program_exists"] is None


# --- 2: the mode radio ----------------------------------------------------------

def test_loading_chats_does_not_reset_the_mode_radio(tmp_path, monkeypatch):
    """Phase 21: the mode lives on the Chats page. An unsaved pick survives
    a backup read and a background refresh."""
    win = _qt_window(tmp_path, monkeypatch)
    state = _qt_state(mode="all")
    win._on_state(state)
    win.chats.set_mode("selected")                  # the user's choice...
    win.chats.peek = []                             # ...a backup read...
    win.chats.set_catalog(None)
    assert win.chats.mode == "selected"
    win._on_state(state)                            # ...a refresh
    assert win.chats.mode == "selected"
    assert win.chats.mode_ctl.index() == 1
    win.chats.discard()            # nothing unsaved, so closing won't ask
    win.close()


# --- 5 and the --until day ---------------------------------------------------

def test_plugin_staleness_follows_the_backup(tmp_path):
    import datetime as dt

    from test_plugin_query import build_store, run
    db = build_store(tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    conn = open_store(db)
    set_state(conn, "last_sync_at", now.isoformat())     # nightly sync...
    set_state(conn, "backup_date",                       # ...of an old backup
              (now - dt.timedelta(days=40)).replace(tzinfo=None).isoformat())
    conn.commit()
    conn.close()
    d = run(db, "status")
    assert d["stale"] is True and d["days_since_backup"] > 39


def test_plugin_until_date_includes_the_whole_day(tmp_path):
    from test_plugin_query import _evening_store, run
    db = _evening_store(tmp_path, tz_name="America/New_York",
                        tz_offset_minutes="-240")
    assert run(db, "search", "evening", "--until", "2026-07-01")["count"] == 1
    assert run(db, "search", "evening", "--until", "2026-06-30")["count"] == 0


def test_cd_helper_is_consistent():
    assert cd(978307200) == 0


# ======================= second review pass =======================

def test_guard_arms_as_soon_as_the_app_purges(tmp_path, monkeypatch):
    """Switching an 'all' archive to selected in the app purges right away
    and must also arm the lost-sidecar guard, before any full sync."""
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)                                  # import_mode = all
    core.apply_selection(tmp_path / "store", "tester", mode="selected",
                         decisions={ALEX: True, GROUP: False})
    selection_path(tmp_path / "store", "tester").unlink()
    with pytest.raises(SyncError, match="selection file is missing"):
        _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0


def test_guard_covers_legacy_archives_with_an_undo_stash(tmp_path,
                                                         monkeypatch):
    _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)
    _select(tmp_path, {ALEX: True, GROUP: False})
    _run(tmp_path)                                  # stash exists now
    conn = _store_conn(tmp_path)
    conn.execute("DELETE FROM sync_state WHERE key='import_mode'")  # legacy
    conn.commit()
    conn.close()
    selection_path(tmp_path / "store", "tester").unlink()
    with pytest.raises(SyncError, match="missing or damaged"):
        _run(tmp_path)


def test_merge_refuses_on_a_damaged_sidecar(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    old = tmp_path / "old.db"
    shutil.copy(store_path(tmp_path / "store", "tester"), old)
    core.apply_selection(tmp_path / "store", "tester", mode="selected",
                         decisions={ALEX: True, GROUP: False})
    selection_path(tmp_path / "store", "tester").write_text(
        "{oops", encoding="utf-8")
    with pytest.raises(merge_mod.MergeError, match="missing or damaged"):
        merge_mod.merge_archive(tmp_path / "store", "tester", old)
    assert _count(tmp_path, GROUP) == 0


def test_plugin_bad_until_is_a_json_error(tmp_path):
    import json
    import subprocess

    from test_plugin_query import SCRIPT, build_store
    db = build_store(tmp_path)
    for bad in ("2026-02-30", "07/01/2026"):
        proc = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                               "search", "deal", "--until", bad],
                              capture_output=True)
        assert proc.returncode == 1
        assert "Bad date" in json.loads(proc.stdout.decode("utf-8"))["error"]


def test_relative_backup_path_is_made_absolute(monkeypatch, tmp_path):
    seen = {}

    def capture(*args):
        if "/XML" in args:
            xml = open(args[args.index("/XML") + 1], encoding="utf-16").read()
            seen["args"] = xml.split("<Arguments>")[1].split(
                "</Arguments>")[0]
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(scheduler, "_schtasks", capture)
    monkeypatch.setattr(scheduler, "cli_exe", lambda: tmp_path / "w.exe")
    monkeypatch.chdir(tmp_path)
    scheduler.schedule_daily("dana", r"Backup\00008101-ABC", "21:00")
    assert str(tmp_path / "Backup" / "00008101-ABC") in seen["args"]


def _qt_window(tmp_path, monkeypatch):
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from whatsapp_recall import qtapp
    ini = str(tmp_path / "s.ini")
    monkeypatch.setattr(qtapp, "QSettings",
                        lambda *a: QSettings(ini, QSettings.IniFormat))
    monkeypatch.setattr(qtapp.MainWindow, "refresh_state",
                        lambda self, force=False: None)
    monkeypatch.setattr(qtapp.MainWindow, "_probe_apple_devices",
                        lambda self: None)
    monkeypatch.setattr(qtapp.MainWindow, "run_bg",
                        lambda self, fn, done, on_progress=None,
                        on_fail=None: done(fn(lambda m: None)))
    monkeypatch.setattr(qtapp.core, "has_saved_password", lambda u: False)
    QApplication.instance() or QApplication([])
    return qtapp.MainWindow(tmp_path / "store", tmp_path / "exports")


def _qt_state(mode="all", **user):
    u = {"user": "dana", "store_exists": True, "stale": False,
         "selection": {"mode": mode, "pending": 0, "included": 0,
                       "palette": []}}
    u.update(user)
    return {"backups": [], "default_user": "dana", "users": [u]}


def test_loading_chats_keeps_an_unsaved_switch_to_all(tmp_path, monkeypatch):
    from whatsapp_recall import core
    core.apply_selection(tmp_path / "store", "dana", mode="selected")
    win = _qt_window(tmp_path, monkeypatch)
    win._on_state(_qt_state(mode="selected"))
    assert win.chats.mode == "selected"
    win.chats.set_mode("all")                      # user switches to "all"
    win.chats.load()
    assert win.chats.mode == "all"
    win.chats.discard()            # nothing unsaved, so closing won't ask
    win.close()


def test_missing_program_warning_needs_task_schedulers_verdict(tmp_path,
                                                               monkeypatch):
    """A path schtasks mangled (best-fit 'Pawel' for 'Paweł') looks missing
    to us. Only Task Scheduler's 'file not found' result counts."""
    win = _qt_window(tmp_path, monkeypatch)
    win._on_state(_qt_state(schedule={
        "program": r"C:\Users\Pawel\w.exe", "program_exists": False,
        "last_result": 0, "last_result_text": "succeeded"}))
    assert win.home.health.isHidden()
    win._on_state(_qt_state(schedule={
        "program": r"C:\Users\Pawel\w.exe", "program_exists": False,
        "last_result": -2147024894, "last_result_text": "failed"}))
    assert "missing" in win.home.health.text.text()
    win.close()


def test_unofferable_stash_entries_expire(tmp_path, monkeypatch):
    """status@broadcast and the like can't be ticked in the picker, so their
    undo copies expire like explicit exclusions, not never."""
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)                                  # all mode: status too
    _select(tmp_path, {ALEX: True, GROUP: True})    # status gets no decision
    _run(tmp_path)
    rec = open_recovery(tmp_path / "store", "tester")
    assert "status@broadcast" in stashed_jids(rec)
    rec.close()
    _age_stash(tmp_path, STASH_DAYS + 5)
    _run(tmp_path)
    rec = open_recovery(tmp_path / "store", "tester")
    assert "status@broadcast" not in stashed_jids(rec)
    rec.close()
