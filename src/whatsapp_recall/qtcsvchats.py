"""The "which chats go in your CSV copy" picker (ADR 0016).

One list of the archive's chats, newest first, a tick per chat, a search box
that also matches tags, and "select all / none" for what the search shows.
The choice is for CSV copies only: the archive keeps every chat. Opened from
Home and Settings, by itself the first time a CSV copy is kept up to date,
and after a sync that found chats nobody has answered about (then it lists
just those).
"""

import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)

from whatsapp_recall import qtstyle as ui

JID = Qt.UserRole
HAYSTACK = Qt.UserRole + 1


def _when(ts) -> str:
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%b %Y")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def chat_line(chat: dict) -> str:
    """One row: the name, then what helps tell chats apart."""
    n = chat.get("messages", 0)
    bits = ["group"] if chat.get("is_group") else []
    bits.append(f"{n:,} message{'' if n == 1 else 's'}")
    when = _when(chat.get("last_ts"))
    if when:
        bits.append(f"last {when}")
    bits += [f"#{t}" for t in chat.get("tags", [])]
    return f"{chat.get('name') or chat['jid']}   ·   " + " · ".join(bits)


class CsvChatsDialog(QDialog):
    """Pick the chats that go in the CSV copy. `only_new` lists just the
    chats that haven't been answered about, and leaves the rest as they
    are."""

    def __init__(self, parent, catalog: dict, only_new: bool = False):
        super().__init__(parent)
        self.setObjectName("dialog")
        self.catalog = catalog
        self.only_new = only_new
        shown = [c for c in catalog["chats"] if c["new"] or not only_new]
        n = len(shown)
        title = (f"{n} new chat{'' if n == 1 else 's'}: in your CSV copy?"
                 if only_new else "Choose the chats in your CSV copy")
        self.setWindowTitle(title)
        self.setMinimumSize(560, 600)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 20)
        lay.setSpacing(10)
        lay.addWidget(ui.label(title, "h2", wrap=True))
        lay.addWidget(ui.label(
            "These turned up since you last chose. Tick the ones that should "
            "go in your CSV copy." if only_new else
            "Only the chats you tick go in your CSV copy. Your archive on "
            "this PC keeps every chat either way.", "muted", wrap=True))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search chats or #tags")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumHeight(34)
        self.search.textChanged.connect(self._filter)
        self.all_btn = ui.button("Select all", "quiet")
        self.all_btn.clicked.connect(lambda: self._set_shown(True))
        self.none_btn = ui.button("Select none", "quiet")
        self.none_btn.clicked.connect(lambda: self._set_shown(False))
        row = ui.hbox(self.search, self.all_btn, self.none_btn, spacing=8)
        row.setStretch(0, 1)
        lay.addLayout(row)
        self.list = QListWidget()
        self.list.setObjectName("chatPicker")
        self.list.setUniformItemSizes(True)
        for c in shown:
            item = QListWidgetItem(chat_line(c))
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            # Asked about for the first time, a chat starts ticked.
            ticked = True if c["new"] else c["included"]
            item.setCheckState(Qt.Checked if ticked else Qt.Unchecked)
            item.setData(JID, c["jid"])
            item.setData(HAYSTACK, " ".join(
                [c.get("name") or "", c["jid"],
                 *(f"#{t}" for t in c.get("tags", []))]).lower())
            self.list.addItem(item)
        # A click anywhere on the row ticks it, not only on the box.
        self._pressed = None
        self.list.itemPressed.connect(self._on_pressed)
        self.list.itemClicked.connect(self._on_clicked)
        self.list.itemChanged.connect(lambda _i: self._count())
        lay.addWidget(self.list, 1)
        self.count = ui.label("", "muted")
        lay.addWidget(self.count)
        self.include_new = QCheckBox(
            "Put new chats in the CSV copy without asking me")
        self.include_new.setChecked(bool(catalog.get("include_new")))
        lay.addWidget(self.include_new)
        cancel = ui.button("Cancel")
        cancel.clicked.connect(self.reject)
        self.save = ui.button("Save", "primary")
        self.save.setDefault(True)
        self.save.clicked.connect(self.accept)
        lay.addLayout(ui.hbox(None, cancel, self.save, spacing=8))
        self._count()
        self.search.setFocus()

    # ---------- the list ----------

    def _items(self):
        return [self.list.item(i) for i in range(self.list.count())]

    def _on_pressed(self, item):
        self._pressed = (item, item.checkState())

    def _on_clicked(self, item):
        before, self._pressed = self._pressed, None
        if before and before[0] is item \
                and before[1] == item.checkState():     # not on the box
            item.setCheckState(Qt.Unchecked if before[1] == Qt.Checked
                               else Qt.Checked)

    def _filter(self, text: str):
        words = text.lower().split()
        for item in self._items():
            hay = item.data(HAYSTACK)
            item.setHidden(not all(w in hay for w in words))
        searching = bool(words)
        self.all_btn.setText("Select these" if searching else "Select all")
        self.none_btn.setText("Unselect these" if searching
                              else "Select none")

    def _set_shown(self, on: bool):
        self.list.blockSignals(True)
        for item in self._items():
            if not item.isHidden():
                item.setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.list.blockSignals(False)
        self._count()

    def _count(self):
        items = self._items()
        ticked = sum(i.checkState() == Qt.Checked for i in items)
        self.count.setText(f"{ticked:,} of {len(items):,} "
                           f"chat{'' if len(items) == 1 else 's'} selected")

    # ---------- the answer ----------

    def choice(self) -> tuple[dict | None, bool]:
        """({chat jid: in or out} for every chat, new chats go in by
        themselves?). None for the chats means every chat, new ones too:
        nothing to remember."""
        chats = {c["jid"]: c["included"] for c in self.catalog["chats"]
                 if not c["new"]}
        for item in self._items():
            chats[item.data(JID)] = item.checkState() == Qt.Checked
        include_new = self.include_new.isChecked()
        if include_new and all(chats.values()):
            return None, True
        return chats, include_new
