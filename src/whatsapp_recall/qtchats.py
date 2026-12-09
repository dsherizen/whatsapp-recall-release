"""The Chats page: every chat in one list, each with an on/off switch for
"in my archive" and its tags.

It replaced two pages (Chats & Tags, Selective Sync) and the old picker
workflow (load the backup, tick boxes in a grid, Save). The list comes from
the archive, the undo copy and the selection sidecar (core.chat_catalog), so
it opens instantly without decrypting the backup. Switches are staged: a bar
at the bottom says what saving will do ("2 chats will leave your archive")
and nothing is removed until the user saves and confirms. Tags apply at
once; they never remove anything.
"""

import datetime
import unicodedata

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QRect,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QAction, QFont, QFontMetrics, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from whatsapp_recall import core
from whatsapp_recall import qtstyle as ui
from whatsapp_recall.qtstyle import G
from whatsapp_recall.recovery import STASH_DAYS
from whatsapp_recall.selection import MODE_ALL, MODE_SELECTED

COL_CHAT, COL_TAGS, COL_ON = range(3)
ROLE_CHAT = Qt.UserRole + 1
ROLE_ON = Qt.UserRole + 2
ROLE_CHANGED = Qt.UserRole + 3
ROLE_SORT = Qt.UserRole + 4

SORTS = [("messages", "Most messages"), ("recent", "Recent activity"),
         ("name", "Name")]
FILTERS = ["all", "people", "groups", "off", "waiting", "changed"]


def fold(text: str) -> str:
    """Case- and accent-insensitive form for search."""
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm
                   if not unicodedata.combining(ch)).casefold()


def when(ts: int | None) -> str:
    """'Today', 'Yesterday', 'Tue', 'Mar 12', 'Mar 12, 2025'."""
    if not ts:
        return ""
    try:
        d = datetime.datetime.fromtimestamp(ts).date()
    except (OverflowError, OSError, ValueError):
        return ""
    today = datetime.date.today()
    days = (today - d).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if 1 < days < 7:
        return d.strftime("%a")
    if d.year == today.year:
        return f"{d.strftime('%b')} {d.day}"
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------

class ChatModel(QAbstractTableModel):
    """The catalog's chats plus the page's staged switches."""

    def __init__(self, page: "ChatsPage"):
        super().__init__()
        self.page = page
        self.rows: list = []

    def set_rows(self, rows: list):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):   # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):   # noqa: N802
        return 3

    def headerData(self, section, orientation, role=Qt.DisplayRole):   # noqa: N802
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ("CHAT", "TAGS", "IN ARCHIVE")[section]
        if orientation == Qt.Horizontal and role == Qt.TextAlignmentRole:
            return int((Qt.AlignRight if section == COL_ON else Qt.AlignLeft)
                       | Qt.AlignVCenter)
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        c = self.rows[index.row()]
        col = index.column()
        if role == ROLE_CHAT:
            return c
        if role == ROLE_ON:
            return self.page.included(c)
        if role == ROLE_CHANGED:
            return self.page.is_changed(c)
        if role == ROLE_SORT:
            return c
        if role == Qt.DisplayRole:
            if col == COL_CHAT:
                return c["name"]
            if col == COL_TAGS:
                return ", ".join(c.get("tags") or [])
            return "On" if self.page.included(c) else "Off"
        if role == Qt.ToolTipRole:
            if col == COL_ON:
                return ("Switch off to leave this chat out of your archive"
                        if self.page.included(c) else
                        "Switch on to bring this chat into your archive")
            if col == COL_TAGS:
                return ("Click to tag this chat" if c["in_archive"] else
                        "Tags work on chats that are in your archive")
            return c["name"]
        return None

    def flags(self, index):
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable

    def refresh_rows(self, rows=None):
        """Repaint (switch flipped, tags changed) without a reset, so the
        selection and scroll position stay put."""
        if not self.rows:
            return
        if rows is None:
            top, bottom = 0, len(self.rows) - 1
        else:
            idx = [self.rows.index(r) for r in rows if r in self.rows]
            if not idx:
                return
            top, bottom = min(idx), max(idx)
        self.dataChanged.emit(self.index(top, 0), self.index(bottom, 2))


class ChatFilter(QSortFilterProxyModel):
    def __init__(self, page: "ChatsPage"):
        super().__init__()
        self.page = page
        self.query = ""
        self.kind = "all"
        self.tag = None          # None = any; "" = no tag
        self.sort_key = "messages"
        self.setDynamicSortFilter(False)

    def set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.invalidate()
        self.resort()

    def resort(self):
        order = Qt.AscendingOrder if self.sort_key == "name" \
            else Qt.DescendingOrder
        self.sort(0, order)

    def filterAcceptsRow(self, row, parent):   # noqa: N802
        c = self.sourceModel().rows[row]
        if self.query:
            hay = fold(c["name"])
            digits = "".join(ch for ch in self.query if ch.isdigit())
            if self.query not in hay and not (
                    digits and len(digits) >= 3 and digits in c["jid"]):
                return False
        k = self.kind
        if k == "people" and c["is_group"]:
            return False
        if k == "groups" and not c["is_group"]:
            return False
        if k == "off" and self.page.included(c):
            return False
        if k == "waiting" and not (c.get("pending")
                                   and c["jid"] not in self.page.staged):
            return False
        if k == "changed" and not self.page.is_changed(c):
            return False
        if self.tag is not None:
            tags = c.get("tags") or []
            if (self.tag == "" and tags) or (self.tag and self.tag not in tags):
                return False
        return True

    def lessThan(self, left, right):   # noqa: N802
        a = self.sourceModel().rows[left.row()]
        b = self.sourceModel().rows[right.row()]
        if self.sort_key == "name":
            return fold(a["name"]) < fold(b["name"])
        key = "message_count" if self.sort_key == "messages" else "last_ts"
        ka, kb = a.get(key) or -1, b.get(key) or -1
        if ka == kb:
            return fold(a["name"]) > fold(b["name"])   # name A-Z under desc
        return ka < kb


# --------------------------------------------------------------------------
# painting a row
# --------------------------------------------------------------------------

ROW_H = 60


class ChatDelegate(QStyledItemDelegate):
    def __init__(self, page: "ChatsPage"):
        super().__init__(page)
        self.page = page

    def sizeHint(self, option, index):   # noqa: N802
        return QSize(100, ROW_H)

    def toggle_rect(self, cell: QRect) -> QRectF:
        return QRectF(cell.right() - 24 - 44, cell.center().y() - 12, 44, 24)

    def paint(self, p, option, index):
        c = index.data(ROLE_CHAT)
        on = index.data(ROLE_ON)
        changed = index.data(ROLE_CHANGED)
        r = option.rect
        p.save()
        p.setRenderHint(p.RenderHint.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        hover = bool(option.state & QStyle.State_MouseOver)
        if selected:
            p.fillRect(r, ui.qc("selected"))
        elif hover:
            p.fillRect(r, ui.qc("hover"))
        p.setPen(ui.qc("card_border"))
        p.drawLine(r.left(), r.bottom(), r.right(), r.bottom())
        col = index.column()
        if col == COL_CHAT:
            self._paint_chat(p, r, c, on, changed)
        elif col == COL_TAGS:
            self._paint_tags(p, r, c, hover)
        else:
            if changed:
                p.setPen(Qt.NoPen)
                p.setBrush(ui.qc("accent"))
                tr = self.toggle_rect(r)
                p.drawEllipse(QRectF(tr.left() - 16, tr.center().y() - 3.5,
                                     7, 7))
            ui.draw_toggle(p, self.toggle_rect(r), on,
                           hover=hover)
        p.restore()

    def _paint_chat(self, p, r, c, on, changed):
        av = QRectF(r.left() + 16, r.center().y() - 19, 38, 38)
        ui.draw_avatar(p, av, c["name"], c["jid"], c["is_group"], dim=not on)
        x = av.right() + 14
        w = r.right() - x - 12
        name_font = ui.font(14, QFont.Weight.DemiBold)
        fm = QFontMetrics(name_font)
        p.setFont(name_font)
        p.setPen(ui.qc("text") if on else ui.qc("muted"))
        name = fm.elidedText(c["name"], Qt.ElideRight, int(w))
        p.drawText(QRectF(x, r.top() + 10, w, 20),
                   Qt.AlignLeft | Qt.AlignVCenter, name)
        meta, tone = self.page.meta(c, on, changed)
        p.setFont(ui.font(12))
        p.setPen(ui.qc(tone))
        meta = QFontMetrics(ui.font(12)).elidedText(meta, Qt.ElideRight,
                                                     int(w))
        p.drawText(QRectF(x, r.top() + 31, w, 18),
                   Qt.AlignLeft | Qt.AlignVCenter, meta)

    def _paint_tags(self, p, r, c, hover):
        tags = c.get("tags") or []
        x = r.left() + 12
        cy = r.center().y()
        limit = r.right() - 8
        if not tags:
            if hover and c["in_archive"]:
                p.setFont(ui.font(12, QFont.Weight.DemiBold))
                p.setPen(ui.qc("accent"))
                p.drawText(QRectF(x, r.top(), 120, r.height()),
                           Qt.AlignLeft | Qt.AlignVCenter, "+ Add tag")
            return
        for i, tag in enumerate(tags):
            fm = QFontMetrics(ui.font(12, QFont.Weight.Medium))
            need = min(140, fm.horizontalAdvance(tag) + 16)
            more = len(tags) - i
            if x + need > limit - (36 if more > 1 else 0):
                ui.draw_chip(p, x, cy, f"+{more}")
                return
            x += ui.draw_chip(p, x, cy, tag, accent=True) + 6

    def editorEvent(self, event, model, option, index):   # noqa: N802
        if event.type() == QEvent.MouseButtonRelease \
                and event.button() == Qt.LeftButton:
            pos = event.position()
            if index.column() == COL_ON and option.rect.contains(
                    pos.toPoint()):
                self.page.toggle_index(index)
                return True
            if index.column() == COL_TAGS:
                self.page.tag_menu_at(index, event.globalPosition().toPoint())
                return True
        return super().editorEvent(event, model, option, index)


# --------------------------------------------------------------------------
# tag manager
# --------------------------------------------------------------------------

class TagManagerDialog(QDialog):
    """Rename and delete tags across every chat."""

    def __init__(self, page: "ChatsPage"):
        super().__init__(page)
        self.page = page
        self.setObjectName("dialog")
        self.setWindowTitle("Manage tags")
        self.setMinimumSize(420, 420)
        self.list = QListWidget()
        self.list.setStyleSheet(
            f"QListWidget {{ background: {ui.t('card')}; border: 1px solid "
            f"{ui.t('card_border')}; border-radius: 8px; padding: 4px; "
            f"outline: none; }}"
            f" QListWidget::item {{ padding: 8px; border-radius: 6px; }}"
            f" QListWidget::item:selected {{ background: {ui.t('selected')};"
            f" color: {ui.t('text')}; }}")
        new = ui.button("New tag", glyph=G.ADD)
        new.clicked.connect(self._new)
        ren = ui.button("Rename", glyph=G.EDIT)
        ren.clicked.connect(self._rename)
        rm = ui.button("Delete", "danger", glyph=G.DELETE)
        rm.clicked.connect(self._delete)
        done = ui.button("Done", "primary")
        done.clicked.connect(self.accept)
        intro = ui.label("Tags label chats (work, family…) so you can find "
                         "them together. They live in your "
                         "archive and survive every sync.", "muted",
                         wrap=True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(12)
        lay.addWidget(ui.label("Manage tags", "h2"))
        lay.addWidget(intro)
        lay.addWidget(self.list, 1)
        lay.addLayout(ui.hbox(new, ren, rm, None, done))
        self.reload()

    def reload(self):
        counts = core.tag_counts(self.page.win.store_root, self.page.win.user)
        self.list.clear()
        for tag in sorted(counts):
            item = QListWidgetItem(f"{tag}    ·  {plural(counts[tag], 'chat')}")
            item.setData(Qt.UserRole, tag)
            self.list.addItem(item)
        if not counts:
            item = QListWidgetItem("No tags yet. Add one with New tag, or "
                                   "right-click a chat.")
            item.setFlags(Qt.NoItemFlags)
            self.list.addItem(item)

    def _current(self) -> str | None:
        item = self.list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _run(self, job):
        def done(_r):
            self.reload()
            self.page.load()
        self.page.win.run_bg(lambda _p: job(), done)

    def _new(self):
        text, ok = QInputDialog.getText(self, "New tag", "Tag name:")
        if not ok:
            return
        if not core.clean_tag(text):
            QMessageBox.warning(self, "New tag", "A tag is 1 to 40 "
                                "characters.")
            return
        store, user = self.page.win.store_root, self.page.win.user
        self._run(lambda: core.add_palette_tag(store, user, text))

    def _rename(self):
        tag = self._current()
        if not tag:
            return
        text, ok = QInputDialog.getText(self, "Rename tag",
                                        f"New name for “{tag}”:", text=tag)
        if not ok:
            return
        if not core.clean_tag(text):
            QMessageBox.warning(self, "Rename tag", "A tag is 1 to 40 "
                                "characters.")
            return
        store, user = self.page.win.store_root, self.page.win.user
        self._run(lambda: core.rename_tag(store, user, tag, text))

    def _delete(self):
        tag = self._current()
        if not tag:
            return
        if QMessageBox.question(
                self, "Delete tag",
                f"Remove the tag “{tag}” from every chat? The chats "
                "themselves stay in your archive.") != QMessageBox.Yes:
            return
        store, user = self.page.win.store_root, self.page.win.user
        self._run(lambda: core.delete_tag(store, user, tag))


# --------------------------------------------------------------------------
# the page
# --------------------------------------------------------------------------

class ChatsPage(QWidget):
    """See the module docstring. `win` is the MainWindow: it owns the
    archive (win.user, win.store_root), background jobs (win.run_bg) and
    syncing."""

    dirty_changed = Signal(bool)

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.catalog: dict = {"mode": MODE_ALL, "chats": [], "palette": [],
                              "other_sessions": {"chats": 0, "messages": 0}}
        self.saved_mode = MODE_ALL
        self.mode = MODE_ALL
        self._mode_touched = False   # the user picked a mode, not saved yet
        self.staged: dict = {}
        self.peek: list | None = None     # last backup read, this session
        self.loading = False
        self.peeking = False
        self._loaded_for = None
        self._build()

    # ---------- layout ----------

    def _build(self):
        self.title = ui.label("Chats", "h1")
        self.summary = ui.label("", "muted")
        self.peek_spinner = ui.Spinner(16)
        self.peek_spinner.hide()
        self.peek_btn = ui.button("Check backup for new chats", None,
                                  G.REFRESH)
        self.peek_btn.setToolTip(
            "Read the chat list from your latest iPhone backup: chats that "
            "aren't in your archive yet, and the names of chats you left "
            "out a while ago.")
        self.peek_btn.clicked.connect(self.request_peek)
        head = ui.hbox(ui.vbox(self.title, self.summary, spacing=2), None,
                       self.peek_spinner, self.peek_btn, spacing=10)

        self.mode_ctl = ui.SegmentedControl(["All chats",
                                             "Only chats I choose"])
        self.mode_ctl.changed.connect(self._mode_clicked)
        self.mode_text = ui.label("", "muted", wrap=True)
        mode_row = ui.hbox(self.mode_ctl, 14, self.mode_text, spacing=0)
        mode_row.setStretch(2, 1)

        self.search = QLineEdit()
        self.search.setObjectName("search")
        self.search.setPlaceholderText("Search chats")
        self.search.setClearButtonEnabled(True)
        self.search_action = self.search.addAction(
            ui.glyph_icon(G.SEARCH, "faint", 16), QLineEdit.LeadingPosition)
        self.search.textChanged.connect(
            lambda s: self.proxy.set(query=fold(s.strip())))
        self.search.setMinimumWidth(180)
        self.search.setMaximumWidth(480)

        self.pills = {}
        pill_row = QHBoxLayout()
        pill_row.setSpacing(6)
        for key in FILTERS:
            b = ui.button(key.title(), "pill")
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            b.clicked.connect(lambda _=False, k=key: self.set_filter(k))
            self.pills[key] = b
            pill_row.addWidget(b)
        pill_row.addStretch(1)
        self.pills["all"].setChecked(True)

        self.tag_filter = QComboBox()
        self.tag_filter.setMinimumWidth(130)
        self.tag_filter.currentIndexChanged.connect(self._tag_filter_changed)
        self.sort = QComboBox()
        for key, text in SORTS:
            self.sort.addItem(text, key)
        self.sort.currentIndexChanged.connect(
            lambda _i: self.proxy.set(sort_key=self.sort.currentData()))
        tools = ui.hbox(self.search, self.tag_filter, self.sort, spacing=8)
        tools.setStretch(0, 1)

        # The list, inside a card, with empty/loading states.
        self.model = ChatModel(self)
        self.proxy = ChatFilter(self)
        self.proxy.setSourceModel(self.model)
        self.view = QTableView()
        self.view.setModel(self.proxy)
        self.view.setItemDelegate(ChatDelegate(self))
        self.view.setMouseTracking(True)
        self.view.setShowGrid(False)
        self.view.setWordWrap(False)
        self.view.setFrameShape(QFrame.NoFrame)
        self.view.verticalHeader().hide()
        self.view.verticalHeader().setDefaultSectionSize(ROW_H)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.view.setFocusPolicy(Qt.StrongFocus)
        hh = self.view.horizontalHeader()
        hh.setSectionResizeMode(COL_CHAT, QHeaderView.Stretch)
        hh.setSectionResizeMode(COL_TAGS, QHeaderView.Fixed)
        hh.setSectionResizeMode(COL_ON, QHeaderView.Fixed)
        hh.resizeSection(COL_TAGS, 250)
        hh.resizeSection(COL_ON, 128)
        hh.setHighlightSections(False)
        hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.selectionModel().selectionChanged.connect(
            self._selection_changed)
        space = QShortcut(QKeySequence(Qt.Key_Space), self.view)
        space.setContext(Qt.WidgetShortcut)   # not while typing a search
        space.activated.connect(self.toggle_selected)

        self.empty_icon = ui.StatusBadge(56)
        self.empty_title = ui.label("", "h2")
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_text = ui.label("", "muted", wrap=True)
        self.empty_text.setAlignment(Qt.AlignCenter)
        self.empty_text.setFixedWidth(440)
        self.empty_btn = ui.button("", "primary")
        self.empty_btn.clicked.connect(lambda: self._empty_action())
        # Centered with stretches, not alignment flags: a wrapped label
        # given an alignment loses its height-for-width and gets clipped.
        empty = ui.vbox(None, ui.hbox(None, self.empty_icon, None), 6,
                        ui.hbox(None, self.empty_title, None),
                        ui.hbox(None, self.empty_text, None), 8,
                        ui.hbox(None, self.empty_btn, None), None, spacing=8)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.view)
        self.stack.addWidget(ui.wrap(empty))
        list_card = QFrame()
        list_card.setObjectName("card")
        lc = QVBoxLayout(list_card)
        lc.setContentsMargins(1, 1, 1, 1)
        lc.setSpacing(0)
        lc.addWidget(ui.wrap(ui.vbox(tools, pill_row, spacing=10,
                                     margins=(14, 14, 14, 10))))
        lc.addWidget(ui.divider())
        lc.addWidget(self.stack)

        # Bulk actions for a multi-row selection.
        self.bulk = QFrame()
        self.bulk.setObjectName("bar")
        self.bulk_label = ui.label("", "h3")
        b_on = ui.button("Switch on", glyph=G.CHECK)
        b_on.clicked.connect(lambda: self.set_selected(True))
        b_off = ui.button("Switch off", glyph=G.CLOSE)
        b_off.clicked.connect(lambda: self.set_selected(False))
        self.bulk_tag = ui.button("Tag", glyph=G.TAG)
        self.bulk_tag.clicked.connect(
            lambda: self.tag_menu(self._selected_chats(),
                                  self.bulk_tag.mapToGlobal(
                                      self.bulk_tag.rect().bottomLeft())))
        b_clear = ui.button("Clear selection", "quiet")
        b_clear.clicked.connect(self.view.clearSelection)
        bl = QHBoxLayout(self.bulk)
        bl.setContentsMargins(16, 8, 10, 8)
        bl.addWidget(self.bulk_label)
        bl.addStretch(1)
        for b in (b_on, b_off, self.bulk_tag, b_clear):
            bl.addWidget(b)
        self.bulk.hide()

        # What saving will do.
        self.changes = QFrame()
        self.changes.setObjectName("changes")
        self.changes_icon = ui.Glyph(G.INFO, 18, "accent")
        self.changes_title = ui.label("", "h3", wrap=True)
        self.changes_text = ui.label("", "muted", wrap=True)
        discard = ui.button("Discard")
        discard.clicked.connect(self.discard)
        self.save_btn = ui.button("Save changes", "primary")
        self.save_btn.clicked.connect(self.save)
        cl = QHBoxLayout(self.changes)
        cl.setContentsMargins(16, 12, 12, 12)
        cl.setSpacing(12)
        cl.addWidget(self.changes_icon, 0, Qt.AlignTop)
        cl.addLayout(ui.vbox(self.changes_title, self.changes_text,
                             spacing=2), 1)
        cl.addWidget(discard, 0, Qt.AlignVCenter)
        cl.addWidget(self.save_btn, 0, Qt.AlignVCenter)
        self.changes.hide()

        self.note = ui.Banner()
        self.problem = ui.Banner()
        self._problem_shown = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(36, 28, 36, 24)
        lay.setSpacing(14)
        lay.addLayout(head)
        lay.addSpacing(2)
        lay.addLayout(mode_row)
        lay.addWidget(self.problem)
        lay.addWidget(self.note)
        lay.addWidget(list_card, 1)
        lay.addWidget(self.bulk)
        lay.addWidget(self.changes)
        self._render_mode_text()

    def restyle(self):
        self.search_action.setIcon(ui.glyph_icon(G.SEARCH, "faint", 16))
        for w in self.findChildren(QPushButton):
            ui.refresh_button_icon(w)
        for g in self.findChildren(ui.Glyph):
            g.refresh()
        self.note.restyle()
        self.problem.restyle()
        self.view.viewport().update()

    # ---------- state ----------

    def baseline(self, c: dict) -> bool:
        """Whether the chat is (or, if not synced yet, will be) in the
        archive with the saved choice."""
        if c["in_archive"]:
            return True
        return core.effective_include(self.saved_mode, c.get("decision"))

    def natural(self, c: dict) -> bool:
        """included() without the chat's own staged switch."""
        if (self.mode == MODE_SELECTED and self.saved_mode == MODE_ALL
                and c["in_archive"] and c.get("decision") is None):
            return True            # the mode switch itself removes nothing
        return core.effective_include(self.mode, c.get("decision"))

    def included(self, c: dict) -> bool:
        """Whether the chat will be in the archive with what's on screen."""
        return self.staged.get(c["jid"], self.natural(c))

    def is_changed(self, c: dict) -> bool:
        return self.included(c) != self.baseline(c)

    def decisions(self) -> dict:
        """The decisions saving would record: every switch the user moved,
        plus, on a switch to "only chats I choose", a yes for each chat
        already in the archive (so the switch alone removes nothing)."""
        out = {}
        if self.mode == MODE_SELECTED and self.saved_mode == MODE_ALL:
            out.update(core.keep_current_chats(self.catalog))
        by_jid = {c["jid"]: c for c in self.catalog["chats"]}
        for jid, on in self.staged.items():
            c = by_jid.get(jid)
            if c is not None and on != self.natural(c):
                out[jid] = on
        return out

    def dirty(self) -> bool:
        return self.mode != self.saved_mode or any(
            self.is_changed(c) for c in self.catalog["chats"]
            if c["jid"] in self.staged)

    def meta(self, c: dict, on: bool, changed: bool) -> tuple[str, str]:
        """The grey line under a chat's name, and its color token."""
        kind = "Group" if c["is_group"] else "Person"
        n = c.get("message_count")
        count = (plural(n, "message") if n else
                 "No messages" if n == 0 else None)
        last = when(c.get("last_ts"))
        facts = " · ".join(x for x in (kind, count, last) if x)
        if changed:
            if on and not c["in_archive"]:
                return "Comes in when you save · " + facts, "accent"
            if not on and c["in_archive"]:
                return "Leaves your archive when you save · " + facts, \
                    "err_text"
        if c["in_archive"]:
            return facts, "muted"
        if c.get("pending") and not on:
            return "New · waiting for your decision · " + facts, "warn_text"
        if on:
            return "Comes in with the next sync · " + facts, "accent"
        if c.get("undo_copy"):
            until = ""
            if c.get("stashed_at"):
                d = datetime.date.fromtimestamp(
                    c["stashed_at"] + STASH_DAYS * 86400)
                until = f" until {d.strftime('%b')} {d.day}"
            return f"Left out · undo copy kept{until} · {facts}", "faint"
        if not c.get("name_known"):
            return "Left out · its name isn't kept on this PC", "faint"
        return "Left out · " + facts, "faint"

    # ---------- loading ----------

    def load(self):
        """(Re)read the catalog in the background. Staged switches survive a
        reload (a sync finishing, a tag added) unless the archive changed."""
        user = self.win.user
        if not core.valid_user(user):
            self.set_catalog(None)
            return
        self.loading = True
        if self._loaded_for != user:
            # Another archive: don't show the last one's chats meanwhile. A
            # refresh of the same archive keeps its list on screen instead.
            self.catalog = dict(self.catalog, chats=[])
            self.model.set_rows([])
        self._render_empty()
        store = self.win.store_root

        def job(_p):
            return user, core.chat_catalog(store, user)
        self.win.run_bg(job, self._on_catalog,
                        on_fail=lambda e: self._on_catalog_failed(e))

    def _on_catalog_failed(self, err):
        self.loading = False
        self._render_empty()
        self.win.show_error(err)

    def _on_catalog(self, result):
        user, catalog = result
        if user != self.win.user:
            return
        self.loading = False
        self.set_catalog(catalog)

    def set_catalog(self, catalog: dict | None):
        user = self.win.user
        if self._loaded_for != user:
            self.staged = {}
            self.peek = None
            self._loaded_for = user
            self._mode_touched = False
        catalog = catalog or {"mode": MODE_ALL, "chats": [], "palette": [],
                              "other_sessions": {"chats": 0, "messages": 0}}
        if self.peek:
            core.merge_peek(catalog, self.peek)
        self.catalog = catalog
        self.saved_mode = catalog["mode"]
        if not self._mode_touched:
            self.mode = self.saved_mode
        # Drop staged switches that now match what's saved.
        jids = {c["jid"]: c for c in catalog["chats"]}
        self.staged = {j: v for j, v in self.staged.items()
                       if j in jids and v != self.baseline(jids[j])}
        self.model.set_rows(catalog["chats"])
        self._fill_tag_filter()
        self.proxy.resort()
        self.mode_ctl.set_index(1 if self.mode == MODE_SELECTED else 0)
        self._render_all()

    def request_peek(self):
        """Read the chat list from the backup (needs the password if it's
        encrypted; the window asks for it)."""
        if self.peeking:
            return

        def done(chats):
            self.peeking = False
            self.peek = chats
            core.merge_peek(self.catalog, chats)
            self.model.set_rows(self.catalog["chats"])
            self.proxy.resort()
            self._render_all()
            new = sum(1 for c in self.catalog["chats"]
                      if not c["in_archive"] and c.get("in_backup"))
            self.flash("ok", "Chat list read from your backup",
                       f"{plural(new, 'chat')} on your phone "
                       f"{'is' if new == 1 else 'are'} not in your archive."
                       if new else "Every chat on your phone is accounted "
                       "for.")

        def failed():
            self.peeking = False
            self._render_all()

        if self.win.peek_chats(done, failed):
            self.peeking = True
            self._render_all()

    # ---------- rendering ----------

    def _render_all(self):
        self._render_problem()
        self._render_summary()
        self._render_mode_text()
        self._render_pills()
        self._render_changes()
        self._render_empty()
        self.peek_spinner.setVisible(self.peeking)
        self.peek_btn.setEnabled(not self.peeking
                                 and self.win.can_read_backup())
        self.peek_btn.setText("Reading your backup…" if self.peeking
                              else "Check backup for new chats")
        self.model.refresh_rows()

    def _render_problem(self):
        """The archive's selection file is missing or damaged: syncing is
        paused (ADR 0008) until the user saves their choices again."""
        problem = (self.win.summary() or {}).get("selection_problem")
        if problem == self._problem_shown:
            return
        self._problem_shown = problem
        if not problem:
            self.problem.hide()
            return
        self.problem.show_message(
            "warn", "Save your chat choices again",
            "The file that remembers which chats you keep is missing or "
            "damaged, so syncing is paused: otherwise chats you left out "
            "would come back. Check the list, switch off anything that "
            "shouldn't be in your archive, then save.",
            [("Save these choices", lambda: self.save(force=True))])

    def _counts(self) -> dict:
        chats = self.catalog["chats"]
        on = [c for c in chats if self.included(c)]
        return {
            "all": len(chats),
            "people": sum(1 for c in chats if not c["is_group"]),
            "groups": sum(1 for c in chats if c["is_group"]),
            "on": len(on),
            "off": len(chats) - len(on),
            "waiting": sum(1 for c in chats if c.get("pending")
                           and c["jid"] not in self.staged),
            "changed": sum(1 for c in chats if c["jid"] in self.staged
                           and self.is_changed(c)),
            "in_archive": sum(1 for c in chats if c["in_archive"]),
        }

    def _render_summary(self):
        n = self._counts()
        if not n["all"]:
            self.summary.setText("Your WhatsApp chats, and which ones your "
                                 "archive keeps.")
            return
        parts = [plural(n["all"], "chat"),
                 f"{n['in_archive']:,} in your archive"]
        left_out = sum(1 for c in self.catalog["chats"]
                       if not c["in_archive"] and not self.baseline(c)
                       and not c.get("pending"))     # those are "waiting"
        if left_out:
            parts.append(f"{left_out:,} left out")
        if n["waiting"] and self.saved_mode == MODE_SELECTED:
            parts.append(f"{n['waiting']:,} waiting for you")
        self.summary.setText(" · ".join(parts))

    def _render_mode_text(self):
        if self.mode == MODE_SELECTED:
            self.mode_text.setText(
                "Nothing comes in unless you switch it on. New chats wait "
                "here for your decision, so nothing personal slips in. Best "
                "for a work PC.")
        else:
            self.mode_text.setText(
                "Every chat comes in, new ones too. Switch a chat off to "
                "keep it out of your archive and its CSV copies.")

    def _render_pills(self):
        n = self._counts()
        labels = {"all": "All", "people": "People", "groups": "Groups",
                  "off": "Off", "waiting": "Waiting", "changed": "Changed"}
        for key, b in self.pills.items():
            b.setText(f"{labels[key]}  {n[key]:,}" if n[key] or key == "all"
                      else labels[key])
        self.pills["waiting"].setVisible(
            self.mode == MODE_SELECTED and n["waiting"] > 0)
        self.pills["changed"].setVisible(n["changed"] > 0)
        current = self.proxy.kind
        if not self.pills[current].isVisible():
            self.set_filter("all")

    def _render_changes(self):
        dirty = self.dirty()
        self.changes.setVisible(dirty)
        self.dirty_changed.emit(dirty)
        if not dirty:
            return
        prev = core.preview_changes(self.catalog, self.mode,
                                    self.decisions())
        title, details = [], []
        if prev["removed"]:
            n = len(prev["removed"])
            title.append(f"{plural(n, 'chat')} will leave your archive")
            details.append(
                f"{prev['removed_messages']:,} messages are removed and "
                "wiped from the archive file. An "
                f"undo copy is kept for {STASH_DAYS} days.")
        if prev["added"]:
            n = len(prev["added"])
            title.append(f"{plural(n, 'chat')} will come in")
            details.append("They're read from your backup right after you "
                           "save.")
        if self.mode != self.saved_mode:
            if self.mode == MODE_SELECTED:
                title.append("new chats will wait for your OK")
                other = prev["other_sessions"]
                if other["chats"]:
                    n = other["messages"]
                    details.append(
                        "Status updates, broadcast lists and channels aren't "
                        "kept in this mode"
                        + (f" ({plural(n, 'message')})." if n else "."))
            else:
                title.append("new chats will come in automatically")
        text = "; ".join(title) if title else "Your changes cancel out"
        self.changes_title.setText(text[0].upper() + text[1:] + ".")
        self.changes_text.setText(" ".join(details))
        self.changes_text.setVisible(bool(details))
        warn = bool(prev["removed"]) or bool(prev["other_sessions"]["chats"])
        self.changes_icon.set(G.WARNING if warn else G.INFO,
                              "warn_icon" if warn else "accent")

    def _render_empty(self):
        user_ok = core.valid_user(self.win.user)
        has_rows = bool(self.catalog["chats"])
        if has_rows:
            if self.proxy.rowCount() == 0 and (self.proxy.query
                                               or self.proxy.kind != "all"
                                               or self.proxy.tag is not None):
                self._empty(G.SEARCH, "info", "No chats match",
                            "Try another name, or clear the filters.",
                            "Clear filters", "clear")
                return
            self.stack.setCurrentIndex(0)
            return
        if self.loading or self.peeking:
            self._empty(G.SYNC, "accent", "Reading your chats…",
                        "This takes a moment. Reading the backup can take a "
                        "minute." if self.peeking else "One moment.",
                        None, None, busy=True)
            return
        archive = self.win.archive_exists()
        if not user_ok or (not archive and self.mode != MODE_SELECTED):
            self._empty(G.CHAT, "accent", "Your chats will appear here",
                        "Build your archive on the Home page first. Or, to "
                        "pick chats before anything comes in, choose “Only "
                        "chats I choose” above.", "Go to Home", "home")
        elif not archive:
            self._empty(G.PHONE, "accent", "Choose the chats to bring in",
                        "Read the chat list from your iPhone backup, then "
                        "switch on the chats you want. Nothing else enters "
                        "the archive.", "Read chats from my backup", "peek")
        else:
            self._empty(G.CHAT, "accent", "No chats yet",
                        "Your archive is empty. Check your backup for "
                        "chats.", "Check backup", "peek")

    def _empty(self, glyph, tone, title, text, btn, action, busy=False):
        self.empty_icon.set(glyph, tone, busy)
        self.empty_title.setText(title)
        self.empty_text.setText(text)
        self.empty_btn.setVisible(bool(btn))
        if btn:
            self.empty_btn.setText(btn)
            self.empty_btn.setEnabled(action != "peek"
                                      or self.win.can_read_backup())
        self._empty_kind = action
        self.stack.setCurrentIndex(1)

    def _empty_action(self):
        kind = getattr(self, "_empty_kind", None)
        if kind == "home":
            self.win.go("home")
        elif kind == "peek":
            self.request_peek()
        elif kind == "clear":
            self.search.clear()
            self.set_filter("all")
            self.tag_filter.setCurrentIndex(0)

    def flash(self, tone: str, title: str, text: str = ""):
        self.note.show_message(tone, title, text,
                               [("Dismiss", self.note.hide)])

    # ---------- filters ----------

    def set_filter(self, kind: str):
        for k, b in self.pills.items():
            b.setChecked(k == kind)
        self.proxy.set(kind=kind)
        self._render_empty()

    def _fill_tag_filter(self):
        current = self.tag_filter.currentData()
        tags = sorted(set(self.catalog.get("palette") or []) | {
            t for c in self.catalog["chats"] for t in c.get("tags") or []})
        self.tag_filter.blockSignals(True)
        self.tag_filter.clear()
        self.tag_filter.addItem("All tags", None)
        for tag in tags:
            self.tag_filter.addItem(f"#{tag}", tag)
        if tags:
            self.tag_filter.addItem("No tag", "")
        i = self.tag_filter.findData(current)
        self.tag_filter.setCurrentIndex(max(0, i))
        self.tag_filter.blockSignals(False)
        self.tag_filter.setVisible(bool(tags))

    def _tag_filter_changed(self, _i):
        self.proxy.set(tag=self.tag_filter.currentData())
        self._render_empty()

    # ---------- switching chats on and off ----------

    def set_mode(self, mode: str):
        """Show a mode as picked (not saved): Home's "Choose chats…"."""
        self.mode = mode
        self._mode_touched = mode != self.saved_mode
        self.mode_ctl.set_index(1 if mode == MODE_SELECTED else 0)
        self._render_all()

    def _mode_clicked(self, i: int):
        self.mode = MODE_SELECTED if i == 1 else MODE_ALL
        self._mode_touched = self.mode != self.saved_mode
        self._render_all()

    def _set(self, chats, on: bool):
        for c in chats:
            if on == self.natural(c):
                self.staged.pop(c["jid"], None)
            else:
                self.staged[c["jid"]] = on
        self.model.refresh_rows(chats)
        self._render_all()

    def toggle_index(self, proxy_index):
        c = proxy_index.data(ROLE_CHAT)
        self._set([c], not self.included(c))

    def _selected_chats(self) -> list:
        rows = {i.row() for i in self.view.selectionModel().selectedRows()}
        return [self.proxy.index(r, 0).data(ROLE_CHAT) for r in sorted(rows)]

    def set_selected(self, on: bool):
        self._set(self._selected_chats(), on)

    def toggle_selected(self):
        chats = self._selected_chats()
        if not chats:
            return
        on = not all(self.included(c) for c in chats)
        self._set(chats, on)

    def _selection_changed(self, *_):
        chats = self._selected_chats()
        self.bulk.setVisible(len(chats) > 1)
        self.bulk_label.setText(f"{len(chats):,} selected")

    def discard(self):
        self.staged = {}
        self.mode = self.saved_mode
        self._mode_touched = False
        self.mode_ctl.set_index(1 if self.mode == MODE_SELECTED else 0)
        self._render_all()

    def save(self, force: bool = False):
        """Save the staged choices. `force` saves them even unchanged, which
        rewrites a lost selection file."""
        if not (force or self.dirty()):
            return
        preview = core.preview_changes(self.catalog, self.mode,
                                       self.decisions())
        self.win.save_selection(self.mode, self.decisions(), preview)

    def saved(self):
        """The window saved our changes: start fresh from the archive."""
        self.staged = {}
        self._mode_touched = False
        self.load()

    # ---------- tags ----------

    def _context_menu(self, pos):
        index = self.view.indexAt(pos)
        if not index.isValid():
            return
        if not self.view.selectionModel().isRowSelected(index.row(),
                                                        QModelIndex()):
            self.view.selectRow(index.row())
        chats = self._selected_chats()
        menu = QMenu(self)
        on = not all(self.included(c) for c in chats)
        what = "this chat" if len(chats) == 1 else plural(len(chats), "chat")
        act = menu.addAction(
            ui.glyph_icon(G.CHECK if on else G.CLOSE, "muted", 16),
            f"Switch on {what}" if on else f"Switch off {what}")
        act.triggered.connect(lambda: self._set(chats, on))
        menu.addSeparator()
        self._add_tag_actions(menu, chats)
        menu.exec(self.view.viewport().mapToGlobal(pos))

    def tag_menu_at(self, proxy_index, global_pos):
        c = proxy_index.data(ROLE_CHAT)
        chats = self._selected_chats()
        if c not in chats:
            chats = [c]
        self.tag_menu(chats, global_pos)

    def tag_menu(self, chats, global_pos):
        if not chats:
            return
        menu = QMenu(self)
        self._add_tag_actions(menu, chats)
        menu.exec(global_pos)

    def _add_tag_actions(self, menu: QMenu, chats: list):
        taggable = [c for c in chats if c["in_archive"]]
        if not taggable:
            a = menu.addAction("Tags work on chats in your archive")
            a.setEnabled(False)
            return
        palette = sorted(set(self.catalog.get("palette") or []) | {
            t for c in self.catalog["chats"] for t in c.get("tags") or []})
        menu.setProperty("hasChecks", True)
        for tag in palette:
            have = all(tag in (c.get("tags") or []) for c in taggable)
            a = QAction(tag, menu)
            a.setCheckable(True)
            a.setChecked(have)
            a.triggered.connect(lambda _=False, tg=tag, h=have:
                                self._tag(taggable, tg, not h))
            menu.addAction(a)
        if palette:
            menu.addSeparator()
        new = menu.addAction(ui.glyph_icon(G.ADD, "muted", 16), "New tag…")
        new.triggered.connect(lambda: self._new_tag(taggable))
        manage = menu.addAction(ui.glyph_icon(G.TAG, "muted", 16),
                                "Manage tags…")
        manage.triggered.connect(lambda: TagManagerDialog(self).exec())

    def _new_tag(self, chats):
        text, ok = QInputDialog.getText(
            self, "New tag", "Tag name (for example work, family, shul):")
        if ok and text.strip():
            self._tag(chats, text, True)

    def _tag(self, chats, tag, add):
        store, user = self.win.store_root, self.win.user
        jids = [c["jid"] for c in chats]
        cleaned = core.clean_tag(tag)
        if not cleaned:
            QMessageBox.warning(self, "Tag", "A tag is 1 to 40 characters.")
            return

        def job(_p):
            return core.set_tags(store, user, jids, cleaned, add)

        def done(_n):
            for c in chats:
                tags = set(c.get("tags") or [])
                (tags.add if add else tags.discard)(cleaned)
                c["tags"] = sorted(tags)
            if add and cleaned not in self.catalog["palette"]:
                self.catalog["palette"].append(cleaned)
                self._fill_tag_filter()
            self.model.refresh_rows(chats)
        self.win.run_bg(job, done)

    def sizeHint(self):   # noqa: N802
        return QSize(900, 700)

