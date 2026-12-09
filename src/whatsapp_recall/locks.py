"""Per-archive OS file locks, shared across processes.

Two locks per archive, both under store/config/ (outside the attached folder):

* the **sync lock** (`<user>.sync.lock`) is held for a whole sync or merge, so
  the scheduled daily task and the app can never write the same archive at
  once. Before this they collided on SQLite's 15 s busy timeout and one side
  failed with "database is locked".
* the **config lock** (`<user>.config.lock`) serializes read-modify-write of
  the selection sidecar, so a sync's end-of-run save can't clobber a decision
  the user made while it ran.

The OS releases these locks when the holding process exits, even on a crash,
so a stale lock can never wedge future syncs. The lock files themselves are
empty and harmless to leave behind.
"""

import os
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


class LockBusy(Exception):
    """Another process (or another thread of this one) holds the lock."""


class FileLock:
    """An exclusive, non-reentrant lock on one file. Use acquire()/release()
    or `with lock:` (which waits up to `timeout` seconds)."""

    def __init__(self, path: Path, timeout: float = 0.0):
        self.path = path
        self.timeout = timeout
        self._fd: int | None = None

    def acquire(self, timeout: float | None = None) -> None:
        """Take the lock, waiting up to `timeout` seconds; LockBusy if not."""
        if self._fd is not None:
            raise LockBusy(f"{self.path} is already held by this object")
        wait = self.timeout if timeout is None else timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                os.close(fd)
                raise LockBusy(str(self.path))
            time.sleep(0.05)
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        _unlock(fd)
        os.close(fd)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def sync_lock(store_root: Path, user: str, timeout: float = 0.0) -> FileLock:
    return FileLock(store_root / "config" / f"{user}.sync.lock", timeout)


def config_lock(store_root: Path, user: str,
                timeout: float = 15.0) -> FileLock:
    return FileLock(store_root / "config" / f"{user}.config.lock", timeout)


def sync_in_progress(store_root: Path, user: str) -> bool:
    """True if some process is syncing this archive right now. Probes the
    sync lock without keeping it."""
    lock = sync_lock(store_root, user)
    try:
        lock.acquire(timeout=0)
    except LockBusy:
        return True
    lock.release()
    return False
