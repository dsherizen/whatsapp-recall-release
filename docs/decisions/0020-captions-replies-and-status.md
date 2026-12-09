# 0020 — Captions, reply threads, and Status kept out of chat lists

**Status:** Accepted
**Date:** 2026-12-09
**Refines:** 0002 (the master store schema).

## Context

The archive held 31,222 photos and videos with no text: WhatsApp keeps a
caption in `ZWAMEDIAITEM.ZTITLE`, not in `ZWAMESSAGE.ZTEXT`, and sync never
read it. Replies showed as plain messages, with nothing saying what they
answered. And Status updates (session type 3) were listed among the chats
that "got new messages" after a sync.

Checked against a real ChatStorage (2026-12-09, structure only):

- `ZTITLE` is set on 13,221 photos, 2,184 videos and 596 documents (the
  file name). On links it is the preview's page title.
- `ZWAMEDIAITEM.ZMETADATA` is a protobuf. Field 5 is the quoted message's
  stanza id and field 6 its sender: 34,143 messages carry field 5, and
  97.6% of those ids name a message in the same ChatStorage.
- 203 Status sessions; their 343 archived updates are kept.

## Decision

- **Captions go into `text`** for photos, videos, GIFs (types 1, 2, 11) and
  documents (8, the file name), when the message has no text of its own.
  Search, the Messages page and the CSV all see them with no other change.
  A link's page title is left out.
- **Schema v4** adds `messages.reply_to` and `reply_to_sender`, filled from
  `ZMETADATA`. A blob that doesn't parse is ignored: it never stops a sync.
  `ZTITLE` and `ZMETADATA` are optional: a source without them still syncs.
- The v3 → v4 migration is additive (ALTER TABLE ADD COLUMN) and sets
  `reread_pending`, so the next sync re-reads the whole history once (an
  upsert, never a duplicate) and older messages get captions and replies.
- **Messages page:** a reply shows the quoted message above it, WhatsApp
  style (sender, one line, a colored bar). Clicking it opens the original,
  highlighted. A reply whose original isn't in the archive says so.
- **CSV:** captioned media read `[photo] Sunset at the lake`; a fifth
  column, `in reply to`, holds `Sender: first 100 characters`. Files with
  the old four-column header are still recognized as ours.
- **Status and broadcast lists** never show as chats with new messages.
  Their rows stay in the archive.
- The undo stash and merge carry the reply columns (old stashes and old
  archives get them added or read as NULL).

## Consequences

- An archive opened by 0.7.0 is v4; an older app refuses it ("has no
  migration from '4'"). Every PC that syncs an archive must update together.
- The first sync after the update reads the whole backup again (minutes,
  not seconds, on a large archive).
- Anything reading the CSV by position sees one more column at the end.
