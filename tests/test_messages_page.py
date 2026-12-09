"""The Messages page (qtmessages.py), driven headless against a fake archive.

The page only needs a few things from the main window (the archive, a
background runner, navigation), so it's tested on a small stand-in rather
than the whole MainWindow. Background jobs run inline, or are held back to
deliver out of order.

Pinned:
* the chat list loads newest first; opening a chat shows its newest
  messages at the bottom;
* scrolling to the top loads older messages without moving what's on
  screen; after a jump, scrolling down loads newer ones;
* a search hit opens its chat at that message, visible and highlighted;
* chat names match at once, message results arrive later, and a stale
  search never overwrites a newer one;
* filters (person, dates, this chat) narrow the results;
* no archive yet: a friendly empty state with a way Home;
* Esc clears the search; dark mode restyles; text can be selected and
  copied; a reload keeps the open chat and shows new messages.
"""

import os
import shutil
import sqlite3
import time

import pytest
from test_browse import DANIEL, FALCON, Archive, make_archive

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class FakeWin:
    """What the page uses of MainWindow."""

    def __init__(self, store_root, user="tester"):
        from PySide6.QtWidgets import QWidget
        self.widget = QWidget()
        self.store_root = store_root
        self.user = user
        self.went = []
        self.defer = False
        self.queue = []

    def archive_exists(self):
        return (self.store_root / "users" / self.user / "whatsapp.db") \
            .exists()

    def run_bg(self, fn, on_done, on_progress=None, on_fail=None):
        if self.defer:
            self.queue.append((fn, on_done, on_fail))
            return
        self._run(fn, on_done, on_fail)

    @staticmethod
    def _run(fn, on_done, on_fail):
        try:
            result = fn(lambda m: None)
        except Exception as e:  # noqa: BLE001
            if on_fail is None:
                raise
            on_fail(e)
            return
        on_done(result)

    def deliver(self, i):
        fn, done, fail = self.queue.pop(i)
        self._run(fn, done, fail)

    def go(self, page):
        self.went.append(page)


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _pump(app, n=4):
    for _ in range(n):
        app.processEvents()


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """The fake archive, built once; each test gets its own copy."""
    root = tmp_path_factory.mktemp("template") / "store"
    make_archive(root, big=1000)
    return root


@pytest.fixture
def make_page(app, tmp_path, template):
    from PySide6.QtWidgets import QVBoxLayout

    from whatsapp_recall.qtmessages import MessagesPage
    made = []

    def make(archive=True):
        root = tmp_path / "store"
        if archive and not root.exists():
            shutil.copytree(template, root)
        win = FakeWin(root)
        page = MessagesPage(win)
        lay = QVBoxLayout(win.widget)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(page)
        win.widget.resize(1200, 820)
        win.widget.show()
        _pump(app)
        made.append(win)
        return page, win
    yield make
    for win in made:
        win.widget.close()
    _pump(app)


def _result_rows(page):
    return [(i, r) for i, r in enumerate(page.results_model.rows)
            if r["kind"] == "result"]


def _visible(page, rowid) -> bool:
    row = page.conv_model.row_of(rowid)
    rect = page.view.visualRect(page.conv_model.index(row))
    return page.view.viewport().rect().intersects(rect)


# --- loading and opening -----------------------------------------------------------

def test_loads_chats_newest_first(make_page):
    page, _win = make_page()
    page.load()
    assert page._loaded_for == "tester"
    assert page.chat_model.rows[0]["jid"] == FALCON
    assert "messages in" in page.summary.text()
    assert page.main_stack.currentIndex() == 0
    assert page.right_stack.currentIndex() == 0      # nothing open yet


def test_open_chat_shows_the_newest_at_the_bottom(make_page, app):
    page, _win = make_page()
    page.load()
    page.open_chat(FALCON)
    _pump(app)
    msgs = page.conv_model.messages
    assert len(msgs) == 200 and page.conv_model.has_older
    assert msgs[-1]["text"].startswith("Great work everyone")
    sb = page.view.verticalScrollBar()
    assert sb.maximum() > 0 and sb.value() == sb.maximum()
    assert page.chat_title.full_text() == "Project Falcon"
    assert "1,009 messages" in page.chat_sub.text()
    assert page.right_stack.currentIndex() == 1
    assert _visible(page, msgs[-1]["rowid"])


def test_clicking_a_chat_opens_it(make_page, app):
    page, _win = make_page()
    page.load()
    row = page.chat_model.row_of(DANIEL)
    page.chat_list.clicked.emit(page.chat_model.index(row))
    _pump(app)
    assert page.open_jid == DANIEL
    assert page.conv_model.messages[-1]["text"].startswith("Found the needle")


def test_scrolling_up_loads_older_and_keeps_the_place(make_page, app):
    page, _win = make_page()
    page.load()
    page.open_chat(FALCON)
    _pump(app)
    sb = page.view.verticalScrollBar()
    sb.blockSignals(True)
    sb.setValue(0)
    sb.blockSignals(False)
    rowid, top = page._top_message()
    page._scrolled()                                 # at the top: load more
    _pump(app)
    assert len(page.conv_model.messages) == 400
    row = page.conv_model.row_of(rowid)
    now_top = page.view.visualRect(page.conv_model.index(row)).top()
    assert abs(now_top - top) <= 2                   # nothing jumped
    assert sb.value() > 0
    keys = [m["rowid"] for m in page.conv_model.messages]
    assert len(keys) == len(set(keys))


def test_a_short_newest_page_loads_more_by_itself(make_page, app, tmp_path):
    root = tmp_path / "store"
    a = Archive(root)
    a.chat(DANIEL, "Daniel Weiss")
    for i in range(205):
        a.msg(DANIEL, a.now - 10000 + i, f"m{i}", sender=DANIEL)
    a.close()
    page, win = make_page(archive=False)
    win.widget.resize(1200, 30000)                   # 200 rows fit, no scroll
    _pump(app)
    page.load()
    page.open_chat(DANIEL)
    _pump(app, 8)
    assert len(page.conv_model.messages) == 205
    assert not page.conv_model.has_older


# --- search --------------------------------------------------------------------------

def test_a_search_hit_opens_its_chat_at_that_message(make_page, app):
    page, _win = make_page()
    page.load()
    page.search.setText("needle")
    page.search_now()
    hits = _result_rows(page)
    assert [r["r"]["jid"] for _i, r in hits] == [FALCON, DANIEL]
    i, hit = hits[1]
    page.results.clicked.emit(page.results_model.index(i))
    _pump(app)
    rowid = hit["r"]["rowid"]
    assert page.open_jid == DANIEL
    assert _visible(page, rowid)
    assert page.highlight_rowid == rowid
    assert page._selected_rowids() == [rowid]
    assert page.list_stack.currentIndex() == 1       # results stay


def test_a_hit_deep_in_a_long_chat_pages_both_ways(make_page, app):
    page, _win = make_page()
    page.load()
    page.search.setText('"Falcon update 100:"')
    page.search_now()
    i, hit = _result_rows(page)[0]
    page.results.clicked.emit(page.results_model.index(i))
    _pump(app)
    rowid = hit["r"]["rowid"]
    assert _visible(page, rowid)
    assert page.conv_model.has_older and page.conv_model.has_newer
    before = len(page.conv_model.messages)
    sb = page.view.verticalScrollBar()
    sb.setValue(sb.maximum())                        # scroll down: newer
    _pump(app)
    assert len(page.conv_model.messages) > before
    assert _visible(page, page.conv_model.messages[-1]["rowid"]) or \
        page.conv_model.has_newer
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    QTest.keyClick(page.view, Qt.Key_End, Qt.ControlModifier)   # Ctrl+End
    _pump(app)
    assert not page.conv_model.has_newer
    assert page.conv_model.messages[-1]["text"].startswith("Great work")
    assert sb.value() == sb.maximum()


def test_chat_names_match_at_once_and_messages_later(make_page, app):
    page, win = make_page()
    page.load()
    win.defer = True
    page.search.setText("daniel")
    kinds = [r["kind"] for r in page.results_model.rows]
    assert kinds[:2] == ["header", "chat"]           # before any query ran
    assert page.results_model.rows[1]["chat"]["jid"] == DANIEL
    assert any(r.get("text") == "Searching…" for r in page.results_model.rows)
    page.search_now()
    while win.queue:
        win.deliver(0)
    assert not any(r.get("text") == "Searching…"
                   for r in page.results_model.rows)


def test_a_stale_search_never_overwrites_a_newer_one(make_page, app):
    page, win = make_page()
    page.load()
    win.defer = True
    page.search.setText("needle")
    page.search_now()
    page.search.setText("contract")
    page.search_now()
    searches = [k for k, (fn, _d, _f) in enumerate(win.queue)
                if "search" in fn.__code__.co_names]
    assert len(searches) == 2
    win.deliver(searches[1])                         # the newer one first
    win.deliver(searches[0] if searches[0] < searches[1] else 0)
    while win.queue:
        win.deliver(0)
    texts = [r["r"]["snippet"] for _i, r in _result_rows(page)]
    assert texts and all("contract" in t.lower() for t in texts)


def test_filters_narrow_the_results(make_page, app):
    page, _win = make_page()
    page.load()
    page.search.setText("falcon")
    page.search_now()
    everyone = page._results["total"]
    i = page.f_person.findData("me")
    assert i > 0
    page.f_person.setCurrentIndex(i)
    mine = [r["r"] for _i, r in _result_rows(page)]
    assert mine and all(r["from_me"] for r in mine)
    assert page._results["total"] < everyone
    page.f_person.setCurrentIndex(0)
    page.f_when.setCurrentIndex(page.f_when.findData(7))
    week = time.time() - 7 * 86400
    recent = [r["r"] for _i, r in _result_rows(page)]
    assert recent and all(r["ts"] >= week - 5 for r in recent)
    page.f_when.setCurrentIndex(page.f_when.findData("custom"))
    assert not page.dates.isHidden()
    page.f_when.setCurrentIndex(0)
    page.open_chat(DANIEL)
    _pump(app)
    page.f_chat.setChecked(True)
    page.search.setText("call")
    page.search_now()
    rows = [r["r"] for _i, r in _result_rows(page)]
    assert rows and all(r["jid"] == DANIEL for r in rows)
    assert not any(r["kind"] == "chat" for r in page.results_model.rows)


def test_no_match_says_so(make_page, app):
    page, _win = make_page()
    page.load()
    page.search.setText("zebra-unicorn")
    page.search_now()
    notes = [r["text"] for r in page.results_model.rows if r["kind"] == "note"]
    assert notes and "No messages match" in notes[0]


def test_punctuation_in_the_box_never_breaks_the_page(make_page, app):
    page, _win = make_page()
    page.load()
    for text in ('"', 'AND', 'NEAR(', '7(b)', '"half a phrase', '-', '*'):
        page.search.setText(text)
        page.search_now()
        assert not any("Couldn't search" in (r.get("text") or "")
                       for r in page.results_model.rows), text


def test_esc_clears_the_search(make_page, app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page, _win = make_page()
    page.load()
    page.search.setText("needle")
    page.search_now()
    assert page.list_stack.currentIndex() == 1
    QTest.keyClick(page.search, Qt.Key_Escape)
    assert page.search.text() == ""
    assert page.list_stack.currentIndex() == 0
    assert page.filters.isHidden()


def test_down_from_the_box_goes_to_the_results(make_page, app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page, _win = make_page()
    page.load()
    page.search.setText("needle")
    page.search_now()
    QTest.keyClick(page.search, Qt.Key_Down)
    cur = page.results.currentIndex()
    assert cur.isValid() and page.results_model.rows[cur.row()]["kind"] \
        == "result"


# --- states, theme, copy, reload ------------------------------------------------------

def test_no_archive_yet_shows_the_empty_state(make_page, app):
    page, win = make_page(archive=False)
    page.load()
    assert page.main_stack.currentIndex() == 1
    assert "after the first sync" in page.empty_text.text()
    page.empty_btn.click()
    assert win.went == ["home"]


def test_a_chat_with_nothing_to_show(make_page, app):
    from test_browse import QUIET
    page, _win = make_page()
    page.load()
    page.open_chat(QUIET)
    _pump(app)
    assert page.conv_stack.currentIndex() == 1
    assert "Nothing to show" in page.conv_empty.text()


def test_dark_mode_restyles(make_page, app):
    from whatsapp_recall import qtmessages
    from whatsapp_recall import qtstyle as ui
    sheet, theme = app.styleSheet(), dict(ui._theme)
    try:
        _dark_mode_restyles(make_page, app, qtmessages, ui)
    finally:
        ui._theme.update(theme)
        app.setStyleSheet(sheet)


def _dark_mode_restyles(make_page, app, qtmessages, ui):
    page, _win = make_page()
    page.load()
    page.open_chat(FALCON)
    _pump(app)
    ui.apply_theme(app, dark=True)
    page.restyle()
    assert qtmessages.cc("mine").name().lower() == "#005c4b"
    assert "#0b141a" in page.view.styleSheet().lower()
    assert not page.grab().isNull()                  # paints without error
    ui.apply_theme(app, dark=False)
    page.restyle()
    assert qtmessages.cc("mine").name().lower() == "#d9fdd3"


def test_copy_and_select_text(make_page, app):
    from PySide6.QtCore import QItemSelectionModel, Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QTextEdit
    page, _win = make_page()
    page.load()
    page.open_chat(DANIEL)
    _pump(app)
    last = page.conv_model.messages[-1]
    idx = page.conv_model.index(page.conv_model.row_of(last["rowid"]))
    page.view.selectionModel().select(idx, QItemSelectionModel.ClearAndSelect)
    QGuiApplication.clipboard().clear()
    QTest.keyClick(page.view, Qt.Key_C, Qt.ControlModifier)
    copied = QGuiApplication.clipboard().text()
    assert "Daniel Weiss: Found the needle in the haystack" in copied
    page.view.edit(idx)                                # double-click's editor
    _pump(app)
    editors = [w for w in page.view.viewport().findChildren(QTextEdit)
               if w.isVisible()]
    assert editors and editors[0].isReadOnly()
    assert editors[0].toPlainText() == last["text"]
    assert page.is_editing(last["rowid"])


def test_reload_keeps_the_open_chat_and_shows_new_messages(make_page, app):
    page, win = make_page()
    page.load()
    page.open_chat(DANIEL)
    _pump(app)
    db = win.store_root / "users" / "tester" / "whatsapp.db"
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO messages(stanza_id, chat_jid, sender_jid, "
                 "sender_name, is_from_me, ts, message_type, text) "
                 "VALUES('new1', ?, ?, 'Daniel Weiss', 0, ?, 0, "
                 "'A brand new message')", (DANIEL, DANIEL, int(time.time())))
    conn.commit()
    conn.close()
    page.load()
    _pump(app)
    assert page.open_jid == DANIEL
    assert page.conv_model.messages[-1]["text"] == "A brand new message"
    sb = page.view.verticalScrollBar()
    assert sb.value() == sb.maximum()


def test_another_archive_starts_fresh(make_page, app, tmp_path):
    page, win = make_page()
    page.load()
    page.open_chat(DANIEL)
    _pump(app)
    other = Archive(win.store_root, user="other")
    other.chat("15559990000@s.whatsapp.net", "Someone Else")
    other.msg("15559990000@s.whatsapp.net", other.now - 50, "hello there",
              sender="15559990000@s.whatsapp.net")
    other.close()
    win.defer = True
    page.search.setText("needle")
    page.search_now()                 # still running when the archive changes
    win.defer = False
    win.user = "other"
    page.load()
    while win.queue:
        win.deliver(0)                # the old archive's answer arrives late
    assert page._results is None
    assert page.open_jid is None
    assert [c["name"] for c in page.chat_model.rows] == ["Someone Else"]


def test_the_page_never_writes(make_page, app):
    import hashlib
    page, win = make_page()
    db = win.store_root / "users" / "tester" / "whatsapp.db"
    before = (hashlib.sha256(db.read_bytes()).hexdigest(),
              os.stat(db).st_mtime_ns)
    page.load()
    page.open_chat(FALCON)
    _pump(app)
    page.view.verticalScrollBar().setValue(0)
    page.search.setText("needle")
    page.search_now()
    after = (hashlib.sha256(db.read_bytes()).hexdigest(),
             os.stat(db).st_mtime_ns)
    assert before == after
