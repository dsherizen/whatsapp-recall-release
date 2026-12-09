"""Choosing which chats go in the CSV copy (ADR 0016): the archive keeps every
chat, the CSV only the chosen ones; a chat that turns up later stays out
until the user answers; the app asks once."""

import csv
import os

import pytest
from click.testing import CliRunner

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from whatsapp_recall import cli, core, export  # noqa: E402
from whatsapp_recall.export import (  # noqa: E402
    csv_chat_catalog,
    load_csv_chats,
    run_export,
    save_csv_chats,
    set_auto_csv_folder,
    update_auto_csv,
)
from whatsapp_recall.store import open_store, store_path  # noqa: E402

from test_qtapp import _state, qt  # noqa: E402, F401  (the window fixture)

AL, BO, CY, STATUS = "al@s.whatsapp.net", "bo@g.us", "cy@s.whatsapp.net", \
    "status@broadcast"


def _store(store_root, user="dana", chats=(AL, BO)):
    """Al (2 messages), the Bo group (1), optionally Cy (1), and a status
    feed that never counts as a chat."""
    conn = open_store(store_path(store_root, user))
    spec = {AL: ("Al", 0, 0, 2), BO: ("Bo group", 1, 1, 1),
            CY: ("Cy", 0, 0, 1), STATUS: ("Status", 2, 0, 1)}
    for i, jid in enumerate((*chats, STATUS)):
        name, kind, group, n = spec[jid]
        conn.execute("INSERT OR REPLACE INTO chats(jid,name,session_type,"
                     "is_group,archived,last_message_ts) VALUES(?,?,?,?,0,?)",
                     (jid, name, kind, group, 1_700_000_000 + i))
        for k in range(n):
            conn.execute(
                "INSERT OR REPLACE INTO messages(stanza_id,chat_jid,"
                "is_from_me,ts,text) VALUES(?,?,0,?,?)",
                (f"{jid}-{k}", jid, 1_700_000_000 + i * 100 + k,
                 f"from {name}"))
    conn.execute("INSERT OR REPLACE INTO chat_tags(chat_jid, tag) "
                 "VALUES(?, 'work')", (BO,))
    conn.commit()
    conn.close()


def _chats_in(path):
    """The chats in a CSV copy: one file, or a copy split by month."""
    files = sorted(path.glob("*.csv")) if path.is_dir() else [path]
    chats = set()
    for one in files:
        with one.open(encoding="utf-8", newline="") as f:
            chats |= {row[1] for row in list(csv.reader(f))[1:]}
    return sorted(chats)


# --- the choice ----------------------------------------------------------------

def test_until_chosen_every_chat_goes_in(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    assert load_csv_chats(exports, "dana") == {
        "chosen": False, "include_new": False, "chats": {}}
    rep = run_export(store, exports, "dana", "all", tmp_path / "out.csv")
    assert _chats_in(tmp_path / "out.csv") == ["Al", "Bo group"]
    assert (rep.chats, rep.messages, rep.left_out_chats) == (2, 3, 0)
    cat = csv_chat_catalog(store, exports, "dana")
    assert (cat["chosen"], cat["total"], cat["included"], cat["new"]) == (
        False, 2, 2, 0)


def test_only_chosen_chats_go_in_and_the_archive_keeps_all(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    save_csv_chats(exports, "dana", {AL: True, BO: False})
    rep = run_export(store, exports, "dana", "all", tmp_path / "out.csv")
    assert _chats_in(tmp_path / "out.csv") == ["Al"]
    assert (rep.chats, rep.messages, rep.left_out_chats) == (1, 2, 1)
    conn = open_store(store_path(store, "dana"))
    assert conn.execute("SELECT count(*) FROM messages WHERE chat_jid=?",
                        (BO,)).fetchone()[0] == 1
    conn.close()


def test_the_catalog_lists_people_and_groups_newest_first(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    save_csv_chats(exports, "dana", {AL: True, BO: False})
    cat = csv_chat_catalog(store, exports, "dana")
    assert [c["jid"] for c in cat["chats"]] == [BO, AL]      # no status feed
    bo, al = cat["chats"]
    assert (bo["name"], bo["is_group"], bo["messages"], bo["tags"],
            bo["included"], bo["new"]) == ("Bo group", True, 1, ["work"],
                                           False, False)
    assert al["included"] and cat["included"] == 1 and cat["new"] == 0


def test_a_chat_that_turns_up_later_stays_out_until_answered(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    save_csv_chats(exports, "dana", {AL: True, BO: True})
    _store(store, chats=(AL, BO, CY))
    cat = csv_chat_catalog(store, exports, "dana")
    cy = next(c for c in cat["chats"] if c["jid"] == CY)
    assert cy["new"] and not cy["included"] and cat["new"] == 1
    run_export(store, exports, "dana", "all", tmp_path / "out.csv")
    assert _chats_in(tmp_path / "out.csv") == ["Al", "Bo group"]


def test_new_chats_can_go_in_by_themselves(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store, chats=(AL, BO, CY))
    save_csv_chats(exports, "dana", {AL: True, BO: False}, include_new=True)
    cat = csv_chat_catalog(store, exports, "dana")
    assert cat["new"] == 0 and cat["included"] == 2      # nobody to ask about
    run_export(store, exports, "dana", "all", tmp_path / "out.csv")
    assert _chats_in(tmp_path / "out.csv") == ["Al", "Cy"]


def test_going_back_to_every_chat(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    save_csv_chats(exports, "dana", {AL: False, BO: False})
    save_csv_chats(exports, "dana", None)
    save_csv_chats(exports, "dana", None)               # twice is fine
    assert not load_csv_chats(exports, "dana")["chosen"]


def test_a_damaged_choice_file_means_every_chat(tmp_path):
    exports = tmp_path / "e"
    (exports / "dana").mkdir(parents=True)
    (exports / "dana" / "csv-chats.json").write_text("{nope")
    assert not load_csv_chats(exports, "dana")["chosen"]
    (exports / "dana" / "csv-chats.json").write_text('{"chats": 3}')
    assert not load_csv_chats(exports, "dana")["chosen"]


def test_the_copy_kept_up_to_date_follows_the_choice(tmp_path):
    store, exports, drive = tmp_path / "s", tmp_path / "e", tmp_path / "Drive"
    drive.mkdir()
    _store(store)
    set_auto_csv_folder(exports, "dana", drive)
    update_auto_csv(store, exports, "dana")
    target = drive / "WhatsApp dana"
    assert _chats_in(target) == ["Al", "Bo group"]
    out = core.choose_csv_chats(store, exports, "dana",
                                {AL: False, BO: True})
    assert out == {"csv_auto": str(target), "csv_auto_error": None}
    assert _chats_in(target) == ["Bo group"]             # rewritten at once
    assert core.csv_chats_summary(store, exports, "dana") == {
        "chosen": True, "include_new": False, "total": 2, "included": 1,
        "new": 0}
    assert core.user_summary(store, exports, "dana")["csv_auto"] == \
        str(drive)


def test_choosing_without_a_kept_copy_just_remembers(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    assert core.choose_csv_chats(store, exports, "dana", {AL: True}) == {
        "csv_auto": None, "csv_auto_error": None}
    assert not core.csv_chats_summary(store, exports, "x")["chosen"]


def test_chats_without_a_name_show_their_number(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    conn = open_store(store_path(store, "dana"))
    conn.execute("UPDATE chats SET name=NULL WHERE jid=?", (AL,))
    conn.commit()
    conn.close()
    names = {c["jid"]: c["name"] for c in
             core.csv_chats(store, exports, "dana")["chats"]}
    assert names[AL] and names[AL] != AL and names[BO] == "Bo group"


def test_cli_csv_chats(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "STORE_ROOT", tmp_path / "s")
    monkeypatch.setattr(cli, "EXPORTS_ROOT", tmp_path / "e")
    _store(tmp_path / "s")
    run = CliRunner().invoke
    res = run(cli.main, ["csv-chats", "--user", "dana"])
    assert res.exit_code == 0 and "every chat" in res.output
    save_csv_chats(tmp_path / "e", "dana", {AL: True})
    res = run(cli.main, ["csv-chats", "--user", "dana"])
    assert "1 of 2" in res.output and "1 new" in res.output
    res = run(cli.main, ["csv-chats", "--user", "dana", "--all"])
    assert res.exit_code == 0 and "every chat" in res.output


def test_a_quiet_daily_run_still_says_whats_waiting(tmp_path, monkeypatch):
    """2026-11-04 to 11-08: "daily ok: +0 messages" five nights running
    while the iPhone hadn't been backed up."""
    import datetime as dt

    from whatsapp_recall.store import set_state
    monkeypatch.setattr(cli, "STORE_ROOT", tmp_path / "s")
    monkeypatch.setattr(cli, "EXPORTS_ROOT", tmp_path / "e")
    _store(tmp_path / "s")
    assert cli._daily_reminders("dana") == []
    conn = open_store(store_path(tmp_path / "s", "dana"))
    set_state(conn, "backup_date", (dt.datetime.now(dt.timezone.utc)
                                    - dt.timedelta(days=5, hours=1))
              .replace(tzinfo=None).isoformat())
    conn.commit()
    conn.close()
    save_csv_chats(tmp_path / "e", "dana", {AL: True})
    notes = cli._daily_reminders("dana")
    assert "last backed up 5 days ago" in notes[0]
    assert "1 new chat not in the CSV copy yet" in notes[1]
    assert cli._daily_reminders("nobody") == []          # never raises


# --- the picker ----------------------------------------------------------------

def _dialog(catalog, only_new=False):
    from PySide6.QtWidgets import QApplication

    from whatsapp_recall.qtcsvchats import CsvChatsDialog
    app = QApplication.instance() or QApplication([])
    dlg = CsvChatsDialog(None, catalog, only_new)
    dlg._app = app
    return dlg


def _ticked(dlg):
    from PySide6.QtCore import Qt
    return [i.data(Qt.UserRole) for i in dlg._items()
            if i.checkState() == Qt.Checked]


def test_the_picker_starts_from_the_current_choice(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    dlg = _dialog(core.csv_chats(store, exports, "dana"))
    assert _ticked(dlg) == [BO, AL]                      # first time: all
    assert dlg.count.text() == "2 of 2 chats selected"
    assert "Bo group" in dlg.list.item(0).text() \
        and "#work" in dlg.list.item(0).text()
    save_csv_chats(exports, "dana", {AL: True, BO: False})
    dlg = _dialog(core.csv_chats(store, exports, "dana"))
    assert _ticked(dlg) == [AL]
    assert dlg.choice() == ({AL: True, BO: False}, False)


def test_search_and_select_none_work_on_what_is_shown(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    dlg = _dialog(core.csv_chats(store, exports, "dana"))
    dlg.search.setText("#work")
    assert [i.isHidden() for i in dlg._items()] == [False, True]
    assert dlg.none_btn.text() == "Unselect these"
    dlg.none_btn.click()
    assert _ticked(dlg) == [AL] and dlg.count.text().startswith("1 of 2")
    dlg.search.setText("")
    dlg.none_btn.click()
    dlg.all_btn.click()
    assert _ticked(dlg) == [BO, AL]


def test_clicking_a_row_ticks_it(tmp_path):
    from PySide6.QtCore import Qt
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    dlg = _dialog(core.csv_chats(store, exports, "dana"))
    item = dlg.list.item(0)
    dlg._on_pressed(item)
    dlg._on_clicked(item)                    # on the name: the row toggles
    assert item.checkState() == Qt.Unchecked
    dlg._on_pressed(item)
    item.setCheckState(Qt.Checked)           # on the box: Qt toggled it
    dlg._on_clicked(item)
    assert item.checkState() == Qt.Checked


def test_every_chat_and_new_ones_too_is_nothing_to_remember(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    dlg = _dialog(core.csv_chats(store, exports, "dana"))
    dlg.include_new.setChecked(True)
    assert dlg.choice() == (None, True)


def test_asked_about_new_chats_the_rest_stay_as_they_are(tmp_path):
    store, exports = tmp_path / "s", tmp_path / "e"
    _store(store)
    save_csv_chats(exports, "dana", {AL: True, BO: False})
    _store(store, chats=(AL, BO, CY))
    dlg = _dialog(core.csv_chats(store, exports, "dana"), only_new=True)
    assert "1 new chat" in dlg.windowTitle()
    assert [i.data(0x100) for i in dlg._items()] == [CY]     # Qt.UserRole
    assert _ticked(dlg) == [CY]                          # starts ticked
    assert dlg.choice() == ({AL: True, BO: False, CY: True}, False)
    dlg.none_btn.click()
    assert dlg.choice() == ({AL: True, BO: False, CY: False}, False)


# --- in the window -------------------------------------------------------------

def _window(qt, tmp_path, auto=True, answer=None):
    """A window on a real small archive. `answer` is what the picker gives
    back: a function taking the dialog, or None to cancel it."""
    store, exports = tmp_path / "store", tmp_path / "exports"
    _store(store)
    drive = tmp_path / "Drive"
    drive.mkdir(exist_ok=True)
    if auto:
        set_auto_csv_folder(exports, "dana", drive)
    asked = []

    def fake_exec(dlg):
        asked.append(dlg)
        if answer is None:
            return qt.qtapp.QDialog.Rejected
        answer(dlg)
        return qt.qtapp.QDialog.Accepted
    import whatsapp_recall.qtcsvchats as picker
    qt.monkeypatch.setattr(picker.CsvChatsDialog, "exec", fake_exec)
    win = qt.make()

    def refresh(force=False):
        s = core.user_summary(store, exports, "dana")
        win._on_state(_state(stale=False, **{
            k: s[k] for k in ("csv_auto", "csv_chats", "messages", "chats")}))
    win.refresh_state = refresh
    refresh()
    return win, asked, drive / "WhatsApp dana"


@pytest.fixture(autouse=True)
def _monkeypatch_on_qt(request, monkeypatch):
    if "qt" in request.fixturenames:
        request.getfixturevalue("qt").monkeypatch = monkeypatch


def test_home_shows_the_csv_copy_not_claude(qt, tmp_path):
    win, _asked, target = _window(qt, tmp_path, auto=False)
    h = win.home
    assert not h.csv.isHidden() and h.claude.isHidden()
    assert "pick a folder" in h.csv_text.text()
    assert h.csv_folder.text() == "Choose a folder…" and h.csv_show.isHidden()
    p = win.settings_page
    assert p.plugin_btn.parent() is None                 # not on the page
    assert "Every chat goes in" in p.csv_chats_state.text()
    for label in win.findChildren(qt.qtapp.QLabel):
        if label.isVisibleTo(win):
            assert "Claude" not in label.text(), label.text()
    set_auto_csv_folder(tmp_path / "exports", "dana", target.parent)
    update_auto_csv(tmp_path / "store", tmp_path / "exports", "dana")
    win.refresh_state()
    assert "Updated" in h.csv_text.text() and "every chat" in h.csv_text.text()
    assert h.csv_folder.text() == "Change folder…" and not h.csv_show.isHidden()


def test_choosing_chats_rewrites_the_copy(qt, tmp_path):
    def untick_al(dlg):
        from PySide6.QtCore import Qt
        dlg.list.item(1).setCheckState(Qt.Unchecked)
    win, asked, target = _window(qt, tmp_path, answer=untick_al)
    win.choose_csv_chats()
    assert len(asked) == 1 and _chats_in(target) == ["Bo group"]
    assert "1 of 2 chats" in win.home.csv_text.text()
    assert "1 of 2 chats go in" in win.settings_page.csv_chats_state.text()
    assert "CSV copy updated with 1 of 2 chats" in win.home.toast.title.text()


def test_cancelling_the_picker_changes_nothing(qt, tmp_path):
    win, asked, _target = _window(qt, tmp_path)
    win.choose_csv_chats()
    assert len(asked) == 1
    assert not load_csv_chats(tmp_path / "exports", "dana")["chosen"]


def test_the_first_sync_with_a_kept_copy_asks_once(qt, tmp_path):
    win, asked, _target = _window(qt, tmp_path)
    win._maybe_ask_csv_chats()
    assert len(asked) == 1 and not asked[0].only_new
    win._maybe_ask_csv_chats()                           # cancelled: not again
    assert len(asked) == 1


def test_a_picker_that_never_got_answered_asks_again(qt, tmp_path):
    """2026-11-10: the app was closed with the picker still open, and it
    never asked again."""
    win, asked, _target = _window(qt, tmp_path)
    win.sync_running = True                  # the picker can't open now
    win._maybe_ask_csv_chats()
    win.choose_csv_chats()
    assert asked == []
    win.sync_running = False
    win._maybe_ask_csv_chats()
    assert len(asked) == 1


def test_without_a_kept_copy_nobody_is_asked(qt, tmp_path):
    win, asked, _target = _window(qt, tmp_path, auto=False)
    win._maybe_ask_csv_chats()
    assert asked == []


def test_new_chats_are_asked_about_once_and_home_reminds(qt, tmp_path):
    win, asked, target = _window(qt, tmp_path)
    save_csv_chats(tmp_path / "exports", "dana", {AL: True, BO: True})
    win.refresh_state()
    win._maybe_ask_csv_chats()
    assert asked == [] and win.home.csv_new.isHidden()   # nothing new
    _store(tmp_path / "store", chats=(AL, BO, CY))       # a sync brings Cy
    win.refresh_state()
    win._maybe_ask_csv_chats()
    assert len(asked) == 1 and asked[0].only_new
    win._maybe_ask_csv_chats()                           # cancelled: not again
    assert len(asked) == 1
    assert not win.home.csv_new.isHidden()
    assert "1 new chat isn't in your CSV copy yet" in \
        win.home.csv_new.title.text()
    update_auto_csv(tmp_path / "store", tmp_path / "exports", "dana")
    assert _chats_in(target) == ["Al", "Bo group"]       # Cy waits


def test_answering_about_new_chats_lets_them_in(qt, tmp_path):
    win, asked, target = _window(qt, tmp_path, answer=lambda dlg: None)
    save_csv_chats(tmp_path / "exports", "dana", {AL: True, BO: False})
    _store(tmp_path / "store", chats=(AL, BO, CY))
    win.refresh_state()
    win._maybe_ask_csv_chats()
    assert len(asked) == 1 and _chats_in(target) == ["Al", "Cy"]
    assert win.home.csv_new.isHidden()
    assert export.load_csv_chats(tmp_path / "exports", "dana")["chats"] == {
        AL: True, BO: False, CY: True}
