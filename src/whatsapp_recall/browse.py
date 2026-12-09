"""Reading the archive for the Messages page: the chat list, one chat's
messages a page at a time, and full-text search.

Read-only by construction. Every call opens the store with
store.connect_readonly (SQLite mode=ro), runs a bounded query and closes the
connection again. A sync writing at the same time (WAL) never waits on the
page, and the page never holds the file open between calls. Nothing here
writes.

Only one-on-one and group chats can be browsed (session_type 0/1), like the
CSV export and the Claude plugin: status updates, channels and broadcast
lists stay out. Some rows carry nothing to show: a group notice or a
"security code changed" event WhatsApp saved without text, or a call record.
Those are left out of conversations and counts, so paging and the numbers
on screen agree.

Times are UTC unix seconds. Callers show them in the archive owner's zone
(zone_info()), which every sync records (localtz.py).
"""

import datetime
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from whatsapp_recall import localtz
from whatsapp_recall.store import connect_readonly, store_path

# Message types, as the Claude plugin and references/schema.md know them
# (derived from a real archive): 0 text, 7 link; 1 photo, 2 video, 3 audio,
# 4 contact, 5 location, 8 document, 11 GIF, 15 sticker; 6 group notices,
# 10 "security code changed", 14 "this message was deleted". Anything else
# is a call or a rarer app event.
TEXT_TYPES = (0, 7)
MEDIA_TYPES = (1, 2, 3, 4, 5, 8, 11, 15)
NOTICE = 6
SECURITY = 10
DELETED = 14

_LABELS = {1: "📷 Photo", 2: "🎥 Video", 4: "👤 Contact", 5: "📍 Location",
           8: "📄 Document", 11: "🎞️ GIF", 15: "🖼️ Sticker"}

PAGE = 200            # messages per page of a conversation
SEARCH_LIMIT = 300    # newest search results shown


def visible(alias: str = "m") -> str:
    """SQL: the message rows a conversation shows. Text, media (even if the
    file is gone) and deleted-message placeholders; not "security code
    changed" notices, nor rows that have nothing to show."""
    a = alias
    shown = ", ".join(str(t) for t in (*MEDIA_TYPES, DELETED))
    return (f"(COALESCE({a}.message_type, 0) != {SECURITY} AND "
            f"(({a}.text IS NOT NULL AND {a}.text != '') "
            f"OR {a}.media_path IS NOT NULL OR {a}.media_size IS NOT NULL "
            f"OR {a}.message_type IN ({shown})))")


_CHAT_KINDS = "c.session_type IN (0, 1)"


def fold(text: str | None) -> str:
    """Case- and accent-insensitive form, for matching chat names."""
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm
                   if not unicodedata.combining(ch)).casefold()


def pretty_jid(jid: str | None) -> str:
    """A readable stand-in for a contact with no name: its phone number."""
    local = (jid or "").split("@", 1)[0]
    if local.isdigit():
        return "+" + local
    return local or "Unknown"


def label_for(message_type, text, media_path=None, media_size=None) -> str:
    """What a message is, in a few words, when it isn't plain text: "📷
    Photo", "🎤 Voice message", "🚫 This message was deleted". Empty for
    plain text."""
    if message_type == DELETED:
        return "" if text else "🚫 This message was deleted"
    if message_type == 3:
        path = (media_path or "").lower()
        return "🎤 Voice message" if path.endswith((".opus", ".ogg")) \
            or not path else "🎵 Audio"
    if message_type in _LABELS:
        return _LABELS[message_type]
    if message_type in TEXT_TYPES or message_type == NOTICE:
        return ""
    if media_path or media_size:
        return "📎 Attachment"
    return ""


def kind_of(message_type, text) -> str:
    """'deleted', 'notice' (a group notice WhatsApp kept text for, shown
    centered), 'media' or 'text'."""
    if message_type == DELETED:
        return "deleted"
    if message_type == NOTICE:
        return "notice"
    if message_type in MEDIA_TYPES:
        return "media"
    return "text"


def preview_text(m: dict) -> str:
    """One line for a chat list or a search result."""
    text = " ".join((m.get("text") or "").split())
    label = m.get("label") or ""
    if label and text:
        return f"{label.split(' ', 1)[0]} {text}"
    return label or text


def fts_query(text: str, prefix: bool = True) -> str | None:
    """The user's words as an FTS5 MATCH expression that can't be a syntax
    error. Every term is quoted, so AND/OR/NEAR, colons, hyphens, brackets
    and stray quotes are just text. "A phrase in quotes" stays a phrase, an
    unclosed one too, while it's being typed. With `prefix`, the last term
    also matches longer words ("meet" finds "meeting"): it's typed live.
    Terms with no letter or digit are dropped. None if nothing is left."""
    terms: list[tuple[str, bool]] = []      # (text, is_phrase)
    raw = text or ""
    i, n = 0, len(raw)
    buf: list[str] = []

    def flush_word():
        if buf:
            terms.append(("".join(buf), False))
            buf.clear()
    open_phrase = False
    while i < n:
        ch = raw[i]
        if ch == '"':
            flush_word()
            end = raw.find('"', i + 1)
            if end == -1:
                terms.append((raw[i + 1:], True))
                open_phrase = True
                break
            terms.append((raw[i + 1:end], True))
            i = end + 1
            continue
        if ch.isspace():
            flush_word()
        else:
            buf.append(ch)
        i += 1
    flush_word()

    def meaningful(s: str) -> bool:
        return any(unicodedata.category(ch)[0] in "LN" for ch in s)
    kept = [(t, p) for t, p in terms if meaningful(t)]
    if not kept:
        return None
    ends_open = bool(raw) and not raw[-1].isspace() and (
        raw[-1] != '"' or open_phrase)
    parts = []
    for k, (term, is_phrase) in enumerate(kept):
        q = '"' + " ".join(term.split()).replace('"', '""') + '"'
        last = k == len(kept) - 1
        letters = sum(1 for ch in term if unicodedata.category(ch)[0] in "LN")
        if prefix and last and ends_open and letters >= 2 and (
                not is_phrase or open_phrase):
            q += "*"
        parts.append(q)
    return " ".join(parts)


def _open(store_root: Path, user: str) -> sqlite3.Connection:
    return connect_readonly(store_path(store_root, user))


def zone_info(conn: sqlite3.Connection):
    """The owner's time zone as the archive recorded it: a tzinfo, or None
    (then the OS local zone is used)."""
    st = dict(conn.execute(
        "SELECT key, value FROM sync_state "
        "WHERE key IN ('tz_name', 'tz_offset_minutes')").fetchall())
    try:
        offset = int(st["tz_offset_minutes"]) \
            if st.get("tz_offset_minutes") not in (None, "") else None
    except ValueError:
        offset = None
    return localtz.zone(st.get("tz_name") or None, offset)


def _sender(from_me, name, jid) -> str | None:
    if from_me:
        return None
    return name or pretty_jid(jid)


def _message(row) -> dict:
    """A messages row (see _MSG_COLUMNS) as the page uses it."""
    (rowid, ts, from_me, name, jid, mtype, text, path, size, reply_to) = row
    text = text if text else None
    return {"rowid": rowid, "ts": ts, "from_me": bool(from_me),
            "sender": _sender(from_me, name, jid), "sender_key": jid or "",
            "type": mtype, "text": text, "kind": kind_of(mtype, text),
            "label": label_for(mtype, text, path, size),
            "reply_to": reply_to, "quote": None}


_MSG_COLUMNS = ("m.rowid, m.ts, m.is_from_me, "
                "COALESCE(m.sender_name, ct.name), m.sender_jid, "
                "m.message_type, m.text, m.media_path, m.media_size, "
                "m.reply_to")

QUOTE_CHARS = 160     # a quoted message's text, at most


def attach_quotes(conn: sqlite3.Connection, jid: str, msgs: list) -> list:
    """Fill in each reply's "quote": the message it answers, looked up in the
    same chat by stanza id: {rowid, from_me, sender, sender_key, text}.
    `text` is the quoted message's words, or its label ("📷 Photo") when it
    has none. A reply whose original isn't in the archive (older than the
    backup, or in a chat left out) gets {"missing": True} instead, so the
    page can still say it is a reply."""
    wanted = sorted({m["reply_to"] for m in msgs if m.get("reply_to")})
    if not wanted:
        return msgs
    found: dict = {}
    for i in range(0, len(wanted), 500):
        part = wanted[i:i + 500]
        for row in conn.execute(
                f"SELECT m.stanza_id, {_MSG_COLUMNS} FROM messages m "
                "LEFT JOIN contacts ct ON ct.jid = m.sender_jid "
                f"WHERE m.chat_jid = ? AND m.stanza_id IN "
                f"({','.join('?' * len(part))})", [jid, *part]):
            q = _message(row[1:])
            # Two rows can share a stanza id (one each way, ADR 0002);
            # the first one found is used.
            found.setdefault(row[0], q)
    for m in msgs:
        if not m.get("reply_to"):
            continue
        q = found.get(m["reply_to"])
        if q is None:
            m["quote"] = {"missing": True}
            continue
        words = " ".join((q["text"] or "").split())
        if len(words) > QUOTE_CHARS:
            words = words[:QUOTE_CHARS - 1].rstrip() + "…"
        m["quote"] = {"rowid": q["rowid"], "from_me": q["from_me"],
                      "sender": "You" if q["from_me"] else q["sender"],
                      "sender_key": q["sender_key"],
                      "text": words or q["label"] or "Message",
                      "missing": False}
    return msgs


def list_chats(store_root: Path, user: str) -> dict:
    """Every browsable chat, newest activity first, each with its last
    message for a preview. Chats with nothing to show come last.

    {"chats": [{jid, name, is_group, count, last_ts, preview, preview_from_me,
    preview_sender, fold}], "messages": total shown, "zone": tzinfo|None}"""
    with closing(_open(store_root, user)) as conn:
        zone = zone_info(conn)
        counts = dict(conn.execute(
            f"SELECT m.chat_jid, count(*) FROM messages m WHERE {visible()} "
            "GROUP BY m.chat_jid").fetchall())
        chats = conn.execute(
            f"SELECT c.jid, c.name, c.is_group, c.last_message_ts FROM chats c"
            f" WHERE {_CHAT_KINDS}").fetchall()
        last = {}
        for row in conn.execute(f"""
                SELECT m.chat_jid, {_MSG_COLUMNS}
                FROM messages m LEFT JOIN contacts ct ON ct.jid = m.sender_jid
                WHERE m.rowid IN (
                    SELECT (SELECT m2.rowid FROM messages m2
                            WHERE m2.chat_jid = c.jid AND {visible('m2')}
                            ORDER BY m2.ts DESC, m2.rowid DESC LIMIT 1)
                    FROM chats c WHERE {_CHAT_KINDS})"""):
            last[row[0]] = _message(row[1:])
    out = []
    for jid, name, is_group, last_ts in chats:
        m = last.get(jid)
        title = name or pretty_jid(jid)
        out.append({
            "jid": jid, "name": title, "is_group": bool(is_group),
            "count": counts.get(jid, 0),
            "last_ts": (m or {}).get("ts") or last_ts,
            "preview": preview_text(m) if m else "",
            "preview_from_me": bool(m and m["from_me"]),
            "preview_sender": (m or {}).get("sender") if is_group else None,
            "fold": fold(title)})
    out.sort(key=lambda c: (c["count"] == 0, -(c["last_ts"] or 0),
                            c["fold"]))
    return {"chats": out, "messages": sum(c["count"] for c in out),
            "zone": zone}


def chat_info(conn: sqlite3.Connection, jid: str) -> dict | None:
    row = conn.execute("SELECT name, is_group FROM chats WHERE jid=?",
                       (jid,)).fetchone()
    if row is None:
        return None
    count, first, last = conn.execute(
        f"SELECT count(*), min(m.ts), max(m.ts) FROM messages m "
        f"WHERE m.chat_jid=? AND {visible()}", (jid,)).fetchone()
    return {"jid": jid, "name": row[0] or pretty_jid(jid),
            "is_group": bool(row[1]), "count": count, "first_ts": first,
            "last_ts": last}


_KEY = "COALESCE(m.ts, -1)"     # undated rows sort as the oldest


def _page(conn, jid, where: str, params: list, order: str, limit: int):
    return conn.execute(
        f"SELECT {_MSG_COLUMNS} FROM messages m "
        f"LEFT JOIN contacts ct ON ct.jid = m.sender_jid "
        f"WHERE m.chat_jid = ? AND {visible()} {where} "
        f"ORDER BY {_KEY} {order}, m.rowid {order} LIMIT ?",
        [jid, *params, limit]).fetchall()


def key_of(m: dict) -> tuple:
    """A message's place in its chat, for paging (before=/after=)."""
    return (m["ts"] if m["ts"] is not None else -1, m["rowid"])


def chat_messages(store_root: Path, user: str, jid: str,
                  before: tuple | None = None, after: tuple | None = None,
                  around: int | None = None, limit: int = PAGE,
                  info: bool = False) -> dict:
    """A page of one chat, oldest first.

    No cursor: the newest `limit`. `before`/`after` (a key_of() tuple): the
    page just older or newer than that message. `around` (a rowid): a window
    with that message in the middle (for a search hit). has_older/has_newer
    say whether more exists that way; None means this call didn't look.
    With `info`, also the chat's name and its message count and date range.
    """
    with closing(_open(store_root, user)) as conn:
        result = {"jid": jid, "messages": [], "has_older": None,
                  "has_newer": None, "target": None,
                  "chat": chat_info(conn, jid) if info else None,
                  "zone": zone_info(conn)}
        if around is not None:
            row = conn.execute(
                f"SELECT {_KEY}, m.rowid FROM messages m "
                f"WHERE m.rowid = ? AND m.chat_jid = ?",
                (around, jid)).fetchone()
            if row is None:
                around = None          # gone (purged): show the newest
            else:
                half = max(1, limit // 2)
                older = _page(conn, jid, f"AND ({_KEY}, m.rowid) <= (?, ?)",
                              list(row), "DESC", half + 1)
                newer = _page(conn, jid, f"AND ({_KEY}, m.rowid) > (?, ?)",
                              list(row), "ASC", limit - half + 1)
                result["has_older"] = len(older) > half
                result["has_newer"] = len(newer) > limit - half
                rows = list(reversed(older[:half])) + newer[:limit - half]
                result["messages"] = [_message(r) for r in rows]
                result["target"] = around
                attach_quotes(conn, jid, result["messages"])
                return result
        if before is not None:
            rows = _page(conn, jid, f"AND ({_KEY}, m.rowid) < (?, ?)",
                         list(before), "DESC", limit + 1)
            result["has_older"] = len(rows) > limit
            result["messages"] = [_message(r) for r in
                                  reversed(rows[:limit])]
        elif after is not None:
            rows = _page(conn, jid, f"AND ({_KEY}, m.rowid) > (?, ?)",
                         list(after), "ASC", limit + 1)
            result["has_newer"] = len(rows) > limit
            result["messages"] = [_message(r) for r in rows[:limit]]
        else:
            rows = _page(conn, jid, "", [], "DESC", limit + 1)
            result["has_older"] = len(rows) > limit
            result["has_newer"] = False
            result["messages"] = [_message(r) for r in
                                  reversed(rows[:limit])]
        attach_quotes(conn, jid, result["messages"])
    return result


def senders(store_root: Path, user: str, jid: str | None = None,
            limit: int = 200) -> list[dict]:
    """Who wrote messages (in one chat, or anywhere), most first: [{key,
    name, count}]. key "me" is the archive's owner."""
    where, params = [f"{_CHAT_KINDS}", "m.text IS NOT NULL"], []
    if jid:
        where.append("m.chat_jid = ?")
        params.append(jid)
    with closing(_open(store_root, user)) as conn:
        rows = conn.execute(f"""
            SELECT CASE WHEN m.is_from_me THEN 'me' ELSE m.sender_jid END AS k,
                   max(COALESCE(m.sender_name, ct.name)), count(*) AS n
            FROM messages m JOIN chats c ON c.jid = m.chat_jid
            LEFT JOIN contacts ct ON ct.jid = m.sender_jid
            WHERE {" AND ".join(where)}
            GROUP BY k HAVING k IS NOT NULL ORDER BY n DESC LIMIT ?""",
                            [*params, limit]).fetchall()
    return [{"key": k, "name": "You" if k == "me" else (name or pretty_jid(k)),
             "count": n} for k, name, n in rows]


MARK_START, MARK_END = "\x02", "\x03"    # around matches in snippets


def search(store_root: Path, user: str, query: str, chat: str | None = None,
           sender: str | None = None, since: int | None = None,
           until: int | None = None, limit: int = SEARCH_LIMIT,
           prefix: bool = True) -> dict:
    """Messages whose text matches `query`, newest first, at most `limit`.
    Narrowed to a chat, a sender ("me" or a jid) and a time range (UTC unix
    seconds, inclusive). Each result's snippet marks the matches with
    MARK_START/MARK_END.

    {"results": [...], "total": all matches, "capped": more than shown,
     "query": the FTS expression used}"""
    match = fts_query(query, prefix)
    if not match:
        return {"results": [], "total": 0, "capped": False, "query": None}
    where, params = ["messages_fts MATCH ?", _CHAT_KINDS], [match]
    if chat:
        where.append("m.chat_jid = ?")
        params.append(chat)
    if sender == "me":
        where.append("m.is_from_me = 1")
    elif sender:
        where.append("m.is_from_me = 0 AND m.sender_jid = ?")
        params.append(sender)
    if since is not None:
        where.append("m.ts >= ?")
        params.append(int(since))
    if until is not None:
        where.append("m.ts <= ?")
        params.append(int(until))
    sql_where = " AND ".join(where)
    joins = ("FROM messages_fts JOIN messages m ON m.rowid = messages_fts.rowid "
             "JOIN chats c ON c.jid = m.chat_jid "
             "LEFT JOIN contacts ct ON ct.jid = m.sender_jid")
    with closing(_open(store_root, user)) as conn:
        rows = conn.execute(f"""
            SELECT m.rowid, m.chat_jid, c.name, c.is_group, m.ts,
                   m.is_from_me, COALESCE(m.sender_name, ct.name),
                   m.sender_jid, m.message_type,
                   snippet(messages_fts, -1, char(2), char(3), '…', 16)
            {joins} WHERE {sql_where}
            ORDER BY m.ts IS NULL, m.ts DESC, m.rowid DESC LIMIT ?""",
                            [*params, limit + 1]).fetchall()
        capped = len(rows) > limit
        total = conn.execute(f"SELECT count(*) {joins} WHERE {sql_where}",
                             params).fetchone()[0] if capped else len(rows)
    results = []
    for (rowid, jid, cname, is_group, ts, from_me, sname, sjid, mtype,
         snip) in rows[:limit]:
        results.append({
            "rowid": rowid, "jid": jid, "chat": cname or pretty_jid(jid),
            "is_group": bool(is_group), "ts": ts, "from_me": bool(from_me),
            "sender": _sender(from_me, sname, sjid), "type": mtype,
            "snippet": " ".join((snip or "").split())})
    return {"results": results, "total": total, "capped": capped,
            "query": match}


def local_day(ts: int | None, zone) -> datetime.date | None:
    """The owner's calendar day of a message, or None if undated or
    implausible."""
    if ts is None:
        return None
    try:
        return localtz.to_local(ts, zone).date()
    except (OverflowError, OSError, ValueError):
        return None
