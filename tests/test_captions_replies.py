"""Photo captions, reply threads and Status updates (schema v4).

Pinned:
* a photo, video, GIF or document's ZWAMEDIAITEM.ZTITLE becomes its text,
  so search, the CSV and the Messages page all see it; a link's doesn't;
* a reply's ZMETADATA (protobuf field 5 = quoted stanza id, field 6 = its
  sender) is stored as reply_to / reply_to_sender; a bad blob never stops a
  sync;
* a source without ZTITLE / ZMETADATA still syncs;
* a v3 archive migrates in place and the next sync re-reads the whole
  history once, then goes back to incremental;
* Status updates never show as "new messages in" a chat;
* the Messages page shows the quoted message above a reply and a click on
  it jumps to the original; the undo stash and merge keep replies.
"""

import os
import sqlite3

import pytest
from test_browse import Archive
from test_sync_export import NOW_UNIX, cd, make_backup, no_pass

from whatsapp_recall import browse
from whatsapp_recall.merge import merge_archive
from whatsapp_recall.recovery import open_recovery, restore_chats, stash_chats
from whatsapp_recall.store import get_state, open_store, store_path
from whatsapp_recall.sync import caption_for, quoted_message, run_sync

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ANA = "15550123456@s.whatsapp.net"
GROUP = "120363000000000001@g.us"
STATUS = "15550123456@status"


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        out.append((n & 0x7F) | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _ld(field: int, value: bytes) -> bytes:
    """One length-delimited protobuf field."""
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def reply_blob(stanza: str, sender: str | None = None) -> bytes:
    # Fields before it, like a real blob: a two-byte key (field 68, as
    # most real ones start) and a varint.
    blob = _ld(68, b"\x10\x01") + b"\x08\x01"
    blob += _ld(5, stanza.encode())
    if sender:
        blob += _ld(6, sender.encode())
    return blob + _ld(19, b"\x00\x01")      # and something after


# ---- the parsers ----------------------------------------------------------

def test_quoted_message_reads_fields_5_and_6():
    assert quoted_message(reply_blob("3EB0ABC", ANA)) == ("3EB0ABC", ANA)
    assert quoted_message(reply_blob("3EB0ABC")) == ("3EB0ABC", None)


@pytest.mark.parametrize("blob", [
    None, b"", b"\x08\x01", b"\x2a\x50abc",           # truncated field 5
    b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff",  # endless varint
    b"\x2a\x02\xff\xfe",                              # not UTF-8
    b"\x2a\x02\x00\x01",                              # not printable
    b"\x0f\x01",                                      # unknown wire type
])
def test_quoted_message_never_raises(blob):
    assert quoted_message(blob) == (None, None)


def test_caption_for():
    assert caption_for(1, None, "  At the beach ") == "At the beach"
    assert caption_for(8, None, "invoice.pdf") == "invoice.pdf"
    assert caption_for(1, "own text", "title") == "own text"
    assert caption_for(7, None, "Page title") is None     # a link preview
    assert caption_for(1, None, "   ") is None


# ---- sync ------------------------------------------------------------------

def make_source(path, optional=True):
    conn = sqlite3.connect(path)
    media_cols = ", ZTITLE TEXT, ZMETADATA BLOB" if optional else ""
    conn.executescript(f"""
    CREATE TABLE ZWACHATSESSION (
        Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT,
        ZSESSIONTYPE INTEGER, ZARCHIVED INTEGER, ZLASTMESSAGEDATE REAL);
    CREATE TABLE ZWAMESSAGE (
        Z_PK INTEGER PRIMARY KEY, ZSTANZAID TEXT, ZCHATSESSION INTEGER,
        ZGROUPMEMBER INTEGER, ZMEDIAITEM INTEGER, ZISFROMME INTEGER,
        ZFROMJID TEXT, ZPUSHNAME TEXT, ZTEXT TEXT, ZMESSAGEDATE REAL,
        ZMESSAGETYPE INTEGER);
    CREATE TABLE ZWAGROUPMEMBER (
        Z_PK INTEGER PRIMARY KEY, ZMEMBERJID TEXT, ZCONTACTNAME TEXT,
        ZFIRSTNAME TEXT);
    CREATE TABLE ZWAPROFILEPUSHNAME (
        Z_PK INTEGER PRIMARY KEY, ZJID TEXT, ZPUSHNAME TEXT);
    CREATE TABLE ZWAMEDIAITEM (
        Z_PK INTEGER PRIMARY KEY, ZMEDIALOCALPATH TEXT, ZFILESIZE INTEGER
        {media_cols});
    """)
    conn.executemany("INSERT INTO ZWACHATSESSION VALUES (?,?,?,?,?,?)", [
        (1, ANA, "Ana", 0, 0, cd(NOW_UNIX)),
        (2, STATUS, None, 3, 0, cd(NOW_UNIX)),
    ])
    media = [(50, "Media/a.jpg", 10), (51, "Media/b.pdf", 20),
             (52, None, None), (53, None, None), (54, None, None)]
    if optional:
        media = [(50, "Media/a.jpg", 10, "Sunset at the lake", None),
                 (51, "Media/b.pdf", 20, "lease-draft.pdf", None),
                 (52, None, None, "Some page", None),
                 (53, None, None, None, reply_blob("st-1", ANA)),
                 (54, None, None, None, b"\x2a\x50broken")]
    conn.executemany(
        f"INSERT INTO ZWAMEDIAITEM VALUES ({','.join('?' * len(media[0]))})",
        media)
    t = cd(NOW_UNIX - 3600)
    conn.executemany(
        "INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            (1, "st-1", 1, None, None, 0, ANA, None, "Dinner at 8?", t, 0),
            (2, "st-2", 1, None, 50, 0, ANA, None, None, t + 1, 1),
            (3, "st-3", 1, None, 51, 1, None, None, None, t + 2, 8),
            (4, "st-4", 1, None, 52, 0, ANA, None, "https://x.test", t + 3,
             7),
            (5, "st-5", 1, None, 53, 1, None, None, "Sounds good", t + 4, 0),
            (6, "st-6", 1, None, 54, 0, ANA, None, "odd blob", t + 5, 0),
            (7, "st-7", 2, None, None, 0, ANA, None, "my status", t + 6, 0),
        ])
    conn.commit()
    conn.close()


def _sync(tmp_path, optional=True):
    cs = tmp_path / "cs.sqlite"
    make_source(cs, optional)
    backup = tmp_path / "00008101-TESTDEVICE"
    make_backup(backup, cs)
    store = tmp_path / "store"
    return run_sync(backup, store, "t", no_pass), store, cs, backup


def _rows(store):
    db = sqlite3.connect(store_path(store, "t"))
    try:
        return {r[0]: r[1:] for r in db.execute(
            "SELECT stanza_id, text, reply_to, reply_to_sender "
            "FROM messages")}
    finally:
        db.close()


def test_sync_imports_captions_and_replies(tmp_path):
    report, store, _, _ = _sync(tmp_path)
    rows = _rows(store)
    assert rows["st-2"][0] == "Sunset at the lake"
    assert rows["st-3"][0] == "lease-draft.pdf"
    assert rows["st-4"][0] == "https://x.test"       # link title left out
    assert rows["st-5"][1:] == ("st-1", ANA)
    assert rows["st-6"][1:] == (None, None)          # bad blob, no reply
    db = sqlite3.connect(store_path(store, "t"))
    hits = db.execute("SELECT count(*) FROM messages_fts "
                      "WHERE messages_fts MATCH 'sunset'").fetchone()[0]
    db.close()
    assert hits == 1
    # The Status update is archived, but isn't a chat with new messages.
    assert rows["st-7"][0] == "my status"
    assert [n for n, _ in report.updated_chats] == ["Ana"]


def test_sync_without_the_optional_columns(tmp_path):
    report, store, _, _ = _sync(tmp_path, optional=False)
    rows = _rows(store)
    assert report.messages_upserted == 7
    assert rows["st-2"][0] is None and rows["st-5"][1] is None


def test_v3_archive_rereads_everything_once(tmp_path):
    _, store, _, backup = _sync(tmp_path)
    path = store_path(store, "t")
    # Make it look like an archive synced by v3: no reply columns, no
    # captions, high-water mark at the end.
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE messages DROP COLUMN reply_to")
    db.execute("ALTER TABLE messages DROP COLUMN reply_to_sender")
    db.execute("UPDATE messages SET text = NULL WHERE stanza_id = 'st-2'")
    db.execute("UPDATE sync_state SET value = '3' "
               "WHERE key = 'schema_version'")
    db.commit()
    db.close()

    conn = open_store(path)
    assert get_state(conn, "schema_version") == "4"
    assert get_state(conn, "reread_pending") == "1"
    conn.close()

    again = run_sync(backup, store, "t", no_pass)
    assert again.full_sync is True
    assert again.messages_upserted == 7
    rows = _rows(store)
    assert rows["st-2"][0] == "Sunset at the lake"
    assert rows["st-5"][1] == "st-1"

    third = run_sync(backup, store, "t", no_pass)
    assert third.full_sync is False and third.messages_upserted == 0


def test_stash_and_merge_keep_replies(tmp_path):
    _, store, _, _ = _sync(tmp_path)
    dst = open_store(store_path(store, "t"))
    rec = open_recovery(store, "t")
    try:
        stash_chats(dst, rec, [ANA])
        dst.execute("DELETE FROM messages WHERE chat_jid = ?", (ANA,))
        dst.commit()
        restore_chats(dst, rec, [ANA])
        dst.commit()
    finally:
        rec.close()
        dst.close()
    assert _rows(store)["st-5"][1:] == ("st-1", ANA)

    other = tmp_path / "other"
    a = Archive(other, "t")
    a.chat(ANA, "Ana")
    a.msg(ANA, NOW_UNIX, "hi", sender=ANA)
    a.close()
    merge_archive(other, "t", store_path(store, "t"))
    db = sqlite3.connect(store_path(other, "t"))
    got = db.execute("SELECT reply_to FROM messages "
                     "WHERE stanza_id = 'st-5'").fetchone()
    db.close()
    assert got == ("st-1",)


# ---- the Messages page -----------------------------------------------------

def _reply_archive(root):
    a = Archive(root)
    a.conn.execute("INSERT OR REPLACE INTO contacts VALUES(?, ?)",
                   (ANA, "Ana"))
    a.chat(ANA, "Ana")
    a.chat(GROUP, "Lake trip", group=True)
    t = NOW_UNIX - 7200
    a.msg(ANA, t, "Are we still on for Sunday?", sender=ANA)       # s1
    a.msg(ANA, t + 5, None, sender=ANA, mtype=1, media="a.jpg")    # s2
    for i in range(3, 40):
        a.msg(ANA, t + 10 * i, f"filler {i}")
    a.conn.execute(
        "INSERT INTO messages(stanza_id, chat_jid, src_pk, is_from_me, ts, "
        "message_type, text, reply_to, reply_to_sender) "
        "VALUES('r1', ?, 900, 1, ?, 0, 'Yes! See you there', 's1', ?), "
        "('r2', ?, 901, 1, ?, 0, 'Nice photo', 's2', ?), "
        "('r3', ?, 902, 1, ?, 0, 'What was that?', 'gone', ?)",
        (ANA, t + 900, ANA, ANA, t + 901, ANA, ANA, t + 902, ANA))
    a.close()


def test_browse_attaches_quotes(tmp_path):
    _reply_archive(tmp_path)
    page = browse.chat_messages(tmp_path, "tester", ANA)
    by_text = {m["text"]: m for m in page["messages"]}
    q = by_text["Yes! See you there"]["quote"]
    assert q["sender"] == "Ana" and q["text"] == "Are we still on for Sunday?"
    assert by_text["Nice photo"]["quote"]["text"] == "📷 Photo"
    assert by_text["What was that?"]["quote"] == {"missing": True}
    assert by_text["filler 5"]["quote"] is None


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_page_draws_the_quote_and_jumps_to_it(app, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from test_messages_page import FakeWin, _pump

    from whatsapp_recall.qtmessages import ROLE_ITEM, MessagesPage

    _reply_archive(tmp_path)
    win = FakeWin(tmp_path)
    page = MessagesPage(win)
    page.resize(1000, 700)
    page.show()
    page.load()
    _pump(app)
    page.open_chat(ANA)
    _pump(app)
    model, view = page.conv_model, page.view
    rows = {model.index(i).data(ROLE_ITEM)["m"]["text"]: model.index(i)
            for i in range(model.rowCount())
            if model.index(i).data(ROLE_ITEM)["kind"] == "msg"}
    reply, plain = rows["Yes! See you there"], rows["filler 38"]
    delegate = view.itemDelegate()
    assert delegate.sizeHint(None, reply).height() > \
        delegate.sizeHint(None, plain).height() + 20
    view.scrollTo(reply)
    _pump(app)
    rect = delegate.quote_rect(reply.data(ROLE_ITEM), view.visualRect(reply))
    assert rect is not None
    target = reply.data(ROLE_ITEM)["m"]["quote"]["rowid"]
    QTest.mouseClick(view.viewport(), Qt.LeftButton,
                     pos=rect.center().toPoint())
    _pump(app)
    assert page.highlight_rowid == target


# ---- the CSV ---------------------------------------------------------------

def _csv_rows(path):
    import csv
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def test_csv_marks_captions_and_names_the_reply(tmp_path):
    from whatsapp_recall.export import REPLY_HEADER, run_export
    _, store, _, _ = _sync(tmp_path)
    report = run_export(store, tmp_path / "exports", "t", "all")
    rows = {r["message"]: r for r in _csv_rows(report.export_file)}
    assert "[photo] Sunset at the lake" in rows
    assert "[document] lease-draft.pdf" in rows
    assert rows["Sounds good"][REPLY_HEADER] == "Ana: Dinner at 8?"
    assert rows["Dinner at 8?"][REPLY_HEADER] == ""
    assert "my status" not in rows                  # Status stays out


def test_split_csv_has_the_reply_column(tmp_path):
    from whatsapp_recall.export import REPLY_HEADER, run_split_export
    _, store, _, _ = _sync(tmp_path)
    out = tmp_path / "drive"
    run_split_export(store, tmp_path / "exports", "t", out)
    files = [f for f in out.rglob("*.csv")]
    assert files
    rows = [r for f in files for r in _csv_rows(f)]
    assert any(r[REPLY_HEADER] == "Ana: Dinner at 8?" for r in rows)
