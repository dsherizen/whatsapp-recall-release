"""Native desktop app (PySide6/Qt).

Three pages in one window: Home (is everything fine, and the one thing to do
if not), Chats (which chats the archive keeps, and their tags) and Settings
(backup, schedule, where things are saved, privacy, about). No web server, no
port, no browser engine: native widgets calling `core.py` in-process (ADR
0006). Single-instance and "bring the running window to the front" use Qt's
local named-pipe IPC (QLocalServer/QLocalSocket), nothing on a network port.

Seamless by design (Phase 21): the app notices new backups by itself (folder
watcher, window activation, a slow timer) and syncs them when it can; it
asks for the backup password only when an action needs it; settings apply
when changed (no Apply buttons); a password, a path, or a destructive step
is explained in place. Closing the window quits the app (X = quit).
"""

import datetime
import getpass
import html
import logging
import os
import sqlite3
import re
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QFileSystemWatcher,
    QObject,
    QSettings,
    Qt,
    QThread,
    QTime,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QShortcut,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from whatsapp_recall import __version__, core
from whatsapp_recall import qtstyle as ui
from whatsapp_recall.devicebackup import (
    PREPARING,
    STEP,
    WAITING,
    BackupCancelled,
    BackupProgress,
    connected_iphones,
    describe,
    same_device,
)
from whatsapp_recall.discover import backup_roots
from whatsapp_recall.export import CSV_LOCKED_NOTE
from whatsapp_recall.paths import downloads_dir
from whatsapp_recall.qtchats import ChatsPage, plural
from whatsapp_recall.qtcsvchats import CsvChatsDialog
from whatsapp_recall.qtmessages import MessagesPage
from whatsapp_recall.qtstyle import G
from whatsapp_recall.recovery import STASH_DAYS
from whatsapp_recall.selection import MODE_SELECTED
from whatsapp_recall.verify import (
    APP_BUSINESS,
    APP_LABELS,
    APP_WHATSAPP,
    PasswordError,
)

APP_TITLE = "WhatsApp Recall"
CREDIT = "Created by David Sherizen"
STALE_BACKUP_DAYS = 3
# Plugging the phone in again soon after a backup doesn't start another.
AUTO_BACKUP_MIN_HOURS = 1
# Nor does anything else start one by itself this soon after a backup ended,
# however it ended (a USB blip as the last one finished started a second).
AUTO_BACKUP_COOLDOWN_S = 15 * 60
WM_DEVICECHANGE = 0x0219
log = logging.getLogger("whatsapp_recall")
# Task Scheduler "not a failure" results: ok, ready, running, not run yet.
_TASK_OK = {0, 0x41300, 0x41301, 0x41303}
APPLE_DEVICES_STORE = "ms-windows-store://pdp/?ProductId=9NP83LWLPZ9K"
CLAUDE_DOWNLOAD = "https://claude.ai/download"
PAGES = ("home", "messages", "chats", "settings")


def _ipc_key() -> str:
    """Single-instance pipe name, per Windows user. Named pipes are
    machine-wide, so a shared key let a second user's launch "activate" the
    first user's window, in another session, and exit."""
    try:
        who = getpass.getuser()
    except Exception:  # noqa: BLE001
        who = "user"
    return "whatsapp-recall-" + re.sub(r"[^A-Za-z0-9_.-]", "_", who)


# --------------------------------------------------------------------------
# background worker (generic)
# --------------------------------------------------------------------------

class Worker(QObject):
    """Runs one callable on a QThread. The callable receives a `progress`
    function it may call with status strings (marshalled to the UI thread
    via the Qt signal). Failures carry the exception itself, so the UI can
    tell a wrong password from everything else."""
    progress = Signal(str)
    done = Signal(object)
    failed = Signal(object)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    @Slot()
    def run(self):
        try:
            result = self._fn(self.progress.emit)
            self.done.emit(result)
        except Exception as e:  # noqa: BLE001 — surface everything to the UI
            self.failed.emit(e)


# Errors whose message is already written for the user; anything else is a
# bug and keeps its type name.
_USER_FACING = {"SyncError", "MergeError", "ExportError", "ScheduleError",
                "VerifyError", "PasswordError", "ValueError", "LockBusy",
                "DeviceBackupError", "BackupCancelled"}


class _Relay(QObject):
    """Receives one worker's signals on the UI thread. A signal connected
    straight to a lambda or nested function runs in the emitting (worker)
    thread, because PySide has no receiver object to queue it to, and
    touching widgets from there crashes the app. Slots of a QObject that
    lives on the UI thread are queued to it instead."""

    def __init__(self, win, thread, on_done, on_fail, on_progress):
        super().__init__(win)
        self._win, self._thread = win, thread
        self._done, self._fail, self._progress = on_done, on_fail, on_progress

    @Slot(object)
    def done(self, result):
        self._thread.quit()
        self._done(result)

    @Slot(object)
    def failed(self, err):
        self._thread.quit()
        self._fail(err)

    @Slot(str)
    def progress(self, msg):
        if self._progress:
            self._progress(msg)

    @Slot()
    def finished(self):
        self._win._threads[:] = [e for e in self._win._threads
                                 if e[2] is not self]
        self._thread.deleteLater()
        self.deleteLater()


def error_text(err) -> str:
    if isinstance(err, BaseException):
        text = str(err) or type(err).__name__
        if type(err).__name__ in _USER_FACING:
            return text
        return f"{type(err).__name__}: {text}"
    return str(err)


def is_password_error(err) -> bool:
    while err is not None:
        if isinstance(err, PasswordError):
            return True
        err = getattr(err, "__cause__", None)
    return False


def _icon_path() -> Path:
    """installer/icon.ico in a dev checkout. When frozen, PyInstaller unpacks
    bundled data (the spec puts icon.ico at ".") into sys._MEIPASS."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS",
                            Path(sys.executable).parent)) / "icon.ico"
    return Path(__file__).resolve().parents[2] / "installer" / "icon.ico"


def _app_icon() -> QIcon:
    """The app icon file if present, else the same design drawn live."""
    ico = _icon_path()
    if ico.is_file():
        return QIcon(str(ico))
    icon = QIcon()
    for s in (16, 24, 32, 48, 64, 128, 256):
        icon.addPixmap(ui.app_icon_pixmap(s))
    return icon


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------

def _parse(iso: str | None) -> datetime.datetime | None:
    if not iso:
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _local(iso: str | None) -> str:
    """'2026-10-06T19:12:52+00:00' -> local '2026-10-06 15:12'."""
    dt = _parse(iso)
    if dt is None:
        return iso or "—"
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return iso


def _clock(dt: datetime.datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def friendly(iso: str | None) -> str:
    """'today at 9:44 AM', 'yesterday at 9:00 PM', 'Oct 18 at 9:00 PM'."""
    dt = _parse(iso)
    if dt is None:
        return "never"
    try:
        local = dt.astimezone()
    except (OverflowError, OSError, ValueError):
        return iso or "never"
    days = (datetime.date.today() - local.date()).days
    if days == 0:
        return f"today at {_clock(local)}"
    if days == 1:
        return f"yesterday at {_clock(local)}"
    if local.year == datetime.date.today().year:
        return f"{local.strftime('%b')} {local.day} at {_clock(local)}"
    return f"{local.strftime('%b')} {local.day}, {local.year}"


def _days_since(iso: str | None) -> float | None:
    dt = _parse(iso)
    if dt is None:
        return None
    return (datetime.datetime.now(datetime.timezone.utc)
            - dt).total_seconds() / 86400


# A backup "in progress" that hasn't shown signs of life for this long was
# stopped part-way (the cable pulled, Stop, the PC asleep). Copying writes
# every few seconds; before copying the folder isn't marked busy at all.
STALLED_BACKUP_MINUTES = 10


def stalled_backup(b: dict) -> bool:
    age = _days_since(b.get("activity_iso"))
    return age is None or age * 24 * 60 > STALLED_BACKUP_MINUTES


def _task_time(text: str | None) -> str:
    """Task Scheduler prints times in the user's locale ("10/21/2026
    9:00:00 PM"); say them like everything else ("today at 9:00 PM")."""
    if not text or text.strip().upper() in ("N/A", "NEVER"):
        return "not yet"
    raw = " ".join(text.split())
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S",
                "%d/%m/%Y %H:%M:%S", "%d.%m.%Y %H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            dt = datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
        local = dt.astimezone()
        return friendly(local.isoformat()).replace(" at ", " at ", 1)
    return f"at {raw}"


def _friendly_phase(msg: str) -> str:
    """The sync's progress lines, in plain words for the Home card."""
    m = msg.lower()
    if m.startswith("checking the backup and extracting"):
        return "Opening your iPhone backup… this can take a minute."
    if m.startswith("checking the whatsapp database"):
        return "Reading WhatsApp from the backup…"
    if m.startswith("full first-time sync"):
        return "Reading your whole history… the first time takes a few minutes."
    if m.startswith("looking for new messages"):
        return "Looking for new messages…"
    if m.startswith("upserted"):
        n = re.search(r"([\d,]+)", msg)
        return (f"Saved {n.group(1)} messages. Updating search…" if n
                else "Updating search…")
    if m.startswith("wiping"):
        return "Wiping left-out chats from the archive file…"
    if m.startswith("all done"):
        return "Finishing up…"
    return msg


# --------------------------------------------------------------------------
# dialogs
# --------------------------------------------------------------------------

class Dialog(QDialog):
    """A plain card-colored dialog with a title, text, and buttons."""

    def __init__(self, parent, title: str, glyph: str | None = None,
                 tone: str = "accent", width: int = 460):
        super().__init__(parent)
        self.setObjectName("dialog")
        self.setWindowTitle(title)
        self.setMinimumWidth(width)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(26, 24, 26, 20)
        self.lay.setSpacing(12)
        head = QHBoxLayout()
        head.setSpacing(14)
        if glyph:
            badge = ui.StatusBadge(44)
            badge.set(glyph, tone)
            head.addWidget(badge, 0, Qt.AlignTop)
        self.heading = ui.label(title, "h2", wrap=True)
        head.addWidget(self.heading, 1)
        self.lay.addLayout(head)
        self.buttons = QHBoxLayout()
        self.buttons.setSpacing(8)
        self.buttons.addStretch(1)

    def text(self, text: str, name: str = "muted") -> QLabel:
        lbl = ui.label(text, name, wrap=True)
        lbl.setTextFormat(Qt.RichText)
        lbl.setOpenExternalLinks(True)
        self.lay.addWidget(lbl)
        return lbl

    def finish(self):
        self.lay.addSpacing(6)
        self.lay.addLayout(self.buttons)

    def add_button(self, text: str, kind: str | None = None,
                   role: str = "reject") -> QPushButton:
        b = ui.button(text, kind)
        b.clicked.connect(self.accept if role == "accept" else self.reject)
        if role == "accept":
            # Enter means "Done", and the focus ring sits on it, not on
            # whichever button happens to come first.
            b.setDefault(True)
            b.setFocus()
        self.buttons.addWidget(b)
        return b


class PasswordDialog(Dialog):
    """Asks for the backup password, only when an action needs it. With
    `verify`, the password is checked against the backup before the dialog
    closes (in the background, with a spinner)."""

    def __init__(self, parent, title: str, message: str,
                 error: str | None = None, remember: bool = True,
                 verify=None, run_bg=None):
        super().__init__(parent, title, G.LOCK, "accent")
        self._verify, self._run_bg = verify, run_bg
        self.text(message)
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.Password)
        self.edit.setPlaceholderText("Backup password")
        self.edit.setMinimumHeight(36)
        self._eye = self.edit.addAction(ui.glyph_icon(G.VIEW, "muted", 16),
                                        QLineEdit.TrailingPosition)
        self._eye.setToolTip("Show the password")
        self._eye.triggered.connect(self._toggle_echo)
        self.lay.addWidget(self.edit)
        self.remember = QCheckBox("Remember it on this PC so automatic sync "
                                  "can run on its own")
        self.remember.setChecked(remember)
        self.lay.addWidget(self.remember)
        self.lay.addWidget(ui.label(
            "Saved encrypted in Windows Credential Manager, never in a file. "
            "You can forget it any time in Settings.", "faint", wrap=True))
        self.error = ui.label(error or "", "error", wrap=True)
        self.error.setVisible(bool(error))
        self.lay.addWidget(self.error)
        self.spinner = ui.Spinner(18)
        self.spinner.hide()
        self.buttons.insertWidget(0, self.spinner)
        self.add_button("Cancel")
        self.ok = ui.button("Continue", "primary")
        self.ok.setDefault(True)
        self.ok.clicked.connect(self._submit)
        self.buttons.addWidget(self.ok)
        self.finish()
        self.edit.setFocus()

    def _toggle_echo(self):
        hidden = self.edit.echoMode() == QLineEdit.Password
        self.edit.setEchoMode(QLineEdit.Normal if hidden
                              else QLineEdit.Password)
        self._eye.setIcon(ui.glyph_icon(G.HIDE if hidden else G.VIEW,
                                        "muted", 16))

    def password(self) -> str:
        return self.edit.text()

    def _submit(self):
        if not self.edit.text():
            self.error.setText("Enter the password.")
            self.error.show()
            return
        if not self._verify:
            self.accept()
            return
        self.ok.setEnabled(False)
        self.edit.setEnabled(False)
        self.spinner.show()
        self.error.hide()
        pw = self.edit.text()

        def failed(err):
            self.spinner.hide()
            self.ok.setEnabled(True)
            self.edit.setEnabled(True)
            self.error.setText(error_text(err))
            self.error.show()
            self.edit.selectAll()
            self.edit.setFocus()

        def done(_r):
            self.spinner.hide()
            self.accept()
        self._run_bg(lambda _p: self._verify(pw), done, on_fail=failed)


class NewArchiveDialog(Dialog):
    def __init__(self, parent, existing: list[str]):
        super().__init__(parent, "New archive", G.ADD)
        self.text("A separate archive, for WhatsApp Business on the same "
                  "phone, for example. Each archive has its own folder, "
                  "chats and schedule.")
        self.name = QLineEdit()
        self.name.setPlaceholderText("Name: letters, digits or _ (e.g. "
                                     "dana_business)")
        self.app = QComboBox()
        self.app.addItem(APP_LABELS[APP_WHATSAPP], APP_WHATSAPP)
        self.app.addItem(APP_LABELS[APP_BUSINESS], APP_BUSINESS)
        self.lay.addWidget(ui.label("Archive name", "h3"))
        self.lay.addWidget(self.name)
        self.lay.addWidget(ui.label("Which WhatsApp", "h3"))
        self.lay.addWidget(self.app)
        self.err = ui.label("", "error", wrap=True)
        self.err.hide()
        self.lay.addWidget(self.err)
        self._existing = existing
        self.add_button("Cancel")
        ok = ui.button("Create", "primary")
        ok.setDefault(True)
        ok.clicked.connect(self._submit)
        self.buttons.addWidget(ok)
        self.finish()

    def value(self) -> str:
        return self.name.text().strip().lower().replace(" ", "_")

    def _submit(self):
        v = self.value()
        if not core.valid_user(v):
            self.err.setText("Use letters, digits and underscores only, "
                             "starting with a letter.")
        elif v in self._existing:
            self.err.setText(f"“{v}” already exists. Pick it in Settings "
                             "instead.")
        else:
            self.accept()
            return
        self.err.show()


# --------------------------------------------------------------------------
# pages
# --------------------------------------------------------------------------

def _scroll(content: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    content.setObjectName("page")
    area.setWidget(content)
    return area


def _column(max_width: int = 900) -> tuple[QWidget, QVBoxLayout]:
    """A page body: a centered column of at most max_width."""
    outer = QWidget()
    row = QHBoxLayout(outer)
    row.setContentsMargins(36, 28, 36, 32)
    inner = QWidget()
    inner.setMaximumWidth(max_width)
    inner.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    col = QVBoxLayout(inner)
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(16)
    row.addWidget(inner, 1)
    row.addStretch(0)
    return outer, col


class HomePage(QWidget):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        body, col = _column()
        self.banners = QVBoxLayout()
        self.banners.setSpacing(10)
        self.health = ui.Banner()
        self.encrypt = ui.Banner()
        self.new_phone = ui.Banner()
        self.toast = ui.Banner()
        self.csv_new = ui.Banner()
        for b in (self.toast, self.health, self.csv_new, self.encrypt,
                  self.new_phone):
            self.banners.addWidget(b)

        # The hero: status, what to do, the one button.
        self.hero = ui.Card(margins=(24, 22, 24, 22), spacing=14)
        self.badge = ui.StatusBadge(56)
        self.title = ui.label("Loading…", "hero", wrap=True)
        self.text = ui.label("", "muted", wrap=True)
        self.result = ui.label("", "ok", wrap=True)
        self.result.hide()
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.primary = ui.button("", "primary")
        self.primary.clicked.connect(lambda: self.win.hero_action("primary"))
        self.secondary = ui.button("")
        self.secondary.clicked.connect(
            lambda: self.win.hero_action("secondary"))
        self.details_btn = ui.button("Show details", "quiet")
        self.details_btn.clicked.connect(self._toggle_log)
        self.details_btn.hide()
        texts = ui.vbox(self.title, self.text, self.progress, self.result,
                        spacing=6)
        buttons = ui.hbox(self.secondary, self.primary, spacing=8)
        top = ui.hbox(self.badge, 4, texts, 12, spacing=14)
        top.setStretch(2, 1)
        top.addLayout(buttons)
        top.setAlignment(buttons, Qt.AlignVCenter)
        self.hero.add(top)
        self.setup = self._build_setup()
        self.hero.add(self.setup)
        self.log = QPlainTextEdit()
        self.log.setObjectName("log")
        self.log.setReadOnly(True)
        self.log.setFixedHeight(150)
        self.log.hide()
        self.hero.add(ui.hbox(None, self.details_btn), self.log)

        # At a glance.
        glance = ui.Card(margins=(10, 8, 10, 8), spacing=0)
        self.row_backup = ui.InfoRow(G.PHONE, "iPhone backup")
        self.row_backup.clicked.connect(lambda: self.win.go("settings"))
        self.row_sync = ui.InfoRow(G.CLOCK, "Automatic sync")
        self.row_sync.clicked.connect(lambda: self.win.go("settings"))
        self.row_chats = ui.InfoRow(G.CHAT, "Chats in your archive")
        self.row_chats.clicked.connect(lambda: self.win.go("chats"))
        glance.add(self.row_backup, self.row_sync, self.row_chats)

        # Using it with Claude.
        self.claude = ui.Card("Ask Claude about your messages")
        self.claude_text = ui.label(
            "In Claude Desktop, attach this folder to your WhatsApp project "
            "(once). Every sync updates it in place, so Claude always sees "
            "your latest messages, and only the chats you keep.", "muted",
            wrap=True)
        self.path = ui.ElidedLabel("", "mono")
        copy = ui.button("Copy path", None, G.COPY)
        copy.clicked.connect(self.win.copy_data_path)
        opener = ui.button("Open folder", None, G.FOLDER)
        opener.clicked.connect(self.win.open_data_folder)
        claude = ui.button("Open Claude", None, G.OPEN)
        claude.clicked.connect(self.win.open_claude)
        how = ui.button("How to connect Claude", "quiet")
        how.clicked.connect(self.win.show_claude_help)
        self.path_row = ui.hbox(self.path, copy, opener, spacing=8)
        self.path_row.setStretch(0, 1)
        self.claude.add(self.claude_text, self.path_row,
                        ui.hbox(claude, how, None))

        # The CSV copy: where it is, how fresh, which chats are in it.
        self.csv = ui.Card("Your CSV copy")
        self.csv_text = ui.label("", "muted", wrap=True)
        self.csv_path = ui.ElidedLabel("", "mono")
        self.csv_show = ui.button("Show file", None, G.FOLDER)
        self.csv_show.clicked.connect(self.win.show_auto_csv)
        self.csv_chats = ui.button("Choose chats…", None, G.CHAT)
        self.csv_chats.clicked.connect(lambda: self.win.choose_csv_chats())
        self.csv_folder = ui.button("Choose a folder…", None, G.FOLDER)
        self.csv_folder.clicked.connect(self.win.choose_csv_folder)
        self.csv.add(self.csv_text, self.csv_path,
                     ui.hbox(self.csv_show, self.csv_chats, self.csv_folder,
                             None))

        self.glance_title = ui.label("AT A GLANCE", "section")
        self.glance = glance
        col.addLayout(self.banners)
        col.addWidget(self.hero)
        col.addWidget(self.csv)
        col.addWidget(self.glance_title)
        col.addWidget(glance)
        col.addWidget(self.claude)
        col.addStretch(1)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(_scroll(body))

    def _build_setup(self) -> QWidget:
        """First run: which chats, and (folded away) name, app, backup."""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(ui.divider())
        lay.addWidget(ui.label("WHICH CHATS GO INTO YOUR ARCHIVE?",
                               "section"))
        self.pick_all = ui.ChoiceCard(
            "All chats", "Everything comes in, new chats too. You can switch "
            "chats off any time.")
        self.pick_some = ui.ChoiceCard(
            "Only chats I choose", "Nothing comes in until you pick it. Best "
            "for a work PC: personal chats never enter.")
        self.pick_all.setChecked(True)
        ui.choice_group(self.pick_all, self.pick_some)
        for card in (self.pick_all, self.pick_some):
            card.toggled.connect(lambda _on: self.win.render_home())
        picks = ui.hbox(self.pick_all, self.pick_some, spacing=12)
        picks.setStretch(0, 1)
        picks.setStretch(1, 1)
        lay.addLayout(picks)
        self.more_btn = ui.button("More options", "quiet", G.DOWN)
        self.more_btn.clicked.connect(self._toggle_more)
        lay.addLayout(ui.hbox(self.more_btn, None))
        self.more = QWidget()
        more = QVBoxLayout(self.more)
        more.setContentsMargins(0, 0, 0, 0)
        more.setSpacing(8)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("archive name, e.g. dana")
        self.name_edit.textEdited.connect(self._name_edited)
        self.app_combo = QComboBox()
        self.app_combo.addItem(APP_LABELS[APP_WHATSAPP], APP_WHATSAPP)
        self.app_combo.addItem(APP_LABELS[APP_BUSINESS], APP_BUSINESS)
        self.backup_combo = QComboBox()
        self.backup_combo.currentIndexChanged.connect(self._backup_picked)
        grid = QVBoxLayout()
        grid.setSpacing(4)
        self.backup_title = ui.label("Backup to read", "h3")
        for title, widget, hint in (
                ("Archive name", self.name_edit,
                 "Names your archive. Letters, digits and _ only."),
                ("Which WhatsApp", self.app_combo,
                 "WhatsApp Business has its own chats; make a second archive "
                 "for it later if you use both."),
                (self.backup_title, self.backup_combo, None)):
            grid.addWidget(title if isinstance(title, QLabel)
                           else ui.label(title, "h3"))
            grid.addWidget(widget)
            if hint:
                grid.addWidget(ui.label(hint, "faint", wrap=True))
            grid.addSpacing(6)
        more.addLayout(grid)
        self.more.hide()
        lay.addWidget(self.more)
        w.hide()
        return w

    def _toggle_more(self):
        show = not self.more.isVisible()
        self.more.setVisible(show)
        self.more_btn.setText("Fewer options" if show else "More options")
        self.more_btn._glyph = G.UP if show else G.DOWN
        ui.refresh_button_icon(self.more_btn)

    def _name_edited(self, text: str):
        self.win.set_new_archive_name(text)

    def _backup_picked(self, _i):
        b = self.backup_combo.currentData()
        if b:
            self.win.choose_backup(b.get("udid"))

    def selected_app(self) -> str:
        return self.app_combo.currentData() or APP_WHATSAPP

    def wants_selected_mode(self) -> bool:
        return self.pick_some.isChecked()

    def _toggle_log(self):
        show = not self.log.isVisible()
        self.log.setVisible(show)
        self.details_btn.setText("Hide details" if show else "Show details")


class SettingsPage(QWidget):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        body, col = _column()
        col.addWidget(ui.label("Settings", "h1"))

        # --- iPhone backup
        self.backup_card = ui.Card("iPhone backup")
        self.device_avatar = ui.IconDisc(G.PHONE, 44)
        self.device_name = ui.label("", "h3")
        self.device_detail = ui.label("", "muted", wrap=True)
        self.backup_pick = QComboBox()
        self.backup_pick.setMinimumWidth(240)
        self.backup_pick.currentIndexChanged.connect(self._backup_picked)
        device_row = ui.hbox(self.device_avatar,
                             ui.vbox(self.device_name, self.device_detail,
                                     spacing=1), None, self.backup_pick,
                             spacing=14)
        device_row.setStretch(1, 1)
        self.device_warning = ui.Banner()
        self.encryption = ui.Banner()
        self.enc_ok_icon = ui.IconDisc(G.LOCK, 28, "ok")
        self.enc_ok = ui.wrap(ui.hbox(
            self.enc_ok_icon,
            ui.label("Encrypted. The backup on this PC is unreadable without "
                     "its password.", "muted", wrap=True), spacing=10))
        self.pw_title = ui.label("Backup password", "h3")
        self.pw_state = ui.label("", "muted", wrap=True)
        self.pw_save = ui.button("Save password…", None, G.LOCK)
        self.pw_save.clicked.connect(self.win.save_password)
        self.pw_forget = ui.button("Forget", "danger")
        self.pw_forget.clicked.connect(self.win.forget_password)
        pw = ui.hbox(ui.vbox(self.pw_title, self.pw_state, spacing=1),
                     self.pw_save, self.pw_forget, spacing=8)
        pw.setStretch(0, 1)
        self.pw_row = ui.wrap(pw)
        # Backing up from here, with Apple's own tool (ADR 0011).
        self.auto_backup = ui.ToggleSwitch()
        self.auto_backup.toggled.connect(self._auto_backup_toggled)
        self.backup_now = ui.button("Back up now", None, G.SYNC)
        self.backup_now.clicked.connect(lambda: self.win.start_backup())
        self.backup_row = ui.wrap(ui.vbox(
            ui.hbox(ui.label("Back up when I plug in my iPhone", "h3"), None,
                    self.auto_backup, spacing=12),
            ui.label("WhatsApp Recall backs your iPhone up with Apple's own "
                     "backup tool, so Apple Devices doesn't need to be open, "
                     "then brings in the new messages. Your iPhone asks for "
                     "its passcode each time.", "muted", wrap=True),
            ui.hbox(self.backup_now, None), spacing=6))
        apple = ui.button("Open Apple Devices", "quiet", G.OPEN)
        apple.clicked.connect(self.win.open_apple_devices)
        recheck = ui.button("Check for new backups", "quiet", G.REFRESH)
        recheck.clicked.connect(lambda: self.win.refresh_state(force=True))
        self.backup_card.add(device_row, self.device_warning, self.enc_ok,
                             self.encryption, ui.divider(), self.pw_row,
                             self.backup_row,
                             ui.hbox(apple, recheck, None, spacing=4))

        # --- automatic sync
        self.sync_card = ui.Card("Automatic sync")
        self.sched_toggle = ui.ToggleSwitch()
        self.sched_toggle.toggled.connect(self._sched_toggled)
        self.sched_time = QTimeEdit(QTime(21, 0))
        self.sched_time.setDisplayFormat("h:mm AP")
        self.sched_time.setFixedWidth(120)
        self.sched_time.timeChanged.connect(self._time_changed)
        self._time_timer = QTimer(self)
        self._time_timer.setSingleShot(True)
        self._time_timer.setInterval(900)
        self._time_timer.timeout.connect(self._apply_time)
        self.sched_status = ui.label("", "muted", wrap=True)
        self.sched_warning = ui.Banner()
        self.sync_card.add(
            ui.hbox(ui.label("Sync every day at", "h3"), self.sched_time,
                    None, self.sched_toggle, spacing=12),
            self.sched_status, self.sched_warning,
            ui.label("WhatsApp Recall also syncs by itself whenever it's open "
                     "and a new backup shows up. If the PC is asleep at sync "
                     "time, the daily sync runs as soon as it wakes, on "
                     "battery too.", "faint", wrap=True))

        # --- where things are saved
        self.saved_card = ui.Card("Where your data is saved")
        self.folder_path = ui.ElidedLabel("", "mono")
        open_f = ui.button("Open", None, G.FOLDER)
        open_f.clicked.connect(self.win.open_data_folder)
        copy_f = ui.button("Copy path", None, G.COPY)
        copy_f.clicked.connect(self.win.copy_data_path)
        folder_row = ui.hbox(self.folder_path, copy_f, open_f, spacing=8)
        folder_row.setStretch(0, 1)
        self.folder_note = ui.label("", "faint", wrap=True)
        self.csv_state = ui.label("", "muted", wrap=True)
        self.csv_save = ui.button("Save a CSV copy…", None, G.DOWNLOAD)
        self.csv_save.clicked.connect(self.win.export_csv)
        self.csv_show = ui.button("Show", "quiet")
        self.csv_show.clicked.connect(self.win.show_csv)
        self.csv_delete = ui.button("Delete copies", "danger")
        self.csv_delete.clicked.connect(self.win.delete_csv)
        self.csv_auto_toggle = ui.ToggleSwitch()
        self.csv_auto_toggle.toggled.connect(self._csv_auto_toggled)
        self.csv_auto_state = ui.label("", "muted", wrap=True)
        self.csv_auto_change = ui.button("Change folder…", "quiet", G.FOLDER)
        self.csv_auto_change.clicked.connect(self.win.choose_csv_folder)
        self.csv_chats_state = ui.label("", "muted", wrap=True)
        self.csv_chats_btn = ui.button("Choose chats…", None, G.CHAT)
        self.csv_chats_btn.clicked.connect(
            lambda: self.win.choose_csv_chats())
        self.plugin_btn = ui.button("Save the Claude plugin…", None, G.DOWNLOAD)
        self.plugin_btn.clicked.connect(self.win.save_plugin)
        self.saved_banner = ui.Banner()
        claude = core.CLAUDE_ENABLED
        self.saved_card.add(
            ui.label("Your archive: the folder you attach in Claude" if claude
                     else "Your archive folder", "h3"),
            folder_row, self.folder_note, ui.divider(),
            ui.label("CSV copy (optional)" if claude else "CSV copy", "h3"),
            ui.label("A spreadsheet of your messages, for pasting into other "
                     "AI tools. " + ("Claude doesn't need it. " if claude
                                     else "")
                     + "Save it wherever you like, Google Drive included, "
                     "once or after every sync. Every copy is deleted when "
                     "you leave a chat out of your archive, since it would "
                     "still hold that chat.", "muted", wrap=True),
            self.csv_state,
            ui.hbox(self.csv_save, self.csv_show, self.csv_delete, None,
                    spacing=8),
            ui.hbox(ui.label("Update a CSV copy after every sync", "h3"),
                    None, self.csv_auto_toggle, spacing=12),
            self.csv_auto_state,
            ui.hbox(self.csv_auto_change, None),
            ui.label("Chats in the CSV copy", "h3"),
            self.csv_chats_state,
            ui.hbox(self.csv_chats_btn, None))
        if claude:
            self.saved_card.add(
                ui.divider(),
                ui.label("Claude plugin", "h3"),
                ui.label("The WhatsApp Recall skills for Claude Desktop. "
                         "Upload the file once in Claude: Customize → "
                         "Plugins.", "muted", wrap=True),
                ui.hbox(self.plugin_btn, None))
        self.saved_card.add(self.saved_banner)

        # --- privacy
        self.privacy_card = ui.Card("Privacy")
        self.stash_state = ui.label("", "muted", wrap=True)
        self.stash_delete = ui.button("Delete undo copies now", "danger",
                                      G.DELETE)
        self.stash_delete.clicked.connect(self.win.forget_excluded)
        self.privacy_card.add(
            ui.label("Undo copies of left-out chats", "h3"),
            self.stash_state, ui.hbox(self.stash_delete, None),
            ui.divider(),
            ui.label(("What Claude can see: only the archive folder above, "
                      "which holds exactly the chats you keep. "
                      if core.CLAUDE_ENABLED else
                      "Your messages stay on this PC, except a CSV copy you "
                      "save somewhere else. ")
                     + "WhatsApp Recall reads your iPhone's backup on this "
                     "PC, never changes it, and never connects to WhatsApp.",
                     "muted", wrap=True))

        # --- archive
        self.archive_card = ui.Card("Archive")
        self.archive_pick = QComboBox()
        self.archive_pick.setMinimumWidth(200)
        self.archive_pick.activated.connect(self._archive_picked)
        self.archive_name = ui.label("", "h3")
        self.archive_detail = ui.label("", "muted", wrap=True)
        new = ui.button("New archive…", None, G.ADD)
        new.clicked.connect(self.win.new_archive)
        self.rescan = ui.button("Re-scan…", None, G.HISTORY)
        self.rescan.clicked.connect(self.win.rescan)
        name_row = ui.hbox(ui.vbox(self.archive_name, self.archive_detail,
                                   spacing=1), self.archive_pick, new,
                           spacing=8)
        name_row.setStretch(0, 1)
        rescan_row = ui.hbox(
            ui.vbox(ui.label("Re-scan full history", "h3"),
                    ui.label("Re-reads every message in the backup. Use it if "
                             "something looks missing. Nothing is duplicated "
                             "or lost; takes a few minutes.", "muted",
                             wrap=True), spacing=1),
            self.rescan, spacing=16)
        rescan_row.setStretch(0, 1)
        self.archive_card.add(name_row, ui.divider(), rescan_row)

        # --- about
        about = ui.Card()
        logo = ui.AppLogo(56)
        about.add(ui.hbox(
            logo, 6,
            ui.vbox(ui.label(APP_TITLE, "h2"),
                    ui.label(f"Version {__version__}", "muted"),
                    ui.label("Turns your iPhone's local backup into a private, "
                             "searchable WhatsApp archive"
                             + (" you can ask Claude about"
                                if core.CLAUDE_ENABLED else
                                " and a CSV copy of the chats you choose")
                             + ". Reads local backups only and never "
                             "connects to WhatsApp.", "faint", wrap=True),
                    spacing=2), spacing=12))

        for w in (self.backup_card, self.sync_card, self.saved_card,
                  self.privacy_card, self.archive_card, about):
            col.addWidget(w)
        col.addStretch(1)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(_scroll(body))
        self._filling = False

    def _backup_picked(self, _i):
        if self._filling:
            return
        b = self.backup_pick.currentData()
        if b:
            self.win.choose_backup(b.get("udid"))

    def _archive_picked(self, _i):
        name = self.archive_pick.currentData()
        if name and name != self.win.user:
            self.win.switch_archive(name)

    def _sched_toggled(self, on: bool):
        if self._filling:
            return
        self.win.set_schedule(on, self.sched_time.time().toString("HH:mm"))

    def _csv_auto_toggled(self, on: bool):
        if self._filling:
            return
        if on:
            self.win.choose_csv_folder()
        else:
            self.win.set_csv_folder(None)

    def _auto_backup_toggled(self, on: bool):
        if not self._filling:
            self.win.settings.setValue("auto_backup", on)

    def _time_changed(self, _t):
        if not self._filling and self.sched_toggle.isChecked():
            self._time_timer.start()

    def _apply_time(self):
        self.win.set_schedule(True, self.sched_time.time().toString("HH:mm"))


# --------------------------------------------------------------------------
# the window
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, store_root: Path, exports_root: Path):
        super().__init__()
        self.store_root = store_root
        self.exports_root = exports_root
        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(_app_icon())
        self.setMinimumSize(980, 640)
        self.resize(1180, 800)

        self.settings = QSettings("WhatsApp Recall", APP_TITLE)
        self.state: dict = {"backups": [], "users": [], "default_user": None}
        self.user = ""
        self._user_chosen = False      # picked by the user, not defaulted
        self.apple_installed: bool | None = None
        self.claude_app_id: str | None = None
        self._csv_new_asked = 0     # new chats already asked about here
        self.sync_running = False
        self.sync_auto = False
        self.sync_full = False
        self.sync_phase = ""
        self.sync_started = 0.0
        self.last_result: str | None = None
        self.last_error: str | None = None
        self.last_error_action = "sync"     # what "Try again" redoes
        # Backing the iPhone up from here, with Apple's tool (ADR 0011).
        self.backup_tool = None             # found in the background
        self.backup_running = False
        self.backup_target: str | None = None
        self.backup_started = 0.0
        self._backup_cancel = threading.Event()
        self._sync_after_backup: str | None = None
        # The running backup's latest BackupProgress, set by the worker.
        self._backup_box: list = [None]
        self._backup_ended = 0.0            # monotonic; 0 = none yet
        self._backed_up_at: dict = {}       # UDID -> wall time it finished
        self.connected: set = set()         # UDIDs of the iPhones plugged in
        self._autobackup_done: set = set()  # backed up since plugged in
        self.state_loaded = False
        self._threads: list = []         # keep worker/thread refs alive
        self._autosynced: set = set()
        self._backup_choice: dict = {}  # archive -> udid picked by the user
        self._refreshing = False
        self._refresh_again = False
        self._last_refresh = 0.0
        self._hero = {}
        self._catalog_seen = None
        self._filled_backups = None
        self._setup_backups = None
        self._tick = QTimer(self)        # elapsed time while syncing
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._on_tick)

        self._build()
        self._restore_geometry()
        self._start_watchers()
        self.refresh_state()
        self._probe_apple_devices()

    # ---------- layout ----------

    def _build(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        row = QHBoxLayout(root)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(236)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 18, 14, 16)
        sl.setSpacing(4)
        logo = ui.AppLogo(30)
        brand = ui.label(APP_TITLE, "brand")
        sl.addLayout(ui.hbox(logo, brand, None, spacing=10,
                             margins=(6, 0, 0, 0)))
        sl.addSpacing(18)
        self.nav = {}
        group = QButtonGroup(self)
        group.setExclusive(True)
        for key, glyph, text in (("home", G.HOME, "Home"),
                                 ("messages", G.MESSAGES, "Messages"),
                                 ("chats", G.CHAT, "Chats"),
                                 ("settings", G.SETTINGS, "Settings")):
            b = ui.NavButton(glyph, text)
            b.clicked.connect(lambda _=False, k=key: self.go(k))
            group.addButton(b)
            self.nav[key] = b
            sl.addWidget(b)
        self.nav["home"].setChecked(True)
        sl.addStretch(1)
        self.side_dot = ui.Dot()
        self.side_status = ui.label("", "small", wrap=True)
        sl.addLayout(ui.hbox(self.side_dot, self.side_status, spacing=8,
                             margins=(8, 0, 0, 0)))
        sl.addSpacing(12)
        sl.addWidget(ui.divider())
        sl.addSpacing(10)
        # The credit lives here, on every page; the version is in Settings.
        self.credit = ui.label(CREDIT, "faint")
        self.credit.setContentsMargins(8, 0, 0, 0)
        sl.addWidget(self.credit)
        row.addWidget(side)

        self.home = HomePage(self)
        self.messages = MessagesPage(self)
        self.chats = ChatsPage(self)
        self.settings_page = SettingsPage(self)
        self.pages = QStackedWidget()
        self.pages.setObjectName("content")
        # The same order as PAGES.
        for page in (self.home, self.messages, self.chats,
                     self.settings_page):
            self.pages.addWidget(page)
        row.addWidget(self.pages, 1)
        self.chats.dirty_changed.connect(self._chats_dirty)

        for keys, fn in ((("F5", "Ctrl+R"), lambda: self.start_sync()),
                         (("Ctrl+1",), lambda: self.go("home")),
                         (("Ctrl+2",), lambda: self.go("messages")),
                         (("Ctrl+3",), lambda: self.go("chats")),
                         (("Ctrl+4", "Ctrl+,"), lambda: self.go("settings")),
                         (("Ctrl+F",), self._focus_search)):
            for k in keys:
                sc = QShortcut(QKeySequence(k), self)
                sc.activated.connect(fn)

    def _focus_search(self):
        """Ctrl+F: the chat filter on the Chats page, else message search."""
        if self.pages.currentWidget() is self.chats:
            self.chats.search.setFocus()
            self.chats.search.selectAll()
            return
        self.go("messages")
        self.messages.focus_search()

    def go(self, page: str):
        i = PAGES.index(page)
        self.nav[page].setChecked(True)
        self.pages.setCurrentIndex(i)
        if page == "chats" and self.chats._loaded_for != self.user:
            self.chats.load()
        if page == "chats" and self.should_auto_peek():
            self.chats.request_peek()
        if page == "messages" and self.messages._loaded_for != self.user:
            self.messages.load()

    def _chats_dirty(self, dirty: bool):
        self.nav["chats"].set_badge("dot" if dirty else self._chats_badge())

    def _chats_badge(self) -> str:
        sel = (self.summary() or {}).get("selection") or {}
        n = sel.get("pending", 0) if sel.get("mode") == MODE_SELECTED else 0
        return str(n) if n else ""

    def restyle(self):
        """The Windows theme changed: recolor what paints itself."""
        ui.apply_theme(QApplication.instance(), ui.system_prefers_dark())
        for w in self.findChildren(QPushButton):
            ui.refresh_button_icon(w)
        for g in self.findChildren(ui.Glyph):
            g.refresh()
        for b in self.findChildren(ui.Banner):
            b.restyle()
        for r in self.findChildren(ui.InfoRow):
            r.restyle()
        self.chats.restyle()
        self.messages.restyle()
        self.update()

    def _restore_geometry(self):
        geo = self.settings.value("geometry")
        if geo is not None:
            try:
                self.restoreGeometry(geo)
            except (TypeError, RuntimeError):
                pass

    # ---------- the current archive ----------

    def summary_for(self, user: str) -> dict | None:
        for s in self.state.get("users", []):
            if s["user"] == user:
                return s
        return None

    def summary(self) -> dict | None:
        return self.summary_for(self.user)

    def current_user(self) -> str:
        return self.user

    def archive_exists(self) -> bool:
        s = self.summary()
        return bool(s and s.get("store_exists"))

    def archives(self) -> list[str]:
        return [s["user"] for s in self.state.get("users", [])
                if s.get("store_exists")]

    def complete_backups(self) -> list[dict]:
        return [b for b in self.state.get("backups", []) if b.get("complete")]

    def backup_by_udid(self, udid: str | None) -> dict | None:
        if not udid:
            return None
        for b in self.state.get("backups", []):
            if b.get("udid") == udid:
                return b
        return None

    def archive_backup(self) -> dict | None:
        """The backup of the device this archive was built from (by UDID)."""
        s = self.summary()
        return self.backup_by_udid(s.get("backup_udid") if s else None)

    def selected_backup(self) -> dict | None:
        """The backup this archive syncs from: the one picked in Settings,
        else the archive's own phone, else (new archive) the newest."""
        picked = self.backup_by_udid(self._backup_choice.get(self.user))
        if picked:
            return picked
        own = self.archive_backup()
        if own:
            return own
        s = self.summary()
        if self.archive_exists() and s.get("backup_udid"):
            return None        # its phone has no backup on this PC
        ready = self.complete_backups()
        return ready[0] if ready else None

    def can_read_backup(self) -> bool:
        b = self.selected_backup()
        return bool(b and b.get("complete")) and not self.sync_running \
            and not self.backup_running

    def choose_backup(self, udid: str | None):
        if udid:
            self._backup_choice[self.user] = udid
        self.render_all()

    def set_new_archive_name(self, text: str):
        name = text.strip().lower().replace(" ", "_")
        if name and name != self.user:
            self.user = name
            self._user_chosen = True
            self.render_all()

    def switch_archive(self, name: str):
        if self.chats.dirty() and QMessageBox.question(
                self, APP_TITLE, "Discard your unsaved chat changes?") \
                != QMessageBox.Yes:
            self.render_settings()
            return
        self.user = name
        self._user_chosen = True
        self.settings.setValue("last_archive", name)
        self.chats.load()
        if self.messages._loaded_for is not None:
            self.messages.load()
        self.render_all()
        self._maybe_autosync()

    def new_archive(self):
        dlg = NewArchiveDialog(self, self.archives())
        if dlg.exec() != QDialog.Accepted:
            return
        self.user = dlg.value()
        self._user_chosen = True
        self.home.name_edit.setText(self.user)
        self.home.app_combo.setCurrentIndex(
            self.home.app_combo.findData(dlg.app.currentData()))
        self.chats.load()
        if self.messages._loaded_for is not None:
            self.messages.load()
        self.render_all()
        self.go("home")

    # ---------- background helper ----------

    def run_bg(self, fn, on_done, on_progress=None, on_fail=None):
        """Run fn(progress) on a worker thread; the callbacks run on the UI
        thread, through a relay that lives there."""
        thread = QThread(self)
        worker = Worker(fn)
        worker.moveToThread(thread)
        relay = _Relay(self, thread, on_done, on_fail or self.show_error,
                       on_progress)
        thread.started.connect(worker.run)
        queued = Qt.QueuedConnection
        worker.done.connect(relay.done, queued)
        worker.failed.connect(relay.failed, queued)
        worker.progress.connect(relay.progress, queued)
        entry = (thread, worker, relay)
        self._threads.append(entry)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(relay.finished, queued)
        thread.start()

    _run_bg = run_bg      # the name older tests use

    def show_error(self, err):
        QMessageBox.critical(self, APP_TITLE, error_text(err))

    _show_error = show_error

    # ---------- state ----------

    def refresh_state(self, force: bool = False):
        """Rebuild the dashboard data in the background. Calls that arrive
        while one is running are folded into one more run."""
        if self._refreshing:
            self._refresh_again = True
            return
        if self.backup_running and not force:
            # Re-reading the backup folder mid-backup gains nothing and reads
            # files Apple's tool is rewriting; the backup's end refreshes.
            return
        self._refreshing = True
        self._last_refresh = time.monotonic()
        store, exports = self.store_root, self.exports_root

        def build(_p):
            return core.build_state(store, exports)

        def done(state):
            self._refreshing = False
            self._on_state(state)
            if self._refresh_again:
                self._refresh_again = False
                self.refresh_state()

        def failed(err):
            self._refreshing = False
            if force:
                self.show_error(err)
        self.run_bg(build, done, on_fail=failed)

    def _on_state(self, state: dict):
        self.state = state
        first = not self.state_loaded
        self.state_loaded = True
        users = self.archives()
        if not self.user or (not self._user_chosen and self.user not in users):
            saved = str(self.settings.value("last_archive", "") or "")
            self.user = (saved if saved in users
                         else state.get("default_user") or "")
        # Reload the chat list whenever the archive changed, also when the
        # Chats page isn't showing: "Review chats" for chats the daily task
        # found opened a list that didn't have them yet.
        stamp = self._catalog_stamp()
        if first or stamp != self._catalog_seen \
                or self.chats._loaded_for != self.user:
            self._catalog_seen = stamp
            self.chats.load()
            if self.messages._loaded_for is not None:   # opened at least once
                self.messages.load()
        self.render_all()
        self._watch_backups()
        self._maybe_autosync()
        self._sync_backed_up()
        self._maybe_autobackup()

    def _catalog_stamp(self) -> tuple:
        """What the Chats page's list depends on, as the summary sees it."""
        s = self.summary() or {}
        sel = s.get("selection") or {}
        return (self.user, s.get("last_sync_at"), s.get("chats"),
                s.get("messages"), sel.get("mode"), sel.get("pending"),
                sel.get("left_out"), (s.get("stash") or {}).get("chats"))

    def render_all(self):
        self.render_home()
        self.render_settings()
        self.render_sidebar()
        if hasattr(self.chats, "_render_all"):
            self.chats._render_all()

    # ---------- Home ----------

    def _hero_state(self) -> dict:
        s = self.summary() or {}
        exists = self.archive_exists()
        backups = self.state.get("backups", [])
        ready = self.complete_backups()
        sel = s.get("selection") or {}
        b = self.selected_backup()
        # `side` is the short version for the sidebar, shown in `tone`.
        if not self.state_loaded:
            return dict(glyph=G.SYNC, tone="accent", busy=True,
                        title="Looking for your iPhone backup…", text="",
                        side="Starting…")
        if self.sync_running:
            title = ("Building your archive…" if not exists else
                     "Re-reading your whole history…" if self.sync_full else
                     "Syncing…")
            elapsed = int(time.monotonic() - self.sync_started)
            text = self.sync_phase or "Starting…"
            if elapsed >= 5:
                text += f"  ({elapsed // 60}:{elapsed % 60:02d})"
            return dict(glyph=G.SYNC, tone="accent", busy=True, title=title,
                        text=text, side="Syncing…")
        if self.backup_running:
            stopping = self._backup_cancel.is_set()
            p = self._backup_box[0] or BackupProgress()
            elapsed = int(time.monotonic() - self.backup_started)
            n, steps = STEP.get(p.stage, 1), len(STEP)
            if stopping:
                text = "Stopping…"
            else:
                stage, detail = describe(p)
                # A clock where there's no estimate to show instead.
                clock = (f" · {elapsed // 60}:{elapsed % 60:02d}"
                         if p.stage in (WAITING, PREPARING) and p.eta is None
                         and elapsed >= 5 else "")
                text = f"Step {n} of {steps} · {stage}{clock}\n{detail}"
            return dict(glyph=G.PHONE, tone="accent", busy=True,
                        title="Backing up your iPhone", text=text,
                        fraction=None if stopping else p.fraction,
                        secondary=None if stopping else ("Stop",
                                                         "cancel_backup"),
                        side="Stopping the backup…" if stopping
                        else f"Backing up iPhone · step {n} of {steps}")
        if self.last_error:
            backup = self.last_error_action == "backup"
            return dict(glyph=G.ERROR, tone="error",
                        title="The iPhone backup didn't finish" if backup
                        else "The sync didn't finish", text=self.last_error,
                        primary=("Try again", "backup" if backup else "sync"),
                        secondary=("Settings", "settings"),
                        side="The last backup failed" if backup
                        else "The last sync failed")
        # With Apple's tool here, the app backs the phone up itself (ADR 0011).
        back_up = ("Back up my iPhone", "backup") if self.backup_tool else None
        if not ready:
            busy = [x for x in backups if not x.get("complete")]
            if exists and not busy:
                return dict(glyph=G.PHONE, tone="warn",
                            side="No backup on this PC",
                            title="No iPhone backup on this PC",
                            text=f"Your archive is safe: "
                                 f"{s.get('messages', 0):,} messages, last "
                                 f"synced {friendly(s.get('last_sync_at'))}. "
                                 + ("Plug in your iPhone and back it up from "
                                    "here: it asks for its passcode, then the "
                                    "new messages come in." if back_up else
                                    "To bring in newer messages, back up your "
                                    "iPhone in Apple Devices; WhatsApp Recall "
                                    "picks it up by itself."),
                            primary=back_up or ("Open Apple Devices", "apple"),
                            secondary=("How?", "backup_help"))
            if busy and all(stalled_backup(x) for x in busy):
                return dict(glyph=G.WARNING, tone="warn",
                            side="Last backup didn't finish",
                            title="Your last iPhone backup didn't finish",
                            text="It stopped part-way, so there's nothing new "
                                 "to bring in until your iPhone is backed up "
                                 "again. "
                                 + (f"Your archive is safe: "
                                    f"{s.get('messages', 0):,} messages. "
                                    if exists else "")
                                 + ("Plug your iPhone in and back it up from "
                                    "here." if back_up else
                                    "Back it up again in Apple Devices."),
                            primary=back_up or ("Open Apple Devices", "apple"),
                            secondary=("How?", "backup_help"))
            if busy:
                return dict(glyph=G.PHONE, tone="accent", busy=True,
                            side="iPhone backing up…",
                            title="Your iPhone is backing up…",
                            text="WhatsApp Recall picks the backup up by "
                                 "itself as soon as it's done.")
            if self.apple_installed is False:
                return dict(glyph=G.PHONE, tone="info",
                            title="Install Apple Devices",
                            text="WhatsApp Recall reads WhatsApp from your "
                                 "iPhone's backup on this PC. Apple's free "
                                 "Apple Devices app makes that backup.",
                            primary=("Get Apple Devices", "get_apple"),
                            secondary=("Check again", "refresh"))
            if back_up:
                return dict(glyph=G.PHONE, tone="info",
                            title="Back up your iPhone",
                            text="Connect your iPhone with a cable and unlock "
                                 "it, then back it up from here: your iPhone "
                                 "asks for its passcode. To encrypt the "
                                 "backup (recommended), tick “Encrypt local "
                                 "backup” in Apple Devices once, first.",
                            primary=back_up,
                            secondary=("How?", "backup_help"))
            return dict(glyph=G.PHONE, tone="info",
                        title="Back up your iPhone",
                        text="Connect your iPhone with a cable, open Apple "
                             "Devices and click Back Up Now. Tick “Encrypt "
                             "local backup” first. This page updates by "
                             "itself when the backup is done.",
                        primary=("Open Apple Devices", "apple"),
                        secondary=("How?", "backup_help"))
        if not exists:
            device = (b or ready[0]).get("device_name") or "your iPhone"
            when = friendly((b or ready[0]).get("last_backup_iso"))
            if self.home.wants_selected_mode():
                return dict(glyph=G.CHAT, tone="accent", setup=True,
                            title="Build your archive",
                            text=f"Choose the chats to bring in from "
                                 f"{device} (backed up {when}). Nothing "
                                 "else enters the archive.",
                            primary=("Choose chats…", "choose"))
            return dict(glyph=G.HISTORY, tone="accent", setup=True,
                        title="Build your archive",
                        text=f"Read WhatsApp from {device}, backed up "
                             f"{when}. WhatsApp Recall never connects to "
                             "WhatsApp. The first sync takes a few minutes.",
                        primary=("Build my archive", "sync"))
        if b is None and ready:
            other = ready[0]
            return dict(glyph=G.PHONE, tone="warn",
                        side="A different iPhone",
                        title="Is this your new iPhone?",
                        text=f"Your archive came from another iPhone, which "
                             f"has no backup on this PC. "
                             f"{other.get('device_name') or 'An iPhone'} was "
                             f"backed up {friendly(other.get('last_backup_iso'))}"
                             ". If it's yours, sync it into this archive.",
                        primary=(f"Use {other.get('device_name') or 'it'}",
                                 "use_other"),
                        secondary=("Settings", "settings"))
        if s.get("selection_problem"):
            return dict(glyph=G.WARNING, tone="warn",
                        side="Chat choices need saving",
                        title="Save your chat choices again",
                        text="The file that remembers which chats you keep "
                             "is missing or damaged, so syncing is paused "
                             "until you save them again on the Chats page.",
                        primary=("Open Chats", "chats"))
        if sel.get("mode") == MODE_SELECTED and sel.get("pending"):
            n = sel["pending"]
            return dict(glyph=G.CHAT, tone="warn",
                        side=f"{plural(n, 'chat')} waiting for you",
                        title=f"{n} new chat{'' if n == 1 else 's'} "
                              f"{'is' if n == 1 else 'are'} waiting",
                        text="They stay out of your archive until you "
                             "switch them on.",
                        primary=("Review chats", "review"))
        if s.get("stale"):
            return dict(glyph=G.SYNC, tone="accent",
                        side="New backup to sync",
                        title="New messages to bring in",
                        text=f"Your iPhone backed up "
                             f"{friendly((b or {}).get('last_backup_iso'))}, "
                             "after the last sync.",
                        primary=("Sync now", "sync"))
        text = (f"{s.get('messages', 0):,} messages across "
                f"{plural(s.get('chats', 0), 'chat')}. Last synced "
                f"{friendly(s.get('last_sync_at'))}.")
        tone, side = "ok", "Up to date"
        age = _days_since((b or {}).get("last_backup_iso"))
        if age is not None and age > STALE_BACKUP_DAYS:
            text += (f" Your iPhone last backed up {int(age)} days ago: "
                     + ("plug it in and back it up from here." if back_up
                        else "connect it to bring in newer messages."))
            tone, side = "warn", f"iPhone backup is {int(age)} days old"
        action = ("Back up & sync", "backup") if back_up else ("Sync now",
                                                               "sync")
        # The main button when there's something to gain: the backup is old,
        # or the phone is plugged in right now.
        main = bool(back_up) and (tone == "warn" or self.own_phone_connected())
        return dict(glyph=G.DONE if tone == "ok" else G.CLOCK, tone=tone,
                    title="You're up to date", text=text, side=side,
                    **{"primary" if main else "secondary": action})

    def render_home(self):
        h = self.home
        st = self._hero_state()
        self._hero = st
        h.badge.set(st["glyph"], st["tone"], st.get("busy", False))
        h.title.setText(st["title"])
        h.text.setText(st.get("text", ""))
        h.text.setVisible(bool(st.get("text")))
        h.progress.setVisible(self.sync_running or self.backup_running)
        # Determinate only when there's a real estimate; busy otherwise.
        fraction = st.get("fraction")
        if fraction is None:
            if h.progress.maximum():
                h.progress.setRange(0, 0)
        else:
            if h.progress.maximum() != 1000:
                h.progress.setRange(0, 1000)
            h.progress.setValue(int(fraction * 1000))
        h.details_btn.setVisible(self.sync_running or bool(
            h.log.toPlainText()))
        if not self.sync_running and not h.log.toPlainText():
            h.log.hide()
        h.result.setVisible(bool(self.last_result) and not self.sync_running
                            and not self.last_error)
        h.result.setText(self.last_result or "")
        for key, btn in (("primary", h.primary), ("secondary", h.secondary)):
            spec = st.get(key)
            btn.setVisible(bool(spec))
            if spec:
                btn.setText(spec[0])
        h.setup.setVisible(bool(st.get("setup")))
        if st.get("setup"):
            self._fill_setup()
        self._render_banners()
        self._render_glance()
        folder = core.data_folder(self.store_root, self.user) \
            if core.valid_user(self.user) else None
        h.claude.setVisible(core.CLAUDE_ENABLED and bool(folder)
                            and self.archive_exists())
        self._render_csv_card()
        h.glance.setVisible(self.archive_exists())
        h.glance_title.setVisible(self.archive_exists())
        if folder:
            h.path.set_full_text(str(folder))

    def _render_csv_card(self):
        """Home's CSV card: where the copy is, when it was last written and
        which chats are in it."""
        h = self.home
        s = self.summary() or {}
        h.csv.setVisible(self.archive_exists())
        if not self.archive_exists():
            h.csv_new.hide()
            return
        cc = s.get("csv_chats") or {}
        which = (f"{cc.get('included', 0):,} of {cc.get('total', 0):,} chats"
                 if cc.get("chosen") else "every chat")
        folder = s.get("csv_auto")
        file = core.auto_csv_dir(self.exports_root, self.user) \
            if folder else None
        busy = self.sync_running
        h.csv_path.setVisible(bool(file))
        h.csv_show.setVisible(bool(file and file.is_dir()))
        h.csv_chats.setEnabled(not busy)
        h.csv_folder.setEnabled(not busy)
        h.csv_folder.setText("Change folder…" if folder
                             else "Choose a folder…")
        if not file:
            h.csv_text.setText(
                "Keep a spreadsheet of your messages up to date by itself: "
                "pick a folder, Google Drive included, and it's rewritten "
                f"there after every sync, with {which}.")
        else:
            h.csv_path.set_full_text(str(file))
            try:
                written = datetime.datetime.fromtimestamp(
                    file.stat().st_mtime, datetime.timezone.utc).isoformat()
            except OSError:
                written = None
            h.csv_text.setText(
                (f"Updated {friendly(written)}" if written else
                 "Not written yet: the next sync writes it")
                + f" · {which} · rewritten after every sync.")
        new = cc.get("new", 0)
        if new:
            h.csv_new.show_message(
                "info",
                f"{plural(new, 'new chat')} "
                f"{'is' if new == 1 else 'are'}n't in your CSV copy yet",
                "They stay out of it until you say they go in.",
                [("Choose", lambda: self.choose_csv_chats(only_new=True))])
        else:
            h.csv_new.hide()

    def _fill_setup(self):
        h = self.home
        if not h.name_edit.hasFocus():
            h.name_edit.setText(self.user)
        ready = self.complete_backups()
        key = tuple((b.get("udid"), b.get("last_backup_iso")) for b in ready)
        if key != self._setup_backups:
            self._setup_backups = key
            h.backup_combo.blockSignals(True)
            h.backup_combo.clear()
            for b in ready:
                h.backup_combo.addItem(self._backup_label(b), b)
            h.backup_combo.blockSignals(False)
        b = self.selected_backup()
        if b:
            for i in range(h.backup_combo.count()):
                if (h.backup_combo.itemData(i) or {}).get("udid") == \
                        b.get("udid"):
                    h.backup_combo.blockSignals(True)
                    h.backup_combo.setCurrentIndex(i)
                    h.backup_combo.blockSignals(False)
        h.backup_combo.setVisible(len(ready) > 1)
        h.backup_title.setVisible(len(ready) > 1)

    @staticmethod
    def _backup_label(b: dict) -> str:
        lock = "encrypted" if b.get("encrypted") else "not encrypted"
        return (f"{b.get('device_name') or 'iPhone'} · "
                f"{friendly(b.get('last_backup_iso'))} · {lock}")

    def _render_banners(self):
        h = self.home
        problem = self._health_problem()
        if problem:
            h.health.show_message("error", "Automatic sync isn't working",
                                  problem,
                                  [("Open Settings",
                                    lambda: self.go("settings"))])
        else:
            h.health.hide()
        b = self.selected_backup()
        unenc = bool(b and b.get("complete") and not b.get("encrypted"))
        if unenc:
            h.encrypt.show_message(
                "warn", "Your iPhone backup isn't encrypted",
                "Everything on your phone (all of WhatsApp, photos, "
                "messages) sits readable on this PC and in anything that "
                "backs the PC up. Turn on encryption in Apple Devices.",
                [("How", self.show_encrypt_help)])
        else:
            h.encrypt.hide()
        h.new_phone.hide()
        own = self.archive_backup()
        if own and self.archive_exists():
            newer = [x for x in self.complete_backups()
                     if x.get("udid") != own.get("udid")
                     and (x.get("last_backup_iso") or "")
                     > (own.get("last_backup_iso") or "")]
            dismissed = set(str(self.settings.value("dismissed_devices", "")
                                or "").split(","))
            newer = [x for x in newer if x.get("udid") not in dismissed]
            if newer:
                x = newer[0]
                h.new_phone.show_message(
                    "info", "Got a new iPhone?",
                    f"There's a newer backup from "
                    f"{x.get('device_name') or 'another iPhone'} "
                    f"({friendly(x.get('last_backup_iso'))}). If it's your "
                    "new phone, switch this archive to it.",
                    [("Switch", lambda u=x.get("udid"): self._use_device(u)),
                     ("Not mine", lambda u=x.get("udid"):
                      self._dismiss_device(u))])

    def _use_device(self, udid: str):
        b = self.backup_by_udid(udid)
        if b:
            self.start_sync(backup=b)

    def _dismiss_device(self, udid: str):
        prev = str(self.settings.value("dismissed_devices", "") or "")
        self.settings.setValue("dismissed_devices",
                               ",".join(x for x in {*prev.split(","), udid}
                                        if x))
        self.render_home()

    def _render_glance(self):
        h = self.home
        s = self.summary() or {}
        b = self.selected_backup()
        if b:
            lock = "encrypted" if b.get("encrypted") else "not encrypted"
            age = _days_since(b.get("last_backup_iso"))
            h.row_backup.set_detail(
                f"{b.get('device_name') or 'iPhone'} · backed up "
                f"{friendly(b.get('last_backup_iso'))} · {lock}"
                + (" · plugged in" if self.own_phone_connected() else ""),
                "warn" if not b.get("encrypted") or (
                    age is not None and age > STALE_BACKUP_DAYS) else "ok")
        else:
            h.row_backup.set_detail("No backup of this archive's iPhone on "
                                    "this PC", "warn")
        sched = s.get("schedule")
        daily = s.get("daily") or {}
        problem = self._health_problem()
        if problem:
            h.row_sync.set_detail(problem, "error")
        elif sched:
            last = (f"last ran {friendly(daily.get('finished_at'))}"
                    + (f", {daily.get('message')}" if daily.get("message")
                       else "")) if daily else "hasn't run yet"
            h.row_sync.set_detail(
                f"Every day at {self._sched_time_text(s)} · {last}", "ok")
        else:
            h.row_sync.set_detail("Off. Turn it on to sync every day without "
                                  "opening the app.", "warn")
        sel = s.get("selection") or {}
        if sel.get("mode") == MODE_SELECTED:
            text = (f"Only chats you choose · {s.get('chats', 0):,} in the "
                    "archive")
            if sel.get("pending"):
                text += f" · {sel['pending']} waiting"
            h.row_chats.set_detail(text, "warn" if sel.get("pending")
                                   else None)
        else:
            n = sel.get("left_out", 0)
            h.row_chats.set_detail(
                "All chats, new ones included" + (
                    f", except {plural(n, 'chat')} you switched off" if n
                    else ""))
        self.nav["chats"].set_badge(
            "dot" if self.chats.dirty() else self._chats_badge())

    def _sched_qtime(self, s: dict) -> QTime | None:
        """The daily sync's time: what was set here, else read back from
        the task's next run ("10/21/2026 9:00:00 PM", any locale)."""
        saved = str(self.settings.value(f"schedule_time/{self.user}", "")
                    or "")
        t = QTime.fromString(saved, "HH:mm")
        if t.isValid():
            return t
        nxt = ((s.get("schedule") or {}).get("next_run") or "").upper()
        m = re.search(r"(\d{1,2}):(\d{2})", nxt)
        if not m:
            return None
        hour = int(m.group(1)) % 24
        if "PM" in nxt and hour < 12:
            hour += 12
        elif "AM" in nxt and hour == 12:
            hour = 0
        return QTime(hour, int(m.group(2)))

    def _sched_time_text(self, s: dict) -> str:
        t = self._sched_qtime(s)
        return (t or self.settings_page.sched_time.time()).toString("h:mm AP")

    def hero_action(self, which: str):
        spec = self._hero.get(which)
        if not spec:
            return
        kind = spec[1]
        if kind == "sync":
            self.start_sync()
        elif kind == "settings":
            self.go("settings")
        elif kind == "refresh":
            self._probe_apple_devices()
            self.refresh_state(force=True)
        elif kind == "get_apple":
            QDesktopServices.openUrl(QUrl(APPLE_DEVICES_STORE))
        elif kind == "apple":
            self.open_apple_devices()
        elif kind == "backup_help":
            self.show_backup_help()
        elif kind == "choose":
            self.chats.set_mode(MODE_SELECTED)
            self.go("chats")
        elif kind == "review":
            self.go("chats")
            self.chats.set_filter("waiting")
        elif kind == "chats":
            self.go("chats")
        elif kind == "backup":
            self.start_backup()
        elif kind == "cancel_backup":
            self.cancel_backup()
        elif kind == "use_other":
            ready = self.complete_backups()
            if ready:
                self.start_sync(backup=ready[0])

    def _health_problem(self) -> str | None:
        """Why automatic syncing isn't working, if it isn't."""
        summary = self.summary()
        if not summary:
            return None
        sched = summary.get("schedule") or {}
        daily = summary.get("daily") or {}
        code = sched.get("last_result")
        if code is not None and (code & 0xFFFFFFFF) in (0x80070002,
                                                        0x80070003):
            # Task Scheduler's own verdict, not our reading of a path that
            # schtasks may have mangled (non-ASCII user names).
            return ("The daily sync can't run: the program it starts is "
                    "missing. Antivirus may have removed it. Reinstall "
                    "WhatsApp Recall, then allowlist it in your antivirus.")
        if daily and not daily.get("ok"):
            return (f"The last automatic sync ({friendly(daily.get('finished_at'))}) "
                    f"failed: {daily.get('message')}")
        if code is not None and (code & 0xFFFFFFFF) not in _TASK_OK:
            return f"The daily sync task {sched.get('last_result_text')}."
        return None

    # ---------- sidebar ----------

    def _on_tick(self):
        """Every second of a sync or backup: the elapsed time, the backup's
        stage and its bar, on Home and in the sidebar."""
        self.render_home()
        self.render_sidebar()

    def render_sidebar(self):
        """Home's status in a line, in the same color, on every page."""
        s = self.summary() or {}
        st = self._hero or {}
        tone, text = st.get("tone"), st.get("side") or ""
        if self.state_loaded and not (self.sync_running or self.backup_running
                                      or self.last_error):
            if self._health_problem():
                tone, text = "error", "Automatic sync isn't working"
            elif not self.archive_exists():
                tone, text = None, "Not set up yet"
        self.side_dot.set({"ok": "ok_icon", "warn": "warn_icon",
                           "error": "err_icon",
                           "accent": "accent"}.get(tone, "faint"))
        if s.get("last_sync_at") and not self.sync_running:
            text += f"\nSynced {friendly(s.get('last_sync_at'))}"
        self.side_status.setText(text)

    # ---------- Settings ----------

    def render_settings(self):
        p = self.settings_page
        p._filling = True
        try:
            self._render_settings_backup(p)
            self._render_settings_schedule(p)
            self._render_settings_saved(p)
            self._render_settings_privacy(p)
            self._render_settings_archive(p)
        finally:
            p._filling = False

    def _render_settings_backup(self, p: SettingsPage):
        b = self.selected_backup()
        ready = self.complete_backups()
        key = tuple((x.get("udid"), x.get("last_backup_iso")) for x in ready)
        if key != self._filled_backups:
            self._filled_backups = key
            p.backup_pick.clear()
            for x in ready:
                p.backup_pick.addItem(self._backup_label(x), x)
        p.backup_pick.setVisible(len(ready) > 1)
        for i in range(p.backup_pick.count()):
            if b and (p.backup_pick.itemData(i) or {}).get("udid") == \
                    b.get("udid"):
                p.backup_pick.setCurrentIndex(i)
        if b:
            p.device_name.setText(b.get("device_name") or "iPhone")
            p.device_detail.setText(
                f"{b.get('product_name') or 'iPhone'} · backed up "
                f"{friendly(b.get('last_backup_iso'))}")
        else:
            p.device_name.setText("No backup found")
            p.device_detail.setText(
                "Back up your iPhone with Apple Devices; it shows up here "
                "by itself.")
        s = self.summary() or {}
        udid = s.get("backup_udid") if self.archive_exists() else None
        if b and udid and b.get("udid") != udid:
            orig = self.backup_by_udid(udid)
            p.device_warning.show_message(
                "warn", "This backup is from a different iPhone",
                f"The archive was built from "
                f"{(orig or {}).get('device_name') or 'another iPhone'}. "
                "Syncing this one merges that phone's chats into it. Only do "
                "that if it's your new phone.")
        else:
            p.device_warning.hide()
        p.enc_ok.setVisible(bool(b and b.get("encrypted")))
        if b and b.get("encrypted"):
            p.encryption.hide()
        elif b:
            p.encryption.show_message(
                "warn", "Not encrypted",
                "Your whole phone sits readable on this PC. Turn on “Encrypt "
                "local backup” in Apple Devices.",
                [("How", self.show_encrypt_help)])
        else:
            p.encryption.hide()
        enc = bool(b and b.get("encrypted"))
        p.pw_row.setVisible(enc)
        if enc:
            saved = core.valid_user(self.user) and \
                core.has_saved_password(self.user)
            p.pw_state.setText(
                "Saved in Windows Credential Manager, so automatic sync can "
                "run on its own." if saved else
                "Not saved. You're asked for it when you sync, and the daily "
                "sync can't run.")
            p.pw_save.setText("Change…" if saved else "Save password…")
            p.pw_forget.setVisible(bool(saved))
        p.backup_row.setVisible(bool(self.backup_tool))
        p.auto_backup.setChecked(self.auto_backup_enabled())
        p.backup_now.setEnabled(not (self.backup_running or self.sync_running))

    def _render_settings_schedule(self, p: SettingsPage):
        s = self.summary() or {}
        info = s.get("schedule")
        daily = s.get("daily") or {}
        p.sched_toggle.setChecked(bool(info))
        p.sched_toggle.setEnabled(self.archive_exists())
        if info:
            t = self._sched_qtime(s)
            if t is not None and not p._time_timer.isActive():
                p.sched_time.setTime(t)
            parts = [f"Next sync {_task_time(info.get('next_run'))}."]
            if daily:
                parts.append(
                    f"Last automatic sync {friendly(daily.get('finished_at'))}"
                    f": {'OK' if daily.get('ok') else 'failed'}"
                    f" ({daily.get('message')}).")
            elif info.get("last_result") is not None:
                parts.append(f"Last run {_task_time(info.get('last_run'))} "
                             f"({info.get('last_result_text')}).")
            p.sched_status.setText(" ".join(parts))
        elif not self.archive_exists():
            p.sched_status.setText("Build your archive first; then it can "
                                   "sync every day by itself.")
        else:
            p.sched_status.setText("Off. Your archive only updates when the "
                                   "app is open.")
        problem = self._health_problem()
        if problem:
            p.sched_warning.show_message("error", "Not working", problem)
        else:
            p.sched_warning.hide()

    def _render_settings_saved(self, p: SettingsPage):
        folder = core.data_folder(self.store_root, self.user) \
            if core.valid_user(self.user) else None
        target = folder or (self.store_root / "users" / self.user
                            if core.valid_user(self.user) else None)
        p.folder_path.set_full_text(str(target) if target else "—")
        p.folder_note.setText(
            f"Settings, undo copies and logs live next to it in "
            f"{self.store_root.parent}. Nothing here syncs to the cloud."
            if folder else
            "Created by your first sync.")
        copies = core.csv_copies(self.exports_root, self.user) \
            if core.valid_user(self.user) else []
        if copies:
            p.csv_state.setText("Saved copies: " + ", ".join(
                str(c) for c in copies[:3]) + (
                f" and {len(copies) - 3} more" if len(copies) > 3 else ""))
        else:
            p.csv_state.setText("No CSV copy on this PC.")
        p.csv_show.setVisible(bool(copies))
        p.csv_delete.setVisible(bool(copies))
        p.csv_save.setEnabled(self.archive_exists() and not self.sync_running)
        auto = core.auto_csv(self.exports_root, self.user)             if core.valid_user(self.user) else None
        p.csv_auto_toggle.setChecked(bool(auto))
        p.csv_auto_toggle.setEnabled(core.valid_user(self.user)
                                     and not self.sync_running)
        p.csv_auto_change.setVisible(bool(auto))
        p.csv_auto_change.setEnabled(not self.sync_running)
        p.csv_auto_state.setText(
            f"On: rewritten in {auto} after every sync, the daily one "
            "included. One file, replaced each time." if auto else
            "Off. Turn it on and pick a folder, Google Drive included, and "
            "the copy there stays up to date by itself.")
        cc = (self.summary() or {}).get("csv_chats") or {}
        if not cc.get("chosen"):
            text = "Every chat goes in. Choose chats to keep some out."
        else:
            text = (f"{cc.get('included', 0):,} of {cc.get('total', 0):,} "
                    "chats go in. ")
            if cc.get("include_new"):
                text += "New chats go in by themselves."
            elif cc.get("new"):
                text += (f"{plural(cc['new'], 'new chat')} "
                         f"{'is' if cc['new'] == 1 else 'are'} waiting for "
                         "your answer.")
            else:
                text += "You're asked about new chats."
        p.csv_chats_state.setText(text + " Your archive keeps every chat "
                                  "either way.")
        p.csv_chats_btn.setEnabled(self.archive_exists()
                                   and not self.sync_running)

    def _render_settings_privacy(self, p: SettingsPage):
        st = (self.summary() or {}).get("stash") or {}
        n = st.get("chats", 0)
        if not n:
            p.stash_state.setText(
                f"When you switch a chat off, an undo copy is kept for "
                f"{STASH_DAYS} days (outside your archive folder), so "
                "switching it back on restores everything. None are kept "
                "right now.")
            p.stash_delete.hide()
            return
        due = ""
        if st.get("next_expiry"):
            d = datetime.date.fromtimestamp(st["next_expiry"])
            due = f" The next one is deleted on {d.strftime('%b')} {d.day}."
        p.stash_state.setText(
            f"Undo copies of {plural(n, 'chat')} "
            f"({st.get('messages', 0):,} messages) are kept outside your "
            f"archive folder, each for {STASH_DAYS} days after you "
            f"switched it off.{due} Delete them now if you don't want to "
            "wait.")
        p.stash_delete.show()

    def _render_settings_archive(self, p: SettingsPage):
        s = self.summary() or {}
        exists = self.archive_exists()
        names = self.archives()
        p.archive_pick.blockSignals(True)
        p.archive_pick.clear()
        for name in names:
            p.archive_pick.addItem(name, name)
        if self.user and self.user not in names:
            p.archive_pick.addItem(f"{self.user} (new)", self.user)
        i = p.archive_pick.findData(self.user)
        p.archive_pick.setCurrentIndex(max(0, i))
        p.archive_pick.blockSignals(False)
        p.archive_pick.setVisible(len(names) + (0 if exists else 1) > 1)
        p.archive_name.setText(f"Archive: {self.user or '—'}")
        app = APP_LABELS.get(s.get("source_app") or APP_WHATSAPP)
        detail = (f"{app} · {s.get('messages', 0):,} messages in "
                  f"{plural(s.get('chats', 0), 'chat')}")
        if s.get("other_messages"):
            detail += (f", plus {s['other_messages']:,} from status updates "
                       "and channels")
        p.archive_detail.setText(
            detail if exists else "Not built yet. Build it on the Home page.")
        p.rescan.setEnabled(exists and not self.sync_running)

    # ---------- sync ----------

    def ask_password(self, title: str, message: str,
                     error: str | None = None, verify=None):
        """(password, remember) or None if cancelled."""
        dlg = PasswordDialog(self, title, message, error=error,
                             verify=verify, run_bg=self.run_bg)
        if dlg.exec() != QDialog.Accepted:
            return None
        return dlg.password(), dlg.remember.isChecked()

    def start_sync(self, full: bool = False, backup: dict | None = None,
                   auto: bool = False, error: str | None = None) -> bool:
        """Sync this archive now. Asks for the backup password only if the
        backup is encrypted and none is saved, or (`error`) when the last
        try's password didn't work; `error` also skips the confirmations
        already answered for that try."""
        if self.sync_running or self.backup_running:
            return False       # never read a backup Apple is still writing
        b = backup or self.selected_backup()
        if not b or not b.get("complete"):
            if not auto:
                QMessageBox.information(
                    self, APP_TITLE, "There's no finished iPhone backup to "
                    "read yet. Back up your iPhone with Apple Devices first.")
            return False
        user = self.user
        if not core.valid_user(user):
            if not auto:
                QMessageBox.warning(
                    self, APP_TITLE, "Give the archive a simple name "
                    "(letters, digits, underscore) under More options.")
            return False
        summary = self.summary_for(user)
        exists = bool(summary and summary.get("store_exists"))
        if not auto and error is None:
            # Guard against a typo silently spawning a second archive.
            existing = core.list_users(self.store_root)
            if existing and user not in existing:
                resp = QMessageBox.question(
                    self, APP_TITLE,
                    f"This creates a NEW archive named “{user}”.\n\n"
                    f"You already have: {', '.join(existing)}.\n\n"
                    "To update an existing one, cancel and pick it in "
                    f"Settings instead. Create “{user}”?")
                if resp != QMessageBox.Yes:
                    return False
            # Guard against merging another person's phone into this archive.
            udid = summary.get("backup_udid") if exists else None
            if udid and b.get("udid") != udid:
                orig = self.backup_by_udid(udid)
                resp = QMessageBox.question(
                    self, APP_TITLE,
                    f"The archive “{user}” was built from "
                    f"{(orig or {}).get('device_name') or 'another device'}, "
                    "but this backup is from "
                    f"{b.get('device_name') or 'a different device'}.\n\n"
                    "Syncing merges that phone's WhatsApp into this "
                    "archive. Only continue if it's YOUR new phone.\n\n"
                    "Continue?")
                if resp != QMessageBox.Yes:
                    return False
        password, remember = None, False
        if b.get("encrypted") and (error is not None
                                   or not core.has_saved_password(user)):
            if auto:
                return False
            got = self.ask_password(
                "Enter your backup password",
                "Your iPhone backup is encrypted. Enter the password you "
                "chose when you turned on encryption in Apple Devices (or "
                "iTunes).", error=error)
            if not got:
                return False
            password, remember = got
        app = None if exists else self.home.selected_app()
        if not exists and self.home.wants_selected_mode() and not auto:
            core.apply_selection(self.store_root, user, mode=MODE_SELECTED)
        self._begin_sync(user, b, password, remember, full, auto, app)
        return True

    def _begin_sync(self, user, b, password, remember, full, auto, app):
        self.settings.setValue("last_archive", user)
        if same_device(b.get("udid"), self._sync_after_backup):
            self._sync_after_backup = None   # this is that backup's sync
        self.sync_running = True
        self.sync_auto = auto
        self.sync_full = full
        self.sync_phase = ""
        self.sync_started = time.monotonic()
        self.last_error = None
        self.last_result = None
        self.home.log.clear()
        self.home.log.appendPlainText(
            "Auto-syncing the new backup…" if auto else "Starting…")
        self._tick.start()
        self.render_all()
        store, exports, path = self.store_root, self.exports_root, b["path"]

        def job(progress):
            return core.sync_archive(store, exports, user, path, password,
                                     full, progress, remember=remember,
                                     app=app)

        def failed(err):
            self._end_sync()
            self._log(f"Failed: {error_text(err)}")
            self.last_error = error_text(err)
            self.last_error_action = "sync"
            if is_password_error(err) and not auto:
                hint = ("That password didn't work. It's the one you set "
                        "for encrypted backups, not your phone's passcode."
                        if password else
                        "The saved password didn't work (it may have "
                        "changed). Enter the current one."
                        if core.has_saved_password(user) else None)
                self.render_all()
                if self.start_sync(full=full, backup=b,
                                   error=hint or error_text(err)):
                    return
            self.render_all()
        self.run_bg(job, self._on_sync_done, on_progress=self._on_progress,
                    on_fail=failed)

    def _end_sync(self):
        self.sync_running = False
        self._tick.stop()

    def _on_progress(self, msg: str):
        self._log(msg)
        self.sync_phase = _friendly_phase(msg)
        self.render_home()

    def _log(self, msg: str):
        self.home.log.appendPlainText(msg)

    def _on_sync_done(self, result: dict):
        self._end_sync()
        s = result.get("sync", {})
        if s.get("full_sync"):
            text = (f"✓ Your whole history is in: "
                    f"{s.get('store_message_count', 0):,} messages.")
        else:
            n = s.get("messages_upserted", 0)
            text = (f"✓ {n:,} new message{'' if n == 1 else 's'}"
                    if n else "✓ Nothing new since the last sync")
            top = [f"{name} +{k:,}" for name, k in
                   (s.get("updated_chats") or [])[:3]]
            if n and top:
                text += " · " + ", ".join(top)
            text += "."
        extra = []
        if s.get("purged_chats"):
            extra.append(f"Removed {plural(s['purged_chats'], 'left-out chat')}.")
        if s.get("restored_messages"):
            extra.append(f"Restored {s['restored_messages']:,} messages from "
                         "the undo copy.")
        if result.get("csv_locked"):
            extra.append(CSV_LOCKED_NOTE)
        if result.get("csv_auto"):
            extra.append("CSV copy updated.")
        elif result.get("csv_auto_error"):
            extra.append(f"The CSV copy wasn't updated: "
                         f"{result['csv_auto_error']}.")
        if s.get("wal_note"):
            extra.append(f"Note: {s['wal_note']}.")
        self.last_result = " ".join([text] + extra)
        self.refresh_state()
        self.chats.load()
        QTimer.singleShot(0, self._maybe_ask_csv_chats)

    def _maybe_autosync(self):
        """Once per backup: if this archive's OWN device has a newer backup,
        sync it automatically. It matches by device (UDID), never "whatever
        backup is first in the list", so another person's phone backed up on
        this PC can't be merged in. Encrypted backups qualify once their
        password is saved."""
        if self.sync_running or self.backup_running:
            return
        if os.environ.get("WHATSAPP_RECALL_NO_AUTOSYNC"):
            return  # opt-out (testing / a first look at the UI)
        user = self.user
        summary = self.summary_for(user)
        if not summary or not summary.get("store_exists") \
                or not summary.get("stale") \
                or summary.get("selection_problem"):
            return
        b = self.archive_backup()
        if not b or not b.get("complete"):
            return
        if b.get("encrypted") and not core.has_saved_password(user):
            return
        key = f"{user}::{b.get('udid')}::{b.get('last_backup_iso')}"
        if key in self._autosynced:
            return
        self._autosynced.add(key)
        self.start_sync(full=False, backup=b, auto=True)

    def rescan(self):
        if QMessageBox.question(
                self, APP_TITLE,
                "Re-read every message in the backup? Existing messages are "
                "updated in place, nothing is duplicated, and history the "
                "phone no longer has stays. It takes a few minutes.") \
                != QMessageBox.Yes:
            return
        self.go("home")
        self.start_sync(full=True)

    # ---------- backing up the iPhone (ADR 0011) ----------

    def auto_backup_enabled(self) -> bool:
        return bool(self.settings.value("auto_backup", True, type=bool))

    def _own_udid(self) -> str | None:
        s = self.summary() or {}
        return s.get("backup_udid") if self.archive_exists() else None

    def own_phone_connected(self) -> bool:
        mine = self._own_udid()
        return any(same_device(u, mine) for u in self.connected)

    def _backup_target(self) -> str | None:
        """This archive's phone; before the first sync, the one plugged in."""
        mine = self._own_udid()
        if mine:
            return mine
        return next(iter(self.connected)) if len(self.connected) == 1 \
            else None

    def _check_devices(self):
        """Which iPhones are plugged in now (a device came or went)."""
        now = connected_iphones()
        # A phone that was unplugged gets backed up again when it returns.
        self._autobackup_done = {
            u for u in self._autobackup_done
            if any(same_device(u, k) for k in now)}
        if now != self.connected:
            self.connected = now
            self.render_all()
        self._maybe_autobackup()

    def _maybe_autobackup(self):
        """Back this archive's phone up when it's plugged in, once per
        plug-in, unless that's switched off in Settings or it was backed up
        within the last hour. Never another phone (ADR 0011)."""
        mine = self._own_udid()
        if not (mine and self.state_loaded and self.backup_tool
                and self.auto_backup_enabled()) \
                or self.backup_running or self.sync_running \
                or not self.own_phone_connected() \
                or any(same_device(u, mine) for u in self._autobackup_done):
            return
        self._autobackup_done.add(mine)
        if self._backup_ended and \
                time.monotonic() - self._backup_ended < AUTO_BACKUP_COOLDOWN_S:
            return
        # The state may not show a backup that has only just finished, so
        # what this window saw finish counts too.
        ages = [_days_since((self.backup_by_udid(mine) or {}).get(
            "last_backup_iso"))]
        ages += [(time.time() - t) / 86400 for u, t in
                 self._backed_up_at.items() if same_device(u, mine)]
        ages = [a for a in ages if a is not None]
        if ages and min(ages) * 24 < AUTO_BACKUP_MIN_HOURS:
            return
        self.start_backup(udid=mine, auto=True)

    def start_backup(self, udid: str | None = None,
                     auto: bool = False) -> bool:
        """Back the iPhone up with Apple's own tool, then sync the backup.
        The phone asks for its passcode first (iOS 16.1+)."""
        if self.backup_running or self.sync_running:
            return False
        if not self.backup_tool:
            if not auto:
                QMessageBox.information(
                    self, APP_TITLE, "Apple's backup tool wasn't found. "
                    "Install Apple Devices from the Microsoft Store (free), "
                    "then try again.")
            return False
        udid = udid or self._backup_target()
        if not udid:
            if not auto:
                QMessageBox.information(
                    self, APP_TITLE,
                    "Leave just your iPhone plugged in, then try again."
                    if len(self.connected) > 1 else
                    "Connect your iPhone with its cable and unlock it, then "
                    "try again.")
            return False
        self.backup_running = True
        self.backup_target = udid
        self.backup_started = time.monotonic()
        self._backup_cancel.clear()
        self._sync_after_backup = udid
        self.last_error = None
        self.last_result = None
        self._tick.start()
        box = self._backup_box = [None]
        log.info("backup start (%s): ...%s",
                 "automatic" if auto else "by hand", udid[-6:])
        self.render_all()
        store, tool, cancel = (self.store_root, self.backup_tool,
                               self._backup_cancel)

        def job(_p):
            # The worker only swaps the box's item; the 1-second tick reads it.
            return core.backup_iphone(
                store, udid, progress=lambda p: box.__setitem__(0, p),
                cancelled=cancel.is_set, tool=tool)
        self.run_bg(job, self._on_backup_done,
                    on_fail=self._on_backup_failed)
        return True

    def cancel_backup(self):
        if self.backup_running:
            self._backup_cancel.set()
            self.render_home()

    def _end_backup(self):
        self.backup_running = False
        self._backup_ended = time.monotonic()
        if not self.sync_running:
            self._tick.stop()

    def _on_backup_done(self, result: dict):
        self._end_backup()
        udid = result.get("udid") or self.backup_target
        if udid:
            self._backed_up_at[udid] = time.time()
        s = int(result.get("seconds", 0))
        log.info("backup ok: ...%s in %d s %s", (udid or "")[-6:], s,
                 result.get("timing") or "")
        self.last_result = (f"✓ iPhone backed up ({s // 60}:{s % 60:02d}). "
                            "Bringing in the new messages…")
        self.render_all()
        self.refresh_state()      # the new backup appears, then it's synced

    def _on_backup_failed(self, err):
        self._end_backup()
        self._sync_after_backup = None
        if isinstance(err, BackupCancelled):
            log.info("backup stopped by the user")
            self.last_result = ("Backup stopped. Back up again any time to "
                                "finish it.")
        else:
            log.warning("backup failed: %s", error_text(err))
            self.last_error = error_text(err)
            self.last_error_action = "backup"
        self.render_all()
        self.refresh_state()

    def _sync_backed_up(self):
        """Sync a backup made here, once Apple has marked it finished."""
        udid = self._sync_after_backup
        if not udid or self.backup_running or self.sync_running:
            return
        b = next((x for x in self.complete_backups()
                  if same_device(x.get("udid"), udid)), None)
        if b is None:
            return      # not finished yet: the folder watcher brings news
        self._sync_after_backup = None
        if not self.archive_exists() and self.home.wants_selected_mode():
            return      # first the chats to bring in (Home: Choose chats…)
        self.start_sync(backup=b)

    def nativeEvent(self, event_type, message):   # noqa: N802
        """A device came or went (WM_DEVICECHANGE): look for iPhones once
        Windows has settled."""
        if sys.platform == "win32":
            try:
                if wintypes.MSG.from_address(int(message)).message == \
                        WM_DEVICECHANGE:
                    self._device_debounce.start()
            except (TypeError, ValueError, OSError):
                pass
        return super().nativeEvent(event_type, message)

    # ---------- chats: peek and save ----------

    def should_auto_peek(self) -> bool:
        """Before the first sync in "only chats I choose" mode, the chat list
        can only come from the backup: read it straight away."""
        return (self.state_loaded and not self.archive_exists()
                and self.chats.mode == MODE_SELECTED
                and self.chats.peek is None and not self.chats.peeking
                and self.can_read_backup())

    def peek_chats(self, done, failed, error: str | None = None) -> bool:
        """Read the chat list from the backup in the background; `done`
        gets the chats. Asks for the password like start_sync. False (after
        calling `failed`) if it didn't start."""
        user = self.user
        b = self.selected_backup()
        if not b or not core.valid_user(user):
            failed()
            return False
        password, remember = None, False
        if b.get("encrypted") and (error is not None
                                   or not core.has_saved_password(user)):
            got = self.ask_password(
                "Read your chat list",
                "To list your chats, WhatsApp Recall reads your encrypted "
                "iPhone backup. Enter its password.", error=error)
            if not got:
                failed()
                return False
            password, remember = got
        app = None if self.archive_exists() else self.home.selected_app()
        store, path = self.store_root, b["path"]

        def job(_p):
            return core.peek_chats(store, user, path, password, app)

        def ok(data):
            if remember and password:
                core.remember_backup_password(user, password)
                self.render_settings()
            done(data.get("chats", []))

        def fail(err):
            if is_password_error(err):
                if self.peek_chats(done, failed, error="That password didn't "
                                   "work. Try again."):
                    return
                failed()
                return
            failed()
            self.show_error(err)
        self.run_bg(job, ok, on_fail=fail)
        return True

    def save_selection(self, mode: str, decisions: dict, preview: dict):
        user = self.user
        removed = preview.get("removed") or []
        other = preview.get("other_sessions") or {}
        exists = self.archive_exists()
        if exists and (removed or other.get("chats")):
            names = [c["name"] for c in removed[:3]]
            more = len(removed) - len(names)
            who = ", ".join(names) + (f" and {more} more" if more else "")
            parts = []
            if removed:
                parts.append(
                    f"{who} ({preview.get('removed_messages', 0):,} "
                    "messages) will be removed from your archive and wiped "
                    "from its file.")
            if other.get("chats"):
                parts.append(
                    f"Status updates, broadcast lists and channels "
                    f"({other['messages']:,} messages) are removed too: "
                    "“Only chats I choose” keeps chats only.")
            parts.append(f"An undo copy is kept outside the archive for "
                         f"{STASH_DAYS} days: switch a chat back on within "
                         "that time and everything comes back.")
            if not self.confirm_destructive(
                    f"Leave out {plural(len(removed), 'chat')}?" if removed
                    else "Switch to “Only chats I choose”?",
                    "\n\n".join(parts),
                    "Leave them out" if removed else "Switch"):
                return
        self.chats.save_btn.setEnabled(False)
        store, exports = self.store_root, self.exports_root
        running = self.sync_running

        def job(_p):
            return core.apply_selection(store, user, mode=mode,
                                        decisions=decisions,
                                        sync_running=running,
                                        exports_root=exports)

        def done(res):
            self.chats.save_btn.setEnabled(True)
            self.chats.saved()
            bits = []
            if res.get("purged"):
                bits.append(f"{plural(res['purged'], 'chat')} removed and "
                            "wiped from the archive.")
            if res.get("deferred"):
                bits.append("A sync is running; the chats you switched off "
                            "are removed as soon as it finishes.")
                self._retry_enforce(user)
            if res.get("csv_removed"):
                bits.append("The old CSV copy was deleted: it held them.")
            if res.get("csv_locked"):
                bits.append(CSV_LOCKED_NOTE)
            added = preview.get("added") or []
            if added and exists:
                bits.append(f"Bringing in {plural(len(added), 'chat')} "
                            "from your backup now.")
            self.chats.flash("ok", "Saved", " ".join(bits))
            self.refresh_state()
            if not exists:
                self.go("home")
                self.start_sync(full=True)
            elif added:
                self.start_sync()

        def failed(err):
            self.chats.save_btn.setEnabled(True)
            self.show_error(err)
        self.run_bg(job, done, on_fail=failed)

    def confirm_destructive(self, title: str, text: str, ok: str) -> bool:
        """A warning with the destructive button named for what it does,
        and Cancel as the default."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(APP_TITLE)
        box.setText(f"<b>{html.escape(title)}</b>")   # the body stays plain
        box.setInformativeText(text)
        go = box.addButton(ok, QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(QMessageBox.Cancel)
        box.exec()
        return box.clickedButton() is go

    def _retry_enforce(self, user: str, tries: int = 120):
        """A purge was deferred because another process (the daily task)
        holds the archive. That holder applies the selection before it lets
        go, and this covers the moment in between: try again every 5 s, for
        up to 10 minutes."""
        if tries <= 0:
            return

        def attempt():
            def done(r):
                if r.get("deferred"):
                    self._retry_enforce(user, tries - 1)
                elif r.get("purged"):
                    self.refresh_state()
                    self.chats.load()
            self.run_bg(lambda _p: core.enforce_selection(
                self.store_root, user, self.exports_root), done,
                on_fail=lambda _m: None)
        QTimer.singleShot(5000, attempt)

    def forget_excluded(self):
        if QMessageBox.question(
                self, APP_TITLE,
                "Permanently delete the undo copies of the chats you "
                "switched off? After this, switching one back on only brings "
                "back what your current backup still has.") \
                != QMessageBox.Yes:
            return
        removed = core.purge_recovery(self.store_root, self.user)
        QMessageBox.information(
            self, APP_TITLE, "Undo copies deleted." if removed
            else "There were none to delete.")
        self.refresh_state()
        self.chats.load()

    # ---------- password ----------

    def save_password(self):
        b = self.selected_backup()
        if not b or not b.get("encrypted"):
            return
        user, path = self.user, b["path"]
        got = self.ask_password(
            "Save your backup password",
            "WhatsApp Recall checks it against your backup, then keeps it in "
            "Windows Credential Manager so syncing never has to ask.",
            verify=lambda pw: core.check_backup_password(path, pw))
        if not got:
            return
        core.remember_backup_password(user, got[0])
        self.render_settings()
        self._maybe_autosync()

    def forget_password(self):
        if not core.valid_user(self.user):
            return
        removed = core.forget_backup_password(self.user)
        QMessageBox.information(
            self, APP_TITLE,
            "Saved backup password removed from Windows Credential Manager. "
            "Automatic sync can't read the encrypted backup until you save "
            "it again." if removed else "No saved password to remove.")
        self.render_all()

    # ---------- schedule ----------

    def set_schedule(self, on: bool, hhmm: str):
        user = self.user
        if on:
            b = self.archive_backup()
            problem = None
            if not self.archive_exists():
                problem = "Build your archive first."
            elif not b:
                problem = ("The backup this archive was built from isn't on "
                           "this PC. Back up your iPhone, then try again.")
            if problem:
                QMessageBox.warning(self, APP_TITLE, problem)
                self.render_settings()
                return
            if b.get("encrypted") and not core.has_saved_password(user):
                path = b["path"]
                got = self.ask_password(
                    "Save your backup password",
                    "The daily sync runs without you, so it needs your "
                    "backup password saved (in Windows Credential Manager).",
                    verify=lambda pw: core.check_backup_password(path, pw))
                if not got:
                    self.render_settings()
                    return
                core.remember_backup_password(user, got[0])
            path = b["path"]
            self.settings.setValue(f"schedule_time/{user}", hhmm)

            def job(_p):
                return core.schedule(user, path, hhmm)
        else:
            def job(_p):
                return core.unschedule_daily(user)

        def failed(err):
            QMessageBox.critical(self, APP_TITLE, error_text(err))
            self.refresh_state()
        self.run_bg(job, lambda _r: self.refresh_state(), on_fail=failed)

    # ---------- folders, CSV, plugin ----------

    def _data_folder(self) -> Path | None:
        return core.data_folder(self.store_root, self.user) \
            if core.valid_user(self.user) else None

    def open_data_folder(self):
        folder = self._data_folder()
        if not folder:
            QMessageBox.information(self, APP_TITLE,
                                    "No archive folder yet. Build your "
                                    "archive first.")
            return
        os.startfile(str(folder))  # noqa: S606 — opening our own folder

    def copy_data_path(self):
        folder = self._data_folder()
        if not folder:
            return
        QGuiApplication.clipboard().setText(str(folder))
        self._toast("Folder path copied.")

    def _toast(self, text: str):
        target = self.pages.currentWidget()
        if target is self.chats:
            self.chats.flash("ok", text)
        elif target is self.settings_page:
            self.settings_page.saved_banner.show_message(
                "ok", text, "", [("OK", self.settings_page.saved_banner.hide)])
        else:
            self.home.toast.show_message(
                "ok", text, "", [("OK", self.home.toast.hide)])
            QTimer.singleShot(6000, self.home.toast.hide)

    def export_csv(self):
        if not self.archive_exists():
            return
        default = downloads_dir() / (
            f"WhatsApp {self.user} {datetime.date.today().isoformat()}.csv")
        start = str(self.settings.value("csv_dir", "") or "")
        if start and Path(start).is_dir():
            default = Path(start) / default.name
        # Wherever the user likes, Google Drive included (ADR 0012).
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save a CSV copy", str(default), "CSV files (*.csv)")
        if not dest:
            return
        self.settings.setValue("csv_dir", str(Path(dest).parent))
        store, exports, user = self.store_root, self.exports_root, self.user
        self.settings_page.csv_save.setEnabled(False)

        def done(report):
            self.settings_page.csv_save.setEnabled(True)
            self.render_settings()
            path = report["export_file"]
            self.settings_page.saved_banner.show_message(
                "ok", "CSV copy saved",
                f"{report['messages']:,} messages to {path}. Delete it when "
                "you're done with it.",
                [("Show", lambda: self._reveal(path)),
                 ("OK", self.settings_page.saved_banner.hide)])

        def failed(err):
            self.settings_page.csv_save.setEnabled(True)
            self.show_error(err)
        self.run_bg(lambda _p: core.export_csv(store, exports, user, dest),
                    done, on_fail=failed)

    def choose_csv_folder(self):
        """Pick the folder a CSV copy is kept up to date in (ADR 0015)."""
        current = core.auto_csv(self.exports_root, self.user)
        start = str(current or self.settings.value("csv_dir", "")
                    or downloads_dir())
        folder = QFileDialog.getExistingDirectory(
            self, "Keep a CSV copy up to date in", start)
        if not folder:
            self.render_settings()      # the switch goes back to how it was
            return
        self.set_csv_folder(folder)

    def set_csv_folder(self, folder: str | None):
        store, exports, user = self.store_root, self.exports_root, self.user
        p = self.settings_page
        if folder is None:
            core.set_auto_csv(store, exports, user, None)
            self.render_settings()
            return
        self.settings.setValue("csv_dir", folder)
        p.csv_auto_toggle.setEnabled(False)
        p.csv_auto_change.setEnabled(False)

        def done(report):
            self.render_settings()
            if report is None:
                p.saved_banner.show_message(
                    "ok", "CSV copy after every sync: on",
                    f"It's written to {folder} after your first sync.",
                    [("OK", p.saved_banner.hide)])
                return
            path = report["export_file"]
            p.saved_banner.show_message(
                "ok", "CSV copy after every sync: on",
                f"Saved to {path} now, and rewritten there after every sync.",
                [("Show", lambda: self._reveal(path)),
                 ("OK", p.saved_banner.hide)])
            self.refresh_state(force=True)
            QTimer.singleShot(0, self._maybe_ask_csv_chats)

        def failed(err):
            self.render_settings()
            self.show_error(err)
        self.run_bg(lambda _p: core.set_auto_csv(store, exports, user, folder),
                    done, on_fail=failed)

    def show_auto_csv(self):
        file = core.auto_csv_dir(self.exports_root, self.user)
        if file and file.is_dir():
            self._reveal(str(file))

    def choose_csv_chats(self, only_new: bool = False):
        """Pick which chats go in CSV copies (ADR 0016). `only_new` asks
        about just the chats that turned up since the last choice. True
        once the user has answered the picker, chosen or closed."""
        if not self.archive_exists() or self.sync_running:
            return False
        store, exports, user = self.store_root, self.exports_root, self.user
        try:
            catalog = core.csv_chats(store, exports, user)
        except sqlite3.Error as e:
            self.show_error(e)
            return False
        only_new = only_new and bool(catalog["new"])
        dlg = CsvChatsDialog(self, catalog, only_new)
        # The app was in the background when a sync ended (2026-11-10: the
        # picker opened unseen behind Apple Devices): come to the front.
        self.showNormal()
        self.raise_()
        self.activateWindow()
        accepted = dlg.exec() == QDialog.Accepted
        # Only now: an app closed with the picker still open asks again.
        self._csv_new_asked = catalog["new"]
        if not accepted:
            return True
        chats, include_new = dlg.choice()
        n = len(chats) if chats is not None else catalog["total"]
        kept = sum(chats.values()) if chats is not None else n

        def done(res):
            self.refresh_state(force=True)
            if res.get("csv_auto_error"):
                self._toast("Saved, but the CSV copy wasn't updated: "
                            f"{res['csv_auto_error']}")
            elif res.get("csv_auto"):
                self._toast(f"CSV copy updated with {kept:,} of {n:,} "
                            "chats.")
            else:
                self._toast(f"Saved: {kept:,} of {n:,} chats go in your "
                            "CSV copies.")
        self.run_bg(lambda _p: core.choose_csv_chats(
            store, exports, user, chats, include_new), done)
        return True

    def _maybe_ask_csv_chats(self):
        """After a sync, or when the kept-up-to-date copy is switched on:
        ask which chats go in it the first time, and afterwards about chats
        that are new. Once each: Home keeps a reminder for the new ones."""
        if not self.archive_exists() or self.sync_running \
                or self.backup_running or not core.valid_user(self.user):
            return
        if not core.auto_csv(self.exports_root, self.user):
            return
        try:
            cc = core.csv_chats_summary(self.store_root, self.exports_root,
                                        self.user)
        except sqlite3.Error:
            return
        if not cc["chosen"]:
            if self.settings.value("csv_chats_asked", False, type=bool):
                return
            if self.choose_csv_chats():
                self.settings.setValue("csv_chats_asked", True)
        elif cc["new"] and cc["new"] != self._csv_new_asked:
            self.choose_csv_chats(only_new=True)

    @staticmethod
    def _reveal(path: str):
        subprocess.Popen(["explorer", "/select,", str(path)],
                         creationflags=getattr(subprocess,
                                               "CREATE_NO_WINDOW", 0))

    def show_csv(self):
        copies = core.csv_copies(self.exports_root, self.user)
        if copies:
            self._reveal(str(copies[0]))

    def delete_csv(self):
        copies = core.csv_copies(self.exports_root, self.user)
        if not copies or QMessageBox.question(
                self, APP_TITLE,
                f"Delete {plural(len(copies), 'CSV copy', 'CSV copies')} of "
                "your messages?") != QMessageBox.Yes:
            return
        res = core.delete_csv_copies(self.exports_root, self.user)
        if res is None:
            QMessageBox.warning(self, APP_TITLE, "Some copies couldn't be "
                                "deleted. Close them (Excel?) and try again.")
        self.render_settings()

    def save_plugin(self):
        default = downloads_dir() / "WhatsAppRecall-Plugin.zip"
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save the Claude plugin", str(default), "Zip files (*.zip)")
        if not dest:
            return
        try:
            core.write_plugin_zip(Path(dest))
        except (OSError, FileNotFoundError) as e:
            self.show_error(e)
            return
        self.settings_page.saved_banner.show_message(
            "ok", "Plugin saved",
            "In Claude Desktop: Customize → Plugins → upload this file. Then "
            "attach your archive folder to a project.",
            [("Show", lambda: self._reveal(dest)),
             ("OK", self.settings_page.saved_banner.hide)])

    # ---------- other apps ----------

    def _probe_apple_devices(self):
        """Which helper apps are here, and Apple's backup tool (both spawn
        PowerShell, so off the UI thread). Then look for a plugged-in
        iPhone: it may have been there before the app started."""
        def job(_p):
            return core.desktop_apps(), core.find_backup_tool()

        def done(result):
            apps, tool = result
            self.apple_installed = bool(apps.get("apple_devices"))
            self.claude_app_id = apps.get("claude")
            self.backup_tool = tool
            self.render_all()
            self._check_devices()
        self.run_bg(job, done, on_fail=lambda _e: None)

    def open_apple_devices(self):
        if not core.launch_start_app(core.APPLE_DEVICES_APP_ID):
            QDesktopServices.openUrl(QUrl(APPLE_DEVICES_STORE))

    def open_claude(self):
        if not (self.claude_app_id
                and core.launch_start_app(self.claude_app_id)):
            QDesktopServices.openUrl(QUrl(CLAUDE_DOWNLOAD))

    def show_encrypt_help(self):
        dlg = Dialog(self, "Encrypt your iPhone backup", G.LOCK)
        dlg.text(
            "<ol style='margin-left:-20px'>"
            "<li>Open <b>Apple Devices</b> and click your iPhone.</li>"
            "<li>Under <b>Backups</b>, tick <b>Encrypt local backup</b>.</li>"
            "<li>Choose a strong password and keep it in your password "
            "manager. Apple has no way to reset it.</li>"
            "<li>Click <b>Back Up Now</b>.</li></ol>"
            "Then come back here: WhatsApp Recall notices the new backup "
            "and asks for the password once.")
        a = dlg.add_button("Open Apple Devices", None)
        a.clicked.connect(self.open_apple_devices)
        dlg.add_button("Done", "primary", "accept")
        dlg.finish()
        dlg.exec()

    def show_backup_help(self):
        dlg = Dialog(self, "Back up your iPhone to this PC", G.PHONE)
        if self.backup_tool:
            dlg.text(
                "<ol style='margin-left:-20px'>"
                "<li>Connect your iPhone with a cable and unlock it. Tap "
                "<b>Trust</b> if it asks.</li>"
                "<li>Once, in <b>Apple Devices</b>: click your iPhone, choose "
                "<b>Back up all of the data on your iPhone to this "
                "computer</b> and tick <b>Encrypt local backup</b>.</li>"
                "<li>In WhatsApp Recall, click <b>Back up</b>, then enter your "
                "iPhone's passcode on the phone when it asks.</li></ol>"
                "From then on, plugging your iPhone in is enough: WhatsApp "
                "Recall backs it up and brings in the new messages. Apple "
                "Devices doesn't need to be open.")
            a = dlg.add_button("Open Apple Devices", None)
            a.clicked.connect(self.open_apple_devices)
            dlg.add_button("Done", "primary", "accept")
            dlg.finish()
            dlg.exec()
            return
        dlg.text(
            "<ol style='margin-left:-20px'>"
            "<li>Connect your iPhone with a cable and unlock it. Tap "
            "<b>Trust</b> if it asks.</li>"
            "<li>Open <b>Apple Devices</b> and click your iPhone.</li>"
            "<li>Choose <b>Back up all of the data on your iPhone to this "
            "computer</b> and tick <b>Encrypt local backup</b>.</li>"
            "<li>Click <b>Back Up Now</b>. It takes a while the first time."
            "</li></ol>"
            "WhatsApp Recall watches for the backup and starts by itself "
            "when it's done.")
        a = dlg.add_button("Open Apple Devices", None)
        a.clicked.connect(self.open_apple_devices)
        dlg.add_button("Done", "primary", "accept")
        dlg.finish()
        dlg.exec()

    def show_claude_help(self):
        dlg = Dialog(self, "Connect Claude to your archive", G.LINK,
                     width=520)
        dlg.text(
            "<ol style='margin-left:-20px'>"
            "<li><b>Add the plugin</b> (once): save it with the button "
            "below, then in Claude Desktop go to <b>Customize → Plugins</b> "
            "and upload the file.</li>"
            "<li><b>Attach your archive</b>: in a Claude project, add a "
            "folder and paste the path you copied from Home.</li>"
            "<li><b>Ask away</b>: “Who should I call back?”, “What did "
            "Avi say about the lease?”, “Find the address Sara sent me.”"
            "</li></ol>"
            "Claude reads only the folder you attach, which holds just the "
            "chats you keep, and only the rows a question needs.")
        copy = dlg.add_button("Copy folder path", None)
        copy.clicked.connect(self.copy_data_path)
        plug = dlg.add_button("Save the plugin…", None)
        plug.clicked.connect(self.save_plugin)
        dlg.add_button("Done", "primary", "accept")
        dlg.finish()
        dlg.exec()

    # ---------- watching for new backups ----------

    def _start_watchers(self):
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._backup_folder_changed)
        self._watcher.fileChanged.connect(self._backup_folder_changed)
        # Plugging a phone in sends a burst of device changes: act once.
        self._device_debounce = QTimer(self)
        self._device_debounce.setSingleShot(True)
        self._device_debounce.setInterval(1500)
        self._device_debounce.timeout.connect(self._check_devices)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(4000)
        self._debounce.timeout.connect(self.refresh_state)
        self._slow = QTimer(self)
        self._slow.setInterval(10 * 60 * 1000)
        self._slow.timeout.connect(self.refresh_state)
        self._slow.start()
        try:
            QGuiApplication.styleHints().colorSchemeChanged.connect(
                lambda _s: self.restyle())
        except (AttributeError, RuntimeError):
            pass

    def _watch_backups(self):
        """Watch the backup folders, so a finished backup is noticed within
        seconds (Apple Devices rewrites Status.plist at the end)."""
        want = []
        for root in backup_roots():
            want.append(str(root))
            for b in self.state.get("backups", []):
                p = Path(b["path"])
                if p.parent == root:
                    want.append(str(p))
                    status = p / "Status.plist"
                    if status.is_file():
                        want.append(str(status))
        have = set(self._watcher.files()) | set(self._watcher.directories())
        missing = [w for w in want if w not in have]
        if missing:
            self._watcher.addPaths(missing)

    def _backup_folder_changed(self, _path: str):
        self._debounce.start()

    def changeEvent(self, e):   # noqa: N802
        if e.type() == QEvent.ActivationChange and self.isActiveWindow() \
                and self.state_loaded \
                and time.monotonic() - self._last_refresh > 30:
            self.refresh_state()
        super().changeEvent(e)

    # ---------- close = quit ----------

    def closeEvent(self, event):   # noqa: N802
        # X quits the whole app (Phase 16 behavior). A sync interrupted here
        # rolls back cleanly and simply reruns next time, but ask first.
        if self.sync_running:
            resp = QMessageBox.question(
                self, APP_TITLE,
                "A sync is still running. Quit anyway? (Nothing is lost; it "
                "starts over next time.)")
            if resp != QMessageBox.Yes:
                event.ignore()
                return
        if self.backup_running:
            # Apple's tool runs on its own, so the backup can just finish.
            resp = QMessageBox.question(
                self, APP_TITLE,
                "Your iPhone is still being backed up. Quit anyway? The "
                "backup finishes by itself, and its messages come in at the "
                "next sync.")
            if resp != QMessageBox.Yes:
                event.ignore()
                return
        if self.chats.dirty():
            resp = QMessageBox.question(
                self, APP_TITLE,
                "You have unsaved changes on the Chats page. Quit without "
                "saving them?")
            if resp != QMessageBox.Yes:
                event.ignore()
                return
        self.settings.setValue("geometry", self.saveGeometry())
        event.accept()
        QApplication.quit()


# --------------------------------------------------------------------------
# single instance + entry point
# --------------------------------------------------------------------------

def _activate_running_instance(key: str) -> bool:
    """Ask an already-running instance to show itself. True if one answered."""
    sock = QLocalSocket()
    sock.connectToServer(key)
    if sock.waitForConnected(300):
        sock.write(b"activate")
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return True
    return False


def run_app(store_root: Path, exports_root: Path) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setStyle("Fusion")
    app.setFont(ui.font(14))
    ui.apply_theme(app)
    app.setWindowIcon(_app_icon())

    # Single instance: if one is already listening, hand off and exit.
    key = _ipc_key()
    if _activate_running_instance(key):
        return 0
    # Stale socket from a crash: remove then listen.
    QLocalServer.removeServer(key)
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.UserAccessOption)
    server.listen(key)

    win = MainWindow(store_root, exports_root)

    def _on_new_connection():
        conn = server.nextPendingConnection()
        if conn:
            conn.readAll()
            conn.close()
        win.showNormal() if win.isMinimized() else win.show()
        win.raise_()
        win.activateWindow()
    server.newConnection.connect(_on_new_connection)

    win.show()
    code = app.exec()
    if win._threads:
        # The user quit during a sync or backup. Qt aborts the process if it
        # destroys a thread that still runs, so leave without that teardown:
        # a sync rolls back, and Apple's backup carries on by itself.
        win.settings.sync()
        logging.shutdown()
        os._exit(code)
    return code

