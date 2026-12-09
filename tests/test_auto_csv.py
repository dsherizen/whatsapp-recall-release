"""A CSV copy kept up to date after every sync, in a folder the user picks
once (ADR 0015)."""

import csv

import pytest
from click.testing import CliRunner

from whatsapp_recall import cli, core, export
from whatsapp_recall.export import (
    ExportError,
    auto_csv_dir,
    auto_csv_folder,
    run_export,
    saved_exports,
    set_auto_csv_folder,
    update_auto_csv,
)
from whatsapp_recall.store import open_store, set_state, store_path
from whatsapp_recall.sync import SyncReport


def _store(store_root, user="tester", text="hello"):
    conn = open_store(store_path(store_root, user))
    conn.execute("INSERT OR REPLACE INTO chats(jid,name,session_type,is_group,"
                 "archived,last_message_ts) VALUES('A@s','Al',0,0,0,10)")
    conn.execute("INSERT OR REPLACE INTO messages(stanza_id,chat_jid,"
                 "is_from_me,ts,text) VALUES('s1','A@s',0,1700000000,?)",
                 (text,))
    conn.commit()
    conn.close()


def _rows(path):
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.reader(f))


def test_folder_setting_round_trips_and_turns_off(tmp_path):
    exports = tmp_path / "e"
    assert auto_csv_folder(exports, "tester") is None
    assert auto_csv_dir(exports, "tester") is None
    set_auto_csv_folder(exports, "tester", tmp_path / "Drive")
    assert auto_csv_folder(exports, "tester") == tmp_path / "Drive"
    assert auto_csv_dir(exports, "tester") == \
        tmp_path / "Drive" / "WhatsApp tester"
    set_auto_csv_folder(exports, "tester", None)
    assert auto_csv_folder(exports, "tester") is None
    set_auto_csv_folder(exports, "tester", None)      # off twice is fine


def test_off_writes_nothing(tmp_path):
    _store(tmp_path / "s")
    assert update_auto_csv(tmp_path / "s", tmp_path / "e", "tester") == \
        (None, None)


def test_rewrites_one_file_each_time(tmp_path):
    store, exports, drive = tmp_path / "s", tmp_path / "e", tmp_path / "Drive"
    drive.mkdir()
    _store(store, text="first")
    set_auto_csv_folder(exports, "tester", drive)
    path, err = update_auto_csv(store, exports, "tester")
    assert err is None and path == drive / "WhatsApp tester"
    month = path / "WhatsApp tester 2023.csv"
    assert _rows(month)[1][3] == "first"
    _store(store, text="second")
    update_auto_csv(store, exports, "tester")
    assert _rows(month)[1][3] == "second"
    assert sorted(p.name for p in path.iterdir()) == [
        "WhatsApp tester 2023.csv", "WhatsApp tester index.md"]
    # Remembered, so a purge deletes it like any other copy (ADR 0010).
    assert path in saved_exports(exports, "tester")


def test_missing_folder_is_reported_not_raised(tmp_path):
    _store(tmp_path / "s")
    set_auto_csv_folder(tmp_path / "e", "tester", tmp_path / "unplugged")
    path, err = update_auto_csv(tmp_path / "s", tmp_path / "e", "tester")
    assert path is None and "isn't there" in err
    assert not (tmp_path / "unplugged").exists()      # not created


def test_a_copy_open_in_excel_is_left_whole(tmp_path, monkeypatch):
    store, out = tmp_path / "s", tmp_path / "Drive" / "x.csv"
    _store(store)
    out.parent.mkdir()
    out.write_text("old copy", encoding="utf-8")

    def locked(src, dst):
        raise PermissionError(32, "in use")
    monkeypatch.setattr(export.os, "replace", locked)
    with pytest.raises(ExportError, match="open"):
        run_export(store, tmp_path / "e", "tester", "all", out)
    assert out.read_text(encoding="utf-8") == "old copy"
    assert [p.name for p in out.parent.iterdir()] == ["x.csv"]   # no .partial


def _fake_sync(monkeypatch, store_root, purge=False):
    def fake_run_sync(*a, **kw):
        _store(store_root, text="after sync")
        if purge:
            conn = open_store(store_path(store_root, "tester"))
            set_state(conn, "purge_gen", "1")
            conn.commit()
            conn.close()
        return SyncReport(
            user="tester", store_file="x", full_sync=False,
            high_water_before=0, high_water_after=1, messages_upserted=1,
            messages_skipped_no_chat=0, chats_upserted=0, contacts_known=0,
            store_message_count=1, updated_chats=[])
    monkeypatch.setattr(core, "run_sync", fake_run_sync)
    monkeypatch.setattr(core.credentials, "load_password", lambda u: None)


def test_every_app_sync_rewrites_it(tmp_path, monkeypatch):
    store, exports, drive = tmp_path / "s", tmp_path / "e", tmp_path / "Drive"
    drive.mkdir()
    set_auto_csv_folder(exports, "tester", drive)
    _fake_sync(monkeypatch, store)
    seen = []
    out = core.sync_archive(store, exports, "tester", "C:/b", None, False,
                            seen.append)
    target = drive / "WhatsApp tester" / "WhatsApp tester 2023.csv"
    assert out["csv_auto"] == str(target.parent)
    assert out["csv_auto_error"] is None
    assert _rows(target)[1][3] == "after sync"
    assert any("Updated the CSV copy" in m for m in seen)


def test_a_sync_that_purges_rewrites_it_after_deleting_it(tmp_path,
                                                          monkeypatch):
    store, exports, drive = tmp_path / "s", tmp_path / "e", tmp_path / "Drive"
    drive.mkdir()
    _store(store, text="before")
    set_auto_csv_folder(exports, "tester", drive)
    update_auto_csv(store, exports, "tester")
    _fake_sync(monkeypatch, store, purge=True)
    out = core.sync_archive(store, exports, "tester", "C:/b", None, False,
                            lambda m: None)
    assert out["csv_removed"] is True
    assert _rows(drive / "WhatsApp tester" / "WhatsApp tester 2023.csv")[1][3] == "after sync"


def test_a_failed_copy_does_not_fail_the_sync(tmp_path, monkeypatch):
    store, exports = tmp_path / "s", tmp_path / "e"
    set_auto_csv_folder(exports, "tester", tmp_path / "unplugged")
    _fake_sync(monkeypatch, store)
    out = core.sync_archive(store, exports, "tester", "C:/b", None, False,
                            lambda m: None)
    assert out["csv_auto"] is None and "isn't there" in out["csv_auto_error"]


def test_turning_it_on_writes_the_first_copy_now(tmp_path):
    store, exports, drive = tmp_path / "s", tmp_path / "e", tmp_path / "Drive"
    drive.mkdir()
    assert core.set_auto_csv(store, exports, "tester", str(drive)) is None
    _store(store)
    rep = core.set_auto_csv(store, exports, "tester", str(drive))
    assert rep["export_file"] == str(drive / "WhatsApp tester")
    assert core.auto_csv(exports, "tester") == drive
    assert core.set_auto_csv(store, exports, "tester", None) is None
    assert core.auto_csv(exports, "tester") is None
    assert (drive / "WhatsApp tester" / "WhatsApp tester 2023.csv").is_file()  # off keeps the file


def test_cli_csv_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STORE_ROOT", tmp_path / "store")
    monkeypatch.setattr(cli, "EXPORTS_ROOT", tmp_path / "exports")
    drive = tmp_path / "Drive"
    drive.mkdir()
    _store(tmp_path / "store")
    run = CliRunner().invoke
    res = run(cli.main, ["csv-folder", "--user", "tester"])
    assert res.exit_code == 0 and "off" in res.output
    res = run(cli.main, ["csv-folder", "--user", "tester",
                         "--folder", str(drive)])
    assert res.exit_code == 0, res.output
    assert (drive / "WhatsApp tester" / "WhatsApp tester 2023.csv").is_file()
    res = run(cli.main, ["csv-folder", "--user", "tester", "--off"])
    assert res.exit_code == 0 and "off" in res.output
    res = run(cli.main, ["csv-folder", "--user", "tester", "--off",
                         "--folder", str(drive)])
    assert res.exit_code == 2


# --- split by month (ADR 0019) -----------------------------------------------

def _many(store_root, rows, user="tester"):
    """rows: (stanza, chat jid, chat name, ts, text)."""
    conn = open_store(store_path(store_root, user))
    for stanza, jid, name, ts, text in rows:
        conn.execute("INSERT OR REPLACE INTO chats(jid,name,session_type,"
                     "is_group,archived,last_message_ts) VALUES(?,?,0,0,0,?)",
                     (jid, name, ts))
        conn.execute("INSERT OR REPLACE INTO messages(stanza_id,chat_jid,"
                     "is_from_me,ts,text) VALUES(?,?,0,?,?)",
                     (stanza, jid, ts, text))
    conn.commit()
    conn.close()


def _now_ts(days_ago=0):
    import time
    return int(time.time()) - days_ago * 86400


def test_this_year_is_one_file_per_month_a_past_year_one_file(tmp_path):
    import datetime
    store, out = tmp_path / "s", tmp_path / "Drive" / "WhatsApp tester"
    year = datetime.date.today().year
    jan = int(datetime.datetime(year, 1, 15, 12).timestamp())
    _many(store, [("a", "A@s", "Al", 1700000000, "old"),
                  ("b", "A@s", "Al", jan, "january"),
                  ("c", "A@s", "Al", _now_ts(), "today")])
    rep = export.run_split_export(store, tmp_path / "e", "tester", out)
    names = sorted(p.name for p in out.iterdir())
    month = datetime.date.today().strftime("%Y-%m")
    expected = {"WhatsApp tester 2023.csv", "WhatsApp tester index.md",
                f"WhatsApp tester {year}-01.csv",
                f"WhatsApp tester {month}.csv"}
    assert set(names) == expected
    assert rep.messages == 3 and rep.files == len(expected) - 1
    index = (out / "WhatsApp tester index.md").read_text(encoding="utf-8")
    assert "WhatsApp tester 2023.csv | 2023-11-14" in index and "| Al |" in index


def test_no_file_is_over_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "SPLIT_LIMIT", 2000)
    store, out = tmp_path / "s", tmp_path / "out"
    ts = _now_ts()
    _many(store, [(f"m{i}", "A@s", "Al", ts + i, "x" * 300)
                  for i in range(20)])
    export.run_split_export(store, tmp_path / "e", "tester", out)
    parts = sorted(out.glob("*part*.csv"))
    assert len(parts) >= 4
    assert all(p.stat().st_size <= 2000 for p in parts)
    texts = [r[3] for p in parts for r in _rows(p)[1:]]
    assert len(texts) == 20


def test_a_file_reads_chat_by_chat(tmp_path):
    store, out = tmp_path / "s", tmp_path / "out"
    ts = _now_ts()
    _many(store, [("1", "A@s", "Al", ts, "a1"), ("2", "B@s", "Bo", ts + 1, "b1"),
                  ("3", "A@s", "Al", ts + 2, "a2"),
                  ("4", "B@s", "Bo", ts + 3, "b2")])
    export.run_split_export(store, tmp_path / "e", "tester", out)
    (f,) = out.glob("*.csv")
    assert [r[3] for r in _rows(f)[1:]] == ["a1", "a2", "b1", "b2"]


def test_files_no_longer_produced_go_and_others_stay(tmp_path):
    store, out = tmp_path / "s", tmp_path / "out"
    out.mkdir()
    (out / "WhatsApp tester 2019.csv").write_text(
        "datetime (UTC),chat,sender,message\n", encoding="utf-8")
    (out / "my notes.txt").write_text("mine", encoding="utf-8")
    _store(store)
    export.run_split_export(store, tmp_path / "e", "tester", out)
    names = {p.name for p in out.iterdir()}
    assert "WhatsApp tester 2019.csv" not in names
    assert "my notes.txt" in names


def test_unchanged_months_are_not_rewritten(tmp_path):
    store, out = tmp_path / "s", tmp_path / "out"
    _store(store)
    export.run_split_export(store, tmp_path / "e", "tester", out)
    f = out / "WhatsApp tester 2023.csv"
    import os
    os.utime(f, (1, 1))
    export.run_split_export(store, tmp_path / "e", "tester", out)
    assert f.stat().st_mtime == 1


def test_the_old_single_file_goes_and_a_purge_deletes_the_split_copy(
        tmp_path):
    store, exports, drive = tmp_path / "s", tmp_path / "e", tmp_path / "Drive"
    drive.mkdir()
    _store(store)
    old = drive / "WhatsApp tester.csv"
    run_export(store, exports, "tester", "all", old)        # the old way
    set_auto_csv_folder(exports, "tester", drive)
    path, err = update_auto_csv(store, exports, "tester")
    assert err is None and not old.exists()
    assert old not in saved_exports(exports, "tester")
    assert path in saved_exports(exports, "tester")
    (path / "keep.txt").write_text("mine", encoding="utf-8")
    assert export.remove_export(exports, "tester") is True
    assert [p.name for p in path.iterdir()] == ["keep.txt"]
