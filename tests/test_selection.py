"""Selective sync (ADR 0005): sidecar config, filtered import, purge on
exclude, backfill on include, pending-new-chat detection."""

import shutil
import sqlite3
from types import SimpleNamespace

from test_sync_export import make_source

from whatsapp_recall import sync as sync_mod
from whatsapp_recall.selection import (
    included_jids,
    load_selection,
    record_pending,
    save_selection,
    selection_path,
)
from whatsapp_recall.store import store_path
from whatsapp_recall.sync import run_sync

ALEX = "15551234567@s.whatsapp.net"
GROUP = "1203630-163@g.us"


# ---------- sidecar module ----------

def test_selection_roundtrip(tmp_path):
    cfg = load_selection(tmp_path, "u")
    assert cfg["mode"] == "all" and cfg["decisions"] == {}
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True, GROUP: False}
    cfg["palette"] = ["work"]
    save_selection(tmp_path, "u", cfg)
    again = load_selection(tmp_path, "u")
    assert again["mode"] == "selected"
    assert again["decisions"] == {ALEX: True, GROUP: False}
    assert again["palette"] == ["work"]
    assert included_jids(again) == {ALEX}


def test_selection_sidecar_is_outside_attached_folder(tmp_path):
    # The attached folder is store/users/<user>/ — the sidecar must not be
    # under it, or excluded chat names would be readable by Claude.
    side = selection_path(tmp_path, "u")
    attached = store_path(tmp_path, "u").parent
    assert attached not in side.parents


def test_corrupt_sidecar_degrades_to_defaults(tmp_path):
    p = selection_path(tmp_path, "u")
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    cfg = load_selection(tmp_path, "u")
    assert cfg["mode"] == "all"
    assert included_jids(cfg) is None


def test_record_pending_merges_and_drops_decided():
    cfg = {"mode": "selected", "decisions": {ALEX: True},
           "pending": [], "palette": []}
    chats = [{"jid": ALEX, "name": "Alex", "is_group": 0,
              "message_count": 5},
             {"jid": GROUP, "name": "Deal Group", "is_group": 1,
              "message_count": 9}]
    n = record_pending(cfg, chats, "2026-07-17T00:00:00+00:00")
    assert n == 1 and cfg["pending"][0]["jid"] == GROUP
    # refresh keeps first_seen, updates the count
    chats[1]["message_count"] = 12
    record_pending(cfg, chats, "2026-07-18T00:00:00+00:00")
    assert cfg["pending"][0]["message_count"] == 12
    assert cfg["pending"][0]["first_seen"] == "2026-07-17T00:00:00+00:00"
    # once decided, it leaves pending
    cfg["decisions"][GROUP] = False
    assert record_pending(cfg, chats, "x") == 0


# ---------- selected-mode sync end-to-end ----------

def _patch_extract(monkeypatch, src_path):
    def fake_materialize(backup_dir, passphrase_provider, out_path, app=None):
        shutil.copy(src_path, out_path)
        return SimpleNamespace(backup_date="2026-07-17T00:00:00",
                               whatsapp_app="whatsapp", wal_note=None,
                               wal_bytes=0)
    monkeypatch.setattr(sync_mod, "materialize_chatstorage",
                        fake_materialize)


def _run(tmp_path, user="tester"):
    return run_sync(tmp_path / "backup", tmp_path / "store", user,
                    lambda: None)


def _store_conn(tmp_path, user="tester"):
    return sqlite3.connect(store_path(tmp_path / "store", user))


def test_selected_mode_imports_only_included(tmp_path, monkeypatch):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True}
    save_selection(tmp_path / "store", "tester", cfg)

    report = _run(tmp_path)
    assert report.import_mode == "selected"

    db = _store_conn(tmp_path)
    # Only a colleague's chat and messages are in the store:
    assert {r[0] for r in db.execute("SELECT jid FROM chats")} == {ALEX}
    assert {r[0] for r in db.execute(
        "SELECT DISTINCT chat_jid FROM messages")} == {ALEX}
    # The group's sender names must not leak via contacts:
    contact_names = {r[0] for r in db.execute("SELECT name FROM contacts")}
    assert "Sam" not in contact_names
    assert "Push-Only Person" not in contact_names
    # FTS only knows included text:
    assert db.execute("SELECT count(*) FROM messages_fts WHERE messages_fts "
                      "MATCH 'group'").fetchone()[0] == 0
    db.close()

    # The undecided group chat is pending in the sidecar; status@broadcast
    # (session type 3) is never offered:
    cfg = load_selection(tmp_path / "store", "tester")
    pend = {p["jid"] for p in cfg["pending"]}
    assert pend == {GROUP}
    assert report.pending_chats == 1


def test_flip_to_excluded_purges(tmp_path, monkeypatch):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True, GROUP: True}
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)

    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages "
                      "WHERE chat_jid=?", (GROUP,)).fetchone()[0] > 0
    db.close()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["decisions"][GROUP] = False
    save_selection(tmp_path / "store", "tester", cfg)
    report = _run(tmp_path)
    assert report.purged_chats == 1

    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages "
                      "WHERE chat_jid=?", (GROUP,)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM chats "
                      "WHERE jid=?", (GROUP,)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM messages_fts WHERE messages_fts "
                      "MATCH 'group'").fetchone()[0] == 0
    db.close()


def test_flip_to_included_backfills_history(tmp_path, monkeypatch):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True}
    save_selection(tmp_path / "store", "tester", cfg)
    r1 = _run(tmp_path)
    # High-water is at the source max — the group's rows are all below it.
    assert r1.high_water_after == 107

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["decisions"][GROUP] = True
    save_selection(tmp_path / "store", "tester", cfg)
    r2 = _run(tmp_path)
    assert r2.backfilled_chats == 1

    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages "
                      "WHERE chat_jid=?", (GROUP,)).fetchone()[0] == 2
    db.close()


def test_purge_is_reversible_even_for_archive_only_rows(tmp_path,
                                                        monkeypatch):
    """The 2026-07-17 incident: the archive can hold messages the current
    backup no longer has (deleted on the phone since an older sync). A purge
    must stash them; re-including the chat must bring them — and the chat's
    tags — back."""
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True, GROUP: True}
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)

    # Simulate history only the archive has: a row no backup contains,
    # plus a user tag (tags never exist in any backup).
    db = _store_conn(tmp_path)
    db.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
               "text) VALUES('st-archive-only', ?, 0, 5, "
               "'deleted from the phone long ago')", (GROUP,))
    db.execute("INSERT INTO chat_tags(chat_jid, tag) VALUES(?, 'work')",
               (GROUP,))
    db.commit()
    db.close()

    # Exclude -> purge (with stash)...
    cfg = load_selection(tmp_path / "store", "tester")
    cfg["decisions"][GROUP] = False
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                      (GROUP,)).fetchone()[0] == 0
    db.close()

    # ...re-include -> backup rows AND the archive-only row AND the tag.
    cfg = load_selection(tmp_path / "store", "tester")
    cfg["decisions"][GROUP] = True
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                      (GROUP,)).fetchone()[0] == 3  # 2 backup + 1 stashed
    assert db.execute("SELECT count(*) FROM messages "
                      "WHERE stanza_id='st-archive-only'").fetchone()[0] == 1
    assert db.execute("SELECT tag FROM chat_tags WHERE chat_jid=?",
                      (GROUP,)).fetchone()[0] == "work"
    # And the restored row is searchable again (FTS via insert trigger):
    assert db.execute("SELECT count(*) FROM messages_fts WHERE messages_fts "
                      "MATCH 'deleted'").fetchone()[0] == 1
    db.close()


def test_all_mode_is_unchanged(tmp_path, monkeypatch):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    report = _run(tmp_path)   # no sidecar at all
    assert report.import_mode == "all"
    assert report.pending_chats == 0

    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM chats").fetchone()[0] == 3
    assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 7
    db.close()


def test_selected_mode_nothing_chosen_imports_nothing(tmp_path, monkeypatch):
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    save_selection(tmp_path / "store", "tester", cfg)
    report = _run(tmp_path)

    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM chats").fetchone()[0] == 0
    db.close()
    # Both real chats await a decision:
    assert report.pending_chats == 2


# ---------- Phase 20: undo copies dropped once restored; back to "all" ----------

def test_reincluded_chat_leaves_the_stash_after_restore(tmp_path, monkeypatch):
    from whatsapp_recall.recovery import open_recovery, stashed_jids
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True, GROUP: True}
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    cfg = load_selection(tmp_path / "store", "tester")
    cfg["decisions"][GROUP] = False
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    rec = open_recovery(tmp_path / "store", "tester")
    assert GROUP in stashed_jids(rec)
    rec.close()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["decisions"][GROUP] = True
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    rec = open_recovery(tmp_path / "store", "tester")
    assert GROUP not in stashed_jids(rec)   # it's back in the archive
    rec.close()


def test_switching_back_to_all_rereads_everything_and_restores(tmp_path,
                                                               monkeypatch):
    """Selected mode advances the high-water mark past chats it skipped, so
    a later switch to "all" must re-read everything once. Before Phase 20,
    left-out chats' history never arrived."""
    src_path = tmp_path / "ChatStorage.sqlite"
    make_source(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "selected"
    cfg["decisions"] = {ALEX: True}
    save_selection(tmp_path / "store", "tester", cfg)
    _run(tmp_path)
    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                      (GROUP,)).fetchone()[0] == 0
    db.close()

    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = "all"
    save_selection(tmp_path / "store", "tester", cfg)
    report = _run(tmp_path)
    assert report.full_sync is True
    assert report.reset_reason == "switched back to all chats"
    db = _store_conn(tmp_path)
    assert db.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                      (GROUP,)).fetchone()[0] == 2
    db.close()
    # The next sync is incremental again.
    assert _run(tmp_path).full_sync is False
