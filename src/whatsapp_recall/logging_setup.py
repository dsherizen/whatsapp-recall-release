"""Rotating file logging.

The shipped app is a windowed (console=False) exe and the daily sync runs
under Task Scheduler, so anything written to stdout/stderr is lost. Without a
log file a failing nightly sync or a startup crash leaves no trace at all.
This writes to %LOCALAPPDATA%\\WhatsAppRecall\\logs\\whatsapp-recall.log.

The backup password never passes through here: it lives only in the sync job
thread's memory and is never handed to the logger (hard rule).
"""

import functools
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_configured = False


def setup_logging(logs_root: Path, level: int = logging.INFO) -> Path | None:
    """Attach a rotating file handler to the root logger (idempotent).

    Returns the log file path, or None if logging could not be set up (never
    raises -- logging must never be the reason the tool fails to run)."""
    global _configured
    try:
        logs_root.mkdir(parents=True, exist_ok=True)
        log_file = logs_root / "whatsapp-recall.log"
        if not _configured:
            handler = RotatingFileHandler(
                log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s"))
            root = logging.getLogger()
            root.setLevel(level)
            root.addHandler(handler)
            _configured = True
        return log_file
    except Exception as e:  # noqa: BLE001 -- diagnostics only, must not throw
        print(f"(could not set up logging: {e})", file=sys.stderr)
        return None


def log_uncaught(context: str):
    """Decorator: log any exception escaping the wrapped entry point (with
    traceback) before re-raising, so a crash in the windowed exe is at least
    recorded on disk."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except SystemExit:
                raise
            except BaseException:
                logging.getLogger("whatsapp_recall").exception(
                    "Unhandled exception in %s", context)
                raise
        return wrapper
    return deco
