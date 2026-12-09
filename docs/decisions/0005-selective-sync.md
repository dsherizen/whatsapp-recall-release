# 0005. Selective sync: per-user import mode with opt-in chat selection

**Status:** Accepted (2026-07-17). Point 6 superseded by 0010 (2026-10-21).

## Context

The tool is being rolled out to non-technical colleagues. the owner's concern
(2026-07-17): people do not want their *personal* chats sitting in a work
tool's archive — and tag-scoping (ADR-less, Phase 13) is instructions-only:
the `whatsapp.db` attached to a Cowork project contains every chat, so Claude
*could* read any of it regardless of what the project instructions say.

Stated goals, in the owner's priority order:
1. **Claude must never see excluded chats** — enforced by what is in the
   attached folder, not by polite instructions.
2. **The archive itself stays lean** — excluded chats are never extracted.
3. **Other people at the machine** shouldn't find personal chats in the
   archive.

Known limit, on the record: **the Apple backup on the PC contains every chat
no matter what this tool does.** Selective sync governs what is *extracted,
searchable, and visible to Claude* — it cannot remove data from the backup.
The mitigation for the raw backup is Apple's backup encryption, which is the
user's choice (see `docs/design-rules.md` environment facts).

## Decision

1. **Per-user import mode, chosen at setup:** `all` (today's behavior,
   unchanged — the owner's own mode) or `selected` (opt-in: only chats the user
   explicitly includes are extracted).

2. **Opt-in, not opt-out.** In `selected` mode nothing enters the archive
   unless chosen. A forgotten decision fails *private* (chat stays out), not
   *leaky*.

3. **New chats are pending until decided.** Every sync compares the backup's
   chat list against recorded decisions; never-seen chats are recorded as
   *pending* and stay excluded until the user includes them. This covers the
   "new colleague joins, new chat appears" case without silently importing
   anyone.

4. **Selection state lives in a sidecar JSON, not in `whatsapp.db`:**
   `store/config/<user>.json` — *outside* the attached folder
   (`store/users/<user>/`). Rationale: in `selected` mode even the *names*
   of excluded chats must not be readable by Claude, and pending/excluded
   metadata (names, jids, counts) is exactly that. The sidecar holds
   `mode`, per-jid `decisions`, the `pending` list, and the user's tag
   `palette`. It is written only by the app/sync machinery on this machine
   and — like tags — survives every re-sync. The archive schema stays at v3;
   no migration.

5. **Enforcement in sync, by construction.** In `selected` mode:
   - `sync_chats` upserts only included jids; `sync_messages` filters on the
     chat's jid at the source query.
   - **Contacts are filtered too**: only jids that are included chats or that
     actually appear as senders in stored messages. Excluded people's names
     must not leak via the contacts table.
   - **Flip to included → backfill**: the chat's full history is pulled on
     the next sync (its jid bypasses the high-water mark once).
   - **Flip to excluded → purge**: its rows are deleted from `messages`
     (FTS follows via triggers), `chats`, and `chat_tags` — immediately when
     the decision is made in the app, and again defensively on every sync.
   - Orphaned messages (no chat session) are simply not imported in
     `selected` mode — an unknown chat cannot be verified as included.

6. **`all` mode is byte-for-byte today's pipeline** (no include filter, no
   purge, orphan-retry list intact). Nothing changes for the owner's existing
   archive.

## Alternatives considered

- **Filter at query/export time only** (tags): rejected as the sole
  mechanism — instructions-only, fails goal 1.
- **Full local archive + derived filtered `whatsapp.db` for the attach
  folder**: satisfies goal 1 but not 2/3; remains a compatible *follow-up*
  for `all`-mode users who want an enforced Claude view without giving up
  their full archive.
- **Selection stored in `whatsapp.db`**: simplest, but puts excluded chats'
  names/jids inside the very file Claude reads. Rejected; hence the sidecar.
- **Opt-out**: less clicking when most chats are wanted, but one forgotten
  chat = leaked. Rejected as the default; a "select all" affordance in the
  picker gives the same convenience explicitly.

## Consequences

- A colleague's archive is clean by construction; "what can Claude see" has
  a one-line answer: *exactly what is in the folder, which is exactly what
  you included.*
- Including a chat later costs a backfill pass on the next sync (source rows
  below the high-water mark are re-read for that jid only).
- The sidecar is a second per-user artifact to back up/migrate if a user
  moves machines (documented in the pipeline doc).
- The pre-sync picker needs the chat list before any sync exists, which
  requires extracting `ChatStorage.sqlite` once just to list chats
  (`/api/peek-chats`) — an extra extraction, acceptable at setup time.
