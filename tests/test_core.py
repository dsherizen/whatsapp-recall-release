"""Tests for the UI-agnostic core (core.py) that the native Qt app calls.

These replace the old test_webapp.py: the HTTP layer is gone, so the logic it
used to exercise over JSON endpoints is now exercised directly. The whole
class of localhost-server vulnerabilities the old guard defended against no
longer exists — there is no server.
"""

import os

from whatsapp_recall import core
from whatsapp_recall.store import open_store, store_path


def _make_store(store_root, user="tester"):
    db = store_path(store_root, user)
    conn = open_store(db)
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('A@s','Al',0,0,0,10)")
    conn.commit()
    conn.close()
    return db


# ---------- helpers ----------

def test_backup_is_newer():
    assert core.backup_is_newer("2026-07-01T10:00:00+00:00",
                                "2026-07-02T10:00:00+00:00") is True
    assert core.backup_is_newer("2026-07-02T10:00:00+00:00",
                                "2026-07-01T10:00:00+00:00") is False
    # garbage / missing must never crash or report stale
    assert core.backup_is_newer(None, "2026-07-02T10:00:00+00:00") is False
    assert core.backup_is_newer("not a date", "also not") is False
    assert core.backup_is_newer("2026-07-01T10:00:00",
                                "2026-07-02T10:00:00+00:00") is False


def test_default_user_name_cleaned(monkeypatch):
    monkeypatch.setattr(core.getpass, "getuser", lambda: "Dana Sherize-1")
    assert core.default_user_name() == "dana_sherize_1"
    monkeypatch.setattr(core.getpass, "getuser", lambda: "危险!!")
    assert core.default_user_name() is None


def test_default_archive_is_the_existing_one(monkeypatch):
    """The Windows login 'JaneDoe' must not beat the real archive
    'dana'. Before Phase 20 the app opened on an empty 'janedoe'."""
    monkeypatch.setattr(core.getpass, "getuser", lambda: "JaneDoe")
    assert core.pick_default_user([]) == "janedoe"
    assert core.pick_default_user([
        {"user": "dana", "store_exists": True,
         "last_sync_at": "2026-09-14T17:46:07+00:00"},
        {"user": "alex", "store_exists": True,
         "last_sync_at": "2026-08-01T00:00:00+00:00"}]) == "dana"


def test_valid_user():
    assert core.valid_user("dana") is True
    assert core.valid_user("..") is False
    assert core.valid_user("") is False
    assert core.valid_user("has space") is False


# ---------- selection ----------

def test_apply_selection_roundtrip_and_purge(tmp_path):
    store_root = tmp_path / "store"
    db = _make_store(store_root)
    conn = open_store(db)
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
                 "text) VALUES('s1','A@s',0,10,'hello')")
    conn.commit()
    conn.close()

    res = core.apply_selection(store_root, "tester", mode="selected",
                               decisions={"A@s": True},
                               palette=["Work", "work", "  Family "])
    assert res["mode"] == "selected"
    assert res["decisions"] == {"A@s": True}
    assert res["palette"] == ["work", "family"]

    # exclude flip -> immediate stash + purge
    res = core.apply_selection(store_root, "tester",
                               decisions={"A@s": False})
    assert res["purged"] == 1
    conn = open_store(db)
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    conn.close()
    from whatsapp_recall.recovery import open_recovery
    rec = open_recovery(store_root, "tester")
    assert rec.execute("SELECT text FROM messages "
                       "WHERE chat_jid='A@s'").fetchone()[0] == "hello"
    rec.close()


def test_apply_selection_skips_purge_during_sync(tmp_path):
    store_root = tmp_path / "store"
    db = _make_store(store_root)
    conn = open_store(db)
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
                 "text) VALUES('s1','A@s',0,10,'hi')")
    conn.commit()
    conn.close()
    core.apply_selection(store_root, "tester", mode="selected",
                         decisions={"A@s": True})
    res = core.apply_selection(store_root, "tester",
                               decisions={"A@s": False}, sync_running=True)
    assert res["purged"] == 0        # deferred to the next sync
    conn = open_store(db)
    assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    conn.close()


def test_peek_chats_lists_backup_chats(tmp_path, monkeypatch):
    from test_sync_export import make_source
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)

    def fake_materialize(backup_dir, passphrase_provider, out_path,
                         app=None):
        import shutil as _sh
        _sh.copy(src_path, out_path)
    monkeypatch.setattr(core, "materialize_chatstorage", fake_materialize)

    store_root = tmp_path / "store"
    core.apply_selection(store_root, "tester", mode="selected",
                         decisions={"1203630-163@g.us": False})
    out = core.peek_chats(store_root, "tester", "C:/fake/backup", None)
    assert out["mode"] == "selected"
    by_jid = {c["jid"]: c for c in out["chats"]}
    assert set(by_jid) == {"15551234567@s.whatsapp.net", "1203630-163@g.us"}
    assert by_jid["1203630-163@g.us"]["decision"] is False
    assert by_jid["15551234567@s.whatsapp.net"]["decision"] is None


# ---------- state ----------

def test_build_state_selection_summary_and_stale(tmp_path, monkeypatch):
    from whatsapp_recall.discover import BackupInfo
    from whatsapp_recall.store import set_state
    store_root, exports_root = tmp_path / "store", tmp_path / "exports"
    db = _make_store(store_root)
    conn = open_store(db)
    set_state(conn, "last_sync_at", "2026-07-01T10:00:00+00:00")
    set_state(conn, "backup_udid", "UDID-1")
    conn.commit()
    conn.close()
    core.apply_selection(store_root, "tester", mode="selected",
                         decisions={"A@s": True})

    monkeypatch.setattr(core, "discover_backups", lambda: [
        BackupInfo(path="X", udid="UDID-1", complete=True,
                   last_backup_iso="2026-07-02T09:00:00+00:00")])
    st = core.build_state(store_root, exports_root)
    assert st["users"][0]["stale"] is True
    assert st["users"][0]["selection"]["mode"] == "selected"
    assert st["users"][0]["selection"]["included"] == 1


# ---------- tags ----------

def test_set_tag_roundtrip_and_unknown(tmp_path):
    store_root = tmp_path / "store"
    _make_store(store_root)
    core.set_tag(store_root, "tester", "A@s", "work", add=True)
    chats = core.list_chats(store_root, "tester")
    assert chats[0]["tags"] == ["work"]
    core.set_tag(store_root, "tester", "A@s", "work", add=False)
    assert core.list_chats(store_root, "tester")[0]["tags"] == []
    import pytest
    with pytest.raises(ValueError):
        core.set_tag(store_root, "tester", "ZZ@s", "work", add=True)


# ---------- backup password resolution + privacy forget ----------

def _fake_sync_export(monkeypatch, seen):
    from whatsapp_recall.export import ExportReport
    from whatsapp_recall.sync import SyncReport

    def fake_run_sync(backup_dir, store_root, user, passphrase_provider,
                      progress=None, force_full=False, app=None):
        seen["pw"] = passphrase_provider()
        return SyncReport(
            user=user, store_file="x", full_sync=False, high_water_before=0,
            high_water_after=1, messages_upserted=0, messages_skipped_no_chat=0,
            chats_upserted=0, contacts_known=0, store_message_count=0,
            updated_chats=[])

    def fake_run_export(store_root, exports_root, user, window):
        return ExportReport(user=user, export_file="x.csv", window=window,
                            cutoff_utc="", chats=0, messages=0, size_bytes=0)

    monkeypatch.setattr(core, "run_sync", fake_run_sync)
    monkeypatch.setattr(core, "run_export", fake_run_export)


def test_sync_uses_saved_password(tmp_path, monkeypatch):
    seen = {}
    _fake_sync_export(monkeypatch, seen)
    monkeypatch.setattr(core.credentials, "load_password", lambda u: "SAVED")
    core.sync_archive(tmp_path / "s", tmp_path / "e", "tester", "C:/b",
                      None, False, lambda m: None)
    assert seen["pw"] == "SAVED"


def test_sync_remembers_typed_password_only_on_success(tmp_path, monkeypatch):
    seen, saved = {}, {}
    _fake_sync_export(monkeypatch, seen)
    monkeypatch.setattr(core.credentials, "load_password", lambda u: None)
    monkeypatch.setattr(core.credentials, "save_password",
                        lambda u, p: saved.update(user=u, pw=p) or True)
    core.sync_archive(tmp_path / "s", tmp_path / "e", "tester", "C:/b",
                      "TYPED", False, lambda m: None, remember=True)
    assert seen["pw"] == "TYPED"
    assert saved == {"user": "tester", "pw": "TYPED"}


def test_sync_no_remember_does_not_save(tmp_path, monkeypatch):
    seen, saved = {}, {}
    _fake_sync_export(monkeypatch, seen)
    monkeypatch.setattr(core.credentials, "load_password", lambda u: None)
    monkeypatch.setattr(core.credentials, "save_password",
                        lambda u, p: saved.update(hit=True) or True)
    core.sync_archive(tmp_path / "s", tmp_path / "e", "tester", "C:/b",
                      "TYPED", False, lambda m: None, remember=False)
    assert saved == {}


def test_purge_recovery_deletes_stash(tmp_path):
    from whatsapp_recall.recovery import open_recovery, recovery_path
    store_root = tmp_path / "store"
    open_recovery(store_root, "tester").close()
    assert recovery_path(store_root, "tester").is_file()
    assert core.purge_recovery(store_root, "tester") is True
    assert not recovery_path(store_root, "tester").is_file()
    assert core.purge_recovery(store_root, "tester") is False


# ---------- Qt GUI construction smoke ----------

def test_mainwindow_constructs_headless(tmp_path, monkeypatch):
    """Build the real window offscreen and render a fake state synchronously —
    catches Qt wiring/name errors without a display or background threads."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from whatsapp_recall import qtapp

    # Neutralize the calls __init__ fires that would touch the real machine
    # (backup scan / PowerShell / the registry) and spin up threads.
    from PySide6.QtCore import QSettings
    ini = str(tmp_path / "settings.ini")
    monkeypatch.setattr(qtapp, "QSettings",
                        lambda *a: QSettings(ini, QSettings.IniFormat))
    monkeypatch.setattr(qtapp.MainWindow, "refresh_state", lambda self: None)
    monkeypatch.setattr(qtapp.MainWindow, "_probe_apple_devices",
                        lambda self: None)

    monkeypatch.setattr(qtapp.MainWindow, "run_bg",
                        lambda self, fn, done, on_progress=None,
                        on_fail=None: done(fn(lambda m: None)))
    app = QApplication.instance() or QApplication([])
    win = qtapp.MainWindow(tmp_path / "store", tmp_path / "exports")
    assert win.windowTitle() == qtapp.APP_TITLE
    assert win.pages.count() == 4          # Home, Messages, Chats, Settings
    assert len(qtapp.PAGES) == win.pages.count()

    # Drive the dashboard render path with a fake "up to date" state.
    win.apple_installed = True
    win._on_state({
        "backups": [{"path": "X", "device_name": "iPhone",
                     "last_backup_date": "2026-07-02 09:00 UTC",
                     "encrypted": False, "complete": True,
                     "last_backup_iso": "2026-07-02T09:00:00+00:00"}],
        "users": [{"user": "tester", "store_exists": True, "stale": False,
                   "messages": 100, "chats": 5,
                   "last_sync_at": "2026-07-02T10:00:00+00:00"}],
        "default_user": "tester"})
    assert "up to date" in win.home.title.text().lower()
    assert win.selected_backup()["path"] == "X"
    win.close()


def test_sync_that_purges_removes_the_csv(tmp_path, monkeypatch):
    from whatsapp_recall.export import EXPORT_FILENAME
    from whatsapp_recall.store import set_state
    from whatsapp_recall.sync import SyncReport

    def fake_run_sync(*a, **kw):
        # A purge counts itself in the archive (sync.stash_and_purge); that
        # count, not the report, is what marks CSV copies stale.
        conn = open_store(store_path(tmp_path / "s", "tester"))
        set_state(conn, "purge_gen", "1")
        conn.commit()
        conn.close()
        return SyncReport(
            user="tester", store_file="x", full_sync=False,
            high_water_before=0, high_water_after=1, messages_upserted=0,
            messages_skipped_no_chat=0, chats_upserted=0, contacts_known=0,
            store_message_count=0, updated_chats=[], purged_chats=1)
    monkeypatch.setattr(core, "run_sync", fake_run_sync)
    monkeypatch.setattr(core.credentials, "load_password", lambda u: None)
    csv = tmp_path / "e" / "tester" / EXPORT_FILENAME
    csv.parent.mkdir(parents=True)
    csv.write_text("old,with,excluded,chat", encoding="utf-8")
    out = core.sync_archive(tmp_path / "s", tmp_path / "e", "tester", "C:/b",
                            None, False, lambda m: None)
    assert out["csv_removed"] is True and not csv.exists()
