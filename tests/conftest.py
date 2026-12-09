"""Shared test setup.

Headless, a modal dialog nobody answers waits forever: one leftover "unsaved
changes, quit anyway?" hung the whole suite (Phase 21). So every test runs
with Qt's modal entry points answered "no" / "cancel" and recorded, and a
test that opened one it didn't answer fails instead of freezing the run.
Tests that mean to answer a dialog patch it themselves (the `qt` fixture in
test_qtapp.py does), which takes precedence over this.

A closed test window sits in a reference cycle until Python's cycle
collector frees it, and the collector runs in whatever thread happens to
allocate. When that was a worker thread, it destroyed widgets off the GUI
thread and crashed the run now and then (heap corruption, abort). So after
each test that used Qt, garbage is collected here, on the main thread.

Tests must never back up (or stop backing up) a real iPhone: the developer's
phone may well be plugged in. So no test finds Apple's backup tool or a
plugged-in phone unless it fakes one, and starting the real tool fails.
"""

import gc
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def _no_real_iphone_backups(monkeypatch):
    from whatsapp_recall import cli, core, devicebackup, qtapp
    for module in (devicebackup, core, cli):
        monkeypatch.setattr(module, "find_backup_tool", lambda: None)
    monkeypatch.setattr(devicebackup, "connected_iphones", lambda: set())
    # Nor does one start Apple's device process or open Apple Devices.
    monkeypatch.setattr(devicebackup, "start_device_process",
                        lambda tool: True)
    monkeypatch.setattr(qtapp, "connected_iphones", lambda: set())
    real_start = devicebackup.BackupRun.start

    def guarded_start(self):
        if Path(self.tool.exe).name.lower() == \
                devicebackup.TOOL_NAME.lower():
            raise AssertionError("a test tried to run Apple's real backup "
                                 "tool")
        return real_start(self)
    monkeypatch.setattr(devicebackup.BackupRun, "start", guarded_start)


@pytest.fixture(autouse=True)
def _no_unanswered_dialogs(monkeypatch):
    from PySide6.QtWidgets import (
        QApplication,
        QDialog,
        QFileDialog,
        QInputDialog,
        QMenu,
        QMessageBox,
    )
    opened = []

    def refuse(what, answer):
        def answer_no(*_a, **_k):
            opened.append(what)
            return answer
        return answer_no

    for name in ("question", "warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            refuse(f"QMessageBox.{name}", QMessageBox.No))
    monkeypatch.setattr(QMessageBox, "exec",
                        refuse("QMessageBox.exec", QMessageBox.Cancel))
    monkeypatch.setattr(QDialog, "exec",
                        refuse("QDialog.exec", QDialog.Rejected))
    monkeypatch.setattr(QMenu, "exec", refuse("QMenu.exec", None))
    monkeypatch.setattr(QInputDialog, "getText",
                        refuse("QInputDialog.getText", ("", False)))
    for name in ("getSaveFileName", "getOpenFileName"):
        monkeypatch.setattr(QFileDialog, name,
                            refuse(f"QFileDialog.{name}", ("", "")))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory",
                        refuse("QFileDialog.getExistingDirectory", ""))
    yield
    if QApplication.instance() is not None:
        gc.collect()
    assert not opened, f"modal dialog(s) nobody answered: {opened}"
