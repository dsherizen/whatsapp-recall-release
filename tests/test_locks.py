"""Cross-process archive locks (locks.py). The scheduled daily task and the
app used to be able to sync the same archive at once and collide on SQLite's
busy timeout; now the second one is turned away cleanly."""

import subprocess
import sys
import time

import pytest

from whatsapp_recall.locks import (
    FileLock,
    LockBusy,
    sync_in_progress,
    sync_lock,
)
from whatsapp_recall.sync import SyncError, run_sync


def test_lock_is_exclusive_and_reusable(tmp_path):
    a = sync_lock(tmp_path, "u")
    b = sync_lock(tmp_path, "u")
    a.acquire()
    try:
        with pytest.raises(LockBusy):
            b.acquire(timeout=0.1)
        assert sync_in_progress(tmp_path, "u") is True
    finally:
        a.release()
    b.acquire()
    b.release()
    assert sync_in_progress(tmp_path, "u") is False


def test_locks_are_per_archive(tmp_path):
    with sync_lock(tmp_path, "alice"):
        with sync_lock(tmp_path, "bob"):
            pass


def test_lock_held_by_another_process(tmp_path):
    path = tmp_path / "config" / "u.sync.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time; from pathlib import Path; "
         "from whatsapp_recall.locks import FileLock; "
         f"l = FileLock(Path(r'{path}')); l.acquire(); "
         "print('held', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockBusy):
            FileLock(path).acquire(timeout=0.2)
    finally:
        holder.kill()
        holder.wait()
    # The OS released it when the holder died: no stale lock.
    deadline = time.monotonic() + 5
    while True:
        try:
            FileLock(path).acquire(timeout=0.2)
            break
        except LockBusy:
            assert time.monotonic() < deadline


def test_second_sync_is_refused_not_deadlocked(tmp_path):
    with sync_lock(tmp_path / "store", "tester"):
        with pytest.raises(SyncError, match="already running"):
            run_sync(tmp_path / "nope", tmp_path / "store", "tester",
                     lambda: None)
