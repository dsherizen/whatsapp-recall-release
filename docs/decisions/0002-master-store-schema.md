# 0002 — Master store schema and ChatStorage mapping

**Status:** Accepted
**Date:** 2026-06-10

## Context

Milestone 1 passed against the owner's real backup (2026-06-10): ChatStorage.sqlite
149 MB, 1,069 chats, 136,711 messages, 2015→2026. The real schema (Core Data,
`Z`-prefixed tables) was dumped the same day and dictates this mapping.
Observed facts that drive the design:

- `ZWAMESSAGE.ZSTANZAID` is the globally unique message identifier; `Z_PK`
  is monotonically increasing (Core Data allocates from `Z_PRIMARYKEY`).
- `ZTEXT` is NULL for ~31k rows (media/system messages). `ZMESSAGETYPE` 0 is
  text (97,429 rows); other types are media/system/calls.
- Sender names live in four places, in decreasing quality: chat session
  `ZPARTNERNAME` (1:1 chats), `ZWAGROUPMEMBER.ZCONTACTNAME` /`ZFIRSTNAME`
  (group senders), `ZWAPROFILEPUSHNAME.ZPUSHNAME` (jid→pushname),
  `ZWAMESSAGE.ZPUSHNAME` (per-message).
- `ZSESSIONTYPE` distribution: 0=individual (514), 1=group (336), plus
  2/3/4/5 (broadcast, status, communities/channels — 219 total).
- Timestamps are Core Data floats (seconds since 2001-01-01 UTC).
- Names contain Unicode control characters (U+200E observed) — everything
  stays UTF-8; the CLI reconfigures stdout/stderr to UTF-8 on Windows.

## Decision

One SQLite file per user: `store/users/<user>/whatsapp.db`, schema:

```sql
chats(
  jid TEXT PRIMARY KEY,          -- ZWACHATSESSION.ZCONTACTJID
  name TEXT,                     -- ZPARTNERNAME
  session_type INTEGER,          -- ZSESSIONTYPE, raw, unmapped
  is_group INTEGER,              -- session_type == 1
  archived INTEGER,
  last_message_ts INTEGER        -- unix seconds
)
messages(
  stanza_id TEXT,                -- ZSTANZAID; PK with chat_jid
  chat_jid TEXT NOT NULL,
  src_pk INTEGER,                -- ZWAMESSAGE.Z_PK, high-water mark
  sender_jid TEXT,               -- ZFROMJID (NULL when from me)
  sender_name TEXT,              -- resolved via the four-step chain
  is_from_me INTEGER,
  ts INTEGER,                    -- unix seconds, converted from Core Data
  message_type INTEGER,          -- ZMESSAGETYPE, raw
  text TEXT,                     -- ZTEXT, NULL for media/system
  media_path TEXT,               -- ZWAMEDIAITEM.ZMEDIALOCALPATH reference
  media_size INTEGER,
  PRIMARY KEY (chat_jid, stanza_id)
)
contacts(jid TEXT PRIMARY KEY, name TEXT)   -- best-known name per jid
messages_fts                                 -- FTS5, external content on messages(text)
sync_state(key TEXT PRIMARY KEY, value TEXT) -- high_water_pk, last_sync_at,
                                             -- backup_udid, source schema sentinel
```

- **All sessions are stored**, including status/broadcast/channels, with the
  raw `session_type`; `export` filters. Storage is cheap, re-syncing isn't.
- **Upsert key** is `(chat_jid, stanza_id)`; rows with NULL stanza_id (rare,
  old system messages) fall back to a synthetic `pk:<Z_PK>` id.
- **Incremental sync** processes only `ZWAMESSAGE.Z_PK > high_water_pk`.
  First run is a full parse. Edited/deleted messages are NOT tracked
  (WhatsApp rewrites text in place for edits; we accept last-write-wins on
  re-sync of overlapping ranges).
- **Media**: references only (path within the backup domain + size). Blob
  extraction is a later, separate concern.
- **Schema drift**: sync asserts the source tables/columns it reads exist;
  any missing column is a hard failure naming the column (per `docs/design-rules.md`,
  fail loudly).
- **Export** (`exports/<user>/whatsapp-recent.db`): same `chats`/`messages`
  shape minus `src_pk`/`media_path`, filtered to `session_type IN (0,1)` and
  `ts >= now - window`, plus its own FTS5 index and a `meta` table
  (export_date, window, user, message_count). Overwritten in place.

## Consequences

Enables: fast FTS5 search over 11 years of history; cheap monthly
incremental sync; a small, schema-stable export Claude can query with SQL.

Constrains: no message-edit/delete reconciliation; contact names are only as
good as WhatsApp's own denormalized copies (no AddressBook join yet — that's
a possible future ADR if name quality disappoints).

## Alternatives considered

- **Re-parse full backup every sync** — simpler, but 137k rows × monthly
  growth is wasteful and destroys the high-water-mark architecture the
  pipeline doc planned for.
- **Normalize session types into an enum** — rejected; WhatsApp adds types
  (channels appeared in 2023). Store raw ints, interpret at query time.
- **Store media blobs in the master DB** — rejected; 31 GB backup vs 149 MB
  text. References preserve the option without the cost.
