"""Look and feel for the desktop app: theme, icons and small custom widgets.

One set of color tokens per theme (light and dark, following Windows), one
stylesheet built from them, and the few widgets Qt has no good stock version
of: a toggle switch, avatars, banners, a segmented control, a spinner. Icons
come from Windows' own icon font (Segoe Fluent Icons, or Segoe MDL2 Assets on
Windows 10), so nothing is bundled and they match the OS.

Everything that paints reads the current theme at paint time, so a live
switch between light and dark only needs a repaint.
"""

import atexit
import hashlib
import shutil
import tempfile
import unicodedata
from pathlib import Path

from PySide6.QtCore import (
    Property,
    QEasingCurve,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

ACCENT = "#25D366"   # WhatsApp green: toggles, the "all good" mark

LIGHT = {
    "bg": "#F4F5F7", "sidebar": "#FFFFFF", "sidebar_border": "#E6E8EB",
    "card": "#FFFFFF", "card_border": "#E3E6EA",
    "text": "#111B21", "muted": "#54656F", "faint": "#8696A0",
    # #008069 keeps white text at AA contrast; the brighter green doesn't.
    "accent": "#008069", "accent_hover": "#00735E", "accent_pressed": "#005C4B",
    "accent_text": "#FFFFFF", "accent_soft": "#E3F4EE", "accent_bright": ACCENT,
    "hover": "#F0F2F5", "pressed": "#E5E8EC", "selected": "#E3F4EE",
    "input": "#FFFFFF", "input_border": "#CED4D9", "focus": "#008069",
    "warn_bg": "#FFF7E6", "warn_border": "#F6D9A0", "warn_text": "#7A4A00",
    "warn_icon": "#C77700",
    "err_bg": "#FDEDED", "err_border": "#F4C7C7", "err_text": "#9F2A20",
    "err_icon": "#D93025",
    "ok_bg": "#E8F6EE", "ok_border": "#BFE3CD", "ok_text": "#16602F",
    "ok_icon": "#1E8E3E",
    "info_bg": "#EBF2FC", "info_border": "#C6D9F5", "info_text": "#1A4F9C",
    "info_icon": "#1A73E8",
    "scroll": "#C7CDD2", "scroll_hover": "#A8B1B8", "toggle_off": "#C3CAD0",
    "chip_bg": "#EDF0F2", "chip_text": "#3B4A54", "mono_bg": "#F5F6F8",
}

DARK = {
    "bg": "#0B141A", "sidebar": "#111B21", "sidebar_border": "#1E2A31",
    "card": "#111B21", "card_border": "#23313A",
    "text": "#E9EDEF", "muted": "#AEBAC1", "faint": "#8696A0",
    "accent": "#00A884", "accent_hover": "#06CF9C", "accent_pressed": "#008C6E",
    "accent_text": "#08130F", "accent_soft": "#11362C", "accent_bright": "#00A884",
    "hover": "#1A262D", "pressed": "#212F37", "selected": "#11362C",
    "input": "#0D1A20", "input_border": "#33434C", "focus": "#00A884",
    "warn_bg": "#2B2213", "warn_border": "#5A461C", "warn_text": "#F2C46D",
    "warn_icon": "#F2B544",
    "err_bg": "#2E1719", "err_border": "#5B2A2F", "err_text": "#F4A3A3",
    "err_icon": "#F15C6D",
    "ok_bg": "#0F2A1D", "ok_border": "#1F4E35", "ok_text": "#86DDA8",
    "ok_icon": "#37C978",
    "info_bg": "#122339", "info_border": "#26426C", "info_text": "#A3C6F5",
    "info_icon": "#6AA6F8",
    "scroll": "#34444D", "scroll_hover": "#465861", "toggle_off": "#3E4E57",
    "chip_bg": "#1F2C33", "chip_text": "#C7D0D5", "mono_bg": "#0D1A20",
}

_theme = {"name": "light", "t": LIGHT}


def is_dark() -> bool:
    return _theme["name"] == "dark"


def t(key: str) -> str:
    """A color token of the current theme."""
    return _theme["t"][key]


def qc(key: str, alpha: float | None = None) -> QColor:
    c = QColor(t(key))
    if alpha is not None:
        c.setAlphaF(alpha)
    return c


def system_prefers_dark() -> bool:
    try:
        hints = QGuiApplication.styleHints()
        return hints.colorScheme() == Qt.ColorScheme.Dark
    except (AttributeError, RuntimeError):
        return False


# --------------------------------------------------------------------------
# fonts and icons
# --------------------------------------------------------------------------

class G:
    """Segoe Fluent Icons code points (same in Segoe MDL2 Assets)."""
    HOME = "\ue80f"
    CHAT = "\ue8bd"
    SETTINGS = "\ue713"
    SYNC = "\ue895"
    REFRESH = "\ue72c"
    SEARCH = "\ue721"
    FOLDER = "\ue8b7"
    COPY = "\ue8c8"
    LOCK = "\ue72e"
    UNLOCK = "\ue785"
    WARNING = "\ue7ba"
    CHECK = "\ue73e"
    DONE = "\ue930"
    ERROR = "\ue783"
    INFO = "\ue946"
    TAG = "\ue8ec"
    PEOPLE = "\ue716"
    PERSON = "\ue77b"
    PHONE = "\ue8ea"
    DELETE = "\ue74d"
    DOWNLOAD = "\ue896"
    MORE = "\ue712"
    ADD = "\ue710"
    CLOSE = "\ue711"
    DOWN = "\ue70d"
    UP = "\ue70e"
    RIGHT = "\ue76c"
    SHIELD = "\uea18"
    OPEN = "\ue8a7"
    HISTORY = "\ue81c"
    CLOCK = "\ue823"
    EDIT = "\ue70f"
    VIEW = "\ue890"
    HIDE = "\ued1a"
    LINK = "\ue71b"
    SPARKLE = "\ue945"
    FILTER = "\ue71c"
    MESSAGES = "\ue8f2"     # two chat bubbles: the Messages page


_icon_family: list = []


def icon_family() -> str | None:
    if not _icon_family:
        fams = set(QFontDatabase.families())
        pick = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets")
                     if f in fams), None)
        _icon_family.append(pick)
    return _icon_family[0]


def ui_family() -> str:
    fams = set(QFontDatabase.families())
    for f in ("Segoe UI Variable Text", "Segoe UI"):
        if f in fams:
            return f
    return QGuiApplication.font().family()


def display_family() -> str:
    fams = set(QFontDatabase.families())
    for f in ("Segoe UI Variable Display", "Segoe UI"):
        if f in fams:
            return f
    return ui_family()


def icon_font(px: int) -> QFont:
    f = QFont(icon_family() or ui_family())
    f.setPixelSize(px)
    return f


def font(px: int, weight=QFont.Weight.Normal, display=False) -> QFont:
    f = QFont(display_family() if display else ui_family())
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def glyph_pixmap(glyph: str, color: QColor | str, px: int,
                 dpr: float = 2.0) -> QPixmap:
    size = int(px * dpr)
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(dpr)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.TextAntialiasing)
    p.setPen(QColor(color))
    p.setFont(icon_font(px))
    p.drawText(QRectF(0, 0, px, px), Qt.AlignCenter, glyph)
    p.end()
    return pm


def glyph_icon(glyph: str, color_key: str = "text", px: int = 16) -> QIcon:
    icon = QIcon()
    icon.addPixmap(glyph_pixmap(glyph, t(color_key), px), QIcon.Normal)
    icon.addPixmap(glyph_pixmap(glyph, t("faint"), px), QIcon.Disabled)
    return icon


def draw_glyph(p: QPainter, rect: QRectF, glyph: str, color, px: int):
    p.save()
    p.setPen(QColor(color))
    p.setFont(icon_font(px))
    p.drawText(rect, Qt.AlignCenter, glyph)
    p.restore()


class Glyph(QLabel):
    """A single icon as a label; recolors itself on theme change."""

    def __init__(self, glyph: str, px: int = 16, color_key: str = "muted",
                 parent=None):
        super().__init__(parent)
        self._glyph, self._px, self._key = glyph, px, color_key
        self.setFixedSize(px + 4, px + 4)
        self.setAlignment(Qt.AlignCenter)
        self.refresh()

    def set(self, glyph: str | None = None, color_key: str | None = None):
        if glyph is not None:
            self._glyph = glyph
        if color_key is not None:
            self._key = color_key
        self.refresh()

    def refresh(self):
        self.setPixmap(glyph_pixmap(self._glyph, t(self._key), self._px,
                                    self.devicePixelRatioF() or 2.0))


# --------------------------------------------------------------------------
# the stylesheet
# --------------------------------------------------------------------------

_asset_dir: list = []


def _assets() -> Path:
    if not _asset_dir:
        d = Path(tempfile.mkdtemp(prefix="whatsapp-recall-ui-"))
        atexit.register(shutil.rmtree, d, True)
        _asset_dir.append(d)
    return _asset_dir[0]


def _asset(glyph: str, color: str, px: int) -> str:
    """A glyph as a PNG file for stylesheet url()s (check marks, arrows)."""
    name = hashlib.sha1(f"{glyph}{color}{px}".encode()).hexdigest()[:12]
    path = _assets() / f"{name}.png"
    if not path.exists():
        glyph_pixmap(glyph, color, px, 2.0).save(str(path))
    return path.as_posix()


def stylesheet() -> str:
    c = _theme["t"]
    ui = ui_family()
    disp = display_family()
    down = _asset(G.DOWN, c["muted"], 12)
    check = _asset(G.CHECK, c["accent_text"], 12)
    up_arrow = _asset("\ue70e", c["muted"], 10)
    down_small = _asset(G.DOWN, c["muted"], 10)
    return f"""
* {{ font-family: "{ui}"; }}
QWidget {{ color: {c['text']}; font-size: 14px; }}
QMainWindow, QDialog, #root, #content {{ background: {c['bg']}; }}
QDialog#dialog {{ background: {c['card']}; }}
QLabel {{ background: transparent; }}
#sidebar {{ background: {c['sidebar']}; border-right: 1px solid {c['sidebar_border']}; }}
QScrollArea, QScrollArea > QWidget > QWidget#page {{ background: transparent; border: none; }}
QFrame#card {{ background: {c['card']}; border: 1px solid {c['card_border']}; border-radius: 12px; }}
QFrame#divider {{ background: {c['card_border']}; max-height: 1px; min-height: 1px; border: none; }}
QLabel#h1 {{ font-family: "{disp}"; font-size: 26px; font-weight: 600; }}
QLabel#hero {{ font-family: "{disp}"; font-size: 22px; font-weight: 600; }}
QLabel#h2 {{ font-family: "{disp}"; font-size: 17px; font-weight: 600; }}
QLabel#h3 {{ font-size: 14px; font-weight: 600; }}
QLabel#brand {{ font-family: "{disp}"; font-size: 15px; font-weight: 600; }}
QLabel#muted {{ color: {c['muted']}; }}
QLabel#faint {{ color: {c['faint']}; font-size: 12px; }}
QLabel#small {{ color: {c['muted']}; font-size: 12px; }}
QLabel#section {{ color: {c['muted']}; font-size: 12px; font-weight: 600; letter-spacing: 0.5px; }}
QLabel#ok {{ color: {c['ok_text']}; font-weight: 600; }}
QLabel#error {{ color: {c['err_text']}; }}
QLabel#mono {{ font-family: "Cascadia Mono", Consolas, monospace; font-size: 12px; color: {c['muted']};
    background: {c['mono_bg']}; border: 1px solid {c['card_border']}; border-radius: 6px; padding: 6px 8px; }}
QLabel a {{ color: {c['accent']}; }}

QPushButton {{ background: {c['card']}; border: 1px solid {c['input_border']}; border-radius: 8px;
    padding: 7px 16px; min-height: 20px; color: {c['text']}; }}
QPushButton:hover {{ background: {c['hover']}; }}
QPushButton:pressed {{ background: {c['pressed']}; }}
QPushButton:disabled {{ color: {c['faint']}; border-color: {c['card_border']}; }}
QPushButton:focus {{ outline: none; border-color: {c['focus']}; }}
QPushButton#primary {{ background: {c['accent']}; color: {c['accent_text']}; border: 1px solid {c['accent']};
    font-weight: 600; padding: 8px 18px; }}
QPushButton#primary:hover {{ background: {c['accent_hover']}; border-color: {c['accent_hover']}; }}
QPushButton#primary:pressed {{ background: {c['accent_pressed']}; border-color: {c['accent_pressed']}; }}
QPushButton#primary:disabled {{ background: {c['toggle_off']}; border-color: {c['toggle_off']}; color: {c['card']}; }}
QPushButton#primary:focus {{ border: 1px solid {c['text']}; }}
QPushButton#quiet {{ background: transparent; border: 1px solid transparent; color: {c['accent']};
    font-weight: 600; padding: 6px 10px; }}
QPushButton#quiet:hover {{ background: {c['hover']}; }}
QPushButton#quiet:disabled {{ color: {c['faint']}; }}
QPushButton#danger {{ color: {c['err_text']}; }}
QPushButton#danger:hover {{ background: {c['err_bg']}; border-color: {c['err_border']}; }}
QPushButton#segment {{ background: transparent; border: 1px solid transparent; border-radius: 7px;
    padding: 5px 14px; color: {c['muted']}; min-height: 18px; }}
QPushButton#segment:hover {{ color: {c['text']}; }}
QPushButton#segment:checked {{ background: {c['card']}; color: {c['accent']};
    border: 1px solid {c['card_border']}; }}
QFrame#segmented {{ background: {c['hover']}; border: 1px solid {c['card_border']}; border-radius: 9px; }}
QPushButton#pill {{ background: transparent; border: 1px solid {c['card_border']}; border-radius: 15px;
    padding: 4px 12px; color: {c['muted']}; min-height: 20px; font-size: 13px; }}
QPushButton#pill:hover {{ background: {c['hover']}; color: {c['text']}; }}
QPushButton#pill:checked {{ background: {c['accent_soft']}; border-color: {c['accent']};
    color: {c['accent']}; }}

QLineEdit, QComboBox, QTimeEdit {{ background: {c['input']}; border: 1px solid {c['input_border']};
    border-radius: 8px; padding: 6px 10px; selection-background-color: {c['accent']};
    selection-color: {c['accent_text']}; min-height: 20px; }}
QLineEdit:focus, QComboBox:focus, QTimeEdit:focus {{ border: 1px solid {c['focus']}; }}
QLineEdit:disabled, QComboBox:disabled, QTimeEdit:disabled {{ color: {c['faint']}; background: {c['hover']}; }}
QLineEdit#search {{ padding-left: 8px; border-radius: 9px; }}
QComboBox {{ padding-right: 28px; }}
QComboBox::drop-down {{ border: none; width: 26px; subcontrol-position: right center; }}
QComboBox::down-arrow {{ image: url("{down}"); width: 12px; height: 12px; }}
QComboBox QAbstractItemView {{ background: {c['card']}; border: 1px solid {c['card_border']};
    border-radius: 8px; padding: 4px; outline: none; selection-background-color: {c['selected']};
    selection-color: {c['text']}; }}
QTimeEdit {{ padding-right: 22px; }}
QTimeEdit::up-button, QTimeEdit::down-button {{ border: none; width: 18px; background: transparent; }}
QTimeEdit::up-arrow {{ image: url("{up_arrow}"); width: 10px; height: 10px; }}
QTimeEdit::down-arrow {{ image: url("{down_small}"); width: 10px; height: 10px; }}

QCheckBox {{ spacing: 10px; background: transparent; }}
QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 5px; border: 1px solid {c['input_border']};
    background: {c['input']}; }}
QCheckBox::indicator:hover {{ border-color: {c['focus']}; }}
QCheckBox::indicator:checked {{ background: {c['accent']}; border-color: {c['accent']}; image: url("{check}"); }}
QRadioButton {{ spacing: 10px; background: transparent; }}

QMenu {{ background: {c['card']}; border: 1px solid {c['card_border']}; border-radius: 10px; padding: 6px; }}
QMenu::item {{ padding: 7px 28px 7px 12px; border-radius: 6px; background: transparent; }}
QMenu::item:selected {{ background: {c['hover']}; }}
QMenu::item:disabled {{ color: {c['faint']}; }}
QMenu::separator {{ height: 1px; background: {c['card_border']}; margin: 5px 6px; }}
QMenu::indicator {{ width: 16px; height: 16px; left: 6px; }}
QMenu::indicator:checked {{ image: url("{_asset(G.CHECK, c['accent'], 12)}"); }}
QMenu[hasChecks="true"]::item {{ padding-left: 30px; }}
QToolTip {{ background: {c['text']}; color: {c['card']}; border: none; padding: 6px 9px; border-radius: 6px; }}

QScrollBar:vertical {{ background: transparent; width: 12px; margin: 2px 2px 2px 0; }}
QScrollBar::handle:vertical {{ background: {c['scroll']}; border-radius: 4px; min-height: 36px; margin: 0 2px; }}
QScrollBar::handle:vertical:hover {{ background: {c['scroll_hover']}; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0 2px 2px 2px; }}
QScrollBar::handle:horizontal {{ background: {c['scroll']}; border-radius: 4px; min-width: 36px; margin: 2px 0; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}

QTableView {{ background: {c['card']}; border: none; outline: none; gridline-color: transparent;
    selection-background-color: {c['selected']}; selection-color: {c['text']}; }}
QHeaderView {{ background: {c['card']}; border: none; }}
QHeaderView::section {{ background: {c['card']}; color: {c['faint']}; border: none;
    border-bottom: 1px solid {c['card_border']}; padding: 9px 16px; font-size: 12px; font-weight: 600; }}
QProgressBar {{ background: {c['hover']}; border: none; border-radius: 3px; max-height: 6px; min-height: 6px; }}
QProgressBar::chunk {{ background: {c['accent_bright']}; border-radius: 3px; }}
QPlainTextEdit#log {{ background: {c['mono_bg']}; border: 1px solid {c['card_border']}; border-radius: 8px;
    font-family: "Cascadia Mono", Consolas, monospace; font-size: 12px; color: {c['muted']}; padding: 6px; }}
QFrame#bar {{ background: {c['card']}; border: 1px solid {c['card_border']}; border-radius: 12px; }}
QFrame#changes {{ background: {c['card']}; border: 1px solid {c['accent']}; border-radius: 12px; }}
"""


def apply_theme(app, dark: bool | None = None) -> None:
    dark = system_prefers_dark() if dark is None else dark
    _theme["name"] = "dark" if dark else "light"
    _theme["t"] = DARK if dark else LIGHT
    app.setStyleSheet(stylesheet())


# --------------------------------------------------------------------------
# layout helpers
# --------------------------------------------------------------------------

def label(text: str = "", name: str | None = None, wrap: bool = False,
          selectable: bool = False) -> QLabel:
    lbl = QLabel(text)
    if name:
        lbl.setObjectName(name)
    if wrap:
        lbl.setWordWrap(True)
    if selectable:
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lbl


class Button(QPushButton):
    """A push button whose icon keeps its gap from the text. Fusion leaves
    almost none, so a space goes before the text; setText() re-adds it, so a
    label that changes later (Save password… → Change…) doesn't lose it, and
    text() returns the label without it."""

    def __init__(self, text: str = "", glyph: str | None = None):
        super().__init__()
        self._glyph = glyph
        self.setText(text)

    def setText(self, text: str) -> None:   # noqa: N802 — Qt API
        super().setText(" " + text if self._glyph and text else text)

    def text(self) -> str:
        raw = super().text()
        return raw[1:] if self._glyph and raw.startswith(" ") else raw


def button(text: str, kind: str | None = None, glyph: str | None = None,
           tip: str | None = None) -> QPushButton:
    b = Button(text, glyph)
    if kind:
        b.setObjectName(kind)
    if glyph:
        refresh_button_icon(b)
    if tip:
        b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    return b


def refresh_button_icon(b: QPushButton) -> None:
    glyph = getattr(b, "_glyph", None)
    if not glyph:
        return
    kind = b.objectName()
    key = ("accent_text" if kind == "primary" else
           "accent" if kind == "quiet" else
           "err_text" if kind == "danger" else "muted")
    b.setIcon(glyph_icon(glyph, key, 16))
    b.setIconSize(QSize(16, 16))


def hbox(*items, spacing: int = 8, margins=(0, 0, 0, 0)) -> QHBoxLayout:
    lay = QHBoxLayout()
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, int):
            lay.addSpacing(it)
        elif isinstance(it, QWidget):
            lay.addWidget(it)
        else:
            lay.addLayout(it)
    return lay


def vbox(*items, spacing: int = 8, margins=(0, 0, 0, 0)) -> QVBoxLayout:
    lay = QVBoxLayout()
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, int):
            lay.addSpacing(it)
        elif isinstance(it, QWidget):
            lay.addWidget(it)
        else:
            lay.addLayout(it)
    return lay


def wrap(layout) -> QWidget:
    w = QWidget()
    w.setLayout(layout)
    return w


class Card(QFrame):
    """A white rounded panel. `body` is its layout."""

    def __init__(self, title: str | None = None, subtitle: str | None = None,
                 margins=(20, 18, 20, 18), spacing: int = 12, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(*margins)
        self.body.setSpacing(spacing)
        self.title_label = None
        if title:
            head = QVBoxLayout()
            head.setSpacing(2)
            self.title_label = label(title, "h2")
            head.addWidget(self.title_label)
            if subtitle:
                self.subtitle_label = label(subtitle, "muted", wrap=True)
                head.addWidget(self.subtitle_label)
            self.body.addLayout(head)

    def add(self, *items):
        for it in items:
            if isinstance(it, QWidget):
                self.body.addWidget(it)
            else:
                self.body.addLayout(it)
        return self


def divider() -> QFrame:
    d = QFrame()
    d.setObjectName("divider")
    d.setFrameShape(QFrame.NoFrame)
    return d


# --------------------------------------------------------------------------
# custom widgets
# --------------------------------------------------------------------------

def draw_toggle(p: QPainter, rect: QRectF, on: bool, pos: float | None = None,
                hover: bool = False, enabled: bool = True) -> None:
    """A switch track with its knob; `pos` (0..1) animates the knob."""
    pos = (1.0 if on else 0.0) if pos is None else pos
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    track = QColor(t("accent_bright") if on else t("toggle_off"))
    if not enabled:
        track.setAlphaF(0.45)
    elif hover:
        track = track.lighter(108) if not is_dark() else track.lighter(118)
    r = rect.height() / 2
    p.setPen(Qt.NoPen)
    p.setBrush(track)
    p.drawRoundedRect(rect, r, r)
    knob_d = rect.height() - 6
    x = rect.left() + 3 + pos * (rect.width() - 6 - knob_d)
    p.setBrush(QColor("#FFFFFF"))
    p.drawEllipse(QRectF(x, rect.top() + 3, knob_d, knob_d))
    p.restore()


class ToggleSwitch(QAbstractButton):
    """An animated on/off switch (checkable)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(44, 24)
        self._pos = 0.0
        self._anim = QPropertyAnimation(self, b"knob", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self._animate)

    def _get(self):
        return self._pos

    def _set(self, v):
        self._pos = v
        self.update()

    knob = Property(float, _get, _set)

    def setChecked(self, on: bool):   # noqa: N802 — Qt API
        super().setChecked(on)
        self._anim.stop()
        self._set(1.0 if on else 0.0)

    def _animate(self, on: bool):
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def paintEvent(self, _e):   # noqa: N802
        p = QPainter(self)
        draw_toggle(p, QRectF(1, 1, self.width() - 2, self.height() - 2),
                    self.isChecked(), self._pos, self.underMouse(),
                    self.isEnabled())
        if self.hasFocus():
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(qc("focus"), 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(0.75, 0.75, self.width() - 1.5,
                                     self.height() - 1.5), 12, 12)
        p.end()

    def sizeHint(self):   # noqa: N802
        return QSize(44, 24)


_AVATAR_COLORS = ["#4C8DF6", "#E67C5C", "#25A784", "#9B6BDD", "#D9A033",
                  "#D65E8E", "#3FA2C6", "#7B8F3A", "#C06A49", "#5D6CC4",
                  "#2E9C9C", "#B0638F"]


def initials(name: str) -> str:
    words = []
    for w in (name or "").split():
        letters = [ch for ch in w if unicodedata.category(ch)[0] in "LN"]
        if letters:
            words.append(letters[0])
        if len(words) == 2:
            break
    return "".join(words).upper()


def avatar_color(key: str) -> QColor:
    h = int(hashlib.md5((key or "?").encode()).hexdigest()[:6], 16)
    return QColor(_AVATAR_COLORS[h % len(_AVATAR_COLORS)])


def draw_avatar(p: QPainter, rect: QRectF, name: str, key: str,
                is_group: bool, dim: bool = False) -> None:
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    color = avatar_color(key)
    if dim:
        color.setAlphaF(0.45)
    p.setPen(Qt.NoPen)
    p.setBrush(color)
    p.drawEllipse(rect)
    text = initials(name)
    if is_group or not text or name.startswith("+"):
        draw_glyph(p, rect, G.PEOPLE if is_group else G.PERSON,
                   QColor("#FFFFFF"), int(rect.height() * 0.42))
    else:
        p.setPen(QColor("#FFFFFF"))
        p.setFont(font(int(rect.height() * 0.38), QFont.Weight.DemiBold))
        p.drawText(rect, Qt.AlignCenter, text)
    p.restore()


def draw_chip(p: QPainter, x: float, cy: float, text: str,
              accent: bool = False, max_w: float = 140) -> float:
    """A rounded tag chip starting at x, vertically centered on cy. Returns
    its width."""
    f = font(12, QFont.Weight.Medium)
    fm = QFontMetrics(f)
    shown = fm.elidedText(text, Qt.ElideRight, int(max_w - 16))
    w = fm.horizontalAdvance(shown) + 16
    h = 22
    r = QRectF(x, cy - h / 2, w, h)
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(qc("accent_soft") if accent else qc("chip_bg"))
    p.drawRoundedRect(r, 11, 11)
    p.setPen(qc("text") if accent else qc("chip_text"))
    p.setFont(f)
    p.drawText(r, Qt.AlignCenter, shown)
    p.restore()
    return w


class Avatar(QWidget):
    def __init__(self, size: int = 40, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._name, self._key, self._group = "", "", False

    def set(self, name: str, key: str, is_group: bool = False):
        self._name, self._key, self._group = name, key, is_group
        self.update()

    def paintEvent(self, _e):   # noqa: N802
        p = QPainter(self)
        draw_avatar(p, QRectF(0, 0, self.width(), self.height()),
                    self._name, self._key, self._group)
        p.end()


class StatusBadge(QWidget):
    """A large round status mark for the Home hero: a glyph on a tinted
    disc, or a spinning arc while something runs."""

    TONES = {"ok": ("ok_bg", "ok_icon"), "warn": ("warn_bg", "warn_icon"),
             "error": ("err_bg", "err_icon"), "info": ("info_bg", "info_icon"),
             "accent": ("accent_soft", "accent")}

    def __init__(self, size: int = 56, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._glyph, self._tone, self._busy = G.DONE, "ok", False
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def set(self, glyph: str, tone: str, busy: bool = False):
        self._glyph, self._tone, self._busy = glyph, tone, busy
        if busy and not self._timer.isActive():
            self._timer.start()
        elif not busy:
            self._timer.stop()
        self.update()

    def _tick(self):
        self._angle = (self._angle + 6) % 360
        self.update()

    def paintEvent(self, _e):   # noqa: N802
        bg_key, fg_key = self.TONES.get(self._tone, self.TONES["info"])
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(0, 0, self.width(), self.height())
        p.setPen(Qt.NoPen)
        p.setBrush(qc(bg_key))
        p.drawEllipse(rect)
        if self._busy:
            pen = QPen(qc(fg_key), 3.5)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            inner = rect.adjusted(13, 13, -13, -13)
            p.drawArc(inner, -self._angle * 16, 270 * 16)
        else:
            draw_glyph(p, rect, self._glyph, qc(fg_key),
                       int(self.height() * 0.44))
        p.end()


class Spinner(QWidget):
    """A small indeterminate spinner; animates only while visible."""

    def __init__(self, size: int = 16, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, e):   # noqa: N802
        self._timer.start()
        super().showEvent(e)

    def hideEvent(self, e):   # noqa: N802
        self._timer.stop()
        super().hideEvent(e)

    def _tick(self):
        self._angle = (self._angle + 7) % 360
        self.update()

    def paintEvent(self, _e):   # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pen = QPen(qc("accent"), 2.2)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        r = QRectF(2, 2, self.width() - 4, self.height() - 4)
        p.drawArc(r, -self._angle * 16, 270 * 16)
        p.end()


class Banner(QFrame):
    """A tinted message strip (warning, error, info, success) with an icon,
    a bold title, body text and optional action buttons."""

    GLYPHS = {"warn": G.WARNING, "error": G.ERROR, "info": G.INFO,
              "ok": G.DONE}

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tone = "info"
        self.icon = Glyph(G.INFO, 18, "info_icon")
        self.title = label("", "h3", wrap=True)
        self.text = label("", None, wrap=True)
        self.text.setOpenExternalLinks(False)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(8)
        col = vbox(self.title, self.text, spacing=2)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(12)
        lay.addWidget(self.icon, 0, Qt.AlignTop)
        lay.addLayout(col, 1)
        lay.addLayout(self.actions)
        self._buttons: list = []
        self.hide()

    def show_message(self, tone: str, title: str, text: str = "",
                     actions=()):
        self._tone = tone
        self.title.setText(title)
        self.title.setVisible(bool(title))
        self.text.setText(text)
        self.text.setVisible(bool(text))
        for b in self._buttons:
            self.actions.removeWidget(b)
            b.deleteLater()
        self._buttons = []
        for text_, callback in actions:
            b = button(text_)
            b.clicked.connect(callback)
            self.actions.addWidget(b, 0, Qt.AlignVCenter)
            self._buttons.append(b)
        self.restyle()
        self.show()

    def restyle(self):
        bg, border, fg, icon = {
            "warn": ("warn_bg", "warn_border", "warn_text", "warn_icon"),
            "error": ("err_bg", "err_border", "err_text", "err_icon"),
            "ok": ("ok_bg", "ok_border", "ok_text", "ok_icon"),
        }.get(self._tone, ("info_bg", "info_border", "info_text",
                           "info_icon"))
        self.setStyleSheet(
            f"Banner {{ background: {t(bg)}; border: 1px solid {t(border)};"
            f" border-radius: 10px; }}"
            f" QLabel {{ color: {t(fg)}; }}")
        self.icon.set(self.GLYPHS.get(self._tone, G.INFO), icon)


class SegmentedControl(QFrame):
    """Mutually exclusive options in one rounded strip."""

    changed = Signal(int)

    def __init__(self, options: list[str], parent=None):
        super().__init__(parent)
        self.setObjectName("segmented")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons = []
        for i, text_ in enumerate(options):
            b = QPushButton(text_)
            b.setObjectName("segment")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            self.group.addButton(b, i)
            lay.addWidget(b)
            self.buttons.append(b)
        self.buttons[0].setChecked(True)
        self.group.idClicked.connect(self.changed.emit)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

    def index(self) -> int:
        return self.group.checkedId()

    def set_index(self, i: int):
        self.buttons[i].setChecked(True)


class _RadioDot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(20, 20)
        self.on = False

    def paintEvent(self, _e):   # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(1, 1, 18, 18)
        p.setBrush(qc("input"))
        p.setPen(QPen(qc("accent") if self.on else qc("input_border"),
                      1.6 if self.on else 1.2))
        p.drawEllipse(r)
        if self.on:
            p.setPen(Qt.NoPen)
            p.setBrush(qc("accent"))
            p.drawEllipse(r.adjusted(4.5, 4.5, -4.5, -4.5))
        p.end()


class ChoiceCard(QFrame):
    """One option of a pick-one choice, as a clickable card: a radio mark,
    a title and a line of explanation. Group them with choice_group()."""

    toggled = Signal(bool)

    def __init__(self, title: str, text: str, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._checked = False
        self.dot = _RadioDot()
        self.title = label(title, "h3")
        self.text = label(text, "small", wrap=True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(12)
        lay.addWidget(self.dot, 0, Qt.AlignTop)
        lay.addLayout(vbox(self.title, self.text, spacing=2), 1)
        self.restyle()

    def isChecked(self) -> bool:   # noqa: N802 — matches Qt's buttons
        return self._checked

    def setChecked(self, on: bool):   # noqa: N802
        if on == self._checked:
            return
        self._checked = on
        self.dot.on = on
        self.restyle()
        self.toggled.emit(on)

    def restyle(self):
        on = self._checked
        self.setStyleSheet(
            f"ChoiceCard {{ background: {t('accent_soft') if on else t('card')};"
            f" border: 1px solid {t('accent') if on else t('card_border')};"
            f" border-radius: 10px; }}")
        self.dot.update()

    def mouseReleaseEvent(self, e):   # noqa: N802
        if e.button() == Qt.LeftButton and self.rect().contains(
                e.position().toPoint()):
            self.setChecked(True)
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):   # noqa: N802
        if e.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self.setChecked(True)
            return
        super().keyPressEvent(e)


def choice_group(*cards: ChoiceCard) -> None:
    """Make the cards exclusive: checking one unchecks the others."""
    def picked(card):
        def handler(on):
            if on:
                for other in cards:
                    if other is not card:
                        other.setChecked(False)
        return handler
    for card in cards:
        card.toggled.connect(picked(card))


class InfoRow(QFrame):
    """A clickable row: icon in a tinted circle, a title and a detail line,
    and a chevron. Used for "at a glance" summaries that lead somewhere."""

    clicked = Signal()

    def __init__(self, glyph: str, title: str, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setObjectName("inforow")
        self.icon = IconDisc(glyph, 36)
        self.title = label(title, "h3")
        self.detail = label("", "muted", wrap=True)
        self.chevron = Glyph(G.RIGHT, 12, "faint")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(14)
        lay.addWidget(self.icon)
        lay.addLayout(vbox(self.title, self.detail, spacing=1), 1)
        self.state = Glyph(G.DONE, 16, "ok_icon")
        self.state.hide()
        lay.addWidget(self.state)
        lay.addWidget(self.chevron)
        self.restyle()

    def set_detail(self, text: str, state: str | None = None):
        self.detail.setText(text)
        if state:
            self.state.set({"ok": G.DONE, "warn": G.WARNING,
                            "error": G.ERROR}.get(state, G.INFO),
                           {"ok": "ok_icon", "warn": "warn_icon",
                            "error": "err_icon"}.get(state, "info_icon"))
            self.state.show()
        else:
            self.state.hide()

    def restyle(self):
        self.setStyleSheet(
            f"InfoRow {{ background: transparent; border-radius: 10px; }}"
            f" InfoRow:hover {{ background: {t('hover')}; }}")
        for g in (self.icon, self.chevron, self.state):
            g.refresh()

    def mouseReleaseEvent(self, e):   # noqa: N802
        if e.button() == Qt.LeftButton and self.rect().contains(
                e.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(e)


class NavButton(QAbstractButton):
    """A sidebar entry: icon, label and an optional count badge."""

    def __init__(self, glyph: str, text: str, parent=None):
        super().__init__(parent)
        self._glyph = glyph
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(40)
        self._badge = ""

    def set_badge(self, text: str):
        self._badge = text
        self.update()

    def sizeHint(self):   # noqa: N802
        return QSize(180, 40)

    def paintEvent(self, _e):   # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self.isChecked():
            p.setPen(Qt.NoPen)
            p.setBrush(qc("selected"))
            p.drawRoundedRect(r, 8, 8)
            p.setBrush(qc("accent"))
            p.drawRoundedRect(QRectF(r.left(), r.center().y() - 8, 3, 16),
                              1.5, 1.5)
        elif self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(qc("hover"))
            p.drawRoundedRect(r, 8, 8)
        fg = qc("text") if self.isChecked() or self.underMouse() \
            else qc("muted")
        draw_glyph(p, QRectF(12, 0, 20, self.height()), self._glyph,
                   qc("accent") if self.isChecked() else fg, 16)
        p.setPen(fg)
        p.setFont(font(14, QFont.Weight.DemiBold if self.isChecked()
                       else QFont.Weight.Normal))
        p.drawText(QRectF(44, 0, self.width() - 90, self.height()),
                   Qt.AlignVCenter | Qt.AlignLeft, self.text())
        if self._badge == "dot":
            p.setPen(Qt.NoPen)
            p.setBrush(qc("accent"))
            p.drawEllipse(QRectF(self.width() - 22, self.height() / 2 - 4,
                                 8, 8))
        elif self._badge:
            f = font(11, QFont.Weight.Bold)
            p.setFont(f)
            w = max(20, QFontMetrics(f).horizontalAdvance(self._badge) + 12)
            br = QRectF(self.width() - w - 10, self.height() / 2 - 10, w, 20)
            p.setPen(Qt.NoPen)
            p.setBrush(qc("accent"))
            p.drawRoundedRect(br, 10, 10)
            p.setPen(qc("accent_text"))
            p.drawText(br, Qt.AlignCenter, self._badge)
        if self.hasFocus():
            p.setPen(QPen(qc("focus"), 1.2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r, 8, 8)
        p.end()

    def enterEvent(self, e):   # noqa: N802
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):   # noqa: N802
        self.update()
        super().leaveEvent(e)


class Dot(QWidget):
    """A small status dot."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(10, 10)
        self._key = "ok_icon"

    def set(self, key: str):
        self._key = key
        self.update()

    def paintEvent(self, _e):   # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(self._key))
        p.drawEllipse(QRectF(1, 1, 8, 8))
        p.end()


# --------------------------------------------------------------------------
# the app icon (drawn, so it's crisp at every size)
# --------------------------------------------------------------------------

def draw_app_icon(p: QPainter, size: float) -> None:
    """A green rounded square with a white chat bubble holding a "history"
    clock: WhatsApp, remembered."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    s = size
    rect = QRectF(0, 0, s, s)
    radius = s * 0.225
    from PySide6.QtGui import QLinearGradient
    grad = QLinearGradient(0, 0, 0, s)
    grad.setColorAt(0.0, QColor("#3BDD82"))
    grad.setColorAt(1.0, QColor("#0A9A63"))
    p.setPen(Qt.NoPen)
    p.setBrush(grad)
    p.drawRoundedRect(rect, radius, radius)
    # Bubble: a circle with a tail at the lower left.
    cx, cy, r = s * 0.5, s * 0.47, s * 0.30
    bubble = QPainterPath()
    bubble.addEllipse(QPointF(cx, cy), r, r)
    tail = QPainterPath()
    tail.moveTo(cx - r * 0.78, cy + r * 0.38)
    tail.lineTo(cx - r * 1.02, cy + r * 1.08)
    tail.lineTo(cx - r * 0.25, cy + r * 0.86)
    tail.closeSubpath()
    bubble = bubble.united(tail)
    p.setBrush(QColor("#FFFFFF"))
    p.drawPath(bubble)
    # Clock hands and a counter-clockwise arc with an arrow head.
    green = QColor("#0C9C64")
    pen = QPen(green, max(1.2, s * 0.045))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    cr = r * 0.58
    arc = QRectF(cx - cr, cy - cr, cr * 2, cr * 2)
    if s >= 28:
        # From 9 o'clock clockwise over the top, round to about 8 o'clock;
        # the arrow head at 9 o'clock points down: time turned back.
        p.drawArc(arc, 180 * 16, -295 * 16)
        head = s * 0.075
        tip = QPointF(cx - cr, cy + head * 1.0)
        arrow = QPainterPath()
        arrow.moveTo(tip)
        arrow.lineTo(QPointF(cx - cr - head, cy - head * 0.25))
        arrow.lineTo(QPointF(cx - cr + head, cy - head * 0.25))
        arrow.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(green)
        p.drawPath(arrow)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
    else:
        p.drawEllipse(arc)
    p.drawLine(QPointF(cx, cy), QPointF(cx, cy - cr * 0.58))
    p.drawLine(QPointF(cx, cy), QPointF(cx + cr * 0.42, cy + cr * 0.28))
    p.restore()


def app_icon_pixmap(size: int, dpr: float = 1.0) -> QPixmap:
    px = int(round(size * dpr))
    pm = QPixmap(px, px)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    draw_app_icon(p, px)
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


class AppLogo(QLabel):
    """The app icon, sharp at the screen's scale."""

    def __init__(self, size: int, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)

    def showEvent(self, e):   # noqa: N802
        self.setPixmap(app_icon_pixmap(self._size,
                                       self.devicePixelRatioF() or 1.0))
        super().showEvent(e)


class IconDisc(QWidget):
    """A glyph on a tinted circle (row icons, device icon)."""

    def __init__(self, glyph: str, size: int = 36, tone: str = "accent",
                 parent=None):
        super().__init__(parent)
        self._glyph, self._tone = glyph, tone
        self.setFixedSize(size, size)

    def set(self, glyph: str | None = None, tone: str | None = None):
        self._glyph = glyph or self._glyph
        self._tone = tone or self._tone
        self.update()

    def refresh(self):
        self.update()

    def paintEvent(self, _e):   # noqa: N802
        bg, fg = StatusBadge.TONES.get(self._tone, StatusBadge.TONES["accent"])
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(qc(bg))
        rect = QRectF(0, 0, self.width(), self.height())
        p.drawEllipse(rect)
        draw_glyph(p, rect, self._glyph, qc(fg), int(self.height() * 0.46))
        p.end()


class ElidedLabel(QLabel):
    """One line of text that shortens in the middle when there's no room
    (paths), with the full text in its tooltip. A plain QLabel would force
    the window wider instead."""

    def __init__(self, text: str = "", name: str | None = None, parent=None):
        super().__init__(parent)
        if name:
            self.setObjectName(name)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.set_full_text(text)

    def set_full_text(self, text: str):
        self._full = text or ""
        self.setToolTip(self._full)
        self._elide()

    def full_text(self) -> str:
        return self._full

    def minimumSizeHint(self):   # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(60, hint.height())

    def resizeEvent(self, e):   # noqa: N802
        self._elide()
        super().resizeEvent(e)

    def _elide(self):
        m = self.contentsMargins()
        room = max(20, self.width() - m.left() - m.right() - 20)
        shown = QFontMetrics(self.font()).elidedText(self._full,
                                                     Qt.ElideMiddle, room)
        if shown != self.text():
            super().setText(shown)
