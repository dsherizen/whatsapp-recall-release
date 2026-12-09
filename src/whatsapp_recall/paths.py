"""Where per-user stores, exports, and logs live.

One place so the CLI, the desktop app, and the scheduled task never disagree
about paths. Data lives under %LOCALAPPDATA%\\WhatsAppRecall on
Windows, or WHATSAPP_RECALL_DATA_DIR if set (dev/tests point it at a temp dir).
"""

import ctypes
import os
import sys
from pathlib import Path


def data_root() -> Path:
    override = os.environ.get("WHATSAPP_RECALL_DATA_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "WhatsAppRecall"
    return Path.home() / ".local" / "share" / "WhatsAppRecall"


def store_root() -> Path:
    return data_root() / "store"


def exports_root() -> Path:
    return data_root() / "exports"


def logs_root() -> Path:
    return data_root() / "logs"


def downloads_dir() -> Path:
    """The user's Downloads folder (local on a typical work PC, unlike
    Documents and Desktop)."""
    if sys.platform == "win32":
        try:
            buf = ctypes.c_wchar_p()
            # FOLDERID_Downloads {374DE290-123F-4565-9164-39C4925E467B}
            guid = (ctypes.c_byte * 16).from_buffer_copy(bytes.fromhex(
                "90e24d373f126545916439c4925e467b"))
            if ctypes.windll.shell32.SHGetKnownFolderPath(
                    ctypes.byref(guid), 0, None, ctypes.byref(buf)) == 0:
                try:
                    return Path(buf.value)
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(buf)
        except (OSError, AttributeError, ValueError):
            pass
    return Path.home() / "Downloads"

