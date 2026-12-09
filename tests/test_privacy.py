"""Selective sync must actually keep excluded chats out of the attached folder
(ADR 0005 goal 1, hardened by ADR 0008). Before Phase 20 these all failed:

* purged text stayed readable in whatsapp.db's bytes (no secure_delete, no
  FTS optimize, no VACUUM);
* an excluded person's contacts row survived the switch to selected mode;
* excluding a chat while a sync ran was silently undone by the sync's
  end-of-run save of the stale config.
"""

import sqlite3

from test_selection import GROUP, ALEX, _patch_extract, _run, _store_conn
from test_sync_export import make_source

from whatsapp_recall import core
from whatsapp_recall import sync as sync_mod
from whatsapp_recall.export import EXPORT_FILENAME
from whatsapp_recall.locks import sync_lock
from whatsapp_recall.selection import load_selection, save_selection
from whatsapp_recall.store import store_path

SECRET = "ZEBRACORN-PRIVATE-MEDICAL-RESULTS"


def _source_with_secret(path):
    """The standard synthetic source plus a distinctive message in the group
    chat, so the test can look for its bytes on disk."""
    make_source(path)
    src = sqlite3.connect(path)
    src.executemany(
        "INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [(900 + i, f"st-secret-{i}", 2, 10, None, 0,
          "15559876543@s.whatsapp.net", None,
          f"{SECRET} number {i} zebracornword", 800000000 + i, 0)
         for i in range(50)])
    src.commit()
    src.close()


def _file_bytes(db_path):
    data = db_path.read_bytes()
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.is_file():
            data += side.read_bytes()
    return data


def _select(tmp_path, decisions, mode="selected"):
    cfg = load_selection(tmp_path / "store", "tester")
    cfg["mode"] = mode
    cfg["decisions"] = decisions
    save_selection(tmp_path / "store", "tester", cfg)


def _setup(tmp_path, monkeypatch):
    src_path = tmp_path / "ChatStorage.sqlite"
    _source_with_secret(src_path)
    _patch_extract(monkeypatch, src_path)
    (tmp_path / "backup").mkdir()
    return store_path(tmp_path / "store", "tester")


def test_excluding_via_sync_leaves_no_bytes_in_the_file(tmp_path,
                                                        monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    _run(tmp_path)                      # "all" mode: the secret goes in
    assert SECRET.encode() in _file_bytes(db)

    _select(tmp_path, {ALEX: True, GROUP: False})
    report = _run(tmp_path)
    assert report.purged_chats >= 1
    raw = _file_bytes(db)
    assert SECRET.encode() not in raw          # message content
    assert b"zebracornword" not in raw         # FTS index tokens
    conn = _store_conn(tmp_path)
    assert conn.execute("SELECT value FROM sync_state "
                        "WHERE key='scrub_pending'").fetchone()[0] == "0"
    conn.close()


def test_excluding_in_the_app_leaves_no_bytes_and_drops_csv(tmp_path,
                                                            monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)
    exports = tmp_path / "exports"
    core.export_csv(tmp_path / "store", exports, "tester")
    assert (exports / "tester" / EXPORT_FILENAME).is_file()

    res = core.apply_selection(tmp_path / "store", "tester",
                               decisions={GROUP: False},
                               exports_root=exports)
    assert res["purged"] == 1 and res["deferred"] is False
    assert res["csv_removed"] is True
    assert not (exports / "tester" / EXPORT_FILENAME).exists()
    raw = _file_bytes(db)
    assert SECRET.encode() not in raw
    assert b"zebracornword" not in raw


def test_switching_to_selected_prunes_excluded_contacts(tmp_path,
                                                        monkeypatch):
    _setup(tmp_path, monkeypatch)
    _run(tmp_path)                       # all mode: everyone is a contact
    conn = _store_conn(tmp_path)
    names = {r[0] for r in conn.execute("SELECT name FROM contacts")}
    conn.close()
    assert "Push-Only Person" in names   # only ever seen in the group

    _select(tmp_path, {ALEX: True, GROUP: False})
    _run(tmp_path)
    conn = _store_conn(tmp_path)
    names = {r[0] for r in conn.execute("SELECT name FROM contacts")}
    jids = {r[0] for r in conn.execute("SELECT jid FROM contacts")}
    conn.close()
    assert "Push-Only Person" not in names
    assert "15550001111@s.whatsapp.net" not in jids
    assert names == {"Alex"}             # the included chat's partner stays


def test_exclusion_made_during_a_sync_wins(tmp_path, monkeypatch):
    """The user unticks a chat while a sync is running. The sync must not
    write the stale config back. It must also purge the chat before it
    finishes."""
    db = _setup(tmp_path, monkeypatch)
    _select(tmp_path, {ALEX: True, GROUP: True})
    _run(tmp_path)

    real = sync_mod.sync_messages

    def sync_messages_and_user_excludes(*a, **kw):
        out = real(*a, **kw)
        # Mid-sync, the app saves an exclusion (the purge is deferred
        # because this sync holds the archive).
        res = core.apply_selection(tmp_path / "store", "tester",
                                   decisions={GROUP: False})
        assert res["deferred"] is True and res["purged"] == 0
        return out

    monkeypatch.setattr(sync_mod, "sync_messages",
                        sync_messages_and_user_excludes)
    report = _run(tmp_path)

    cfg = load_selection(tmp_path / "store", "tester")
    assert cfg["decisions"][GROUP] is False          # not clobbered back
    assert report.purged_chats == 1
    conn = _store_conn(tmp_path)
    assert conn.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                        (GROUP,)).fetchone()[0] == 0
    conn.close()
    assert SECRET.encode() not in _file_bytes(db)


def test_switch_to_selected_during_a_sync_purges_at_the_end(tmp_path,
                                                            monkeypatch):
    _setup(tmp_path, monkeypatch)
    real = sync_mod.sync_messages

    def flip_mode(*a, **kw):
        out = real(*a, **kw)
        core.apply_selection(tmp_path / "store", "tester", mode="selected",
                             decisions={ALEX: True})
        return out

    monkeypatch.setattr(sync_mod, "sync_messages", flip_mode)
    report = _run(tmp_path)            # started in "all" mode
    assert report.import_mode == "selected"
    conn = _store_conn(tmp_path)
    assert {r[0] for r in conn.execute("SELECT jid FROM chats")} == {ALEX}
    conn.close()


def test_apply_selection_defers_purge_while_another_process_syncs(tmp_path):
    store_root = tmp_path / "store"
    conn = core.open_store(store_path(store_root, "tester"))
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('A@s','Al',0,0,0,10)")
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, is_from_me, ts, "
                 "text) VALUES('s1','A@s',0,10,'hi')")
    conn.commit()
    conn.close()
    core.apply_selection(store_root, "tester", mode="selected",
                         decisions={"A@s": True})
    with sync_lock(store_root, "tester"):     # "the daily task is syncing"
        res = core.apply_selection(store_root, "tester",
                                   decisions={"A@s": False})
    assert res["deferred"] is True and res["purged"] == 0
    assert load_selection(store_root, "tester")["decisions"]["A@s"] is False
