"""Behavior of the native window (qtapp.py, qtchats.py), driven headless.

Background jobs run inline here (run_bg patched), except in the one test
that checks the real thread hand-off. Dialogs are answered by patches, so
nothing waits for a click.

Pinned from Phase 20:
* the app opens on the archive you actually have;
* auto-sync only ever syncs the archive's OWN phone (matched by UDID);
* encrypted backups auto-sync once their password is saved;
* a failing or deleted daily task is shown on Home.
Phase 21 (the rebuild):
* one Chats page: switches are staged, the bar says what saving does, a
  switch to "only chats I choose" removes nothing by itself, staged
  switches survive searching;
* the password is asked for only when needed, and again (not in a loop)
  when the saved one stops working;
* callbacks of background jobs run on the UI thread (the crash fix);
* the CSV is saved wherever the user picks, a cloud-synced folder included;
* settings apply when changed.
"""

import os
import sqlite3

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from whatsapp_recall import qtapp as _qtapp  # noqa: E402  (after the env var)

# The fixture stubs refresh_state; a test that needs the real one uses this.
_REAL_REFRESH = _qtapp.MainWindow.refresh_state

ALEX = "15551234567@s.whatsapp.net"
GROUP = "1203630-163@g.us"


@pytest.fixture
def qt(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from whatsapp_recall import qtapp
    ini = str(tmp_path / "settings.ini")
    monkeypatch.setattr(qtapp, "QSettings",
                        lambda *a: QSettings(ini, QSettings.IniFormat))
    monkeypatch.setattr(qtapp.MainWindow, "refresh_state",
                        lambda self, force=False: None)
    monkeypatch.setattr(qtapp.MainWindow, "_probe_apple_devices",
                        lambda self: None)
    monkeypatch.setattr(qtapp.core, "has_saved_password", lambda u: False)
    monkeypatch.delenv("WHATSAPP_RECALL_NO_AUTOSYNC", raising=False)

    real_run_bg = qtapp.MainWindow.run_bg

    def run_inline(self, fn, on_done, on_progress=None, on_fail=None):
        try:
            result = fn(on_progress or (lambda m: None))
        except Exception as e:  # noqa: BLE001
            (on_fail or self.show_error)(e)
            return
        on_done(result)
    monkeypatch.setattr(qtapp.MainWindow, "run_bg", run_inline)
    monkeypatch.setattr(qtapp.MainWindow, "_run_bg", run_inline)
    errors, questions = [], []
    monkeypatch.setattr(qtapp.QMessageBox, "critical",
                        lambda *a, **k: errors.append(a[2] if len(a) > 2
                                                      else a))
    monkeypatch.setattr(qtapp.QMessageBox, "warning",
                        lambda *a, **k: errors.append(a[2] if len(a) > 2
                                                      else a))
    monkeypatch.setattr(qtapp.QMessageBox, "information",
                        lambda *a, **k: None)

    def question(*a, **k):
        questions.append(a[2] if len(a) > 2 else a)
        return qtapp.QMessageBox.Yes
    monkeypatch.setattr(qtapp.QMessageBox, "question", question)
    app = QApplication.instance() or QApplication([])
    made = []

    class Ctx:
        pass
    ctx = Ctx()
    ctx.qtapp, ctx.errors, ctx.questions = qtapp, errors, questions
    ctx.real_run_bg = real_run_bg
    ctx.store_root = tmp_path / "store"

    def make():
        w = qtapp.MainWindow(tmp_path / "store", tmp_path / "exports")
        w.apple_installed = True
        made.append(w)
        return w
    ctx.make = make
    yield ctx
    for w in made:
        w.sync_running = False
        w.chats.discard()
        w.close()
    del app


def _backups(mine_encrypted=False):
    return [
        # Newest backup first, and it's NOT this archive's phone.
        {"path": "P-OTHER", "udid": "OTHER", "device_name": "Spouse iPhone",
         "last_backup_date": "2026-10-06 19:00 UTC",
         "last_backup_iso": "2026-10-06T19:00:00+00:00",
         "encrypted": False, "complete": True},
        {"path": "P-MINE", "udid": "MINE", "device_name": "the owner's iPhone",
         "last_backup_date": "2026-10-05 19:00 UTC",
         "last_backup_iso": "2026-10-05T19:00:00+00:00",
         "encrypted": mine_encrypted, "complete": True},
    ]


def _state(mine_encrypted=False, stale=True, backups=None, **user_over):
    user = {"user": "dana", "store_exists": True, "stale": stale,
            "messages": 10, "chats": 2,
            "last_sync_at": "2026-09-14T17:46:07+00:00",
            "backup_udid": "MINE", "source_app": "whatsapp",
            "selection": {"mode": "all", "pending": 0, "included": 0,
                          "left_out": 0, "palette": []}}
    user.update(user_over)
    return {"backups": _backups(mine_encrypted) if backups is None
            else backups, "users": [user], "default_user": "dana"}


def _capture_sync(win):
    calls = []
    win.start_sync = lambda full=False, backup=None, auto=False, \
        error=None: calls.append(((backup or {}).get("udid"), auto)) or True
    return calls


def _archive(store_root, user="dana"):
    """A small real archive: Alex (3 messages) and a group (2)."""
    from whatsapp_recall.store import open_store, store_path
    conn = open_store(store_path(store_root, user))
    conn.execute("INSERT INTO chats VALUES(?, 'Alex', 0, 0, 0, 1760000000)",
                 (ALEX,))
    conn.execute("INSERT INTO chats VALUES(?, 'Deal Group', 1, 1, 0, "
                 "1760000500)", (GROUP,))
    for i in range(3):
        conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, "
                     "ts, text) VALUES(?, ?, 0, ?, 'hi')",
                     (f"j{i}", ALEX, 1760000000 + i))
    for i in range(2):
        conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, "
                     "ts, text) VALUES(?, ?, 0, ?, 'deal')",
                     (f"g{i}", GROUP, 1760000500 + i))
    conn.execute("INSERT INTO sync_state VALUES('backup_udid', 'MINE') "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    conn.commit()
    conn.close()


def _rows(win):
    return {c["jid"]: c for c in win.chats.catalog["chats"]}


# --- opening, auto-sync, health (Phase 20) -----------------------------------

def test_opens_on_the_existing_archive(qt):
    win = qt.make()
    win._on_state(_state(stale=False))
    assert win.current_user() == "dana"
    assert win.home.title.text() == "You're up to date"
    # The backup used is the archive's own phone, not the newest one.
    assert win.selected_backup()["udid"] == "MINE"
    assert win.home.setup.isHidden()


def test_autosync_uses_the_archives_own_phone(qt):
    win = qt.make()
    calls = _capture_sync(win)
    win._on_state(_state())
    assert calls == [("MINE", True)]
    win._on_state(_state())                   # once per backup, not again
    assert calls == [("MINE", True)]


def test_autosync_skips_encrypted_without_saved_password(qt):
    win = qt.make()
    calls = _capture_sync(win)
    win._on_state(_state(mine_encrypted=True))
    assert calls == []
    # ...and says so: the hero offers the manual sync instead.
    assert win.home.title.text() == "New messages to bring in"


def test_autosync_runs_encrypted_with_saved_password(qt, monkeypatch):
    monkeypatch.setattr(qt.qtapp.core, "has_saved_password", lambda u: True)
    win = qt.make()
    calls = _capture_sync(win)
    win._on_state(_state(mine_encrypted=True))
    assert calls == [("MINE", True)]


def test_other_device_backup_is_flagged(qt):
    win = qt.make()
    win._on_state(_state(stale=False))
    win.choose_backup("OTHER")
    warn = win.settings_page.device_warning
    assert not warn.isHidden()
    assert "different iPhone" in warn.title.text()


def test_deleted_daily_program_is_shown_on_home(qt):
    win = qt.make()
    win._on_state(_state(stale=False, schedule={
        "program": r"C:\gone\whatsapp-recall.exe", "program_exists": False,
        "last_result": -2147024894, "last_result_text": "failed"}))
    assert not win.home.health.isHidden()
    assert "missing" in win.home.health.text.text()


def test_missing_program_warning_needs_task_schedulers_verdict(qt):
    """A path schtasks mangled (best-fit 'Pawel' for 'Paweł') looks missing
    to us. Only Task Scheduler's 'file not found' result counts."""
    win = qt.make()
    win._on_state(_state(stale=False, schedule={
        "program": r"C:\Users\Pawel\w.exe", "program_exists": False,
        "last_result": 0, "last_result_text": "succeeded"}))
    assert win.home.health.isHidden()


def test_failed_daily_sync_is_shown_on_home(qt):
    win = qt.make()
    win._on_state(_state(stale=False, daily={
        "ok": False, "finished_at": "2026-10-06T01:00:00+00:00",
        "message": "no password saved"}))
    assert "no password saved" in win.home.health.text.text()
    assert not win.home.health.isHidden()
    assert win.side_status.text().startswith("Automatic sync isn't working")
    assert win.side_dot._key == "err_icon"


def test_sidebar_says_what_home_says(qt):
    """It said "Up to date" in green while Home said there's no backup."""
    win = qt.make()
    win._on_state(_state(stale=False, backups=[]))
    assert win.home.title.text() == "No iPhone backup on this PC"
    assert win.side_status.text().startswith("No backup on this PC")
    assert win.side_dot._key == "warn_icon"
    import datetime as dt
    fresh = dict(_backups()[1], last_backup_iso=dt.datetime.now(
        dt.timezone.utc).isoformat())
    win._on_state(_state(stale=False, backups=[fresh]))
    assert win.side_status.text().startswith("Up to date")
    assert win.side_dot._key == "ok_icon"


def test_icon_buttons_keep_their_gap_when_relabelled(qt):
    from PySide6.QtWidgets import QPushButton

    from whatsapp_recall import qtstyle
    b = qtstyle.button("Save password…", None, qtstyle.G.LOCK)
    b.setText("Change…")
    assert QPushButton.text(b) == " Change…"     # what Qt paints
    assert b.text() == "Change…"
    plain = qtstyle.button("Done", "primary")
    plain.setText("Close")
    assert QPushButton.text(plain) == "Close"


def test_pending_chats_get_a_review_prompt(qt):
    win = qt.make()
    win._on_state(_state(stale=False, selection={
        "mode": "selected", "pending": 3, "included": 4, "left_out": 0,
        "palette": []}))
    assert win.home.title.text() == "3 new chats are waiting"
    assert win.nav["chats"]._badge == "3"


def test_first_run_offers_setup(qt):
    win = qt.make()
    state = _state()
    state["users"] = []
    win._on_state(state)
    assert win.home.title.text() == "Build your archive"
    assert not win.home.setup.isHidden()
    assert win.home.primary.text() == "Build my archive"
    win.home.pick_some.setChecked(True)
    assert win.home.primary.text() == "Choose chats…"
    assert not win.home.pick_all.isChecked()
    assert win.home.glance.isHidden()          # nothing to summarize yet


def test_a_new_iphone_is_offered(qt):
    win = qt.make()
    win._on_state(_state(backups=_backups()[:1]))   # only OTHER is here
    assert win.home.title.text() == "Is this your new iPhone?"
    calls = _capture_sync(win)
    win.hero_action("primary")
    assert calls == [("OTHER", False)]


def test_the_credit_line_is_on_screen(qt):
    win = qt.make()
    assert win.credit.text() == "Created by David Sherizen"


# --- the Chats page ---------------------------------------------------------

def _chats_window(qt, **state):
    _archive(qt.store_root)
    win = qt.make()
    win._on_state(_state(stale=False, **state))
    win.go("chats")
    return win


def test_chats_list_comes_from_the_archive(qt):
    win = _chats_window(qt)
    rows = _rows(win)
    assert set(rows) == {ALEX, GROUP}
    assert rows[ALEX]["message_count"] == 3
    assert win.chats.proxy.rowCount() == 2
    assert not win.chats.dirty()
    assert win.chats.changes.isHidden()


def test_switching_a_chat_off_is_staged_and_explained(qt):
    win = _chats_window(qt)
    c = _rows(win)[GROUP]
    win.chats._set([c], False)
    assert win.chats.dirty()
    assert not win.chats.changes.isHidden()
    assert win.chats.changes_title.text() == "1 chat will leave your archive."
    assert "2 messages" in win.chats.changes_text.text()
    assert win.nav["chats"]._badge == "dot"
    win.chats._set([c], True)               # back to how it was
    assert not win.chats.dirty()
    win.chats._set([c], False)
    win.chats.discard()
    assert not win.chats.dirty() and win.chats.staged == {}


def test_staged_switches_survive_searching(qt):
    win = _chats_window(qt)
    win.chats.search.setText("deal")
    assert win.chats.proxy.rowCount() == 1
    win.chats.toggle_index(win.chats.proxy.index(0, 2))
    win.chats.search.setText("")
    assert win.chats.proxy.rowCount() == 2
    assert win.chats.staged == {GROUP: False}


def test_switch_to_selected_mode_removes_nothing_by_itself(qt):
    """The old picker started every box unticked: switching mode and
    saving would have purged the whole archive."""
    win = _chats_window(qt)
    win.chats.set_mode("selected")
    assert win.chats.dirty()
    assert all(win.chats.included(c) for c in win.chats.catalog["chats"])
    assert win.chats.decisions() == {ALEX: True, GROUP: True}
    assert "wait for your OK" in win.chats.changes_title.text()


def test_saving_leaves_the_chat_out_of_the_archive(qt, monkeypatch):
    from whatsapp_recall.store import store_path
    win = _chats_window(qt)
    asked = []
    monkeypatch.setattr(win, "confirm_destructive",
                        lambda title, text, ok: asked.append(title) or True)
    win.chats._set([_rows(win)[GROUP]], False)
    win.chats.save()
    assert asked == ["Leave out 1 chat?"]
    conn = sqlite3.connect(store_path(qt.store_root, "dana"))
    assert conn.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                        (GROUP,)).fetchone()[0] == 0
    conn.close()
    rows = _rows(win)                       # reloaded after saving
    assert rows[GROUP]["in_archive"] is False
    assert rows[GROUP]["decision"] is False
    assert rows[GROUP]["name"] == "Deal Group"   # from the undo copy
    assert not win.chats.dirty()


def test_cancelling_the_confirmation_changes_nothing(qt, monkeypatch):
    from whatsapp_recall.store import store_path
    win = _chats_window(qt)
    monkeypatch.setattr(win, "confirm_destructive", lambda *a: False)
    win.chats._set([_rows(win)[GROUP]], False)
    win.chats.save()
    conn = sqlite3.connect(store_path(qt.store_root, "dana"))
    assert conn.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                        (GROUP,)).fetchone()[0] == 2
    conn.close()
    assert win.chats.dirty()                # still staged, nothing lost


def test_switching_a_chat_back_on_syncs_it_in(qt, monkeypatch):
    win = _chats_window(qt)
    monkeypatch.setattr(win, "confirm_destructive", lambda *a: True)
    win.chats._set([_rows(win)[GROUP]], False)
    win.chats.save()
    calls = _capture_sync(win)
    win.chats._set([_rows(win)[GROUP]], True)
    assert "will come in" in win.chats.changes_title.text()
    win.chats.save()
    assert calls == [(None, False)]


def test_tags_apply_at_once(qt):
    win = _chats_window(qt)
    win.chats._tag([_rows(win)[ALEX]], "Work", True)
    assert _rows(win)[ALEX]["tags"] == ["work"], qt.errors
    win.chats.load()
    assert _rows(win)[ALEX]["tags"] == ["work"]
    assert win.chats.tag_filter.findData("work") >= 0


def test_review_chats_shows_the_chats_the_daily_task_found(qt):
    """Home said "1 new chat is waiting", but Review opened the list loaded
    before the daily task found it: "No chats match"."""
    from whatsapp_recall.selection import update_selection
    win = _chats_window(qt)                      # list loaded, nothing waits

    def daily_task_found_one(cfg):
        cfg["mode"] = "selected"
        cfg["decisions"] = {ALEX: True, GROUP: True}
        cfg["pending"] = [{"jid": "15559990000@s.whatsapp.net",
                           "name": "New Person", "is_group": 0,
                           "message_count": 2, "last_ts": 1760000000,
                           "first_seen": "x"}]
        return True
    update_selection(qt.store_root, "dana", daily_task_found_one)
    win.go("home")
    win._on_state(_state(stale=False, selection={
        "mode": "selected", "pending": 1, "included": 2, "left_out": 0,
        "palette": []}))
    assert win.home.title.text() == "1 new chat is waiting"
    win.hero_action("primary")                   # Review chats
    assert win.chats.mode == "selected"
    assert win.chats.proxy.kind == "waiting"
    assert win.chats.proxy.rowCount() == 1


# --- backing up the iPhone (ADR 0011) ------------------------------------------

def _with_tool(win):
    from whatsapp_recall.devicebackup import BackupTool
    win.backup_tool = BackupTool(r"C:\fake\FakeBackup.exe", "Fake_x", "App")
    return win


def test_the_app_offers_to_back_up_the_iphone(qt, monkeypatch):
    import datetime as dt
    win = _with_tool(qt.make())
    fresh = dict(_backups()[1], last_backup_iso=dt.datetime.now(
        dt.timezone.utc).isoformat())
    win._on_state(_state(stale=False, backups=[fresh]))
    assert win._hero["secondary"] == ("Back up & sync", "backup")
    # Plugged in: the main button (and no automatic backup: it's fresh).
    monkeypatch.setattr(qt.qtapp, "connected_iphones", lambda: {"MINE"})
    win._check_devices()
    assert not win.backup_running
    assert win._hero["primary"] == ("Back up & sync", "backup")
    assert win.home.row_backup.detail.text().endswith("· plugged in")


def test_back_up_then_sync_the_new_backup(qt, monkeypatch):
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))
    during = {}

    def fake_backup(store, udid, progress=None, cancelled=None, tool=None):
        during.update(udid=udid, title=win.home.title.text(),
                      side=win.side_status.text().splitlines()[0],
                      sync_allowed=win.start_sync())
        return {"udid": udid, "seconds": 75}
    monkeypatch.setattr(qt.qtapp.core, "backup_iphone", fake_backup)
    # The last backup is weeks old, so backing up is the main button.
    assert win._hero["primary"] == ("Back up & sync", "backup")
    win.hero_action("primary")
    assert during == {"udid": "MINE", "title": "Backing up your iPhone",
                      "side": "Backing up iPhone · step 1 of 4",
                      "sync_allowed": False}
    assert "backed up (1:15)" in win.last_result
    calls = _capture_sync(win)
    win._on_state(_state(stale=False))              # Apple marked it done
    assert calls == [("MINE", False)]
    assert win._sync_after_backup is None


def test_plugging_in_the_iphone_backs_it_up_once(qt, monkeypatch):
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))              # last backup: Oct 5
    started, plugged = [], set()
    monkeypatch.setattr(win, "start_backup", lambda udid=None, auto=False:
                        started.append((udid, auto)) or True)
    monkeypatch.setattr(qt.qtapp, "connected_iphones", lambda: set(plugged))
    plugged.add("OTHER")                            # someone else's phone
    win._check_devices()
    assert started == []
    plugged.add("MINE")
    win._check_devices()
    win._check_devices()                            # still plugged in
    assert started == [("MINE", True)]
    plugged.clear()
    win._check_devices()
    plugged.add("MINE")                             # plugged in again
    win._check_devices()
    assert started == [("MINE", True)] * 2
    win.settings.setValue("auto_backup", False)     # switched off
    plugged.clear()
    win._check_devices()
    plugged.add("MINE")
    win._check_devices()
    assert len(started) == 2


def test_a_failed_backup_offers_to_try_again(qt, monkeypatch):
    from whatsapp_recall.devicebackup import DeviceBackupError
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))

    def unreachable(*a, **k):
        raise DeviceBackupError("Couldn't reach your iPhone. Connect it "
                                "with its cable, unlock it, and try again.")
    monkeypatch.setattr(qt.qtapp.core, "backup_iphone", unreachable)
    win.start_backup()
    assert win.home.title.text() == "The iPhone backup didn't finish"
    assert "Couldn't reach your iPhone" in win.home.text.text()
    assert win._hero["primary"] == ("Try again", "backup")
    assert not win.backup_running and win._sync_after_backup is None


def test_stopping_a_backup_is_not_an_error(qt, monkeypatch):
    from whatsapp_recall.devicebackup import BackupCancelled
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))

    def stopped_midway(store, udid, progress=None, cancelled=None,
                       tool=None):
        assert win._hero["secondary"] == ("Stop", "cancel_backup")
        win.hero_action("secondary")                # the user clicks Stop
        assert cancelled()
        raise BackupCancelled("The backup was stopped.")
    monkeypatch.setattr(qt.qtapp.core, "backup_iphone", stopped_midway)
    win.start_backup()
    assert win.last_error is None and "stopped" in win.last_result


def test_backup_progress_shows_the_real_stage(qt, monkeypatch, caplog):
    """Dana, watching a spinner for 4 minutes: "does this mean that it
    thinks my iPhone is not unlocked yet?" Each stage now says what's
    happening, and the bar fills only when there's a real estimate."""
    import logging

    from whatsapp_recall.devicebackup import COPYING, BackupProgress
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))
    seen = {}

    def fake_backup(store, udid, progress=None, cancelled=None, tool=None):
        win.render_home()
        seen["waiting"] = (win.home.text.text(),
                           win.home.progress.maximum())
        progress(BackupProgress(stage=COPYING, elapsed=400, stage_elapsed=30,
                                files=54, bytes=280_000_000, eta=95,
                                fraction=0.25))
        win._on_tick()                       # what the 1-second timer does
        seen["copying"] = (win.home.text.text(), win.home.progress.maximum(),
                           win.home.progress.value(),
                           win.side_status.text().splitlines()[0])
        return {"udid": udid, "seconds": 500}
    monkeypatch.setattr(qt.qtapp.core, "backup_iphone", fake_backup)
    with caplog.at_level(logging.INFO, logger="whatsapp_recall"):
        win.start_backup()
    text, busy = seen["waiting"]
    assert text.startswith("Step 1 of 4 · Waiting for your iPhone\n")
    assert "passcode" in text and busy == 0          # 0 = the busy animation
    assert seen["copying"] == (
        "Step 3 of 4 · Copying from your iPhone\n54 files, 280 MB so far · "
        "about 2 minutes left", 1000, 250, "Backing up iPhone · step 3 of 4")
    logged = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("backup start (by hand)") for m in logged)
    assert any(m.startswith("backup ok") for m in logged)


def test_no_second_backup_right_after_one_finishes(qt, monkeypatch):
    """2026-10-22: a backup finished and another started by itself 17
    seconds later, before the new backup had been read (the state still said
    it was hours old), costing a second passcode and ten minutes."""
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))           # this state: backed up Oct 5
    _capture_sync(win)
    plugged = {"MINE"}
    monkeypatch.setattr(qt.qtapp, "connected_iphones", lambda: set(plugged))
    runs = []
    monkeypatch.setattr(qt.qtapp.core, "backup_iphone",
                        lambda store, udid, progress=None, cancelled=None,
                        tool=None: runs.append(udid) or {"udid": udid,
                                                          "seconds": 400})

    def blip():                                  # gone and back over USB
        plugged.clear()
        win._check_devices()
        plugged.add("MINE")
        win._check_devices()
    win._check_devices()                         # plugged in: one backup
    assert runs == ["MINE"]
    blip()
    win._on_state(_state(stale=False))           # still the old date
    assert runs == ["MINE"]
    # Past the cool-down, this window still knows it has just backed up.
    win._backup_ended -= qt.qtapp.AUTO_BACKUP_COOLDOWN_S + 1
    blip()
    assert runs == ["MINE"]
    win.start_backup()                           # a click works any time
    assert runs == ["MINE", "MINE"]


def test_a_backup_stopped_part_way_says_so(qt):
    """Stop during Apple's final step left the folder marked "uploading":
    Home said "Your iPhone is backing up…" forever."""
    import datetime as dt
    win = _with_tool(qt.make())
    now = dt.datetime.now(dt.timezone.utc)
    stuck = dict(_backups()[1], complete=False,
                 state_note="backup in progress or aborted (uploading)",
                 activity_iso=(now - dt.timedelta(minutes=40)).isoformat())
    win._on_state(_state(stale=False, backups=[stuck]))
    assert win._hero["title"] == "Your last iPhone backup didn't finish"
    assert win._hero["primary"] == ("Back up my iPhone", "backup")
    assert "10 messages" in win._hero["text"]
    live = dict(stuck, activity_iso=(now - dt.timedelta(minutes=1)).isoformat())
    win._on_state(_state(stale=False, backups=[live]))
    assert win._hero["title"] == "Your iPhone is backing up…"


def test_nothing_rereads_the_backup_folder_mid_backup(qt, monkeypatch):
    win = _with_tool(qt.make())
    win._on_state(_state(stale=False))
    monkeypatch.setattr(qt.qtapp.MainWindow, "refresh_state", _REAL_REFRESH)
    built = []
    monkeypatch.setattr(qt.qtapp.core, "build_state", lambda store, exports: (
        built.append(1) or _state(stale=False)))
    win.backup_running = True
    win.refresh_state()                          # e.g. the folder watcher
    assert built == []
    win.backup_running = False
    win.refresh_state()
    assert built == [1]


def test_without_apples_tool_the_app_points_at_apple_devices(qt):
    win = qt.make()
    state = _state(backups=[])
    win._on_state(state)
    assert win._hero["primary"] == ("Open Apple Devices", "apple")
    _with_tool(win)
    win._on_state(state)
    assert win._hero["primary"] == ("Back up my iPhone", "backup")


# --- the Messages page in the window ----------------------------------------

def test_the_messages_page_is_in_the_window(qt):
    """Read on first visit, Ctrl+F searches messages (except on Chats, where
    it filters the list), and a sync that changes the archive reloads it."""
    _archive(qt.store_root)
    win = qt.make()
    win._on_state(_state(stale=False))
    assert win.messages._loaded_for is None            # not read until opened
    win.go("messages")
    assert win.pages.currentWidget() is win.messages
    assert win.nav["messages"].isChecked()
    assert win.messages._loaded_for == "dana"
    win.go("home")
    win._focus_search()
    assert win.pages.currentWidget() is win.messages
    win.go("chats")
    win._focus_search()
    assert win.pages.currentWidget() is win.chats
    loads = []
    real = win.messages.load
    win.messages.load = lambda: loads.append(1) or real()
    win._on_state(_state(stale=False))                 # nothing changed
    win._on_state(_state(stale=False, messages=11))    # a sync added one
    assert loads == [1]


# --- passwords --------------------------------------------------------------

def test_wrong_saved_password_asks_again_instead_of_looping(qt, monkeypatch):
    from whatsapp_recall.sync import SyncError
    from whatsapp_recall.verify import PasswordError
    monkeypatch.setattr(qt.qtapp.core, "has_saved_password", lambda u: True)
    win = qt.make()
    win._on_state(_state(mine_encrypted=True, stale=False))
    tries = []

    def fake_sync(store, exports, user, path, password, full, progress,
                  remember=False, app=None):
        tries.append(password)
        if password != "right":
            try:
                raise PasswordError("Could not decrypt backup")
            except PasswordError as e:
                raise SyncError(str(e)) from e
        return {"sync": {"messages_upserted": 1}}
    monkeypatch.setattr(qt.qtapp.core, "sync_archive", fake_sync)
    prompts = []
    monkeypatch.setattr(win, "ask_password",
                        lambda title, msg, error=None, verify=None:
                        prompts.append(error) or ("right", True))
    assert win.start_sync()
    assert tries == [None, "right"]          # saved one, then the typed one
    assert len(prompts) == 1 and "saved password" in prompts[0]
    assert win.last_error is None


def test_password_is_asked_only_when_needed(qt, monkeypatch):
    win = qt.make()
    win._on_state(_state(mine_encrypted=True, stale=False))
    seen = []
    monkeypatch.setattr(qt.qtapp.core, "sync_archive",
                        lambda *a, **k: seen.append(a[4]) or {"sync": {}})
    monkeypatch.setattr(win, "ask_password",
                        lambda *a, **k: ("typed", False))
    win.start_sync()
    assert seen == ["typed"]
    monkeypatch.setattr(qt.qtapp.core, "has_saved_password", lambda u: True)
    monkeypatch.setattr(win, "ask_password",
                        lambda *a, **k: pytest.fail("asked again"))
    win.start_sync()
    assert seen == ["typed", None]           # the saved one is used


# --- threads ------------------------------------------------------------------

def test_background_callbacks_run_on_the_ui_thread(qt):
    """A worker's done/failed connected straight to a closure ran in the
    worker thread, and the closure touching widgets crashed the app."""
    from PySide6.QtCore import QEventLoop, QThread, QTimer
    from PySide6.QtWidgets import QApplication
    win = qt.make()
    loop = QEventLoop()
    where = {}

    def done(result):
        where["done"] = QThread.currentThread() is QApplication.instance(
        ).thread()
        where["result"] = result
        loop.quit()

    def fail(err):
        where["fail"] = QThread.currentThread() is QApplication.instance(
        ).thread()
        loop.quit()
    qt.real_run_bg(win, lambda _p: 42, done)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    assert where == {"done": True, "result": 42}
    qt.real_run_bg(win, lambda _p: 1 / 0, done, on_fail=fail)
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    assert where.get("fail") is True
    # A QThread destroyed while it still runs aborts the process, so the
    # threads must be over before the window can go: wait for each, then let
    # the relays run their clean-up.
    for thread, _worker, _relay in list(win._threads):
        thread.wait(5000)
    for _ in range(3):
        QApplication.processEvents()
    assert win._threads == []


# --- settings ---------------------------------------------------------------

def test_csv_saves_into_google_drive_and_starts_there_next_time(
        qt, monkeypatch, tmp_path):
    """ADR 0012: wherever the user picks, no warning, and the next save
    starts in that folder."""
    _archive(qt.store_root)
    win = qt.make()
    win._on_state(_state(stale=False))
    drive = tmp_path / "Google Drive" / "My Drive"
    drive.mkdir(parents=True)
    starts = []

    def pick(_parent, _title, start, _filter):
        starts.append(os.path.dirname(start))
        return str(drive / "w.csv"), "CSV files (*.csv)"
    monkeypatch.setattr(qt.qtapp.QFileDialog, "getSaveFileName", pick)
    win.export_csv()
    assert qt.errors == []
    assert (drive / "w.csv").is_file()
    assert not win.settings_page.saved_banner.isHidden()
    win.export_csv()
    assert starts[-1] == str(drive)


def test_csv_after_every_sync_switch(qt, monkeypatch, tmp_path):
    """ADR 0015: switching it on asks for a folder and writes the copy
    there now; cancelling leaves it off; switching off keeps the file."""
    _archive(qt.store_root)
    win = qt.make()
    win._on_state(_state(stale=False))
    p = win.settings_page
    drive = tmp_path / "Google Drive" / "My Drive"
    drive.mkdir(parents=True)
    answer = [""]
    monkeypatch.setattr(qt.qtapp.QFileDialog, "getExistingDirectory",
                        lambda *a: answer[0])
    p.csv_auto_toggle.setChecked(True)               # cancelled
    assert not p.csv_auto_toggle.isChecked()
    assert qt.qtapp.core.auto_csv(win.exports_root, win.user) is None
    answer[0] = str(drive)
    p.csv_auto_toggle.setChecked(True)
    assert qt.errors == []
    assert p.csv_auto_toggle.isChecked()
    assert (drive / f"WhatsApp {win.user}" / f"WhatsApp {win.user} index.md").is_file()
    assert str(drive) in p.csv_auto_state.text()
    assert not p.saved_banner.isHidden()
    p.csv_auto_toggle.setChecked(False)
    assert qt.qtapp.core.auto_csv(win.exports_root, win.user) is None
    assert (drive / f"WhatsApp {win.user}" / f"WhatsApp {win.user} index.md").is_file()


def test_schedule_applies_when_switched_on(qt, monkeypatch):
    win = qt.make()
    win._on_state(_state(stale=False))
    calls = []
    monkeypatch.setattr(qt.qtapp.core, "schedule",
                        lambda user, path, hhmm: calls.append(
                            (user, path, hhmm)))
    win.settings_page.sched_toggle.click()
    assert calls == [("dana", "P-MINE", "21:00")]


def test_encrypted_schedule_saves_a_checked_password(qt, monkeypatch):
    win = qt.make()
    win._on_state(_state(mine_encrypted=True, stale=False))
    saved, calls, asked = [], [], []
    monkeypatch.setattr(qt.qtapp.core, "remember_backup_password",
                        lambda u, pw: saved.append((u, pw)))
    monkeypatch.setattr(qt.qtapp.core, "schedule",
                        lambda *a: calls.append(a))
    monkeypatch.setattr(win, "ask_password",
                        lambda title, msg, error=None, verify=None:
                        asked.append(verify) or ("pw", True))
    win.set_schedule(True, "21:30")
    assert asked and asked[0] is not None     # verified before saving
    assert saved == [("dana", "pw")]
    assert calls == [("dana", "P-MINE", "21:30")]


def test_dark_theme_switches_live(qt):
    from PySide6.QtWidgets import QApplication

    from whatsapp_recall import qtstyle
    win = qt.make()
    win._on_state(_state(stale=False))
    qtstyle.apply_theme(QApplication.instance(), True)
    assert qtstyle.is_dark()
    win.restyle()
    qtstyle.apply_theme(QApplication.instance(), False)
    assert not qtstyle.is_dark()


def test_friendly_times():
    import datetime as dt

    from whatsapp_recall import qtapp
    now = dt.datetime.now().astimezone()
    assert qtapp.friendly(now.isoformat()).startswith("today at ")
    assert qtapp.friendly(None) == "never"
    assert qtapp._task_time("N/A") == "not yet"
    assert qtapp._task_time("garbage") == "at garbage"
    stamp = now.strftime("%m/%d/%Y %I:%M:%S %p")
    assert qtapp._task_time(stamp).startswith("today at ")
