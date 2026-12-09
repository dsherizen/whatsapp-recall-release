"""Per-user chat selection: which chats may enter the archive (ADR 0005).

The selection sidecar lives at store/config/<user>.json — deliberately
OUTSIDE the attached folder (store/users/<user>/), because in `selected`
mode even the names and jids of excluded chats must not be readable by
Claude. Written only by the app and the sync machinery on this machine;
like tags, it survives every re-sync.

Sidecar layout:
    {
      "format": 2,
      "mode": "all" | "selected",
      "decisions": {"<jid>": true|false},          # true = include
      "pending": [{"jid","name","is_group","message_count","first_seen"}],
      "palette": ["work", "family", ...]           # predefined tag names
    }

Decisions count in both modes (ADR 0010). The mode only says what happens
to a chat with no decision, a new one for example: "all" lets it in,
"selected" keeps it out and lists it as pending.

Format 1 (no "format" key, before Phase 21) ignored decisions in mode
"all", and its picker saved every chat left unticked as false, even in that
mode. Read as format 2 those would purge chats nobody switched off, so a
format-1 file in mode "all" loads without its false decisions.
"""

import json
import os
import tempfile
import time
from pathlib import Path

from whatsapp_recall.locks import config_lock

MODE_ALL = "all"
MODE_SELECTED = "selected"
FORMAT = 2

_DEFAULTS = {"mode": MODE_ALL, "decisions": {}, "pending": [], "palette": []}


def selection_path(store_root: Path, user: str) -> Path:
    return store_root / "config" / f"{user}.json"


def load_selection(store_root: Path, user: str) -> dict:
    """The user's selection config, with defaults filled in. A missing or
    corrupt file degrades to the defaults (mode 'all' — today's behavior),
    never an exception: selection must not be able to brick a sync."""
    cfg = dict(_DEFAULTS, decisions={}, pending=[], palette=[])
    path = selection_path(store_root, user)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if raw.get("mode") in (MODE_ALL, MODE_SELECTED):
        cfg["mode"] = raw["mode"]
    if isinstance(raw.get("decisions"), dict):
        cfg["decisions"] = {str(j): bool(v)
                            for j, v in raw["decisions"].items()}
        if raw.get("format") != FORMAT and cfg["mode"] == MODE_ALL:
            # Format 1: those false decisions never kept anything out.
            cfg["decisions"] = {j: v for j, v in cfg["decisions"].items()
                                if v}
    if isinstance(raw.get("pending"), list):
        cfg["pending"] = [p for p in raw["pending"]
                          if isinstance(p, dict) and p.get("jid")]
    if isinstance(raw.get("palette"), list):
        cfg["palette"] = [str(t) for t in raw["palette"] if str(t).strip()]
    return cfg


def selection_status(store_root: Path, user: str) -> str:
    """'ok', 'missing' or 'corrupt'. load_selection quietly degrades the last
    two to mode 'all', which is right for a new archive. For an archive known
    to be in selected mode, though, it would pull every excluded chat back in,
    so sync checks this first (ADR 0008)."""
    path = selection_path(store_root, user)
    if not path.is_file():
        return "missing"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return "corrupt"
    if not isinstance(raw, dict) or raw.get("mode") not in (MODE_ALL,
                                                          MODE_SELECTED):
        return "corrupt"
    return "ok"


def save_selection(store_root: Path, user: str, cfg: dict) -> Path:
    """Atomic write (tmp file + os.replace) so a crash mid-write can't leave
    a truncated sidecar — a corrupt file would silently flip the user back
    to 'all' mode on the next load."""
    path = selection_path(store_root, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({**cfg, "format": FORMAT}, f, ensure_ascii=False,
                      indent=1)
        # On Windows, antivirus/indexer briefly locks the freshly-written tmp
        # file, so os.replace can raise a transient PermissionError. Retry a
        # few times before giving up — a sync must not die on a virus scan.
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def update_selection(store_root: Path, user: str, change) -> dict:
    """Read-modify-write the sidecar under the per-archive config lock:
    load the CURRENT file, apply `change(cfg)` (which mutates it and returns
    True if anything changed), save if so, and return the cfg.

    Every writer goes through here. A sync and the app editing decisions at
    the same moment then can't overwrite each other. Before this, a sync's
    end-of-run save wrote back the config it loaded at the start, which
    silently undid an exclusion made mid-sync."""
    with config_lock(store_root, user):
        cfg = load_selection(store_root, user)
        if change(cfg):
            save_selection(store_root, user, cfg)
        return cfg


def included_jids(cfg: dict) -> set | None:
    """The set of jids allowed into the archive, or None when everything is
    (mode 'all'). An empty set is a real answer: selected mode, nothing
    chosen yet."""
    if cfg.get("mode") != MODE_SELECTED:
        return None
    return {j for j, inc in cfg.get("decisions", {}).items() if inc}


def excluded_jids(cfg: dict) -> set:
    """Jids explicitly excluded (decision recorded as False). Used for the
    defensive purge; undecided/pending chats are simply never imported."""
    return {j for j, inc in cfg.get("decisions", {}).items() if not inc}


def left_out_jids(cfg: dict) -> set:
    """Mode 'all': the chats the user switched off. Everything else comes in,
    new chats included (ADR 0010). Empty in mode 'selected', where only
    included_jids gets in, so a False decision changes nothing extra."""
    if cfg.get("mode") == MODE_SELECTED:
        return set()
    return excluded_jids(cfg)


def is_allowed(cfg: dict, jid: str) -> bool:
    """Whether a chat may be in the archive under this selection."""
    include = included_jids(cfg)
    if include is not None:
        return jid in include
    return jid not in left_out_jids(cfg)


def record_pending(cfg: dict, chats: list[dict], now_iso: str) -> int:
    """Merge never-seen chats into the pending list. `chats` are
    {jid,name,is_group,message_count} straight from the backup. A chat is
    pending iff it has no decision yet. Known pending entries get their
    name/count refreshed; decided ones are dropped from pending. Returns the
    number of pending chats after the merge."""
    decisions = cfg.get("decisions", {})
    by_jid = {p["jid"]: p for p in cfg.get("pending", [])}
    for c in chats:
        jid = c.get("jid")
        if not jid or jid in decisions:
            continue
        entry = by_jid.get(jid)
        if entry is None:
            by_jid[jid] = {"jid": jid, "name": c.get("name"),
                           "is_group": int(bool(c.get("is_group"))),
                           "message_count": c.get("message_count", 0),
                           "last_ts": c.get("last_ts"),
                           "first_seen": now_iso}
        else:
            entry["name"] = c.get("name") or entry.get("name")
            entry["message_count"] = c.get("message_count",
                                           entry.get("message_count", 0))
            entry["last_ts"] = c.get("last_ts") or entry.get("last_ts")
    cfg["pending"] = [p for p in by_jid.values()
                      if p["jid"] not in decisions]
    return len(cfg["pending"])
