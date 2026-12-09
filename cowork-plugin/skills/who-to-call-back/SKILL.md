---
name: who-to-call-back
description: This skill should be used when the user asks "who should I call back", "who haven't I gotten back to", "who am I ignoring", "who's waiting on me", "who did I leave on read", "anyone I need to reply to", or wants a list of people in their WhatsApp archive who are awaiting a reply.
version: 0.3.0
allowed-tools:
  - Read
  - Bash
---

# Who to call back

Answer "who should I call back?" from the local WhatsApp Recall archive by
finding one-on-one chats where the other person sent the most recent message —
so the ball is in the owner's court.

## How to run

1. Locate `whatsapp.db` in the attached WhatsApp Recall folder. If the exact
   path is unknown, pass `--root <attached folder>` and let the script find it.
2. Run the bundled query script (read-only):

   ```
   python "${CLAUDE_SKILL_DIR}/../../scripts/whatsapp_query.py" callback --db <path-to-whatsapp.db>
   ```

   Options: `--days N` (default 60 — only people who wrote within N days),
   `--limit N`, `--kind all` (include group chats; default is individual only),
   `--tag NAME` (only chats the user labelled with that tag, e.g. `--tag work`;
   repeatable for OR). If the user scopes to a category ("who from work should
   I call back?"), pass `--tag`; run the `tags` command first if unsure of the
   name.
3. Present `waiting_on_you` conversationally: each person's name and how long
   they have been waiting (`days_waiting`), freshest first. `last_kind` says
   what their last message was (`text`, `media`, or `other` for calls and
   app events). Mention `total_unanswered` for the size of the full backlog.
   Always say what the list is current as of (`freshness.last_sync_at`).
   App notices like "security code changed" are already ignored.

## Rules

- Do not dump message text — this skill lists people, not conversations. If the
  user wants the context of one person's messages, hand off to the
  ask-messages skill (`thread` or `around`) for that chat only.
- Check `freshness.stale` in the output. If true (no sync for 3+ days), say
  up front that the list may be missing recent messages, with
  `freshness.last_sync_at`, before presenting it.
- Never modify the archive; this skill is read-only.
