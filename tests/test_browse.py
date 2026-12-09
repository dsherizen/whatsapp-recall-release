"""The Messages page's query layer (browse.py), against fake archives.

Pinned:
* chats come newest first, each with a preview of its last real message
  ("You: …", "Name: …" in groups, media labels), and chats with nothing to
  show come last;
* a conversation pages cleanly: the newest page, older and newer pages
  that meet without gaps or repeats, and a window around a search hit;
* rows with nothing to show (security notices, bare group notices) are left
  out everywhere, so paging and counts agree with the screen;
* search finds words newest first, Hebrew included, matches prefixes while
  typing, never raises on punctuation, quotes or FTS keywords, honours every
  filter, and caps the list;
* nothing writes: the archive file is byte-for-byte and mtime unchanged.
"""

import hashlib
import os
import random
import time

import pytest

from whatsapp_recall import browse
from whatsapp_recall.store import open_store, store_path

DAY = 86400
ME = None                                   # is_from_me rows carry no sender

FAMILY = "120363001@g.us"
FALCON = "120363002@g.us"
DANIEL = "15550001111@s.whatsapp.net"
RINA = "972501234567@s.whatsapp.net"
QUIET = "15550002222@s.whatsapp.net"        # only events WhatsApp kept no text for
STATUS = "status@broadcast"

PEOPLE = {
    "15550003333@s.whatsapp.net": "Mom",
    "15550004444@s.whatsapp.net": "Dad",
    "15550005555@s.whatsapp.net": "Sarah",
    DANIEL: "Daniel Weiss",
    "15550006666@s.whatsapp.net": "Leah Adler",
    "15550007777@s.whatsapp.net": "Moshe Katz",
    RINA: "רינה לוי",
}


def _jid(name):
    return next(j for j, n in PEOPLE.items() if n == name)


class Archive:
    """Writes a fake archive the way sync does (open_store + inserts)."""

    def __init__(self, store_root, user="tester", now=None):
        self.path = store_path(store_root, user)
        self.conn = open_store(self.path)
        self.now = int(now or time.time())
        self.n = 0
        self.conn.execute("INSERT INTO sync_state VALUES('tz_name', "
                          "'America/New_York') ON CONFLICT(key) DO UPDATE "
                          "SET value=excluded.value")
        self.conn.execute("INSERT INTO sync_state VALUES('tz_offset_minutes',"
                          " '-240') ON CONFLICT(key) DO UPDATE SET "
                          "value=excluded.value")
        for jid, name in PEOPLE.items():
            self.conn.execute("INSERT OR REPLACE INTO contacts VALUES(?, ?)",
                              (jid, name))

    def chat(self, jid, name, group=False, session=None):
        self.conn.execute(
            "INSERT OR REPLACE INTO chats VALUES(?, ?, ?, ?, 0, NULL)",
            (jid, name, (1 if group else 0) if session is None else session,
             1 if group else 0))

    def msg(self, jid, ts, text=None, sender=ME, mtype=0, media=None,
            size=None, name=None):
        self.n += 1
        mine = sender is ME
        self.conn.execute(
            "INSERT INTO messages(stanza_id, chat_jid, src_pk, sender_jid, "
            "sender_name, is_from_me, ts, message_type, text, media_path, "
            "media_size) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (f"s{self.n}", jid, self.n, None if mine else sender,
             None if mine else (name if name is not None
                                else PEOPLE.get(sender)),
             1 if mine else 0, ts, mtype, text, media, size))
        self.conn.execute("UPDATE chats SET last_message_ts = max("
                          "COALESCE(last_message_ts, 0), ?) WHERE jid=?",
                          (ts or 0, jid))
        return self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    def close(self):
        self.conn.commit()
        self.conn.close()
        return self.path


def make_archive(store_root, user="tester", big=1200, now=None):
    """A realistic little archive (fake people and words):

    * "Family 👨‍👩‍👧": a group, Hebrew and English with emoji, 40 days;
    * "Project Falcon": a busy group of `big` messages, with photos, voice
      notes, documents, a location, a sticker, deleted messages, a group
      notice and security notices;
    * Daniel Weiss and רינה לוי: one-on-one chats;
    * a chat with only security notices (nothing to show), 20 small
      chats, and a status update that never shows."""
    a = Archive(store_root, user, now)
    rnd = random.Random(7)
    now = a.now
    a.chat(FAMILY, "Family 👨‍👩‍👧", group=True)
    a.chat(FALCON, "Project Falcon", group=True)
    a.chat(DANIEL, "Daniel Weiss")
    a.chat(RINA, "רינה לוי")
    a.chat(QUIET, "Quiet Contact")
    a.chat(STATUS, None, session=3)

    lines_he = ["שלום! מה שלומכם?", "שבת שלום לכולם 🕯️🕯️",
                "מי מגיע ביום שישי?", "אני אביא עוגה 🎂", "תודה רבה ❤️",
                "הילדים נהנו מאוד מהטיול", "נדבר מחר בבוקר"]
    lines_en = ["Running 10 minutes late, sorry!", "Can someone pick up "
                "bread on the way? 🍞", "Photos from today are amazing 😍",
                "Happy birthday Sarah!!! 🎉🎉", "Who's driving on Sunday?",
                "Don't forget the e-mail from the school",
                "Love you all ❤️"]
    family = ["Mom", "Dad", "Sarah"]
    for d in range(40, -1, -1):
        base = now - d * DAY - 6 * 3600
        for k in range(rnd.randint(2, 6)):
            ts = base + k * rnd.randint(60, 2400)
            if ts > now:
                continue
            who = rnd.choice(family + ["me"])
            text = rnd.choice(lines_he if rnd.random() < 0.45 else lines_en)
            a.msg(FAMILY, ts, text, sender=ME if who == "me" else _jid(who))

    team = ["Daniel Weiss", "Leah Adler", "Moshe Katz"]
    words = ["budget", "timeline", "deck", "client call", "forecast",
             "contract", "launch", "review", "invoice", "kickoff"]
    start = now - 90 * DAY
    step = (90 * DAY) // max(1, big)
    for i in range(big):
        ts = start + i * step + rnd.randint(0, step // 2)
        who = rnd.choice(team + ["me", "me"])
        sender = ME if who == "me" else _jid(who)
        w = rnd.choice(words)
        a.msg(FALCON, ts, f"Falcon update {i}: the {w} looks good, "
              f"let's keep going.", sender=sender)
    t0 = now - 2 * DAY
    a.msg(FALCON, t0, "Here's the site visit 📸", sender=_jid("Leah Adler"),
          mtype=1, media="Media/120363002@g.us/a/b/photo1.jpg", size=231000)
    a.msg(FALCON, t0 + 60, None, sender=_jid("Moshe Katz"), mtype=3,
          media="Media/120363002@g.us/a/b/voice.opus", size=40000)
    a.msg(FALCON, t0 + 120, "Q3-forecast.pdf", sender=ME, mtype=8,
          media="Media/120363002@g.us/a/b/doc.pdf", size=880000)
    a.msg(FALCON, t0 + 180, None, sender=_jid("Daniel Weiss"), mtype=5)
    a.msg(FALCON, t0 + 240, None, sender=_jid("Leah Adler"), mtype=15,
          media="Media/x/sticker.webp", size=12000)
    a.msg(FALCON, t0 + 300, None, sender=_jid("Moshe Katz"), mtype=14)
    a.msg(FALCON, t0 + 360, "This one was deleted on the phone later",
          sender=_jid("Daniel Weiss"), mtype=14)
    a.msg(FALCON, t0 + 420, "Daniel added Leah", sender=_jid("Daniel Weiss"),
          mtype=6)
    a.msg(FALCON, t0 + 480, None, sender=_jid("Moshe Katz"), mtype=6)
    a.msg(FALCON, t0 + 540, None, sender=_jid("Leah Adler"), mtype=10)
    a.msg(FALCON, now - 3600, "Great work everyone, the needle moved "
          "this week 🚀", sender=ME)

    for d in range(12, 0, -1):
        ts = now - d * DAY + 3600
        a.msg(DANIEL, ts, f"Call at {d + 1}pm? I have the contract draft.",
              sender=DANIEL)
        a.msg(DANIEL, ts + 300, "Sounds good, talk then 👍", sender=ME)
    a.msg(DANIEL, now - 5 * 3600, "Found the needle in the haystack: "
          "clause 7(b).", sender=DANIEL)

    a.msg(RINA, now - 3 * DAY, "היי, מה המצב? 😊", sender=RINA)
    a.msg(RINA, now - 3 * DAY + 600, "הכל טוב! נדבר בשבוע הבא", sender=ME)
    a.msg(RINA, now - DAY, "שלחתי לך את המסמך, תעדכן אותי",
          sender=RINA)

    a.msg(QUIET, now - 20 * DAY, None, sender=QUIET, mtype=10)
    a.msg(STATUS, now - 600, "status text that never shows", sender=DANIEL)

    names = ["Avi", "Bina", "Chaim", "Dina", "Eli", "Faye", "Gil", "Hadas",
             "Itai", "Juli", "Kobi", "Lior", "Maya", "Noa", "Oren", "Pnina",
             "Rafi", "Shira", "Tal", "Uri"]
    for i, name in enumerate(names):
        jid = f"1555010{i:04d}@s.whatsapp.net"
        a.chat(jid, f"{name} {rnd.choice(['Cohen', 'Levi', 'Mizrahi'])}")
        for k in range(rnd.randint(1, 5)):
            a.msg(jid, now - (5 + i * 3) * DAY + k * 400,
                  rnd.choice(lines_en), sender=rnd.choice([ME, jid]))
    return a.close()


@pytest.fixture
def archive(tmp_path):
    root = tmp_path / "store"
    make_archive(root, big=600)
    return root


def _chats(root):
    return {c["jid"]: c for c in browse.list_chats(root, "tester")["chats"]}


# --- the chat list -----------------------------------------------------------

def test_chats_newest_first_with_previews(archive):
    res = browse.list_chats(archive, "tester")
    jids = [c["jid"] for c in res["chats"]]
    assert jids[0] == FALCON                    # its newest is an hour old
    assert STATUS not in jids                   # status never shows
    assert jids[-1] == QUIET                    # nothing to show: last
    c = _chats(archive)
    assert c[FALCON]["preview"].startswith("Great work everyone")
    assert c[FALCON]["preview_from_me"] is True
    assert c[DANIEL]["preview"].startswith("Found the needle")
    assert c[DANIEL]["preview_sender"] is None  # 1:1: no name prefix
    assert c[QUIET]["count"] == 0 and c[QUIET]["preview"] == ""
    assert res["zone"] is not None
    assert res["messages"] == sum(x["count"] for x in res["chats"])


def test_group_preview_names_the_sender(tmp_path):
    root = tmp_path / "store"
    a = Archive(root)
    a.chat(FAMILY, "Family", group=True)
    a.msg(FAMILY, a.now - 60, "שבת שלום", sender=_jid("Mom"))
    a.close()
    c = _chats(root)[FAMILY]
    assert c["preview_sender"] == "Mom" and c["preview"] == "שבת שלום"


def test_media_preview_uses_the_label(tmp_path):
    root = tmp_path / "store"
    a = Archive(root)
    a.chat(DANIEL, "Daniel")
    a.msg(DANIEL, a.now - 60, None, sender=DANIEL, mtype=1,
          media="Media/x.jpg")
    a.close()
    assert _chats(root)[DANIEL]["preview"] == "📷 Photo"


def test_counts_leave_out_what_shows_nothing(archive):
    c = _chats(archive)
    # Falcon: `big` texts plus photo, voice, doc, location, sticker, two
    # deleted, the notice with text and the last text; not the bare notice
    # nor the security notice.
    assert c[FALCON]["count"] == 600 + 9


# --- labels --------------------------------------------------------------------

@pytest.mark.parametrize("mtype,text,path,label", [
    (0, "hi", None, ""),
    (7, "https://example.com", None, ""),
    (1, None, "a.jpg", "📷 Photo"),
    (2, "caption", "a.mp4", "🎥 Video"),
    (3, None, "Media/v.opus", "🎤 Voice message"),
    (3, None, "Media/song.mp3", "🎵 Audio"),
    (4, None, None, "👤 Contact"),
    (5, None, None, "📍 Location"),
    (8, "report.pdf", "d.pdf", "📄 Document"),
    (11, None, "g.mp4", "🎞️ GIF"),
    (15, None, "s.webp", "🖼️ Sticker"),
    (14, None, None, "🚫 This message was deleted"),
    (14, "kept by the archive", None, ""),
    (59, None, "x.bin", "📎 Attachment"),
    (59, None, None, ""),
])
def test_type_labels(mtype, text, path, label):
    assert browse.label_for(mtype, text, path) == label


def test_kinds():
    assert browse.kind_of(14, "x") == "deleted"
    assert browse.kind_of(6, "Dan added Leah") == "notice"
    assert browse.kind_of(1, None) == "media"
    assert browse.kind_of(0, "hi") == "text"
    assert browse.kind_of(None, "hi") == "text"


# --- a conversation, page by page -----------------------------------------------

def test_newest_page_then_older_pages_meet_exactly(archive):
    first = browse.chat_messages(archive, "tester", FALCON, limit=200,
                                 info=True)
    msgs = first["messages"]
    assert len(msgs) == 200 and first["has_older"] is True
    assert first["has_newer"] is False
    assert msgs[-1]["text"].startswith("Great work everyone")
    assert [browse.key_of(m) for m in msgs] == sorted(
        browse.key_of(m) for m in msgs)            # oldest first
    seen = [m["rowid"] for m in msgs]
    page = first
    while page["has_older"]:
        page = browse.chat_messages(archive, "tester", FALCON,
                                    before=browse.key_of(page["messages"][0]
                                                         if page is not first
                                                         else msgs[0]),
                                    limit=200)
        msgs = page["messages"] + msgs
        seen = [m["rowid"] for m in page["messages"]] + seen
    assert len(seen) == len(set(seen)) == first["chat"]["count"] == 609
    keys = [browse.key_of(m) for m in msgs]
    assert keys == sorted(keys)


def test_newer_pages_after_a_jump(archive):
    hits = browse.search(archive, "tester", "Falcon update 100")["results"]
    target = next(r for r in hits if r["jid"] == FALCON)["rowid"]
    win = browse.chat_messages(archive, "tester", FALCON, around=target,
                               limit=50)
    rowids = [m["rowid"] for m in win["messages"]]
    assert target in rowids and win["target"] == target
    assert 20 <= rowids.index(target) <= 30          # in the middle
    assert win["has_older"] and win["has_newer"]
    after = browse.chat_messages(archive, "tester", FALCON,
                                 after=browse.key_of(win["messages"][-1]),
                                 limit=50)
    assert after["messages"][0]["rowid"] not in rowids
    assert browse.key_of(after["messages"][0]) > browse.key_of(
        win["messages"][-1])


def test_around_a_gone_message_shows_the_newest(archive):
    res = browse.chat_messages(archive, "tester", FALCON, around=10 ** 9,
                               limit=20)
    assert res["target"] is None
    assert res["messages"][-1]["text"].startswith("Great work everyone")


def test_messages_carry_what_the_bubble_needs(archive):
    msgs = browse.chat_messages(archive, "tester", FALCON,
                                limit=30)["messages"]
    by_text = {m["text"]: m for m in msgs if m["text"]}
    doc = by_text["Q3-forecast.pdf"]
    assert doc["from_me"] and doc["sender"] is None
    assert doc["label"] == "📄 Document" and doc["kind"] == "media"
    photo = by_text["Here's the site visit 📸"]
    assert photo["sender"] == "Leah Adler" and photo["label"] == "📷 Photo"
    kept = by_text["This one was deleted on the phone later"]
    assert kept["kind"] == "deleted" and kept["label"] == ""
    notice = by_text["Daniel added Leah"]
    assert notice["kind"] == "notice"
    labels = [m["label"] for m in msgs]
    assert "🎤 Voice message" in labels and "📍 Location" in labels
    assert "🚫 This message was deleted" in labels
    assert all(m["type"] != browse.SECURITY for m in msgs)
    assert not any(m["type"] == browse.NOTICE and not m["text"]
                   for m in msgs)


def test_chat_info_and_an_empty_chat(archive):
    res = browse.chat_messages(archive, "tester", QUIET, info=True)
    assert res["messages"] == [] and res["chat"]["count"] == 0
    assert browse.chat_messages(archive, "tester", "nope@g.us",
                                info=True)["chat"] is None


def test_undated_messages_page_as_the_oldest(tmp_path):
    root = tmp_path / "store"
    a = Archive(root)
    a.chat(DANIEL, "Daniel")
    old = a.msg(DANIEL, None, "no date", sender=DANIEL)
    for i in range(5):
        a.msg(DANIEL, a.now - 100 + i, f"m{i}", sender=DANIEL)
    a.close()
    first = browse.chat_messages(root, "tester", DANIEL, limit=3)
    older = browse.chat_messages(root, "tester", DANIEL,
                                 before=browse.key_of(first["messages"][0]),
                                 limit=3)
    assert older["messages"][0]["rowid"] == old
    assert not older["has_older"]


# --- search ---------------------------------------------------------------------

def test_search_newest_first_with_marked_snippets(archive):
    res = browse.search(archive, "tester", "needle")
    texts = [r["snippet"] for r in res["results"]]
    assert len(texts) == 2
    assert res["results"][0]["jid"] == FALCON       # an hour ago
    assert res["results"][1]["jid"] == DANIEL       # five hours ago
    assert f"{browse.MARK_START}needle{browse.MARK_END}" in texts[0]
    assert res["total"] == 2 and not res["capped"]


def test_search_hebrew_and_prefix_while_typing(archive):
    assert browse.search(archive, "tester", "שבת")["total"] > 0
    typed = browse.search(archive, "tester", "שלו")      # half a word
    assert typed["total"] > 0
    whole = browse.search(archive, "tester", "שלו ")      # a finished word
    assert whole["total"] == 0
    assert browse.search(archive, "tester", "contr")["total"] > 0


def test_phrases_and_hyphens(archive):
    assert browse.search(archive, "tester", '"talk then"')["total"] == 12
    assert browse.search(archive, "tester", "e-mail")["total"] > 0
    assert browse.search(archive, "tester", '"talk then')["total"] == 12


@pytest.mark.parametrize("nasty", [
    '"', '""', '"""', "'", "AND", "OR NOT", "NEAR(", "a:b", "*", "-", "^",
    "(", ")", "{}", "\\", "a AND", "hello OR", 'he said "hi', "--help",
    "7(b)", "c++", "x*", "𝓗𝓮𝓵𝓵𝓸", "👍", "%_%", ";DROP TABLE messages;",
    "a" * 300,
])
def test_punctuation_never_raises(archive, nasty):
    res = browse.search(archive, "tester", nasty)
    assert isinstance(res["results"], list)


def test_fts_query_shapes():
    assert browse.fts_query("") is None
    assert browse.fts_query("  - ! ") is None
    assert browse.fts_query("meet") == '"meet"*'
    assert browse.fts_query("meet ") == '"meet"'
    assert browse.fts_query("a") == '"a"'                # too short to prefix
    assert browse.fts_query('say "hi there"') == '"say" "hi there"'
    assert browse.fts_query('say "hi the') == '"say" "hi the"*'
    assert browse.fts_query('x AND yes') == '"x" "AND" "yes"*'
    assert browse.fts_query('a"b') == '"a" "b"'


def test_search_filters(archive):
    falcon = browse.search(archive, "tester", "falcon", chat=FALCON)
    assert falcon["total"] >= 600 and all(r["jid"] == FALCON
                                          for r in falcon["results"])
    mine = browse.search(archive, "tester", "falcon", sender="me")
    assert mine["total"] and all(r["from_me"] for r in mine["results"])
    leah = _jid("Leah Adler")
    hers = browse.search(archive, "tester", "falcon", sender=leah)
    assert hers["total"] and all(r["sender"] == "Leah Adler"
                                 for r in hers["results"])
    assert mine["total"] + hers["total"] < falcon["total"]
    now = int(time.time())
    recent = browse.search(archive, "tester", "falcon", since=now - 7 * DAY)
    assert 0 < recent["total"] < falcon["total"]
    assert all(r["ts"] >= now - 7 * DAY for r in recent["results"])
    old = browse.search(archive, "tester", "falcon", until=now - 60 * DAY)
    assert all(r["ts"] <= now - 60 * DAY for r in old["results"])
    assert old["total"] + recent["total"] < falcon["total"]


def test_search_caps_newest_first(archive):
    res = browse.search(archive, "tester", "falcon", limit=50)
    assert res["capped"] and len(res["results"]) == 50
    assert res["total"] >= 600
    ts = [r["ts"] for r in res["results"]]
    assert ts == sorted(ts, reverse=True)


def test_status_updates_never_match(archive):
    assert browse.search(archive, "tester", "status text")["total"] == 0


def test_senders(archive):
    people = browse.senders(archive, "tester", FALCON)
    keys = {p["key"] for p in people}
    assert "me" in keys and _jid("Leah Adler") in keys
    assert next(p for p in people if p["key"] == "me")["name"] == "You"
    counts = [p["count"] for p in people]
    assert counts == sorted(counts, reverse=True)
    everyone = browse.senders(archive, "tester")
    assert {_jid("Mom"), RINA} <= {p["key"] for p in everyone}
    assert DANIEL in {p["key"] for p in everyone}


# --- read-only ---------------------------------------------------------------------

def test_browsing_never_writes(archive):
    db = store_path(archive, "tester")
    before = (hashlib.sha256(db.read_bytes()).hexdigest(),
              os.stat(db).st_mtime_ns)
    browse.list_chats(archive, "tester")
    res = browse.chat_messages(archive, "tester", FALCON, info=True)
    browse.chat_messages(archive, "tester", FALCON,
                         before=browse.key_of(res["messages"][0]))
    browse.search(archive, "tester", "needle", sender="me")
    browse.senders(archive, "tester")
    after = (hashlib.sha256(db.read_bytes()).hexdigest(),
             os.stat(db).st_mtime_ns)
    assert before == after


def test_a_big_chat_pages_fast(tmp_path):
    root = tmp_path / "store"
    make_archive(root, big=20000)
    t0 = time.perf_counter()
    first = browse.chat_messages(root, "tester", FALCON, info=True)
    browse.chat_messages(root, "tester", FALCON,
                         before=browse.key_of(first["messages"][0]))
    browse.list_chats(root, "tester")
    assert time.perf_counter() - t0 < 2.0
