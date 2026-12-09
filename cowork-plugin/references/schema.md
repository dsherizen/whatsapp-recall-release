# WhatsApp Recall store schema (read-only)

One SQLite file per person: `whatsapp.db`. Prefer the bundled query script;
drop to raw SQL (read-only, `file:...?mode=ro`) only for questions its commands
do not cover. All timestamps are unix seconds (UTC) or NULL. For display,
convert to the owner's zone from `sync_state.tz_name` (IANA, e.g.
`America/New_York`), falling back to `tz_offset_minutes`; the query script
does this already.

## Tables

- `chats(jid PK, name, session_type, is_group, archived, last_message_ts)`
  - `session_type`: 0 = one-on-one, 1 = group, other = broadcast/status (skip).
- `messages(chat_jid, stanza_id, is_from_me, sender_jid, sender_name, ts,
            message_type, text, media_path, media_size,
            PRIMARY KEY (chat_jid, stanza_id, is_from_me))`
  - `is_from_me`: 1 = sent by the archive's owner, 0 = received.
  - `sender_name` may be NULL — fall back to `contacts.name`, then `sender_jid`.
  - `ts` may be NULL (some system messages) — guard before formatting a date.
  - `message_type`: 0 text, 7 link, 1 image, 2 video, 3 audio, 4 contact,
    5 location, 8 document, 11 GIF, 15 sticker. 6, 10 and 14 are app events
    (group notices, "security code changed", deleted-message placeholders),
    not conversation. Other values are calls and rarer events.
  - Indexed on `(ts)` and `(chat_jid, ts)`.
- `contacts(jid PK, name)`
- `chat_tags(chat_jid, tag, PRIMARY KEY (chat_jid, tag))` — the owner's own
  labels on chats (work, family, ...), set in the app, never written by sync
  (so they survive re-syncs). `tag` is stored lowercased. A chat may have many
  tags. May be empty or, on a pre-v3 archive, absent — guard before joining.
  Filter chats by tag with
  `chat_jid IN (SELECT chat_jid FROM chat_tags WHERE tag = ?)`.
- `messages_fts` — FTS5 over `messages.text` (external content; join by
  `rowid`).
- `sync_state(key, value)` — includes `last_sync_at` (UTC ISO),
  `backup_udid`, `schema_version` (now `3`), `source_app` (`whatsapp` or
  `business`), `import_mode` (`all` or `selected`), `tz_name`,
  `tz_offset_minutes`.

## Common patterns

- Sender display name:
  `COALESCE(m.sender_name, ct.name, m.sender_jid)`, shown as "Me" when
  `is_from_me = 1` (LEFT JOIN `contacts ct ON ct.jid = m.sender_jid`).
- Full-text search:
  `SELECT ... FROM messages_fts JOIN messages m ON m.rowid = messages_fts.rowid
   WHERE messages_fts MATCH ?` — quote each token to avoid FTS syntax errors.
- Never `SELECT *` across all messages into context. Always filter (chat, date,
  sender) and `LIMIT`.
- Formatting `ts`: out-of-range values exist in real data and raise on some
  platforms — treat conversion failures as "unknown date", not an error.
