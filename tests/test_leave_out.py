"""Leaving chats out in mode "all" (ADR 0010).

Decisions count in both modes; the mode only decides chats nobody has
decided on. So "every chat except these" works: the switched-off chats stay
out (purged, scrubbed, contacts pruned), and new chats still come in by
themselves. Before this, mode "all" ignored decisions, and leaving one chat
out meant switching to "only chats I choose" and ticking every other chat.
"""

import shutil
import sqlite3
import time

import pytest
from test_privacy import SECRET, _file_bytes, _source_with_secret
from test_selection import GROUP, ALEX, _patch_extract, _run, _store_conn
from test_sync_export import cd, make_source

from whatsapp_recall import core
from whatsapp_recall.merge import merge_archive
from whatsapp_recall.recovery import STASH_DAYS, open_recovery, stashed_jids
from whatsapp_recall.selection import (
    is_allowed,
    left_out_jids,
    load_selection,
    save_selection,
    selection_path,
)
from whatsapp_recall.store import get_state, open_store, store_path
from whatsapp_recall.sync import SyncError

NEWCOMER = "15557770000@s.whatsapp.net"


def _decide(tmp_path, decisions, mode="all"):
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


def _count(tmp_path, jid):
    conn = _store_conn(tmp_path)
    try:
        return conn.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                            (jid,)).fetchone()[0]
    finally:
        conn.close()


def _chat_jids(tmp_path):
    conn = _store_conn(tmp_path)
    try:
        return {r[0] for r in conn.execute("SELECT jid FROM chats")}
    finally:
        conn.close()


def _add_new_chat(src_path):
    """A chat that appears on the phone after the first sync."""
    conn = sqlite3.connect(src_path)
    conn.execute("INSERT INTO ZWACHATSESSION VALUES (4, ?, 'Newcomer', 0, 0,"
                 " ?)", (NEWCOMER, cd(int(time.time()))))
    conn.execute("INSERT INTO ZWAMESSAGE VALUES (200, 'st-200', 4, NULL, NULL,"
                 " 0, ?, NULL, 'hello, new here', ?, 0)",
                 (NEWCOMER, cd(int(time.time()))))
    conn.commit()
    conn.close()


# --- the selection helpers ----------------------------------------------------

def test_decisions_count_in_both_modes():
    cfg = {"mode": "all", "decisions": {ALEX: False, GROUP: True},
           "pending": [], "palette": []}
    assert left_out_jids(cfg) == {ALEX}
    assert not is_allowed(cfg, ALEX)
    assert is_allowed(cfg, GROUP) and is_allowed(cfg, NEWCOMER)
    cfg["mode"] = "selected"
    assert left_out_jids(cfg) == set()      # selected: include list rules
    assert is_allowed(cfg, GROUP)
    assert not is_allowed(cfg, ALEX) and not is_allowed(cfg, NEWCOMER)


# --- sync --------------------------------------------------------------------

def test_left_out_chat_never_enters_and_others_do(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _decide(tmp_path, {GROUP: False})
    report = _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0
    assert _count(tmp_path, ALEX) == 4
    # Everything else still comes in, status updates included (unlike
    # "only chats I choose", which only keeps chats you can pick).
    assert _chat_jids(tmp_path) == {ALEX, "status@broadcast"}
    assert report.import_mode == "all_except"
    assert report.pending_chats == 0


def test_switching_a_chat_off_purges_and_scrubs_it(tmp_path, monkeypatch):
    db = store_path(tmp_path / "store", "tester")
    _setup(tmp_path, monkeypatch, secret=True)
    _run(tmp_path)
    assert SECRET.encode() in _file_bytes(db)
    _decide(tmp_path, {GROUP: False})
    report = _run(tmp_path)
    assert report.purged_chats == 1
    assert _count(tmp_path, GROUP) == 0
    raw = _file_bytes(db)
    assert SECRET.encode() not in raw
    assert b"zebracornword" not in raw          # FTS tokens too
    assert _count(tmp_path, ALEX) == 4          # nothing else touched


def test_switching_off_in_the_app_purges_right_away(tmp_path, monkeypatch):
    db = store_path(tmp_path / "store", "tester")
    _setup(tmp_path, monkeypatch, secret=True)
    _run(tmp_path)
    exports = tmp_path / "exports"
    core.export_csv(tmp_path / "store", exports, "tester")
    res = core.apply_selection(tmp_path / "store", "tester",
                               decisions={GROUP: False},
                               exports_root=exports)
    assert res["purged"] == 1 and res["deferred"] is False
    assert res["csv_removed"] is True
    assert SECRET.encode() not in _file_bytes(db)
    conn = open_store(db)
    assert get_state(conn, "import_mode") == "all_except"   # guard armed
    conn.close()


def test_new_chats_still_come_in_by_themselves(tmp_path, monkeypatch):
    src = _setup(tmp_path, monkeypatch)
    _decide(tmp_path, {GROUP: False})
    _run(tmp_path)
    _add_new_chat(src)
    report = _run(tmp_path)
    assert _count(tmp_path, NEWCOMER) == 1
    assert report.pending_chats == 0
    assert load_selection(tmp_path / "store", "tester")["pending"] == []


def test_switching_back_on_brings_the_whole_history(tmp_path, monkeypatch):
    """The chat's old messages sit below the high-water mark, and the undo
    copy holds what the phone no longer has. Both must come back."""
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    conn = _store_conn(tmp_path)
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
                 "text) VALUES('gone', ?, 0, 5, 'deleted from the phone')",
                 (GROUP,))
    conn.commit()
    conn.close()
    _decide(tmp_path, {GROUP: False})
    _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0
    _decide(tmp_path, {GROUP: True})
    report = _run(tmp_path)
    assert report.full_sync is False           # a backfill, not a re-read
    assert _count(tmp_path, GROUP) == 3        # 2 from the backup + 1 lost
    rec = open_recovery(tmp_path / "store", "tester")
    assert GROUP not in stashed_jids(rec)      # undo copy no longer needed
    rec.close()
    # Undeciding (no decision at all) means "in" under mode all, too.
    _decide(tmp_path, {})
    _run(tmp_path)
    assert _count(tmp_path, GROUP) == 3


def test_left_out_contacts_are_pruned(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    _decide(tmp_path, {ALEX: False})
    _run(tmp_path)
    conn = _store_conn(tmp_path)
    jids = {r[0] for r in conn.execute("SELECT jid FROM contacts")}
    conn.close()
    assert ALEX not in jids                    # the left-out partner
    assert "15550001111@s.whatsapp.net" in jids   # a sender still visible


def test_left_out_undo_copy_expires_others_do_not(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    _decide(tmp_path, {GROUP: False})
    _run(tmp_path)
    rec = open_recovery(tmp_path / "store", "tester")
    rec.execute("UPDATE stash_meta SET stashed_at = ?",
                (int(time.time()) - (STASH_DAYS + 3) * 86400,))
    rec.commit()
    rec.close()
    report = _run(tmp_path)
    assert report.expired_stash_chats == 1
    rec = open_recovery(tmp_path / "store", "tester")
    assert GROUP not in stashed_jids(rec)
    rec.close()


def test_lost_sidecar_guard_covers_left_out_chats(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _decide(tmp_path, {GROUP: False})
    _run(tmp_path)
    selection_path(tmp_path / "store", "tester").unlink()
    with pytest.raises(SyncError, match="switched off"):
        _run(tmp_path)
    assert _count(tmp_path, GROUP) == 0


def test_from_selected_to_all_keeps_explicit_no(tmp_path, monkeypatch):
    """Switching "only chats I choose" -> "all chats": undecided chats come
    in, but one the user explicitly switched off stays out."""
    _setup(tmp_path, monkeypatch)
    _decide(tmp_path, {ALEX: True, GROUP: False}, mode="selected")
    _run(tmp_path)
    assert _chat_jids(tmp_path) == {ALEX}
    _decide(tmp_path, {ALEX: True, GROUP: False}, mode="all")
    report = _run(tmp_path)
    assert report.full_sync is True            # widened: orphans retried too
    assert _count(tmp_path, GROUP) == 0
    assert "status@broadcast" in _chat_jids(tmp_path)


def test_merge_skips_left_out_chats(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)
    old = tmp_path / "old.db"
    shutil.copy(store_path(tmp_path / "store", "tester"), old)
    _decide(tmp_path, {GROUP: False})
    _run(tmp_path)
    r = merge_archive(tmp_path / "store", "tester", old)
    assert r.skipped_excluded_chats == 1
    assert _count(tmp_path, GROUP) == 0
    conn = _store_conn(tmp_path)
    jids = {r[0] for r in conn.execute("SELECT jid FROM contacts")}
    conn.close()
    assert "15550001111@s.whatsapp.net" not in jids   # only seen in GROUP


def test_exclusion_during_a_sync_wins_in_mode_all(tmp_path, monkeypatch):
    from whatsapp_recall import sync as sync_mod
    db = store_path(tmp_path / "store", "tester")
    _setup(tmp_path, monkeypatch, secret=True)
    _run(tmp_path)
    real = sync_mod.sync_messages

    def user_switches_off(*a, **kw):
        out = real(*a, **kw)
        res = core.apply_selection(tmp_path / "store", "tester",
                                   decisions={GROUP: False})
        assert res["deferred"] is True
        return out

    monkeypatch.setattr(sync_mod, "sync_messages", user_switches_off)
    report = _run(tmp_path)
    assert report.purged_chats == 1
    assert _count(tmp_path, GROUP) == 0
    assert SECRET.encode() not in _file_bytes(db)
