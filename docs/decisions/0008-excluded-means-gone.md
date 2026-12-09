# 0008 — Excluded means gone: scrubbed purges, pruned contacts, a 30-day undo window, CSV on demand

**Status:** Accepted
**Date:** 2026-10-06
**Refines:** 0005 (selective sync) and 0007 (corporate posture). Neither is
superseded.

## Context

ADR 0005's first goal is that Claude never sees excluded chats, enforced by
what's in the attached folder. ADR 0007 relies on that: the archive can sit in
`%LOCALAPPDATA%` and be backed up because it holds only chosen chats. A
Phase 20 review found the enforcement leaked. Each point was confirmed by test:

- Deleting rows doesn't remove their bytes. secure_delete was off, FTS5 keeps
  a deleted message's tokens in old index segments until they are merged, and
  nothing VACUUMed. A purged chat's text stayed readable in `whatsapp.db`,
  the file attached to Claude.
- `sync_contacts` only ever added rows. An archive that started in "all" mode
  (the default) kept every excluded person's name and phone-number JID after
  switching to selected mode, findable with the plugin's `resolve` command.
- The sync's end-of-run save wrote back the config it loaded at the start.
  A chat excluded while a sync ran was silently included again.
- The undo stash kept excluded chats' full text forever, unless the user
  found a button.
- The CSV export, a second plaintext copy of the archive, was rewritten on
  every sync. It wasn't touched when a chat was excluded, and Cowork doesn't
  use it.

## Decision

1. **A purge is scrubbed.** The store runs with `secure_delete=ON`. After any
   purge, `store.scrub()` runs FTS `optimize`, `VACUUM` and
   `wal_checkpoint(TRUNCATE)`. If a reader blocks it, `scrub_pending` in
   sync_state makes the next sync finish the job.
2. **Contacts follow visibility.** In selected mode, any contact who is
   neither a chat in the archive nor a sender of a message in it is deleted,
   on every sync, every in-app exclusion and every merge.
3. **Decisions made during a sync win.** All sidecar writes go through
   `selection.update_selection` under a per-archive config lock. At the end
   of a run, the sync re-reads the sidecar and purges anything excluded
   meanwhile. A cross-process sync lock stops the daily task and the app from
   syncing one archive at the same time.
4. **The stash is a 30-day undo window, not a second archive.** Each stashed
   chat records when it was stashed and is deleted `STASH_DAYS` (30) later. It
   is also dropped once the chat is back in the archive. "Forget excluded
   chats now" still deletes everything at once.
5. **CSV is on demand.** Syncs no longer write it. "Export a CSV copy…" in the
   app or `whatsapp-recall export` writes it explicitly. Any purge deletes an
   existing CSV, because it would still hold the purged chat.

## Consequences

"What can Claude see?" again has a one-line, true answer: what's in the
folder, which is exactly what you included. Costs: a purge now rewrites the
whole file (VACUUM, a few seconds on a 60 MB archive), and secure_delete adds
some write I/O. An exclusion can no longer be undone after 30 days; the UI
says so wherever undo is mentioned.

## Alternatives considered

- **Serve Claude a derived, filtered copy of the archive** (ADR 0005's
  "compatible follow-up"). It would give byte-level cleanliness by
  construction, but it doubles the disk and adds a second file to keep
  current. The scrub achieves the same result in place. Still compatible
  later.
- **Keep the stash forever.** Rejected: on a work PC that turns "never
  imported" into "imported, then hidden in a side file".
- **Encrypt the stash.** Same objection as encrypting the archive in ADR 0007:
  the key would have to sit on the same machine.
