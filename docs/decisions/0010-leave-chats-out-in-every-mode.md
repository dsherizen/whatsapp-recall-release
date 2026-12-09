# 0010 — Leaving chats out works in every mode

**Status:** Accepted. The "never into a cloud-synced folder" clause of
point 6 superseded by 0012 (2026-10-22).
**Date:** 2026-10-21
**Supersedes:** point 6 of 0005 ("`all` mode is byte-for-byte today's
pipeline"). **Refines:** 0008 (point 5, CSV copies).

## Context

the owner (2026-10-21): "filtering out chats: it's not easy to use." In mode
`all` (the default, and the owner's own) decisions were ignored (0005, point 6).
To leave out one chat you had to switch to `selected`, wait while the backup
was decrypted just to list the chats, tick about 900 boxes in a grid, and from
then on decide on every new chat yourself, several a day. The old picker also
started with every box unticked, so switching the mode and saving would have
purged the whole archive.

## Decision

1. **Decisions count in both modes.** A chat switched off in mode `all` is
   left out exactly like an excluded chat in `selected` mode (0005 point 5,
   0008). It is filtered at the source query, purged with an undo copy and
   scrubbed, its contacts are pruned, and merges skip it.
2. **The mode only decides chats nobody has decided on.** `all` lets them in
   (new chats too). `selected` keeps them out and lists them as waiting.
3. **Switching `all` → `selected` removes nothing by itself.** Every chat in
   the archive at that moment is recorded as a yes. A chat that arrives after
   the user loaded the list (say, one a background sync brought in while the
   Chats page was open) is new, so it waits for the user's OK. That is the
   point of the mode. Switching back to `all` lets every undecided chat in,
   with one full re-read.
4. **The lost-sidecar guard covers mode `all`.** The archive records that it
   leaves chats out (`import_mode = all_except`). With the sidecar missing or
   damaged, syncs and merges refuse to run (0008), and only an explicit save
   on the Chats page rewrites the file. Tag-palette edits also live in the
   sidecar. While it is lost they are skipped, rather than writing defaults
   that read as "every chat".
5. **Sidecar format 2.** Format 1 (no `format` key) ignored decisions in mode
   `all`, and its picker saved every unticked chat as a no, even in that mode.
   Read under the new rules, those would purge chats nobody switched off. So a
   format-1 sidecar in mode `all` loads without its no decisions, and every
   save writes format 2.
6. **CSV copies follow every purge, wherever they are** (refines 0008 point
   5). The app saves a copy where the user picks it, but never into a
   cloud-synced folder: OneDrive, Google Drive (any folder on its virtual
   drive), Dropbox and the like, per `docs/design-rules.md`. Each place is remembered in
   `exports/<user>/locations.json`. Every purge counts itself in the archive,
   in the same transaction (`purge_gen`). Whoever runs next with the exports
   folder (a sync, the daily task, a merge, the app) deletes every remembered
   copy that is still ours, then records the count it caught up with
   (`csv_clean_gen`). A copy it can't delete or read (open in Excel, or on a
   drive that isn't connected) stays on the list and is retried.

## Consequences

- "Every chat except these" is one switch per chat on the Chats page, and new
  chats keep coming in by themselves.
- A chat left out in mode `all` is gone the way an excluded one is: there is
  an undo copy for 30 days, then switching it back on brings back only what
  the backup still has.
- `selected` mode is unchanged. So is mode `all` for an archive with no
  chats switched off.
- **Don't downgrade.** A version before 0.3.0 reads `all_except` as plain
  `all`, ignores the decisions, and restores every left-out chat from the
  undo copy.

## Alternatives considered

- **Keep `all` free of decisions and make `selected` easier** (a "select all,
  then untick" picker). Every new chat would still have to wait for a
  decision, which is the wrong default for someone who wants nearly
  everything.
- **A third mode, `all_except`, in the sidecar.** It behaves the same, but
  gives two ways to say "all" and needs a migration for no gain. The archive's
  `import_mode` records it for the guard instead.
- **Re-read "keep the current chats" in the backend at save time,** so that a
  chat imported after the page loaded is kept too. Rejected: in "only chats I
  choose" a chat the user never saw must wait for their OK, not get in
  silently.
