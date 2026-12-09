"""The Messages page: read and search the archive, laid out like WhatsApp.

Chats on the left, newest first. One search box finds chats by name at once
and messages by their words (FTS5, browse.search) a moment later, newest
first, narrowed by person, date or the open chat. The conversation on the
right loads a page at a time (browse.chat_messages): the newest 200, older
ones as you scroll up, newer ones as you scroll down after jumping to a
search hit. Bubbles are painted by a delegate, not built as widgets, so a
chat with fifty thousand messages scrolls like one with fifty.

Read-only: every query runs in the background on a fresh read-only
connection (browse.py), and nothing on this page writes. Double-click a
message to select part of its text; Ctrl+C copies whole messages.
"""

import datetime
import html
import math
import time
from collections import OrderedDict

from PySide6.QtCore import (
    QAbstractListModel,
    QDate,
    QEvent,
    QItemSelectionModel,
    QLocale,
    QModelIndex,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTime,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeySequence,
    QPalette,
    QPen,
    QTextDocument,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from whatsapp_recall import browse, core, localtz
from whatsapp_recall import qtstyle as ui
from whatsapp_recall.qtstyle import G

ROLE_ITEM = Qt.UserRole + 1

SEARCH_DELAY_MS = 250      # typing pause before a message search runs
LOAD_MARGIN = 600          # px from an end of the conversation: load more
MAX_CHAT_HITS = 8          # chats listed above the message results

# Conversation colors, per theme: WhatsApp's own bubble greens on a quiet
# background, so the page reads as WhatsApp at a glance.
_CONV = {
    "light": {"bg": "#EFF2F5", "mine": "#D9FDD3", "theirs": "#FFFFFF",
              "text": "#111B21", "meta": "#667781", "pill": "#FFFFFF",
              "pill_text": "#54656F", "hit": "#FFD54F", "shadow": "#0B141A"},
    "dark": {"bg": "#0B141A", "mine": "#005C4B", "theirs": "#202C33",
             "text": "#E9EDEF", "meta": "#8FA3AE", "pill": "#182229",
             "pill_text": "#8696A0", "hit": "#C79A16", "shadow": "#000000"},
}


def cc(key: str, alpha: float | None = None) -> QColor:
    c = QColor(_CONV["dark" if ui.is_dark() else "light"][key])
    if alpha is not None:
        c.setAlphaF(alpha)
    return c


# --------------------------------------------------------------------------
# dates, in the owner's zone and the user's own date format
# --------------------------------------------------------------------------

def _local(ts, zone) -> datetime.datetime | None:
    if ts is None:
        return None
    try:
        return localtz.to_local(ts, zone)
    except (OverflowError, OSError, ValueError):
        return None


def today_in(zone) -> datetime.date:
    return (datetime.datetime.now(zone) if zone is not None
            else datetime.datetime.now()).date()


def clock(dt: datetime.datetime | None) -> str:
    if dt is None:
        return ""
    return QLocale.system().toString(QTime(dt.hour, dt.minute),
                                     QLocale.FormatType.ShortFormat)


def short_date(d: datetime.date) -> str:
    return QLocale.system().toString(QDate(d.year, d.month, d.day),
                                     QLocale.FormatType.ShortFormat)


def day_label(d: datetime.date | None, today: datetime.date) -> str:
    """'Today', 'Yesterday', 'Tuesday, October 14, 2025' (in the user's own
    format)."""
    if d is None:
        return "Undated"
    if d == today:
        return "Today"
    if d == today - datetime.timedelta(days=1):
        return "Yesterday"
    return QLocale.system().toString(QDate(d.year, d.month, d.day),
                                     QLocale.FormatType.LongFormat)


def list_when(ts, zone, today: datetime.date) -> str:
    """The chat list's date: a time today, 'Yesterday', a weekday this
    week, else a short date."""
    dt = _local(ts, zone)
    if dt is None:
        return ""
    d = dt.date()
    if d == today:
        return clock(dt)
    if d == today - datetime.timedelta(days=1):
        return "Yesterday"
    if 1 < (today - d).days < 7:
        return QLocale.system().dayName(d.isoweekday(),
                                        QLocale.FormatType.ShortFormat)
    return short_date(d)


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


# --------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------

class ChatListModel(QAbstractListModel):
    """The browsable chats (browse.list_chats rows), newest first."""

    def __init__(self, page: "MessagesPage"):
        super().__init__()
        self.page = page
        self.rows: list = []

    def set_rows(self, rows: list):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):   # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        c = self.rows[index.row()]
        if role == ROLE_ITEM:
            return c
        if role == Qt.DisplayRole:
            return c["name"]
        if role == Qt.AccessibleTextRole:
            return (f"{c['name']}, "
                    f"{list_when(c['last_ts'], self.page.zone, today_in(self.page.zone))}"
                    f", {c['preview']}")
        if role == Qt.ToolTipRole:
            return c["name"]
        return None

    def row_of(self, jid: str) -> int | None:
        for i, c in enumerate(self.rows):
            if c["jid"] == jid:
                return i
        return None


class ResultsModel(QAbstractListModel):
    """Search mode's list: matching chats, then matching messages, with
    section headers and notes ("Searching…", "Showing the newest 300…")."""

    def __init__(self, page: "MessagesPage"):
        super().__init__()
        self.page = page
        self.rows: list = []

    def set_rows(self, rows: list):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):   # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        kind = self.rows[index.row()]["kind"]
        if kind in ("chat", "result"):
            return Qt.ItemIsEnabled | Qt.ItemIsSelectable
        return Qt.ItemIsEnabled

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if role == ROLE_ITEM:
            return row
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            if row["kind"] == "chat":
                return row["chat"]["name"]
            if row["kind"] == "result":
                r = row["r"]
                text = r["snippet"].replace(browse.MARK_START, "").replace(
                    browse.MARK_END, "")
                return f"{r['chat']}: {text}"
            return row.get("text", "")
        return None

    def first_selectable(self) -> int | None:
        for i, row in enumerate(self.rows):
            if row["kind"] in ("chat", "result"):
                return i
        return None


class ConversationModel(QAbstractListModel):
    """One chat's loaded messages, oldest first, as rows: day separators,
    centered notices, and messages (with "first of a run" flags, so a burst
    from one person reads as one block with one name)."""

    RUN_SECONDS = 5 * 60

    def __init__(self, page: "MessagesPage"):
        super().__init__()
        self.page = page
        self.messages: list = []
        self.rows: list = []
        self.has_older = False
        self.has_newer = False
        self.is_group = False

    # ---- loading ----

    def set_messages(self, msgs: list, has_older: bool, has_newer: bool,
                     is_group: bool):
        self.messages = list(msgs)
        self.has_older = bool(has_older)
        self.has_newer = bool(has_newer)
        self.is_group = is_group
        self._rebuild()

    def add_older(self, msgs: list, has_older: bool):
        known = {m["rowid"] for m in self.messages}
        self.messages = [m for m in msgs if m["rowid"] not in known] \
            + self.messages
        self.has_older = bool(has_older)
        self._rebuild()

    def add_newer(self, msgs: list, has_newer: bool):
        known = {m["rowid"] for m in self.messages}
        self.messages += [m for m in msgs if m["rowid"] not in known]
        self.has_newer = bool(has_newer)
        self._rebuild()

    def clear(self):
        self.set_messages([], False, False, False)

    def _rebuild(self):
        zone = self.page.zone
        today = today_in(zone)
        rows = []
        prev_day = object()
        prev = None
        for m in self.messages:
            dt = _local(m["ts"], zone)
            day = dt.date() if dt else None
            if day != prev_day:
                rows.append({"kind": "day", "day": day,
                             "text": day_label(day, today)})
                prev_day = day
                prev = None
            if m["kind"] == "notice":
                rows.append({"kind": "notice", "m": m, "text": m["text"]})
                prev = None
                continue
            first = not (prev is not None
                         and prev["from_me"] == m["from_me"]
                         and prev["sender_key"] == m["sender_key"]
                         and m["ts"] is not None and prev["ts"] is not None
                         and m["ts"] - prev["ts"] <= self.RUN_SECONDS)
            meta = clock(dt)
            if m["kind"] == "deleted" and m["text"]:
                meta = f"Deleted on phone · {meta}" if meta else \
                    "Deleted on phone"
            rows.append({"kind": "msg", "m": m, "first": first,
                         "group": self.is_group, "meta": meta, "dt": dt})
            prev = m
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    # ---- Qt ----

    def rowCount(self, parent=QModelIndex()):   # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        row = self.rows[index.row()]
        if row["kind"] != "msg":
            return Qt.ItemIsEnabled
        f = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if row["m"]["text"]:
            f |= Qt.ItemIsEditable      # the selectable-text overlay
        return f

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if role == ROLE_ITEM:
            return row
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            if row["kind"] != "msg":
                return row["text"]
            m = row["m"]
            who = "You" if m["from_me"] else (m["sender"] or "")
            body = " ".join(x for x in (m["label"], m["text"]) if x)
            return f"{who}, {row['meta']}: {body}"
        return None

    def setData(self, index, value, role=Qt.EditRole):   # noqa: N802
        return False                 # read-only archive

    def row_of(self, rowid: int) -> int | None:
        for i, row in enumerate(self.rows):
            if row["kind"] != "day" and row.get("m", {}).get("rowid") == rowid:
                return i
        return None


# --------------------------------------------------------------------------
# painting
# --------------------------------------------------------------------------

def _doc(text: str, width: float, font: QFont) -> QTextDocument:
    """Plain text laid out like a bubble: wrapped, each paragraph in its own
    direction (Hebrew right to left), emoji from the system's fallback."""
    doc = QTextDocument()
    doc.setDocumentMargin(0)
    doc.setDefaultFont(font)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    doc.setDefaultTextOption(opt)
    doc.setPlainText(text)
    doc.setTextWidth(width)
    return doc


def _draw_doc(p, doc: QTextDocument, x: float, y: float, color: QColor,
              clip: QRectF | None = None):
    p.save()
    p.translate(x, y)
    ctx = QAbstractTextDocumentLayout.PaintContext()
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Text, color)
    ctx.palette = pal
    if clip is not None:
        ctx.clip = clip
        p.setClipRect(clip)
    doc.documentLayout().draw(p, ctx)
    p.restore()


def paint_chat_row(p, r, c: dict, page: "MessagesPage", selected: bool,
                   hover: bool):
    """A chat in the list: avatar, name, date, and its last message."""
    p.save()
    p.setRenderHint(p.RenderHint.Antialiasing)
    if selected:
        p.fillRect(r, ui.qc("selected"))
    elif hover:
        p.fillRect(r, ui.qc("hover"))
    av = QRectF(r.left() + 14, r.center().y() - 20, 40, 40)
    ui.draw_avatar(p, av, c["name"], c["jid"], c["is_group"])
    x = av.right() + 12
    right = r.right() - 14
    when = list_when(c["last_ts"], page.zone, page.today)
    f_when = ui.font(12)
    fm_when = QFontMetrics(f_when)
    when_w = fm_when.horizontalAdvance(when) + 2 if when else 0
    name_font = ui.font(14, QFont.Weight.DemiBold)
    fm = QFontMetrics(name_font)
    p.setFont(name_font)
    p.setPen(ui.qc("text"))
    name_w = right - x - when_w - 8
    p.drawText(QRectF(x, r.top() + 11, name_w, 20),
               Qt.AlignLeft | Qt.AlignVCenter,
               fm.elidedText(c["name"], Qt.ElideRight, int(name_w)))
    if when:
        p.setFont(f_when)
        p.setPen(ui.qc("faint"))
        p.drawText(QRectF(right - when_w, r.top() + 11, when_w, 20),
                   Qt.AlignRight | Qt.AlignVCenter, when)
    preview = c["preview"]
    if c["preview_from_me"]:
        preview = f"You: {preview}"
    elif c.get("preview_sender") and preview:
        preview = f"{c['preview_sender']}: {preview}"
    if not preview:
        preview = "No messages" if not c["count"] else ""
    f_prev = ui.font(13)
    p.setFont(f_prev)
    p.setPen(ui.qc("muted"))
    preview = " ".join(preview.split())
    p.drawText(QRectF(x, r.top() + 33, right - x, 20),
               Qt.AlignLeft | Qt.AlignVCenter,
               QFontMetrics(f_prev).elidedText(preview, Qt.ElideRight,
                                               int(right - x)))
    p.setPen(ui.qc("card_border"))
    p.drawLine(int(x), r.bottom(), r.right(), r.bottom())
    p.restore()


CHAT_ROW_H = 64


class ChatRowDelegate(QStyledItemDelegate):
    def __init__(self, page: "MessagesPage"):
        super().__init__(page)
        self.page = page

    def sizeHint(self, option, index):   # noqa: N802
        return QSize(200, CHAT_ROW_H)

    def paint(self, p, option, index):
        paint_chat_row(p, option.rect, index.data(ROLE_ITEM), self.page,
                       bool(option.state & QStyle.State_Selected),
                       bool(option.state & QStyle.State_MouseOver))


class ResultsDelegate(QStyledItemDelegate):
    """Search mode's rows: headers, chats, message hits and notes."""

    HEIGHTS = {"header": 34, "chat": CHAT_ROW_H, "result": 70}

    def __init__(self, page: "MessagesPage"):
        super().__init__(page)
        self.page = page
        self._docs: OrderedDict = OrderedDict()

    def _note_height(self, row, width) -> int:
        fm = QFontMetrics(ui.font(13))
        rect = fm.boundingRect(0, 0, max(80, width - 32), 2000,
                               Qt.TextWordWrap, row["text"])
        return rect.height() + 24

    def sizeHint(self, option, index):   # noqa: N802
        row = index.data(ROLE_ITEM)
        width = self.page.results.viewport().width()
        h = self.HEIGHTS.get(row["kind"])
        if h is None:
            h = self._note_height(row, width)
        return QSize(max(100, width), h)

    def _snippet(self, r: dict, width: int) -> QTextDocument:
        key = (r["rowid"], width, ui.is_dark())
        doc = self._docs.get(key)
        if doc is not None:
            self._docs.move_to_end(key)
            return doc
        parts, hot = [], False
        for chunk in r["snippet"].replace(browse.MARK_END,
                                          browse.MARK_START).split(
                                              browse.MARK_START):
            if chunk:
                esc = html.escape(chunk)
                parts.append(f"<span style='color:{ui.t('text')};"
                             f" font-weight:600'>{esc}</span>" if hot
                             else esc)
            hot = not hot
        who = "You" if r["from_me"] else (r["sender"] if r["is_group"]
                                          else "")
        prefix = (f"<span style='color:{ui.t('muted')}'>"
                  f"{html.escape(who)}: </span>") if who else ""
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(ui.font(13))
        doc.setDefaultStyleSheet(f"body {{ color: {ui.t('muted')}; }}")
        doc.setHtml(f"<body>{prefix}{''.join(parts)}</body>")
        doc.setTextWidth(width)
        self._docs[key] = doc
        while len(self._docs) > 400:
            self._docs.popitem(last=False)
        return doc

    def paint(self, p, option, index):
        row = index.data(ROLE_ITEM)
        r = option.rect
        selected = bool(option.state & QStyle.State_Selected)
        hover = bool(option.state & QStyle.State_MouseOver)
        kind = row["kind"]
        if kind == "chat":
            paint_chat_row(p, r, row["chat"], self.page, selected, hover)
            return
        p.save()
        p.setRenderHint(p.RenderHint.Antialiasing)
        if kind == "header":
            p.setFont(ui.font(12, QFont.Weight.DemiBold))
            p.setPen(ui.qc("accent"))
            p.drawText(QRectF(r.left() + 16, r.top() + 6, r.width() - 32,
                              r.height() - 6),
                       Qt.AlignLeft | Qt.AlignVCenter, row["text"])
        elif kind == "result":
            if selected:
                p.fillRect(r, ui.qc("selected"))
            elif hover:
                p.fillRect(r, ui.qc("hover"))
            res = row["r"]
            x, right = r.left() + 16, r.right() - 16
            when = list_when(res["ts"], self.page.zone, self.page.today)
            f_when = ui.font(12)
            when_w = QFontMetrics(f_when).horizontalAdvance(when) + 2
            f_name = ui.font(14, QFont.Weight.DemiBold)
            p.setFont(f_name)
            p.setPen(ui.qc("text"))
            name_w = right - x - when_w - 8
            p.drawText(QRectF(x, r.top() + 9, name_w, 20),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(f_name).elidedText(
                           res["chat"], Qt.ElideRight, int(name_w)))
            p.setFont(f_when)
            p.setPen(ui.qc("faint"))
            p.drawText(QRectF(right - when_w, r.top() + 9, when_w, 20),
                       Qt.AlignRight | Qt.AlignVCenter, when)
            doc = self._snippet(res, int(right - x))
            line_h = QFontMetrics(ui.font(13)).lineSpacing()
            _draw_doc(p, doc, x, r.top() + 31, ui.qc("muted"),
                      QRectF(0, 0, right - x, line_h * 2 + 1))
            p.setPen(ui.qc("card_border"))
            p.drawLine(x, r.bottom(), r.right(), r.bottom())
        else:                                   # a note
            p.setFont(ui.font(13))
            p.setPen(ui.qc("muted"))
            p.drawText(QRectF(r.left() + 16, r.top() + 12, r.width() - 32,
                              r.height() - 24),
                       Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap,
                       row["text"])
        p.restore()


class BubbleDelegate(QStyledItemDelegate):
    """Paints the conversation: day pills, notices and message bubbles.
    Each bubble's text is a QTextDocument (wrapping, per-paragraph direction,
    emoji), measured once per width and cached."""

    SIDE = 22          # bubble distance from the pane's edge
    PAD_H, PAD_V = 10, 7
    GAP_FIRST, GAP_RUN = 10, 3
    BOTTOM = 14        # room under the newest message
    RADIUS = 9

    def __init__(self, page: "MessagesPage"):
        super().__init__(page)
        self.page = page
        self._cache: OrderedDict = OrderedDict()
        self.f_text = ui.font(14)
        self.f_name = ui.font(13, QFont.Weight.DemiBold)
        self.f_meta = ui.font(11)
        self.f_label = ui.font(14)
        self.f_deleted = ui.font(14)
        self.f_deleted.setItalic(True)
        self.f_pill = ui.font(12, QFont.Weight.Medium)
        self.f_qname = ui.font(12, QFont.Weight.DemiBold)
        self.f_quote = ui.font(13)

    # A reply's quoted block: a tinted card with a colored bar on the left,
    # the quoted sender on top and one line of what they said. Click it to
    # jump to the original.
    Q_PAD_H, Q_PAD_V, Q_BAR, Q_GAP = 9, 5, 4, 5

    def _quote_geometry(self, quote: dict | None, text_max: int) -> tuple:
        """(width, height incl. the gap under it, name, line) or zeros."""
        if not quote:
            return 0, 0, None, None
        if quote.get("missing"):
            name, line = None, "↩ Reply to a message not in this archive"
        else:
            name, line = quote["sender"] or "Unknown", quote["text"]
        fm_n, fm_q = QFontMetrics(self.f_qname), QFontMetrics(self.f_quote)
        inner = max(fm_n.horizontalAdvance(name) if name else 0,
                    fm_q.horizontalAdvance(line)) + 2
        w = min(text_max, inner + 2 * self.Q_PAD_H + self.Q_BAR)
        h = (2 * self.Q_PAD_V + fm_q.height()
             + (fm_n.height() + 1 if name else 0))
        return max(w, 140 if name else 0), h + self.Q_GAP, name, line

    def clear(self):
        self._cache.clear()

    def _width(self) -> int:
        return max(260, self.page.view.viewport().width())

    def _text_max(self, vw: int) -> int:
        bubble = min(int(vw * 0.74), 660, vw - 2 * self.SIDE - 30)
        return max(120, bubble - 2 * self.PAD_H)

    def geometry(self, row: dict, vw: int) -> dict:
        m = row["m"]
        show_name = row["first"] and row["group"] and not m["from_me"]
        key = (m["rowid"], vw, show_name, row["meta"])
        g = self._cache.get(key)
        if g is not None:
            self._cache.move_to_end(key)
            return g
        text_max = self._text_max(vw)
        fm_meta = QFontMetrics(self.f_meta)
        meta = row["meta"]
        meta_w = fm_meta.horizontalAdvance(meta) + 2 if meta else 0
        meta_h = fm_meta.height() if meta else 0
        name = m["sender"] if show_name else None
        fm_name = QFontMetrics(self.f_name)
        name_w = min(text_max, fm_name.horizontalAdvance(name) + 2) \
            if name else 0
        name_h = fm_name.height() + 2 if name else 0
        quote_w, quote_h, q_name, q_line = self._quote_geometry(
            m.get("quote"), text_max)
        name_h += quote_h      # the quote sits between the name and the rest
        label = m["label"]
        lab_font = self.f_deleted if m["kind"] == "deleted" else self.f_label
        fm_lab = QFontMetrics(lab_font)
        label_w = min(text_max, fm_lab.horizontalAdvance(label) + 2) \
            if label else 0
        label_h = fm_lab.height() + (2 if m["text"] else 0) if label else 0
        doc, text_w, text_h, last_w, rtl = None, 0, 0, 0.0, False
        if m["text"]:
            doc = _doc(m["text"], text_max, self.f_text)
            text_w = min(text_max, math.ceil(doc.idealWidth()) + 1)
            doc.setTextWidth(text_w)
            text_h = math.ceil(doc.size().height())
            block = doc.lastBlock()
            lay = block.layout()
            if lay is not None and lay.lineCount():
                last_w = lay.lineAt(lay.lineCount() - 1).naturalTextWidth()
            rtl = block.textDirection() == Qt.RightToLeft
        content_w = max(text_w, label_w, name_w, quote_w)
        gap = 12
        if meta and doc is not None and not rtl \
                and last_w + gap + meta_w <= text_max:
            inline = True
            content_w = max(content_w, math.ceil(last_w) + gap + meta_w)
            body_h = name_h + label_h + text_h
        elif meta and doc is None and label \
                and label_w + gap + meta_w <= text_max:
            inline = True
            content_w = max(content_w, label_w + gap + meta_w)
            body_h = name_h + label_h
        else:
            inline = False
            content_w = max(content_w, meta_w)
            body_h = name_h + label_h + text_h + (meta_h + 1 if meta else 0)
        g = {"doc": doc, "name": name, "name_h": name_h, "label": label,
             "quote_w": quote_w, "quote_h": quote_h, "q_name": q_name,
             "q_line": q_line,
             "label_font": lab_font, "label_h": label_h, "text_h": text_h,
             "text_w": text_w, "meta": meta, "meta_w": meta_w,
             "meta_h": meta_h, "inline": inline,
             "w": content_w + 2 * self.PAD_H,
             "h": body_h + 2 * self.PAD_V}
        self._cache[key] = g
        while len(self._cache) > 2500:
            self._cache.popitem(last=False)
        return g

    def _pill(self, text: str, vw: int) -> tuple:
        fm = QFontMetrics(self.f_pill)
        maxw = min(int(vw * 0.7), 560)
        rect = fm.boundingRect(0, 0, maxw - 24, 2000,
                               Qt.TextWordWrap | Qt.AlignCenter, text)
        return rect.width() + 26, rect.height() + 10

    def sizeHint(self, option, index):   # noqa: N802
        row = index.data(ROLE_ITEM)
        vw = self._width()
        if row["kind"] == "day":
            return QSize(vw, 46)
        if row["kind"] == "notice":
            return QSize(vw, self._pill(row["text"], vw)[1] + 14)
        g = self.geometry(row, vw)
        gap = self.GAP_FIRST if row["first"] else self.GAP_RUN
        last = index.row() == index.model().rowCount() - 1
        return QSize(vw, g["h"] + gap + (self.BOTTOM if last else 0))

    def bubble_rect(self, row: dict, r) -> QRectF:
        g = self.geometry(row, r.width())
        gap = self.GAP_FIRST if row["first"] else self.GAP_RUN
        x = r.right() - self.SIDE - g["w"] if row["m"]["from_me"] \
            else r.left() + self.SIDE
        return QRectF(x, r.top() + gap, g["w"], g["h"])

    def quote_rect(self, row: dict, r) -> QRectF | None:
        """Where a reply's quoted block sits, or None."""
        if row.get("kind") != "msg":
            return None
        g = self.geometry(row, r.width())
        if not g["quote_h"]:
            return None
        b = self.bubble_rect(row, r)
        top = g["name_h"] - g["quote_h"]
        return QRectF(b.left() + self.PAD_H, b.top() + self.PAD_V + top,
                      b.width() - 2 * self.PAD_H, g["quote_h"] - self.Q_GAP)

    def text_rect(self, row: dict, r) -> QRectF:
        """Where the message text sits (the selectable overlay goes here)."""
        g = self.geometry(row, r.width())
        b = self.bubble_rect(row, r)
        y = b.top() + self.PAD_V + g["name_h"] + g["label_h"]
        return QRectF(b.left() + self.PAD_H, y, g["text_w"], g["text_h"])

    def paint(self, p, option, index):
        row = index.data(ROLE_ITEM)
        r = option.rect
        p.save()
        p.setRenderHint(p.RenderHint.Antialiasing)
        p.setRenderHint(p.RenderHint.TextAntialiasing)
        if row["kind"] == "day":
            self._paint_pill(p, r, row["text"], top=12)
        elif row["kind"] == "notice":
            self._paint_pill(p, r, row["text"], top=7)
        else:
            self._paint_bubble(p, option, r, row)
        p.restore()

    def _paint_pill(self, p, r, text, top):
        w, h = self._pill(text, r.width())
        rect = QRectF(r.center().x() - w / 2, r.top() + top, w, h)
        if not ui.is_dark():
            p.setPen(Qt.NoPen)
            p.setBrush(cc("shadow", 0.06))
            p.drawRoundedRect(rect.translated(0, 1), 8, 8)
        p.setPen(Qt.NoPen)
        p.setBrush(cc("pill"))
        p.drawRoundedRect(rect, 8, 8)
        p.setFont(self.f_pill)
        p.setPen(cc("pill_text"))
        p.drawText(rect.adjusted(12, 5, -12, -5),
                   Qt.AlignCenter | Qt.TextWordWrap, text)

    def _paint_bubble(self, p, option, r, row):
        m = row["m"]
        g = self.geometry(row, r.width())
        b = self.bubble_rect(row, r)
        mine = m["from_me"]
        hit = self.page.highlight_strength(m["rowid"])
        if hit > 0:
            p.setPen(Qt.NoPen)
            p.setBrush(cc("hit", 0.55 * hit))
            p.drawRoundedRect(b.adjusted(-4, -3, 4, 3), self.RADIUS + 3,
                              self.RADIUS + 3)
        if not ui.is_dark():
            p.setPen(Qt.NoPen)
            p.setBrush(cc("shadow", 0.08))
            p.drawRoundedRect(b.translated(0, 1), self.RADIUS, self.RADIUS)
        p.setPen(Qt.NoPen)
        p.setBrush(cc("mine" if mine else "theirs"))
        p.drawRoundedRect(b, self.RADIUS, self.RADIUS)
        if option.state & QStyle.State_Selected:
            p.setPen(QPen(ui.qc("accent"), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(b.adjusted(-1, -1, 1, 1), self.RADIUS + 1,
                              self.RADIUS + 1)
        x = b.left() + self.PAD_H
        y = b.top() + self.PAD_V
        inner_w = b.width() - 2 * self.PAD_H
        if g["name"]:
            p.setFont(self.f_name)
            color = QColor(ui.avatar_color(m["sender_key"] or m["sender"]))
            if ui.is_dark():
                color = color.lighter(125)
            p.setPen(color)
            nh = g["name_h"] - g["quote_h"]
            p.drawText(QRectF(x, y, inner_w, nh),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       QFontMetrics(self.f_name).elidedText(
                           g["name"], Qt.ElideRight, int(inner_w)))
            y += nh
        if g["quote_h"]:
            self._paint_quote(p, m["quote"], g, x, y, inner_w)
            y += g["quote_h"]
        if g["label"]:
            p.setFont(g["label_font"])
            p.setPen(cc("meta") if m["kind"] == "deleted" else cc("text"))
            p.drawText(QRectF(x, y, inner_w, g["label_h"]),
                       Qt.AlignLeft | Qt.AlignTop,
                       QFontMetrics(g["label_font"]).elidedText(
                           g["label"], Qt.ElideRight, int(inner_w)))
            y += g["label_h"]
        if g["doc"] is not None and not self.page.is_editing(m["rowid"]):
            _draw_doc(p, g["doc"], x, y, cc("text"))
        if g["meta"]:
            p.setFont(self.f_meta)
            p.setPen(cc("meta"))
            p.drawText(QRectF(b.right() - self.PAD_H - g["meta_w"],
                              b.bottom() - self.PAD_V - g["meta_h"] + 1,
                              g["meta_w"], g["meta_h"]),
                       Qt.AlignRight | Qt.AlignVCenter, g["meta"])

    def _paint_quote(self, p, quote, g, x, y, inner_w):
        h = g["quote_h"] - self.Q_GAP
        rect = QRectF(x, y, inner_w, h)
        shade = QColor("#FFFFFF" if ui.is_dark() else "#0B141A")
        shade.setAlphaF(0.07 if ui.is_dark() else 0.05)
        p.setPen(Qt.NoPen)
        p.setBrush(shade)
        p.drawRoundedRect(rect, 6, 6)
        if quote.get("missing"):
            bar = cc("meta")
        elif quote.get("from_me"):
            bar = ui.qc("accent")
        else:
            bar = QColor(ui.avatar_color(quote.get("sender_key")
                                         or quote.get("sender") or ""))
            if ui.is_dark():
                bar = bar.lighter(125)
        p.setBrush(bar)
        p.drawRoundedRect(QRectF(x, y, self.Q_BAR, h), 2, 2)
        tx = x + self.Q_BAR + self.Q_PAD_H
        tw = int(inner_w - self.Q_BAR - 2 * self.Q_PAD_H)
        ty = y + self.Q_PAD_V
        if g["q_name"]:
            fm = QFontMetrics(self.f_qname)
            p.setFont(self.f_qname)
            p.setPen(bar)
            p.drawText(QRectF(tx, ty, tw, fm.height()),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       fm.elidedText(g["q_name"], Qt.ElideRight, tw))
            ty += fm.height() + 1
        fm = QFontMetrics(self.f_quote)
        p.setFont(self.f_quote)
        p.setPen(cc("meta"))
        p.drawText(QRectF(tx, ty, tw, fm.height()),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   fm.elidedText(g["q_line"], Qt.ElideRight, tw))

    # ---- selecting part of a message: a read-only text overlay ----

    def createEditor(self, parent, option, index):   # noqa: N802
        row = index.data(ROLE_ITEM)
        if row["kind"] != "msg" or not row["m"]["text"]:
            return None
        ed = QTextEdit(parent)
        ed.setReadOnly(True)
        ed.setFrameShape(QFrame.NoFrame)
        ed.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        ed.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        ed.setTextInteractionFlags(Qt.TextSelectableByMouse
                                   | Qt.TextSelectableByKeyboard)
        ed.setFont(self.f_text)
        ed.document().setDocumentMargin(0)
        ed.setContentsMargins(0, 0, 0, 0)
        ed.setViewportMargins(0, 0, 0, 0)
        ed.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        mine = row["m"]["from_me"]
        ed.setStyleSheet(
            f"QTextEdit {{ background: {cc('mine' if mine else 'theirs').name()};"
            f" color: {cc('text').name()}; border: none; padding: 0;"
            f" selection-background-color: {ui.t('accent')};"
            f" selection-color: {ui.t('accent_text')}; }}")
        ed.setAccessibleName("Message text")
        self.page.editing_rowid = row["m"]["rowid"]
        ed.destroyed.connect(self.page.editor_closed)
        return ed

    def setEditorData(self, editor, index):   # noqa: N802
        row = index.data(ROLE_ITEM)
        editor.setPlainText(row["m"]["text"] or "")

    def setModelData(self, editor, model, index):   # noqa: N802
        pass                                # read-only archive

    def updateEditorGeometry(self, editor, option, index):   # noqa: N802
        row = index.data(ROLE_ITEM)
        rect = self.text_rect(row, option.rect)
        editor.setGeometry(rect.adjusted(0, 0, 2, 2).toAlignedRect())


class ConversationView(QListView):
    """The conversation list, plus copy and End (jump to the newest)."""

    def __init__(self, page: "MessagesPage"):
        super().__init__()
        self.page = page

    def _quote_at(self, pos) -> dict | None:
        index = self.indexAt(pos)
        if not index.isValid():
            return None
        row = index.data(ROLE_ITEM)
        delegate = self.itemDelegate()
        rect = delegate.quote_rect(row, self.visualRect(index)) \
            if hasattr(delegate, "quote_rect") else None
        if rect is None or not rect.contains(pos.toPointF()):
            return None
        quote = row["m"].get("quote") or {}
        return quote if quote.get("rowid") is not None else None

    def mouseMoveEvent(self, e):   # noqa: N802
        over = self._quote_at(e.position().toPoint()) is not None
        self.viewport().setCursor(Qt.PointingHandCursor if over
                                  else Qt.ArrowCursor)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):   # noqa: N802
        if e.button() == Qt.LeftButton:
            quote = self._quote_at(e.position().toPoint())
            if quote is not None and self.page.open_jid:
                self.page.open_chat(self.page.open_jid, quote["rowid"])
                return
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):   # noqa: N802
        if e.matches(QKeySequence.Copy):
            self.page.copy_selected()
            return
        if e.key() == Qt.Key_End and e.modifiers() & Qt.ControlModifier:
            self.page.jump_to_latest()
            return
        super().keyPressEvent(e)


# --------------------------------------------------------------------------
# the page
# --------------------------------------------------------------------------

WHEN_OPTIONS = [("Any time", None), ("Last 7 days", 7), ("Last 30 days", 30),
                ("Last 12 months", 365), ("Custom dates…", "custom")]


class MessagesPage(QWidget):
    """See the module docstring. `win` is the MainWindow: it owns the
    archive (win.user, win.store_root, win.archive_exists()) and background
    jobs (win.run_bg)."""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self._loaded_for = None
        self.zone = None
        self.today = today_in(None)
        self.chats: list = []
        self.open_jid: str | None = None
        self.open_info: dict | None = None
        self.editing_rowid: int | None = None
        self._seq = {"chats": 0, "conv": 0, "more": 0, "search": 0,
                     "senders": 0}
        self._loading_more = False
        self._adjusting = False      # rows being rebuilt, place restored
        self._target: int | None = None
        self._hl_rowid: int | None = None
        self._hl_value = 0.0
        self._results: dict | None = None
        self._build()

    # ---------- layout ----------

    def _build(self):
        self.title = ui.label("Messages", "h1")
        self.summary = ui.label("", "muted")
        head = ui.hbox(ui.vbox(self.title, self.summary, spacing=2), None,
                       spacing=10)

        # Left: search, filters, then the chats or the search results.
        self.search = QLineEdit()
        self.search.setObjectName("search")
        self.search.setPlaceholderText("Search messages or chats")
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("Search messages")
        self.search_action = self.search.addAction(
            ui.glyph_icon(G.SEARCH, "faint", 16), QLineEdit.LeadingPosition)
        self.search.textChanged.connect(self._search_text_changed)
        self.search.installEventFilter(self)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DELAY_MS)
        self._search_timer.timeout.connect(self.search_now)

        self.f_person = QComboBox()
        self.f_person.setAccessibleName("Who wrote it")
        self.f_person.setToolTip("Only messages from this person")
        self.f_person.addItem("Anyone", None)
        self.f_person.currentIndexChanged.connect(self._filters_changed)
        self.f_when = QComboBox()
        self.f_when.setAccessibleName("When")
        for text, value in WHEN_OPTIONS:
            self.f_when.addItem(text, value)
        self.f_when.currentIndexChanged.connect(self._when_changed)
        for box in (self.f_person, self.f_when):
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(8)
            box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.f_chat = QCheckBox("In this chat only")
        self.f_chat.setAccessibleName("Search in the open chat only")
        self.f_chat.toggled.connect(self._chat_scope_changed)
        self.f_chat.hide()
        self.f_from = QDateEdit()
        self.f_to = QDateEdit()
        for d, name in ((self.f_from, "From date"), (self.f_to, "To date")):
            d.setCalendarPopup(True)
            d.setAccessibleName(name)
            d.setDisplayFormat(QLocale.system().dateFormat(
                QLocale.FormatType.ShortFormat))
            d.dateChanged.connect(self._filters_changed)
        today = QDate.currentDate()
        self.f_to.setDate(today)
        self.f_from.setDate(today.addMonths(-1))
        self.filters = ui.wrap(ui.vbox(
            ui.hbox(self.f_person, self.f_when, spacing=8),
            self.f_chat, spacing=8))
        self.dates = ui.wrap(ui.hbox(ui.label("From", "small"), self.f_from,
                                     ui.label("to", "small"), self.f_to,
                                     spacing=6))
        self.filters.hide()
        self.dates.hide()

        self.chat_model = ChatListModel(self)
        self.chat_list = QListView()
        self.chat_list.setModel(self.chat_model)
        self.chat_list.setItemDelegate(ChatRowDelegate(self))
        self._list_view_setup(self.chat_list, "Chats")
        self.chat_list.setUniformItemSizes(True)
        self.chat_list.clicked.connect(self._chat_clicked)
        self.chat_list.activated.connect(self._chat_clicked)
        self.chat_list.selectionModel().currentChanged.connect(
            self._chat_current_changed)
        self._open_timer = QTimer(self)
        self._open_timer.setSingleShot(True)
        self._open_timer.setInterval(160)
        self._open_timer.timeout.connect(self._open_current_chat)

        self.results_model = ResultsModel(self)
        self.results = QListView()
        self.results.setModel(self.results_model)
        self.results.setItemDelegate(ResultsDelegate(self))
        self._list_view_setup(self.results, "Search results")
        self.results.clicked.connect(self._result_clicked)
        self.results.activated.connect(self._result_clicked)

        self.list_stack = QStackedWidget()
        self.list_stack.addWidget(self.chat_list)
        self.list_stack.addWidget(self.results)

        left = QFrame()
        left.setObjectName("msgLeft")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)
        ll.addWidget(ui.wrap(ui.vbox(self.search, self.filters, self.dates,
                                     spacing=8, margins=(12, 12, 12, 10))))
        ll.addWidget(ui.divider())
        ll.addWidget(self.list_stack, 1)
        left.setFixedWidth(360)

        # Right: the open chat, or a hint when none is open.
        self.avatar = ui.Avatar(40)
        self.chat_title = ui.ElidedLabel("", "h2")
        self.chat_sub = ui.label("", "muted")
        self.chat_spinner = ui.Spinner(18)
        self.chat_spinner.hide()
        self.find_in_chat = ui.button("", "quiet", G.SEARCH,
                                      tip="Search this chat")
        self.find_in_chat.setAccessibleName("Search this chat")
        self.find_in_chat.clicked.connect(self.search_this_chat)
        conv_head = ui.hbox(self.avatar, ui.vbox(self.chat_title,
                                                 self.chat_sub, spacing=0),
                            None, self.chat_spinner, self.find_in_chat,
                            spacing=12, margins=(16, 10, 12, 10))
        conv_head.setStretch(1, 1)

        self.conv_model = ConversationModel(self)
        self.view = ConversationView(self)
        self.view.setModel(self.conv_model)
        self.bubbles = BubbleDelegate(self)
        self.view.setItemDelegate(self.bubbles)
        self.view.setAccessibleName("Conversation")
        self.view.setFrameShape(QFrame.NoFrame)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.view.verticalScrollBar().setSingleStep(24)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.view.setUniformItemSizes(False)
        self.view.setResizeMode(QListView.ResizeMode.Adjust)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setEditTriggers(QAbstractItemView.DoubleClicked)
        self.view.setMouseTracking(True)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._conv_menu)
        self.view.verticalScrollBar().valueChanged.connect(
            self._scrolled)
        self.view.verticalScrollBar().rangeChanged.connect(
            lambda *_: self._scrolled())
        self.view.viewport().installEventFilter(self)

        self.latest = QPushButton(self.view.viewport())
        self.latest.setObjectName("latest")
        self.latest.setCursor(Qt.PointingHandCursor)
        self.latest.setToolTip("Jump to the newest message (Ctrl+End)")
        self.latest.setAccessibleName("Jump to the newest message")
        self.latest.setFixedSize(38, 38)
        self.latest.clicked.connect(self.jump_to_latest)
        self.latest.hide()

        self.conv_empty = ui.label("", "muted", wrap=True)
        self.conv_empty.setAlignment(Qt.AlignCenter)
        self.conv_empty.setFixedWidth(380)
        self.conv_stack = QStackedWidget()
        self.conv_stack.addWidget(self.view)
        self.conv_stack.addWidget(ui.wrap(ui.vbox(
            None, ui.hbox(None, self.conv_empty, None), None)))

        conv = QWidget()
        cl = QVBoxLayout(conv)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addLayout(conv_head)
        cl.addWidget(ui.divider())
        cl.addWidget(self.conv_stack, 1)

        self.pick_icon = ui.IconDisc(G.MESSAGES, 64, "accent")
        self.pick_title = ui.label("Your WhatsApp, on this PC", "h2")
        self.pick_title.setAlignment(Qt.AlignCenter)
        self.pick_text = ui.label(
            "Pick a chat on the left, or search all your messages. Nothing "
            "here leaves your computer.", "muted", wrap=True)
        self.pick_text.setAlignment(Qt.AlignCenter)
        self.pick_text.setFixedWidth(360)
        pick = ui.wrap(ui.vbox(None, ui.hbox(None, self.pick_icon, None), 6,
                               ui.hbox(None, self.pick_title, None),
                               ui.hbox(None, self.pick_text, None), None,
                               spacing=8))
        self.right_stack = QStackedWidget()
        self.right_stack.addWidget(pick)
        self.right_stack.addWidget(conv)

        self.vline = QFrame()
        self.vline.setFixedWidth(1)
        body = QFrame()
        body.setObjectName("card")
        bl = QHBoxLayout(body)
        bl.setContentsMargins(1, 1, 1, 1)
        bl.setSpacing(0)
        bl.addWidget(left)
        bl.addWidget(self.vline)
        bl.addWidget(self.right_stack, 1)

        # No archive yet.
        self.empty_icon = ui.StatusBadge(56)
        self.empty_icon.set(G.MESSAGES, "accent")
        self.empty_title = ui.label("No messages yet", "h2")
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_text = ui.label(
            "Your messages show up here after the first sync.", "muted",
            wrap=True)
        self.empty_text.setAlignment(Qt.AlignCenter)
        self.empty_text.setFixedWidth(420)
        self.empty_btn = ui.button("Go to Home", "primary")
        self.empty_btn.clicked.connect(lambda: self.win.go("home"))
        empty = ui.wrap(ui.vbox(None, ui.hbox(None, self.empty_icon, None),
                                6, ui.hbox(None, self.empty_title, None),
                                ui.hbox(None, self.empty_text, None), 8,
                                ui.hbox(None, self.empty_btn, None), None,
                                spacing=8))
        self.main_stack = QStackedWidget()
        self.main_stack.addWidget(body)
        self.main_stack.addWidget(empty)

        self.banner = ui.Banner()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(36, 28, 36, 24)
        lay.setSpacing(14)
        lay.addLayout(head)
        lay.addWidget(self.banner)
        lay.addWidget(self.main_stack, 1)


        self._hl_anim = QVariantAnimation(self)
        self._hl_anim.setStartValue(1.0)
        self._hl_anim.setEndValue(0.0)
        self._hl_anim.setDuration(2400)
        self._hl_anim.valueChanged.connect(self._hl_step)
        self.restyle()

    def _list_view_setup(self, view: QListView, name: str):
        view.setAccessibleName(name)
        view.setFrameShape(QFrame.NoFrame)
        view.setMouseTracking(True)
        view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        view.setSelectionMode(QAbstractItemView.SingleSelection)
        view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        view.setResizeMode(QListView.ResizeMode.Adjust)

    def restyle(self):
        self.search_action.setIcon(ui.glyph_icon(G.SEARCH, "faint", 16))
        for w in self.findChildren(QPushButton):
            ui.refresh_button_icon(w)
        for g in self.findChildren(ui.Glyph):
            g.refresh()
        self.banner.restyle()
        self.vline.setStyleSheet(f"background: {ui.t('card_border')};")
        flat = (f"QListView {{ background: {ui.t('card')}; border: none;"
                f" outline: none; }}")
        self.chat_list.setStyleSheet(flat)
        self.results.setStyleSheet(flat)
        self.view.setStyleSheet(
            f"QListView {{ background: {cc('bg').name()}; border: none;"
            f" outline: none; }}")
        self.latest.setIcon(ui.glyph_icon(G.DOWN, "muted", 16))
        self.latest.setStyleSheet(
            f"QPushButton#latest {{ background: {ui.t('card')};"
            f" border: 1px solid {ui.t('card_border')}; border-radius: 19px;"
            f" padding: 0; min-height: 0; }}"
            f" QPushButton#latest:hover {{ background: {ui.t('hover')}; }}")
        self.bubbles.clear()
        self.results.itemDelegate()._docs.clear()
        for v in (self.chat_list, self.results, self.view):
            v.viewport().update()

    # ---------- loading ----------

    def load(self):
        """(Re)read the chat list for win.user in the background. The open
        chat stays open (and refreshes if it shows the newest messages) as
        long as it's still in the archive."""
        user = self.win.user
        valid = core.valid_user(user)
        if not valid or not self.win.archive_exists():
            if self._loaded_for != user:
                self._reset_for_archive()
            self._loaded_for = user if valid else None
            self.main_stack.setCurrentIndex(1)
            self.summary.setText("")
            return
        self.main_stack.setCurrentIndex(0)
        if self._loaded_for not in (None, user):
            self._reset_for_archive()
        self._seq["chats"] += 1
        seq = self._seq["chats"]
        store = self.win.store_root

        def job(_p):
            return user, browse.list_chats(store, user)
        self.win.run_bg(job, lambda res: self._on_chats(seq, res),
                        on_fail=lambda e: self._on_failed(seq, "chats", e))

    def _reset_for_archive(self):
        """Another archive: forget everything about the last one, including
        answers still on their way from it."""
        for kind in self._seq:
            self._seq[kind] += 1
        self._loading_more = False
        self._results = None
        self.chats = []
        self.chat_model.set_rows([])
        self.close_chat()
        if self.search.text():
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
            self._show_search_mode(False)
        self.f_person.blockSignals(True)
        self.f_person.clear()
        self.f_person.addItem("Anyone", None)
        self.f_person.blockSignals(False)

    def _on_chats(self, seq: int, res):
        if seq != self._seq["chats"]:
            return
        user, data = res
        if user != self.win.user:
            return
        self._loaded_for = user
        self.banner.hide()
        self.zone = data["zone"]
        self.today = today_in(self.zone)
        self.chats = data["chats"]
        shown = [c for c in self.chats if c["count"]]
        self.summary.setText(
            f"{plural(data['messages'], 'message')} in "
            f"{plural(len(shown), 'chat')}. Read-only: nothing here changes "
            "your archive.")
        self.chat_model.set_rows(self.chats)
        if self.open_jid and self.chat_model.row_of(self.open_jid) is None:
            self.close_chat()
        elif self.open_jid:
            self._select_in_list(self.open_jid)
            if not self.conv_model.has_newer:
                self._refresh_newest()
        if self.search.text().strip():
            self._update_chat_hits()
            self.search_now()

    def _on_failed(self, seq: int, kind: str, err):
        if seq != self._seq[kind]:
            return
        if kind == "conv":
            self.chat_spinner.hide()
        self._loading_more = False
        self.banner.show_message(
            "error", "Couldn't read your archive",
            f"{err}" if str(err) else type(err).__name__,
            [("Try again", self.load)])

    # ---------- the chat list ----------

    def _select_in_list(self, jid: str):
        row = self.chat_model.row_of(jid)
        if row is None:
            return
        idx = self.chat_model.index(row)
        sm = self.chat_list.selectionModel()
        sm.blockSignals(True)
        sm.setCurrentIndex(idx, QItemSelectionModel.ClearAndSelect)
        sm.blockSignals(False)
        self.chat_list.viewport().update()

    def _chat_clicked(self, index):
        c = index.data(ROLE_ITEM)
        if c and c["jid"] != self.open_jid:
            self._open_timer.stop()
            self.open_chat(c["jid"])

    def _chat_current_changed(self, current, _previous):
        if current.isValid():
            self._open_timer.start()       # arrow keys: open once settled

    def _open_current_chat(self):
        idx = self.chat_list.currentIndex()
        c = idx.data(ROLE_ITEM) if idx.isValid() else None
        if c and c["jid"] != self.open_jid:
            self.open_chat(c["jid"])

    # ---------- a conversation ----------

    def open_chat(self, jid: str, rowid: int | None = None):
        """Show a chat: its newest messages, or the ones around `rowid` with
        that message highlighted (a search hit)."""
        same = jid == self.open_jid and self.conv_model.messages
        if same and rowid is not None and self.conv_model.row_of(rowid) \
                is not None:
            self._show_target(rowid)
            return
        self.open_jid = jid
        self._target = rowid
        self._seq["conv"] += 1
        seq = self._seq["conv"]
        c = next((x for x in self.chats if x["jid"] == jid), None)
        if not same:
            self.open_info = None
            self.conv_model.clear()
            self._set_header(c["name"] if c else "", c["jid"] if c else jid,
                             bool(c and c["is_group"]), "")
        self.right_stack.setCurrentIndex(1)
        self.conv_stack.setCurrentIndex(0)
        self.chat_spinner.show()
        self.f_chat.setVisible(True)
        if not self.search.text().strip():
            self._select_in_list(jid)
        store, user = self.win.store_root, self.win.user

        def job(_p):
            return browse.chat_messages(store, user, jid, around=rowid,
                                        info=True)
        self.win.run_bg(job, lambda res: self._on_conversation(seq, res),
                        on_fail=lambda e: self._on_failed(seq, "conv", e))

    def _set_header(self, name: str, jid: str, is_group: bool, sub: str):
        self.avatar.set(name, jid, is_group)
        self.chat_title.set_full_text(name)
        self.chat_sub.setText(sub)

    def _header_sub(self, info: dict) -> str:
        n = info["count"]
        if not n:
            return "No messages"
        first = _local(info["first_ts"], self.zone)
        last = _local(info["last_ts"], self.zone)
        span = ""
        if first and last:
            a, b = short_date(first.date()), short_date(last.date())
            span = f" · {a} – {b}" if a != b else f" · {a}"
        kind = "Group · " if info["is_group"] else ""
        return f"{kind}{plural(n, 'message')}{span}"

    def _on_conversation(self, seq: int, res: dict):
        if seq != self._seq["conv"] or res["jid"] != self.open_jid:
            return
        self.chat_spinner.hide()
        self.banner.hide()
        self.zone = res["zone"] if res["zone"] is not None else self.zone
        info = res["chat"]
        if info is None:                       # purged meanwhile
            self.close_chat()
            return
        self.open_info = info
        self._set_header(info["name"], info["jid"], info["is_group"],
                         self._header_sub(info))
        # Placing the first page scrolls (a reset starts at the top): that
        # must not look like the user scrolling up for older messages.
        self._adjusting = True
        try:
            self.conv_model.set_messages(res["messages"],
                                         res["has_older"], res["has_newer"],
                                         info["is_group"])
            if not res["messages"]:
                self.conv_empty.setText(
                    "Nothing to show in this chat. WhatsApp kept no text or "
                    "media for its messages.")
                self.conv_stack.setCurrentIndex(1)
                return
            self.conv_stack.setCurrentIndex(0)
            target = res.get("target")
            self.view.doItemsLayout()
            if target is not None:
                self._show_target(target)
            else:
                self.view.scrollToBottom()
        finally:
            self._adjusting = False
        self._update_latest()
        QTimer.singleShot(0, self._fill_if_short)

    def _refresh_newest(self):
        """New messages may have arrived (a sync): reload the newest page,
        staying at the bottom if the user was there."""
        if not self.open_jid:
            return
        at_bottom = self._at_bottom()
        self._seq["conv"] += 1
        seq = self._seq["conv"]
        jid = self.open_jid
        store, user = self.win.store_root, self.win.user
        keep = len(self.conv_model.messages)

        def job(_p):
            return browse.chat_messages(store, user, jid,
                                        limit=max(browse.PAGE, keep),
                                        info=True)

        def done(res):
            if seq != self._seq["conv"] or res["jid"] != self.open_jid:
                return
            if res["chat"] is None:
                self.close_chat()
                return
            self.open_info = res["chat"]
            self._set_header(res["chat"]["name"], jid,
                             res["chat"]["is_group"],
                             self._header_sub(res["chat"]))
            with self._keep_place():
                self.conv_model.set_messages(
                    res["messages"], res["has_older"], False,
                    res["chat"]["is_group"])
            if at_bottom:
                self.view.scrollToBottom()
            self.conv_stack.setCurrentIndex(0 if res["messages"] else 1)
        self.win.run_bg(job, done,
                        on_fail=lambda e: self._on_failed(seq, "conv", e))

    def close_chat(self):
        self.open_jid = None
        self.open_info = None
        self._target = None
        self.conv_model.clear()
        self.right_stack.setCurrentIndex(0)
        self.chat_spinner.hide()
        self.latest.hide()
        if self.f_chat.isChecked():
            self.f_chat.setChecked(False)
        self.f_chat.setVisible(False)
        self.chat_list.clearSelection()

    def _fill_if_short(self):
        """A chat whose newest page doesn't fill the pane can't be scrolled
        up to load older messages: load them now."""
        sb = self.view.verticalScrollBar()
        if self.open_jid and sb.maximum() == 0 and self.conv_model.has_older:
            self._load_more(older=True)

    # ---- scrolling and paging ----

    def _at_bottom(self) -> bool:
        sb = self.view.verticalScrollBar()
        return sb.value() >= sb.maximum() - 4

    def _scrolled(self, *_):
        if self._adjusting:
            return
        self._update_latest()
        if not self.open_jid or self._loading_more:
            return
        sb = self.view.verticalScrollBar()
        if sb.maximum() <= 0:
            return
        if sb.value() <= LOAD_MARGIN and self.conv_model.has_older:
            self._load_more(older=True)
        elif sb.value() >= sb.maximum() - LOAD_MARGIN \
                and self.conv_model.has_newer:
            self._load_more(older=False)

    def _load_more(self, older: bool):
        msgs = self.conv_model.messages
        if not msgs or self._loading_more:
            return
        self._loading_more = True
        self._seq["more"] += 1
        seq = self._seq["more"]
        jid = self.open_jid
        store, user = self.win.store_root, self.win.user
        edge = browse.key_of(msgs[0] if older else msgs[-1])

        def job(_p):
            if older:
                return browse.chat_messages(store, user, jid, before=edge)
            return browse.chat_messages(store, user, jid, after=edge)

        def done(res):
            self._loading_more = False
            if seq != self._seq["more"] or res["jid"] != self.open_jid:
                return
            with self._keep_place():
                if older:
                    self.conv_model.add_older(res["messages"],
                                              res["has_older"])
                else:
                    self.conv_model.add_newer(res["messages"],
                                              res["has_newer"])
            self._update_latest()
            if older:
                QTimer.singleShot(0, self._fill_if_short)

        def failed(e):
            self._loading_more = False
            self._on_failed(self._seq["more"], "more", e)
        self.win.run_bg(job, done, on_fail=failed)

    def _keep_place(self):
        """Context: rebuild the rows, then scroll so the message that was at
        the top of the pane is exactly where it was."""
        page = self

        class Keep:
            def __enter__(self):
                page._adjusting = True
                self.rowid, self.top = page._top_message()
                self.selected = page._selected_rowids()

            def __exit__(self, *exc):
                page.view.doItemsLayout()
                if self.rowid is not None:
                    row = page.conv_model.row_of(self.rowid)
                    if row is not None:
                        idx = page.conv_model.index(row)
                        sb = page.view.verticalScrollBar()
                        rect = page.view.visualRect(idx)
                        sb.setValue(sb.value() + rect.top() - self.top)
                page._reselect(self.selected)
                page._adjusting = False
                return False
        return Keep()

    def _top_message(self) -> tuple:
        vp = self.view.viewport()
        idx = self.view.indexAt(QPoint(vp.width() // 2, 1))
        row = idx.row() if idx.isValid() else 0
        rows = self.conv_model.rows
        while row < len(rows):
            if rows[row]["kind"] != "day":
                idx = self.conv_model.index(row)
                return rows[row]["m"]["rowid"], self.view.visualRect(idx).top()
            row += 1
        return None, 0

    def _selected_rowids(self) -> list:
        out = []
        for idx in self.view.selectionModel().selectedIndexes():
            row = idx.data(ROLE_ITEM)
            if row and row["kind"] == "msg":
                out.append(row["m"]["rowid"])
        return out

    def _reselect(self, rowids: list):
        sm = self.view.selectionModel()
        for rowid in rowids:
            row = self.conv_model.row_of(rowid)
            if row is not None:
                sm.select(self.conv_model.index(row),
                          QItemSelectionModel.Select)

    def _show_target(self, rowid: int):
        row = self.conv_model.row_of(rowid)
        if row is None:
            return
        idx = self.conv_model.index(row)
        self.view.doItemsLayout()
        self.view.scrollTo(idx, QAbstractItemView.PositionAtCenter)
        self.view.selectionModel().setCurrentIndex(
            idx, QItemSelectionModel.ClearAndSelect)
        self._hl_rowid = rowid
        self._hl_anim.stop()
        self._hl_value = 1.0               # lit at once; the animation fades it
        self._hl_anim.start()
        self.view.viewport().update()
        self._update_latest()

    def _hl_step(self, value):
        self._hl_value = float(value)
        self.view.viewport().update()

    def highlight_strength(self, rowid: int) -> float:
        return self._hl_value if rowid == self._hl_rowid else 0.0

    @property
    def highlight_rowid(self) -> int | None:
        return self._hl_rowid if self._hl_value > 0 else None

    def _update_latest(self):
        show = bool(self.open_jid) and (
            self.conv_model.has_newer or (
                self.view.verticalScrollBar().maximum()
                - self.view.verticalScrollBar().value()
                > self.view.viewport().height()))
        self.latest.setVisible(show)
        self._place_latest()

    def _place_latest(self):
        vp = self.view.viewport()
        self.latest.move(vp.width() - self.latest.width() - 16,
                         vp.height() - self.latest.height() - 16)

    def jump_to_latest(self):
        if not self.open_jid:
            return
        if self.conv_model.has_newer:
            self._target = None
            jid = self.open_jid
            self.open_jid = None           # force a fresh newest page
            self.open_chat(jid)
            return
        self.view.scrollToBottom()
        self._update_latest()

    # ---- selecting and copying ----

    def is_editing(self, rowid: int) -> bool:
        return rowid == self.editing_rowid

    def editor_closed(self, *_):
        self.editing_rowid = None
        self.view.viewport().update()

    def selected_text(self) -> str:
        rows = sorted(self.view.selectionModel().selectedIndexes(),
                      key=lambda i: i.row())
        lines = []
        for idx in rows:
            row = idx.data(ROLE_ITEM)
            if not row or row["kind"] != "msg":
                continue
            m = row["m"]
            who = "You" if m["from_me"] else (m["sender"] or
                                              (self.open_info or {}).get(
                                                  "name", ""))
            dt = row["dt"]
            stamp = f"{short_date(dt.date())} {clock(dt)}" if dt else ""
            body = " ".join(x for x in (m["label"], m["text"]) if x)
            lines.append(f"[{stamp}] {who}: {body}" if stamp
                         else f"{who}: {body}")
        return "\n".join(lines)

    def copy_selected(self):
        text = self.selected_text()
        if text:
            QGuiApplication.clipboard().setText(text)

    def _conv_menu(self, pos):
        idx = self.view.indexAt(pos)
        row = idx.data(ROLE_ITEM) if idx.isValid() else None
        if not row or row["kind"] != "msg":
            return
        if not self.view.selectionModel().isSelected(idx):
            self.view.selectionModel().setCurrentIndex(
                idx, QItemSelectionModel.ClearAndSelect)
        menu = QMenu(self)
        copy = menu.addAction("Copy")
        copy.triggered.connect(self.copy_selected)
        if row["m"]["text"]:
            part = menu.addAction("Select text…")
            part.triggered.connect(lambda: self.view.edit(idx))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    # ---------- search ----------

    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()

    def search_this_chat(self):
        if self.open_jid:
            self.f_chat.setChecked(True)
        self.focus_search()

    def clear_search(self):
        if self.search.text():
            self.search.clear()
        else:
            self.f_chat.setChecked(False)

    def _show_search_mode(self, on: bool):
        self.list_stack.setCurrentIndex(1 if on else 0)
        self.filters.setVisible(on)
        self.dates.setVisible(on and self.f_when.currentData() == "custom")
        if not on and self.open_jid:
            self._select_in_list(self.open_jid)

    def _search_text_changed(self, text: str):
        on = bool(text.strip())
        was = self.list_stack.currentIndex() == 1
        self._show_search_mode(on)
        if not on:
            self._search_timer.stop()
            self._seq["search"] += 1        # drop a search still running
            self._results = None
            self.results_model.set_rows([])
            return
        if not was:
            self._load_senders()
        self._update_chat_hits()
        self._render_results()
        self._search_timer.start()

    def _filters_changed(self, *_):
        if self.search.text().strip():
            self._render_results()
            self.search_now()

    def _when_changed(self, *_):
        self.dates.setVisible(bool(self.search.text().strip())
                              and self.f_when.currentData() == "custom")
        self._filters_changed()

    def _chat_scope_changed(self, *_):
        self._load_senders()
        self._filters_changed()

    def _load_senders(self):
        """Fill the person filter: the open chat's people when searching just
        that chat, else everyone who wrote most."""
        self._seq["senders"] += 1
        seq = self._seq["senders"]
        jid = self.open_jid if self.f_chat.isChecked() else None
        store, user = self.win.store_root, self.win.user
        if not core.valid_user(user) or not self.win.archive_exists():
            return

        def job(_p):
            return browse.senders(store, user, jid)

        def done(people):
            if seq != self._seq["senders"]:
                return
            keep = self.f_person.currentData()
            self.f_person.blockSignals(True)
            self.f_person.clear()
            self.f_person.addItem("Anyone", None)
            for person in people:
                self.f_person.addItem(person["name"], person["key"])
            i = self.f_person.findData(keep) if keep else 0
            self.f_person.setCurrentIndex(max(0, i))
            self.f_person.blockSignals(False)
            if keep and i < 0:
                self._filters_changed()
        self.win.run_bg(job, done, on_fail=lambda _e: None)

    def _range(self) -> tuple:
        value = self.f_when.currentData()
        if value is None:
            return None, None
        if value == "custom":
            a, b = self.f_from.date(), self.f_to.date()
            if a > b:
                a, b = b, a
            start = datetime.datetime(a.year(), a.month(), a.day())
            end = datetime.datetime(b.year(), b.month(), b.day(), 23, 59, 59)
            if self.zone is not None:
                start = start.replace(tzinfo=self.zone)
                end = end.replace(tzinfo=self.zone)
            else:
                start, end = start.astimezone(), end.astimezone()
            return int(start.timestamp()), int(end.timestamp())
        return int(time.time()) - int(value) * 86400, None

    def search_now(self):
        """Run the message search for what's typed, with the filters."""
        self._search_timer.stop()
        query = self.search.text().strip()
        if not query:
            return
        self._seq["search"] += 1
        seq = self._seq["search"]
        store, user = self.win.store_root, self.win.user
        if not core.valid_user(user) or not self.win.archive_exists():
            return
        chat = self.open_jid if (self.f_chat.isChecked()
                                 and self.open_jid) else None
        sender = self.f_person.currentData()
        since, until = self._range()

        def job(_p):
            return browse.search(store, user, query, chat=chat,
                                 sender=sender, since=since, until=until)

        def done(res):
            if seq != self._seq["search"]:
                return                      # typed on since: stale
            self._results = res
            self._render_results()

        def failed(err):
            if seq != self._seq["search"]:
                return
            self._results = {"results": [], "total": 0, "capped": False,
                             "error": str(err) or type(err).__name__}
            self._render_results()
        self.win.run_bg(job, done, on_fail=failed)

    def _update_chat_hits(self):
        q = browse.fold(self.search.text().strip())
        if self.f_chat.isChecked():
            self._chat_hits = []
            return
        self._chat_hits = [c for c in self.chats if q and q in c["fold"]]

    def _render_results(self):
        query = self.search.text().strip()
        rows = []
        hits = getattr(self, "_chat_hits", [])
        if hits:
            rows.append({"kind": "header", "text": "CHATS"})
            for c in hits[:MAX_CHAT_HITS]:
                rows.append({"kind": "chat", "chat": c})
            if len(hits) > MAX_CHAT_HITS:
                more = len(hits) - MAX_CHAT_HITS
                rows.append({"kind": "note",
                             "text": f"And {plural(more, 'more chat')}. "
                                     "Keep typing to narrow it down."})
        res = self._results
        if res is None:
            rows.append({"kind": "header", "text": "MESSAGES"})
            rows.append({"kind": "note", "text": "Searching…"})
        elif res.get("error"):
            rows.append({"kind": "header", "text": "MESSAGES"})
            rows.append({"kind": "note",
                         "text": f"Couldn't search: {res['error']}"})
        else:
            total = res["total"]
            rows.append({"kind": "header",
                         "text": f"MESSAGES · {total:,}" if total
                         else "MESSAGES"})
            for r in res["results"]:
                rows.append({"kind": "result", "r": r})
            if not res["results"]:
                where = " in this chat" if self.f_chat.isChecked() else ""
                rows.append({"kind": "note",
                             "text": f"No messages{where} match “{query}”."
                                     + (" Try fewer words or another filter."
                                        if self._filtered() else "")})
            elif res["capped"]:
                rows.append({"kind": "note",
                             "text": f"Showing the newest "
                                     f"{len(res['results']):,} of {total:,}. "
                                     "Add a word or a filter to narrow it "
                                     "down."})
        self.results_model.set_rows(rows)

    def _filtered(self) -> bool:
        return bool(self.f_person.currentData() or self.f_when.currentData()
                    or self.f_chat.isChecked())

    def _result_clicked(self, index):
        row = index.data(ROLE_ITEM)
        if not row:
            return
        if row["kind"] == "chat":
            self.open_chat(row["chat"]["jid"])
        elif row["kind"] == "result":
            self.open_chat(row["r"]["jid"], row["r"]["rowid"])

    # ---------- events ----------

    def eventFilter(self, obj, event):   # noqa: N802
        if obj is self.search and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Escape:
                self.clear_search()
                return True
            if event.key() in (Qt.Key_Down, Qt.Key_Return, Qt.Key_Enter):
                view = self.results if self.list_stack.currentIndex() == 1 \
                    else self.chat_list
                model = view.model()
                if model.rowCount():
                    row = model.first_selectable() \
                        if isinstance(model, ResultsModel) else 0
                    if row is not None:
                        view.setFocus()
                        view.setCurrentIndex(model.index(row, 0))
                        if event.key() != Qt.Key_Down:
                            view.activated.emit(model.index(row, 0))
                return True
        view = getattr(self, "view", None)     # None while being built
        if view is not None and event.type() == QEvent.Resize \
                and obj is view.viewport():
            self._place_latest()
        return super().eventFilter(obj, event)
