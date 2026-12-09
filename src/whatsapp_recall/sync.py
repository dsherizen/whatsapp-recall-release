"""Milestone 2: parse ChatStorage.sqlite into the per-user master store.

First run is a full parse; later runs only process source rows with
Z_PK above the stored high-water mark. The source schema is asserted
column-by-column before any parsing — schema drift fails loudly (ADR 0002).
"""

import datetime
import json
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from whatsapp_recall import localtz
from whatsapp_recall.locks import LockBusy, sync_lock
from whatsapp_recall.recovery import (
    STASH_DAYS,
    drop_stashed,
    expire_stash,
    open_recovery,
    recovery_path,
    restore_chats,
    stash_chats,
    stashed_jids,
    unofferable_jids,
)
from whatsapp_recall.selection import (
    included_jids,
    left_out_jids,
    load_selection,
    record_pending,
    selection_status,
    update_selection,
)
from whatsapp_recall.store import (
    connect_readonly,
    get_state,
    open_store,
    scrub,
    set_state,
    store_path,
)
from whatsapp_recall.verify import (
    APP_AUTO,
    APP_LABELS,
    APP_WHATSAPP,
    APPLE_EPOCH_OFFSET,
    VerifyError,
    materialize_chatstorage,
    new_extract_dir,
)

# Source columns we read; any missing one is a hard failure (schema drift).
REQUIRED_SOURCE_COLUMNS = {
    "ZWACHATSESSION": ["Z_PK", "ZCONTACTJID", "ZPARTNERNAME", "ZSESSIONTYPE",
                       "ZARCHIVED", "ZLASTMESSAGEDATE"],
    "ZWAMESSAGE": ["Z_PK", "ZSTANZAID", "ZCHATSESSION", "ZGROUPMEMBER",
                   "ZMEDIAITEM", "ZISFROMME", "ZFROMJID", "ZPUSHNAME",
                   "ZTEXT", "ZMESSAGEDATE", "ZMESSAGETYPE"],
    "ZWAGROUPMEMBER": ["Z_PK", "ZMEMBERJID", "ZCONTACTNAME", "ZFIRSTNAME"],
    "ZWAPROFILEPUSHNAME": ["ZJID", "ZPUSHNAME"],
    "ZWAMEDIAITEM": ["Z_PK", "ZMEDIALOCALPATH", "ZFILESIZE"],
}


# Optional source columns (schema v4): read when present, NULL otherwise, so
# an older WhatsApp schema still syncs, just without captions and replies.
OPTIONAL_MEDIA_COLUMNS = ("ZTITLE", "ZMETADATA")

# Message types whose ZWAMEDIAITEM.ZTITLE is what the user typed or sees as
# the message: a photo, video or GIF caption, a document's file name. (A
# link's ZTITLE is the page title of its preview: the text already has the
# link, so it is left out.)
CAPTION_TYPES = (1, 2, 8, 11)

# Session types that are not conversations: 2 broadcast lists, 3 Status
# updates. Their rows stay in the archive, but never show as "new messages
# in" a chat.
NOT_A_CHAT = (2, 3)


def _varint(b: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = b[i]
        i += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, i
        if shift > 63:
            raise ValueError("varint too long")


def quoted_message(metadata) -> tuple[str | None, str | None]:
    """(stanza id, sender jid) of the message a reply quotes, from
    ZWAMEDIAITEM.ZMETADATA: a protobuf whose field 5 is the quoted stanza id
    and field 6 its sender (checked against a real backup: 97.6% of field 5
    values name a message in the same ChatStorage). (None, None) for a
    message that quotes nothing or a blob this doesn't understand: a bad
    blob must never stop a sync."""
    if not metadata:
        return None, None
    b = bytes(metadata)
    found: dict = {}
    i = 0
    try:
        while i < len(b) and len(found) < 2:
            key, i = _varint(b, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                _, i = _varint(b, i)
            elif wire == 1:
                i += 8
            elif wire == 5:
                i += 4
            elif wire == 2:
                n, i = _varint(b, i)
                if i + n > len(b):
                    break                 # truncated: keep what was whole
                if field in (5, 6) and field not in found:
                    found[field] = b[i:i + n]
                i += n
            else:
                break
    except (IndexError, ValueError):
        pass                              # keep the fields read before it

    def text(v):
        try:
            t = v.decode("utf-8").strip() if v is not None else ""
        except UnicodeDecodeError:
            return None
        return t if t and t.isprintable() else None
    stanza = text(found.get(5))
    return stanza, (text(found.get(6)) if stanza else None)


def caption_for(message_type, text, title):
    """The text a message shows: its own, else its caption (CAPTION_TYPES)."""
    if text:
        return text
    if message_type in CAPTION_TYPES and title and title.strip():
        return title.strip()
    return text


class SyncError(Exception):
    """Sync failed; message is user-facing."""


@dataclass
class SyncReport:
    user: str
    store_file: str
    full_sync: bool
    high_water_before: int
    high_water_after: int
    messages_upserted: int
    messages_skipped_no_chat: int
    chats_upserted: int
    contacts_known: int
    store_message_count: int
    updated_chats: list = None  # [(chat name or jid, new message count)], desc
    reset_reason: str | None = None  # set when a full re-sync was forced
    pending_retry: int = 0  # orphaned rows carried forward to retry next time
    import_mode: str = "all"  # "all" | "all_except" | "selected" (ADR 0010)
    pending_chats: int = 0         # undecided chats awaiting include/exclude
    purged_chats: int = 0          # newly-excluded chats removed this run
    backfilled_chats: int = 0      # newly-included chats fully re-read
    whatsapp_app: str = APP_WHATSAPP   # which app's chats (ADR 0009)
    restored_messages: int = 0     # brought back from the undo stash
    expired_stash_chats: int = 0   # undo copies older than STASH_DAYS deleted
    wal_bytes: int = 0             # ChatStorage WAL folded in (newest msgs)
    wal_note: str | None = None    # set if a WAL existed but couldn't be used


def assert_source_schema(src: sqlite3.Connection) -> None:
    for table, cols in REQUIRED_SOURCE_COLUMNS.items():
        try:
            present = {r[1] for r in src.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error as e:
            raise SyncError(f"Cannot inspect source table {table}: {e}") from e
        if not present:
            raise SyncError(
                f"Source ChatStorage.sqlite has no table {table}. WhatsApp "
                "schema has drifted; refusing to guess."
            )
        missing = [c for c in cols if c not in present]
        if missing:
            raise SyncError(
                f"Source table {table} is missing columns {missing}. "
                "WhatsApp schema has drifted; refusing to guess."
            )


def to_unix(core_data_ts) -> int | None:
    if core_data_ts is None:
        return None
    return int(core_data_ts + APPLE_EPOCH_OFFSET)


def build_name_maps(src: sqlite3.Connection) -> tuple[dict, dict]:
    """(partner_names, push_names): jid -> best known display name."""
    partner = {jid: name for jid, name in src.execute(
        "SELECT ZCONTACTJID, ZPARTNERNAME FROM ZWACHATSESSION "
        "WHERE ZCONTACTJID IS NOT NULL AND ZPARTNERNAME IS NOT NULL "
        "AND ZSESSIONTYPE = 0")}
    push = {jid: name for jid, name in src.execute(
        "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME "
        "WHERE ZJID IS NOT NULL AND ZPUSHNAME IS NOT NULL")}
    return partner, push


def list_source_chats(src: sqlite3.Connection) -> list[dict]:
    """Individual/group chats in the source with message counts — feeds the
    pre-sync picker and pending-new-chat detection (ADR 0005). Status
    broadcasts (session type 3) are not offered for selection."""
    counts = dict(src.execute(
        "SELECT ZCHATSESSION, COUNT(*) FROM ZWAMESSAGE "
        "WHERE ZCHATSESSION IS NOT NULL GROUP BY ZCHATSESSION"))
    rows = src.execute(
        "SELECT Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, "
        "ZLASTMESSAGEDATE FROM ZWACHATSESSION "
        "WHERE ZCONTACTJID IS NOT NULL AND ZSESSIONTYPE IN (0, 1)").fetchall()
    chats = [{"jid": jid, "name": name or jid,
              "is_group": 1 if stype == 1 else 0,
              "message_count": counts.get(pk, 0),
              "last_ts": to_unix(last)}
             for pk, jid, name, stype, last in rows]
    chats.sort(key=lambda c: -c["message_count"])
    return chats


def purge_chats(dst: sqlite3.Connection, jids) -> int:
    """Remove chats (and their messages and tags) from the store. Used when a
    chat's decision flips to excluded — 'Claude must never see it' means the
    rows must actually leave the file. FTS follows via the delete trigger.
    Returns the number of chats that had a row to remove."""
    n = 0
    for jid in jids:
        dst.execute("DELETE FROM messages WHERE chat_jid=?", (jid,))
        dst.execute("DELETE FROM chat_tags WHERE chat_jid=?", (jid,))
        cur = dst.execute("DELETE FROM chats WHERE jid=?", (jid,))
        n += 1 if cur.rowcount else 0
    return n


def stash_and_purge(dst: sqlite3.Connection, store_root: Path, user: str,
                    jids) -> int:
    """The reversible purge: copy the chats into the undo stash (committed
    there first, so it is durable before anything is deleted), then delete
    them from the store. The caller commits the store and then calls
    store.scrub(), so the deleted text doesn't linger in the file. Returns
    the number of chats removed.

    It also counts the purge (purge_gen), in the same transaction: any CSV
    copy made before it still holds these chats. Whoever runs next with the
    exports folder deletes the copies (export.remove_stale_csv), whichever
    path did the purge, a failed sync's clean-up and a merge included."""
    jids = set(jids)
    if not jids:
        return 0
    rec = open_recovery(store_root, user)
    try:
        stash_chats(dst, rec, jids)
    finally:
        rec.close()
    set_state(dst, "purge_gen", str(int(get_state(dst, "purge_gen") or 0) + 1))
    return purge_chats(dst, jids)


def archive_jids(dst: sqlite3.Connection) -> set:
    """Every chat with anything in the store: a chats row or any message."""
    return ({r[0] for r in dst.execute("SELECT jid FROM chats "
                                        "WHERE jid IS NOT NULL")}
            | {r[0] for r in dst.execute("SELECT DISTINCT chat_jid "
                                          "FROM messages")})


def enforce_selection_locked(store_root: Path, user: str, say=None) -> int:
    """Make the archive match the selection as it is right now: stash-and-
    purge every chat that may not be in it (in selected mode, anything not
    included; in mode all, the chats left out), prune contacts, and scrub
    the file. Returns the number of chats purged.

    The caller must hold the archive's sync lock. Every lock holder (sync,
    merge, the app's purge) runs this just before releasing it. An exclusion
    the app reported as deferred because the lock was busy is therefore
    applied when the lock frees up, even if the holder failed half way. It
    never purges when the sidecar is missing or corrupt (that reads as mode
    'all' with nothing left out)."""
    say = say or (lambda msg: None)
    db_path = store_path(store_root, user)
    if not db_path.is_file():
        return 0
    cfg = load_selection(store_root, user)
    include = included_jids(cfg)
    leave_out = left_out_jids(cfg)
    if include is None and not leave_out:
        return 0
    dst = open_store(db_path)
    try:
        # Arms the lost-sidecar guard (selection_problem) right away, not
        # only after the next sync. "selected" is never downgraded here: the
        # next sync still has to widen that archive (re-read everything).
        stored = get_state(dst, "import_mode")
        armed = "selected" if include is not None else (
            stored if stored == "selected" else "all_except")
        if stored != armed:
            set_state(dst, "import_mode", armed)
            dst.commit()
        late = (archive_jids(dst) - include if include is not None
                else archive_jids(dst) & leave_out)
        if late:
            say(f"Removing {len(late)} excluded chat(s) from the archive...")
            stash_and_purge(dst, store_root, user, late)
            prune_contacts(dst)
            set_state(dst, "scrub_pending", "1")
            dst.commit()
        if get_state(dst, "scrub_pending") == "1":
            scrub(dst)
        return len(late)
    finally:
        dst.close()


def selection_problem(dst: sqlite3.Connection, store_root: Path,
                      user: str) -> str | None:
    """A reason to refuse touching this archive, or None. If the archive is
    (or may be) in selected mode but its selection sidecar is missing or
    damaged, load_selection would read it as mode 'all' and the next
    sync/merge would pull every excluded chat back into the folder Claude
    reads. "May be" covers archives that never recorded import_mode but have
    an undo stash (only selected mode makes one)."""
    mode = get_state(dst, "import_mode")
    risky = mode in ("selected", "all_except") or (
        mode is None and recovery_path(store_root, user).is_file())
    if risky and selection_status(store_root, user) != "ok":
        what = ("imports only the chats you chose" if mode != "all_except"
                else "leaves out chats you switched off")
        return (f"This archive {what}, but its selection file is missing "
                "or damaged, so nothing was changed. Open the app's Chats "
                "page and apply your choice again.")
    return None


def _enforce_quietly(store_root: Path, user: str, say) -> int:
    """enforce_selection_locked that never raises. It runs on the way out of
    a sync or merge, including a failed one, and must not mask that
    outcome."""
    try:
        return enforce_selection_locked(store_root, user, say)
    except Exception:  # noqa: BLE001 — best effort; the next run retries
        return 0


def prune_contacts(dst: sqlite3.Connection) -> int:
    """Whenever chats are kept out (selected mode, or chats left out in mode
    all): drop every contact who is neither a chat in the archive nor a
    sender of a message in it. sync_contacts only ever adds, so without this
    an archive that started in "all" mode kept every excluded person's name
    and number after switching to selected mode, readable by Claude via
    `resolve` (ADR 0008). Returns the number of contacts removed."""
    cur = dst.execute(
        "DELETE FROM contacts WHERE jid NOT IN "
        "(SELECT jid FROM chats WHERE jid IS NOT NULL) AND jid NOT IN "
        "(SELECT sender_jid FROM messages WHERE sender_jid IS NOT NULL)")
    return cur.rowcount


def sync_chats(src: sqlite3.Connection, dst: sqlite3.Connection,
               include_jids: set | None = None,
               leave_out: set | None = None) -> int:
    """Upsert chat sessions (cheap; ~1k rows). include_jids, when given,
    limits the upsert to those chats (selected mode, ADR 0005); leave_out
    skips the chats switched off in mode all (ADR 0010)."""
    rows = src.execute(
        "SELECT ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZARCHIVED, "
        "ZLASTMESSAGEDATE FROM ZWACHATSESSION WHERE ZCONTACTJID IS NOT NULL"
    ).fetchall()
    n = 0
    for jid, name, stype, archived, last_ts in rows:
        if include_jids is not None and jid not in include_jids:
            continue
        if leave_out and jid in leave_out:
            continue
        dst.execute(
            "INSERT INTO chats(jid, name, session_type, is_group, archived, "
            "last_message_ts) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(jid) DO UPDATE SET name=excluded.name, "
            "session_type=excluded.session_type, is_group=excluded.is_group, "
            "archived=excluded.archived, "
            "last_message_ts=excluded.last_message_ts",
            (jid, name, stype, 1 if stype == 1 else 0, archived,
             to_unix(last_ts)))
        n += 1
    return n


def sync_messages(src: sqlite3.Connection, dst: sqlite3.Connection,
                  high_water: int, partner: dict, push: dict,
                  retry_pks=(), include_jids: set | None = None,
                  backfill_jids: set | None = None,
                  leave_out: set | None = None
                  ) -> tuple[int, int, int, dict, list]:
    """Upsert messages with Z_PK above high_water, plus any retry_pks
    (rows skipped by a previous run because their chat session was missing).

    include_jids (selected mode, ADR 0005) restricts the scan to those
    chats' messages at the source query — excluded rows are never read into
    Python, let alone written. leave_out does the reverse for mode all
    (ADR 0010): those chats' rows are filtered out at the source query the
    same way. backfill_jids bypass the high-water mark for chats newly
    flipped to included, so their full history is pulled once.

    Returns (upserted, skipped_no_chat, new_high_water, per_chat,
    still_skipped) where per_chat maps chat_jid -> count upserted this run
    and still_skipped lists Z_PKs that are still orphaned and must be
    retried next time. The high-water mark advances past skipped rows (so
    incremental sync stays cheap); orphans are tracked explicitly instead."""
    retry = list(dict.fromkeys(int(pk) for pk in retry_pks))
    where = "m.Z_PK > ?"
    params: list = [high_water]
    if retry:
        where += f" OR m.Z_PK IN ({','.join('?' * len(retry))})"
        params += retry
    backfill = sorted(backfill_jids or ())
    if backfill:
        where += (" OR cs.ZCONTACTJID IN "
                  f"({','.join('?' * len(backfill))})")
        params += backfill
    if include_jids is not None:
        inc = sorted(include_jids)
        # Empty include set must match nothing (selected mode, nothing
        # chosen yet) — "IN ()" is a syntax error, so use a false clause.
        inc_clause = (f"cs.ZCONTACTJID IN ({','.join('?' * len(inc))})"
                      if inc else "0")
        where = f"({where}) AND {inc_clause}"
        params += inc
    if leave_out:
        out = sorted(leave_out)
        # A message with no chat session stays in the scan: it is skipped
        # below (never written) and retried once its chat is known.
        where = (f"({where}) AND (cs.ZCONTACTJID IS NULL OR cs.ZCONTACTJID "
                 f"NOT IN ({','.join('?' * len(out))}))")
        params += out
    have = {r[1] for r in src.execute("PRAGMA table_info(ZWAMEDIAITEM)")}
    extra = ", ".join(f"mi.{c}" if c in have else "NULL"
                      for c in OPTIONAL_MEDIA_COLUMNS)
    cur = src.execute(
        f"""
        SELECT m.Z_PK, m.ZSTANZAID, m.ZISFROMME, m.ZFROMJID, m.ZTEXT,
               m.ZMESSAGEDATE, m.ZMESSAGETYPE, m.ZPUSHNAME,
               cs.ZCONTACTJID,
               gm.ZMEMBERJID, gm.ZCONTACTNAME, gm.ZFIRSTNAME,
               mi.ZMEDIALOCALPATH, mi.ZFILESIZE, {extra}
        FROM ZWAMESSAGE m
        LEFT JOIN ZWACHATSESSION cs ON cs.Z_PK = m.ZCHATSESSION
        LEFT JOIN ZWAGROUPMEMBER gm ON gm.Z_PK = m.ZGROUPMEMBER
        LEFT JOIN ZWAMEDIAITEM mi ON mi.Z_PK = m.ZMEDIAITEM
        WHERE {where}
        ORDER BY m.Z_PK
        """, params)
    upserted = skipped = 0
    new_high_water = high_water
    per_chat: dict = {}
    still_skipped: list = []
    for (pk, stanza_id, is_from_me, from_jid, text, msg_date, msg_type,
         msg_pushname, chat_jid, member_jid, member_name, member_first,
         media_path, media_size, title, metadata) in cur:
        new_high_water = max(new_high_water, pk)
        if chat_jid is None:
            skipped += 1
            still_skipped.append(pk)
            continue
        if is_from_me:
            sender_jid, sender_name = None, None
        else:
            sender_jid = member_jid or from_jid or chat_jid
            sender_name = (member_name or member_first
                           or partner.get(sender_jid)
                           or push.get(sender_jid)
                           or msg_pushname)
        text = caption_for(msg_type, text, title)
        reply_to, reply_sender = quoted_message(metadata)
        dst.execute(
            "INSERT INTO messages(stanza_id, chat_jid, src_pk, sender_jid, "
            "sender_name, is_from_me, ts, message_type, text, media_path, "
            "media_size, reply_to, reply_to_sender) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            # A re-read must not erase what the archive kept: a message
            # later "deleted for everyone" comes back with no text, and media
            # cleared off the phone with no path. COALESCE keeps the archived
            # values (the archive's whole point is history the phone lost);
            # new non-NULL values (edits, renames) still win.
            "ON CONFLICT(chat_jid, stanza_id, is_from_me) DO UPDATE SET "
            "src_pk=excluded.src_pk, "
            "sender_jid=COALESCE(excluded.sender_jid, messages.sender_jid), "
            "sender_name=COALESCE(excluded.sender_name, "
            "messages.sender_name), "
            "ts=COALESCE(excluded.ts, messages.ts), "
            "message_type=excluded.message_type, "
            "text=COALESCE(excluded.text, messages.text), "
            "media_path=COALESCE(excluded.media_path, messages.media_path), "
            "media_size=COALESCE(excluded.media_size, messages.media_size), "
            "reply_to=COALESCE(excluded.reply_to, messages.reply_to), "
            "reply_to_sender=COALESCE(excluded.reply_to_sender, "
            "messages.reply_to_sender)",
            (stanza_id or f"pk:{pk}", chat_jid, pk, sender_jid, sender_name,
             1 if is_from_me else 0, to_unix(msg_date), msg_type, text,
             media_path, media_size, reply_to, reply_sender))
        upserted += 1
        per_chat[chat_jid] = per_chat.get(chat_jid, 0) + 1
    return upserted, skipped, new_high_water, per_chat, still_skipped


def sync_contacts(dst: sqlite3.Connection, partner: dict, push: dict,
                  allowed_jids: set | None = None) -> int:
    """Best-known name per jid: partner names win over push names.
    allowed_jids (selected mode, ADR 0005) limits writes to people who are
    actually visible in the archive — an excluded chat's partner name must
    not leak in via the contacts table."""
    for jid, name in push.items():
        if allowed_jids is not None and jid not in allowed_jids:
            continue
        dst.execute("INSERT INTO contacts(jid, name) VALUES(?,?) "
                    "ON CONFLICT(jid) DO NOTHING", (jid, name))
    for jid, name in partner.items():
        if allowed_jids is not None and jid not in allowed_jids:
            continue
        dst.execute("INSERT INTO contacts(jid, name) VALUES(?,?) "
                    "ON CONFLICT(jid) DO UPDATE SET name=excluded.name",
                    (jid, name))
    return dst.execute("SELECT count(*) FROM contacts").fetchone()[0]


def _detect_reset(dst: sqlite3.Connection, backup_dir: Path,
                  high_water: int, source_max_pk: int) -> str | None:
    """Return a human-readable reason if the stored high-water mark cannot be
    trusted against this source, else None.

    Core Data Z_PK is only monotonic within one database instance. A new
    phone, a restore, a WhatsApp reinstall, or simply pointing --user at a
    different backup all produce a ChatStorage whose Z_PKs restart low; the
    old mark would then filter out the entire new history and sync would
    report success having ingested nothing. Detect that and force a full
    re-parse (safe: the upsert is idempotent)."""
    if high_water <= 0:
        return None
    stored_udid = get_state(dst, "backup_udid")
    if stored_udid and stored_udid != backup_dir.name:
        return (f"the backup source changed (was {stored_udid!r}, now "
                f"{backup_dir.name!r})")
    if source_max_pk < high_water:
        return ("the WhatsApp database was regenerated (its newest internal "
                f"row {source_max_pk:,} is below the last synced mark "
                f"{high_water:,}) — typically a phone restore or WhatsApp "
                "reinstall")
    return None


def _peek_state(db_path: Path, key: str) -> str | None:
    """Read one sync_state value without creating or migrating the store."""
    if not db_path.is_file():
        return None
    try:
        conn = connect_readonly(db_path)
        try:
            return get_state(conn, key)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def run_sync(backup_dir: Path, store_root: Path, user: str,
             passphrase_provider, progress=None,
             force_full: bool = False, app: str | None = None) -> SyncReport:
    """Extract ChatStorage from the backup and sync it into the user's
    master store. The extracted plaintext copy is deleted afterwards.

    progress, if given, is called with human-readable phase strings.
    force_full re-reads the whole history regardless of the stored mark.
    app picks WhatsApp or WhatsApp Business (ADR 0009). None means: whatever
    this archive already holds, else auto.

    Holds the archive's sync lock for the whole run, so the scheduled task and
    the app can't sync the same archive at once."""
    say = progress or (lambda msg: None)
    lock = sync_lock(store_root, user)
    try:
        lock.acquire()
    except LockBusy as e:
        raise SyncError(
            "Another sync of this archive is already running (the daily "
            "task or the app). Wait for it to finish, then try again."
        ) from e
    try:
        try:
            report = _run_sync_locked(backup_dir, store_root, user,
                                      passphrase_provider, say, force_full,
                                      app)
        except BaseException:
            # A failed sync (wrong password, say) must still apply
            # exclusions the user made while it held the lock.
            _enforce_quietly(store_root, user, say)
            raise
        report.purged_chats += _enforce_quietly(store_root, user, say)
        return report
    finally:
        lock.release()


def _run_sync_locked(backup_dir, store_root, user, passphrase_provider, say,
                     force_full, app) -> SyncReport:
    db_path = store_path(store_root, user)
    stored_app = _peek_state(db_path, "source_app")
    if app not in (None, APP_AUTO) and stored_app and app != stored_app:
        raise SyncError(
            f"The archive {user!r} holds {APP_LABELS.get(stored_app, stored_app)} "
            f"chats. One archive holds one app, so sync "
            f"{APP_LABELS.get(app, app)} into a new archive name instead.")
    want_app = app if app not in (None, APP_AUTO) else (stored_app or APP_AUTO)

    temp_dir = new_extract_dir("sync")
    try:
        say("Checking the backup and extracting ChatStorage.sqlite "
            "(can take a minute)...")
        chatstorage = temp_dir / "ChatStorage.sqlite"
        extract_report = materialize_chatstorage(
            backup_dir, passphrase_provider, chatstorage, want_app)
        wal_note = getattr(extract_report, "wal_note", None)
        if wal_note:
            say(f"Warning: {wal_note}.")

        src = sqlite3.connect(f"file:{chatstorage.as_posix()}?mode=ro",
                              uri=True)
        try:
            say("Checking the WhatsApp database layout...")
            assert_source_schema(src)
            dst = open_store(db_path)
            try:
                return _sync_into(src, dst, db_path, backup_dir, store_root,
                                  user, extract_report, say, force_full)
            finally:
                dst.close()
        finally:
            src.close()
    except VerifyError as e:
        raise SyncError(str(e)) from e
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _sync_into(src, dst, db_path, backup_dir, store_root, user,
               extract_report, say, force_full) -> SyncReport:
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    stored_hw = int(get_state(dst, "high_water_pk") or 0)
    source_max_pk = src.execute(
        "SELECT COALESCE(MAX(Z_PK), 0) FROM ZWAMESSAGE").fetchone()[0]
    reset_reason = _detect_reset(dst, backup_dir, stored_hw, source_max_pk)

    # Selection (ADR 0005): which chats may enter this archive. This is the
    # snapshot the scan uses; the end of the run re-reads the sidecar in case
    # the user changed their mind meanwhile.
    stored_mode = get_state(dst, "import_mode")
    problem = selection_problem(dst, store_root, user)
    if problem:
        raise SyncError(problem)
    cfg = load_selection(store_root, user)
    include = included_jids(cfg)   # None = everything (mode all)
    leave_out = left_out_jids(cfg)  # mode all: the chats switched off
    # Back to "all" after a selected-mode scan: chats that were left out
    # have history below the high-water mark, so read everything once.
    # Archives from before import_mode was recorded count as selected if
    # their sidecar holds decisions.
    widened = include is None and (
        stored_mode == "selected"
        or (stored_mode is None and stored_hw > 0
            and bool(cfg["decisions"])))

    reread = get_state(dst, "reread_pending") == "1"
    if force_full:
        high_water = 0
        say("Full re-sync requested; re-reading the whole history "
            "(existing messages are updated in place, not duplicated)...")
    elif reset_reason:
        high_water = 0
        say(f"Detected that {reset_reason}. Doing a full re-sync so no "
            "messages are missed.")
    elif widened:
        high_water = 0
        say("You switched back to importing all chats; re-reading the whole "
            "history once so the chats that were left out come in.")
    elif reread and stored_hw > 0:
        high_water = 0
        say("This version reads photo captions and replies: re-reading the "
            "whole history once so older messages get them too (existing "
            "messages are updated in place, not duplicated)...")
    else:
        high_water = stored_hw
        say("Full first-time sync (the whole history)..."
            if high_water == 0 else "Looking for new messages...")

    # Undo copies of explicitly excluded chats are kept STASH_DAYS, then
    # deleted. Chats that are undecided (e.g. only in the archive, never shown
    # in the picker) or included again keep theirs. A re-included chat is
    # restored below.
    expired = 0
    if recovery_path(store_root, user).is_file():
        rec = open_recovery(store_root, user)
        try:
            excluded = ({j for j, inc in cfg["decisions"].items() if not inc}
                        | unofferable_jids(rec)
                        if include is not None else leave_out)
            expired = expire_stash(rec, only=excluded)
        finally:
            rec.close()
        if expired:
            say(f"Deleted the undo copies of {expired} chat(s) excluded more "
                f"than {STASH_DAYS} days ago.")

    purged: set = set()
    backfill: set = set()
    if include is not None:
        say("Selected-chats mode: only the chats you chose are imported.")
        existing = archive_jids(dst)
        # Decision flips: newly-excluded chats leave the store (stashed
        # first — a purge must be reversible, because the archive can hold
        # history the current backup no longer has); newly-included ones get
        # their history backfilled from the backup plus the stash.
        to_purge = existing - include
        if to_purge:
            stash_and_purge(dst, store_root, user, to_purge)
            purged |= to_purge
        backfill = include - existing
    else:
        # Mode all (ADR 0010). Chats switched off leave the store the same
        # way. Any chat in the backup that the archive doesn't hold yet and
        # isn't switched off gets its whole history: a chat switched back on
        # has its old messages below the high-water mark. (A brand-new chat
        # is all above it anyway, so this costs nothing in the usual case,
        # and a full scan reads everything regardless.)
        existing = archive_jids(dst)
        to_purge = existing & leave_out
        if to_purge:
            say(f"Leaving out {len(to_purge)} chat(s) you switched off...")
            stash_and_purge(dst, store_root, user, to_purge)
            purged |= to_purge
        if high_water > 0:
            backfill = {r[0] for r in src.execute(
                "SELECT ZCONTACTJID FROM ZWACHATSESSION "
                "WHERE ZCONTACTJID IS NOT NULL")} - existing - leave_out

    # A full re-scan revisits every row, so any previously-orphaned rows are
    # retried automatically; drop the stale retry list. (Selected mode never
    # tracks orphans: a message whose chat session is missing cannot be
    # verified as included.)
    pending = ([] if high_water == 0 or include is not None else
               json.loads(get_state(dst, "pending_skipped_pks") or "[]"))

    partner, push = build_name_maps(src)
    chats_n = sync_chats(src, dst, include, leave_out)
    upserted, skipped, new_hw, per_chat, still_skipped = sync_messages(
        src, dst, high_water, partner, push, pending, include, backfill,
        leave_out)
    say(f"Upserted {upserted:,} messages; updating contacts and search "
        "index...")

    # Chats coming (back) in: top up from the undo stash. That restores tags
    # and any messages the current backup lost. The backup's fresh rows
    # already won via the sync above. In "all" mode every stashed chat that
    # isn't switched off is included again.
    restored_msgs = 0
    restored_jids: set = set()
    if recovery_path(store_root, user).is_file():
        rec = open_recovery(store_root, user)
        try:
            stashed = stashed_jids(rec)
            want_back = (stashed & backfill if include is not None
                         else stashed - leave_out)
            if want_back:
                restored_msgs = restore_chats(dst, rec, want_back)
                restored_jids = want_back
        finally:
            rec.close()
        if restored_msgs:
            say(f"Restored {restored_msgs:,} message(s) from the undo copy "
                "that the backup no longer had.")

    if include is not None:
        still_skipped = []
    if include is not None or leave_out:
        # The scan was filtered, so new_hw only saw the rows it kept; every
        # source row up to max was still considered. (Mode all keeps its
        # orphan list: a row with no chat session is never filtered out.)
        new_hw = max(new_hw, source_max_pk)

    # Reconcile with the sidecar as it is NOW. A decision made while this sync
    # ran must win. Excluding a chat mid-sync used to be silently undone,
    # because the end-of-run save wrote back the start-of-run config.
    # Undecided chats are recorded as pending, in the sidecar and not the
    # store: excluded names must not be readable from the attached folder.
    late: set = set()
    n_pending = 0

    def reconcile(fresh: dict) -> bool:
        nonlocal late, n_pending
        fresh_inc = included_jids(fresh)
        if fresh_inc is None:
            # Mode all: nothing is pending, only switched-off chats go.
            late = archive_jids(dst) & left_out_jids(fresh)
            if late:
                stash_and_purge(dst, store_root, user, late)
            return False
        late = archive_jids(dst) - fresh_inc
        if late:
            stash_and_purge(dst, store_root, user, late)
        n_pending = record_pending(fresh, list_source_chats(src), now_iso)
        return True

    fresh_cfg = update_selection(store_root, user, reconcile)
    fresh_include = included_jids(fresh_cfg)
    fresh_leave_out = left_out_jids(fresh_cfg)
    purged |= late
    if n_pending:
        say(f"{n_pending} chat(s) are waiting for your include/exclude "
            "decision.")

    allowed = None
    if fresh_include is not None or fresh_leave_out:
        # Contacts: only people visible in this archive, meaning its chats
        # (the included ones, or everything not switched off) plus actual
        # message senders.
        visible = (fresh_include if fresh_include is not None else
                   {r[0] for r in dst.execute(
                       "SELECT jid FROM chats WHERE jid IS NOT NULL")})
        allowed = visible | {r[0] for r in dst.execute(
            "SELECT DISTINCT sender_jid FROM messages "
            "WHERE sender_jid IS NOT NULL")}
    contacts_n = sync_contacts(dst, partner, push, allowed)
    if allowed is not None:
        prune_contacts(dst)
        contacts_n = dst.execute("SELECT count(*) FROM contacts").fetchone()[0]

    chat_names, not_chats = {}, set()
    for jid, name, stype in dst.execute(
            "SELECT jid, name, session_type FROM chats"):
        chat_names[jid] = name
        if stype in NOT_A_CHAT:
            not_chats.add(jid)
    updated_chats = sorted(
        ((chat_names.get(jid) or jid, n)
         for jid, n in per_chat.items()
         if jid not in purged and jid not in not_chats),
        key=lambda x: -x[1])
    whatsapp_app = getattr(extract_report, "whatsapp_app", None)         or APP_WHATSAPP
    set_state(dst, "high_water_pk", str(new_hw))
    if high_water == 0:
        set_state(dst, "reread_pending", "0")
    set_state(dst, "pending_skipped_pks", json.dumps(still_skipped))
    set_state(dst, "last_sync_at", now_iso)
    set_state(dst, "backup_udid", backup_dir.name)
    set_state(dst, "backup_date", extract_report.backup_date or "")
    set_state(dst, "source_app", whatsapp_app)
    # The archive's shape: a filtered scan (or an end-of-run purge) leaves only
    # chosen chats, so a later switch to "all" must re-read everything once.
    # "all_except" (chats switched off in mode all) needs no re-read, but
    # arms the lost-sidecar guard all the same.
    import_mode = ("selected" if include is not None
                   or fresh_include is not None
                   else "all_except" if leave_out or fresh_leave_out
                   else "all")
    set_state(dst, "import_mode", import_mode)
    set_state(dst, "tz_name", localtz.iana_name() or "")
    set_state(dst, "tz_offset_minutes", str(localtz.utc_offset_minutes()))
    scrub_due = bool(purged) or get_state(dst, "scrub_pending") == "1"
    if scrub_due:
        set_state(dst, "scrub_pending", "1")   # cleared by a finished scrub
    dst.commit()

    if scrub_due:
        say("Wiping the excluded chats' leftovers from the archive file...")
        if not scrub(dst):
            say("Couldn't finish wiping them right now (the archive is in "
                "use); the next sync finishes it.")
    # The store has committed the restored rows, so the undo copies are now
    # redundant. Keep any chat that was excluded again before the end of this
    # run.
    done = {j for j in restored_jids
            if (fresh_include is None or j in fresh_include)
            and j not in purged}
    if done:
        rec = open_recovery(store_root, user)
        try:
            drop_stashed(rec, done)
        finally:
            rec.close()

    total = dst.execute("SELECT count(*) FROM messages").fetchone()[0]
    return SyncReport(
        user=user,
        store_file=str(db_path),
        full_sync=(high_water == 0),
        high_water_before=stored_hw,
        high_water_after=new_hw,
        messages_upserted=upserted,
        messages_skipped_no_chat=skipped,
        chats_upserted=chats_n,
        contacts_known=contacts_n,
        store_message_count=total,
        updated_chats=updated_chats,
        reset_reason=("full re-sync requested" if force_full else
                      reset_reason or ("switched back to all chats"
                                       if widened else None)),
        pending_retry=len(still_skipped),
        import_mode=("selected" if fresh_include is not None else
                     "all_except" if fresh_leave_out else "all"),
        pending_chats=n_pending,
        purged_chats=len(purged),
        backfilled_chats=len(backfill),
        whatsapp_app=whatsapp_app,
        restored_messages=restored_msgs,
        expired_stash_chats=expired,
        wal_bytes=getattr(extract_report, "wal_bytes", 0) or 0,
        wal_note=getattr(extract_report, "wal_note", None),
    )
