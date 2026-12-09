"""Tests for the Cowork plugin's standalone query engine (whatsapp_query.py).

Runs the script as a subprocess (as Cowork will) against a synthetic store and
checks the JSON. Captures stdout as bytes + decodes UTF-8, so console encoding
never interferes."""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from whatsapp_recall.store import (
    add_chat_tag,
    open_store,
    set_state,
    store_path,
)

SCRIPT = (Path(__file__).resolve().parents[1]
          / "cowork-plugin" / "scripts" / "whatsapp_query.py")
NOW = int(time.time())
DAY = 86400


def build_store(tmp_path):
    db = store_path(tmp_path / "store", "tester")
    conn = open_store(db)
    conn.executemany(
        "INSERT INTO chats(jid,name,session_type,is_group,archived,"
        "last_message_ts) VALUES(?,?,?,?,?,?)", [
            ("A@s.whatsapp.net", "Alice", 0, 0, 0, NOW),
            ("B@s.whatsapp.net", "Bob", 0, 0, 0, NOW),
            # Carol has an out-of-range last_message_ts -> must not crash.
            ("C@s.whatsapp.net", "Carol", 0, 0, 0, 99999999999999),
        ])
    conn.executemany(
        "INSERT INTO messages(chat_jid,stanza_id,is_from_me,sender_jid,"
        "sender_name,ts,text) VALUES(?,?,?,?,?,?,?)", [
            # Alice: they spoke last -> a call-back
            ("A@s.whatsapp.net", "a1", 0, "A@s.whatsapp.net", "Alice",
             NOW - 2 * DAY, "you around to talk about the deal?"),
            ("A@s.whatsapp.net", "a2", 0, "A@s.whatsapp.net", "Alice",
             NOW - 1 * DAY, "let me know"),
            # Bob: I spoke last -> NOT a call-back
            ("B@s.whatsapp.net", "b1", 0, "B@s.whatsapp.net", "Bob",
             NOW - 2 * DAY, "hey"),
            ("B@s.whatsapp.net", "b2", 1, None, None, NOW - 1 * DAY, "on it"),
            # Carol: I spoke last -> NOT a call-back
            ("C@s.whatsapp.net", "c1", 1, None, None, NOW - 1 * DAY, "ok"),
        ])
    set_state(conn, "last_sync_at", "2026-07-15T00:00:00+00:00")
    conn.commit()
    add_chat_tag(conn, "A@s.whatsapp.net", "work")     # Alice -> work
    add_chat_tag(conn, "B@s.whatsapp.net", "family")   # Bob -> family
    conn.close()
    return db


def drop_tags_table(db):
    """Simulate a pre-v3 archive that has no chat_tags table yet."""
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE chat_tags")
    conn.commit()
    conn.close()


def run(db, *args):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), *args],
        capture_output=True)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(proc.stdout.decode("utf-8"))


def test_status(tmp_path):
    d = run(build_store(tmp_path), "status")
    assert d["messages"] == 5
    assert d["chats"] == 3
    assert "stale" in d


def test_callback_only_lists_chats_where_they_spoke_last(tmp_path):
    d = run(build_store(tmp_path), "callback", "--days", "3650")
    names = [w["name"] for w in d["waiting_on_you"]]
    assert names == ["Alice"]          # Bob and Carol: I spoke last
    assert d["total_unanswered"] == 1
    assert d["waiting_on_you"][0]["days_waiting"] >= 1


def test_search_finds_message(tmp_path):
    d = run(build_store(tmp_path), "search", "deal")
    assert d["count"] == 1
    assert "<<deal>>" in d["messages"][0]["snippet"]
    assert d["messages"][0]["sender"] == "Alice"


def test_list_chats_survives_out_of_range_timestamp(tmp_path):
    d = run(build_store(tmp_path), "list-chats")
    carol = [c for c in d["chats"] if c["name"] == "Carol"]
    assert len(carol) == 1
    assert carol[0]["last_message_at"] is None   # bad ts -> None, not a crash


def test_missing_db_reports_error_not_crash(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--db",
         str(tmp_path / "nope.db"), "status"], capture_output=True)
    assert proc.returncode == 1
    assert "error" in json.loads(proc.stdout.decode("utf-8"))


def test_list_chats_reports_tags(tmp_path):
    d = run(build_store(tmp_path), "list-chats")
    by = {c["name"]: c for c in d["chats"]}
    assert by["Alice"]["tags"] == ["work"]
    assert by["Bob"]["tags"] == ["family"]
    assert by["Carol"]["tags"] == []


def test_tags_command_lists_tags_with_counts(tmp_path):
    d = run(build_store(tmp_path), "tags")
    assert {t["tag"]: t["chat_count"] for t in d["tags"]} == {"work": 1,
                                                              "family": 1}


def test_search_tag_filter_scopes_results(tmp_path):
    db = build_store(tmp_path)
    # "deal" lives in Alice's chat, which is tagged work (not family).
    assert run(db, "search", "deal", "--tag", "work")["count"] == 1
    assert run(db, "search", "deal", "--tag", "family")["count"] == 0


def test_tag_filter_is_case_insensitive(tmp_path):
    assert run(build_store(tmp_path), "search", "deal",
               "--tag", "WORK")["count"] == 1


def test_callback_tag_filter(tmp_path):
    db = build_store(tmp_path)
    work = run(db, "callback", "--days", "3650", "--tag", "work")
    assert [w["name"] for w in work["waiting_on_you"]] == ["Alice"]
    # Bob is family but I spoke last -> not a call-back; so family yields none.
    assert run(db, "callback", "--days", "3650",
               "--tag", "family")["count"] == 0


def test_tags_command_without_table_is_empty(tmp_path):
    db = build_store(tmp_path)
    drop_tags_table(db)
    d = run(db, "tags")
    assert d["tags"] == []
    assert "note" in d


def test_tag_filter_without_table_errors_clearly(tmp_path):
    db = build_store(tmp_path)
    drop_tags_table(db)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db),
         "search", "deal", "--tag", "work"], capture_output=True)
    assert proc.returncode == 1
    assert "no tags" in json.loads(
        proc.stdout.decode("utf-8"))["error"].lower()


# ---------- Phase 20: freshness, local time, system notices ----------

def _store_with_state(tmp_path, **state):
    db = build_store(tmp_path)
    conn = open_store(db)
    for k, v in state.items():
        set_state(conn, k, v)
    conn.commit()
    conn.close()
    return db


def _iso_days_ago(days):
    import datetime as _dt
    return (_dt.datetime.now(_dt.timezone.utc)
            - _dt.timedelta(days=days)).isoformat()


def test_freshness_is_about_the_last_sync(tmp_path):
    """A 3-week-old archive used to read as fresh (the rule was newest
    message > 35 days). Now: no sync for 3+ days = stale."""
    d = run(_store_with_state(tmp_path, last_sync_at=_iso_days_ago(22)),
            "status")
    assert d["stale"] is True
    assert 21.5 < d["days_since_sync"] < 22.5
    d = run(_store_with_state(tmp_path / "b", last_sync_at=_iso_days_ago(0.5)),
            "status")
    assert d["stale"] is False


def _evening_store(tmp_path, **tz):
    """One message at 2026-07-01 23:30 New York time = 03:30 UTC on July 2."""
    import datetime as _dt
    db = store_path(tmp_path / "store", "tester")
    conn = open_store(db)
    conn.execute("INSERT INTO chats(jid,name,session_type,is_group,archived,"
                 "last_message_ts) VALUES('A@s.whatsapp.net','Alice',0,0,0,1)")
    ts = int(_dt.datetime(2026, 7, 2, 3, 30, tzinfo=_dt.timezone.utc)
             .timestamp())
    conn.execute("INSERT INTO messages(chat_jid,stanza_id,is_from_me,"
                 "sender_name,ts,text) VALUES('A@s.whatsapp.net','e1',0,"
                 "'Alice',?,'late evening note')", (ts,))
    set_state(conn, "last_sync_at", _iso_days_ago(0))
    for k, v in tz.items():
        set_state(conn, k, v)
    conn.commit()
    conn.close()
    return db


def test_times_are_shown_and_filtered_in_local_time(tmp_path):
    db = _evening_store(tmp_path, tz_name="America/New_York",
                        tz_offset_minutes="-240")
    d = run(db, "search", "evening")
    assert d["messages"][0]["at"] == "2026-07-01 23:30"   # not July 2
    assert d["freshness"]["timezone"] == "America/New_York"
    # "On July 1st" in local terms includes it; "since July 2nd" doesn't.
    assert run(db, "search", "evening", "--since", "2026-07-01",
               "--until", "2026-07-01T23:59")["count"] == 1
    assert run(db, "search", "evening", "--since", "2026-07-02")["count"] == 0
    buckets = run(db, "activity", "--granularity", "month")["buckets"]
    assert buckets == [{"period": "2026-07", "message_count": 1}]


def test_unknown_zone_falls_back_to_recorded_offset(tmp_path):
    db = _evening_store(tmp_path, tz_name="Not/AZone",
                        tz_offset_minutes="-240")
    d = run(db, "search", "evening")
    assert d["messages"][0]["at"] == "2026-07-01 23:30"
    assert d["freshness"]["timezone"] == "UTC-04:00"


def test_old_archive_without_zone_stays_utc(tmp_path):
    d = run(_evening_store(tmp_path), "search", "evening")
    assert d["messages"][0]["at"] == "2026-07-02 03:30"
    assert d["freshness"]["timezone"] == "UTC"


def test_callback_ignores_system_notices(tmp_path):
    """Bob's last row is a 'security code changed' notice (type 10, from his
    side). The last real message was mine, so he's not waiting on me.
    Alice's last real message is text, so she is."""
    db = build_store(tmp_path)
    conn = open_store(db)
    conn.execute("INSERT INTO messages(chat_jid,stanza_id,is_from_me,"
                 "sender_jid,ts,message_type,text) VALUES('B@s.whatsapp.net',"
                 "'b3',0,'B@s.whatsapp.net',?,10,NULL)", (NOW - 3600,))
    conn.execute("UPDATE messages SET message_type=0")
    conn.execute("UPDATE messages SET message_type=10 WHERE stanza_id='b3'")
    conn.commit()
    conn.close()
    d = run(db, "callback", "--days", "3650")
    names = [w["name"] for w in d["waiting_on_you"]]
    assert names == ["Alice"]
    assert d["waiting_on_you"][0]["last_kind"] == "text"
