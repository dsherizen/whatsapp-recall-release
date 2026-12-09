---
name: setup
description: This skill should be used when the user asks to "set up WhatsApp Recall", "connect my WhatsApp archive", "where is my WhatsApp data", "is my archive connected", "check WhatsApp Recall", "why can't you see my messages", or when another WhatsApp Recall skill cannot find whatsapp.db.
version: 0.3.0
allowed-tools:
  - Read
  - Bash
---

# WhatsApp Recall setup check

Confirm the local archive is reachable from this session and report its state.

## Steps

1. Find `whatsapp.db` in the attached folder. The WhatsApp Recall app writes it
   into its data folder; the user attaches that folder to Claude Desktop. Use
   `--root <attached folder>` to auto-find it.
2. Run the read-only status query:

   ```
   python "${CLAUDE_SKILL_DIR}/../../scripts/whatsapp_query.py" status --db <path-to-whatsapp.db>
   ```

3. Report clearly: message count, chat count, date range (`oldest_message_at`
   to `newest_message_at`), `last_sync_at` (and `days_since_sync`), the
   `timezone` times are shown in, and whether the data is `stale` (no sync for
   3+ days).

## If whatsapp.db is not found

Explain the two things the user must do, in order:

1. Open the **WhatsApp Recall** app and run a sync (it reads the latest iPhone
   backup and writes `whatsapp.db`). The app shows where its data folder is.
2. In **Claude Desktop**, attach that data folder to this session so the skills
   can read it.

Do not attempt to create, move, or modify the archive — these skills are
read-only.

## If found but stale

Explain that the archive is only as fresh as the last iPhone backup plus sync.
Suggest plugging in the phone, letting the backup complete, and running a sync
in the app. Then re-run the status check. If it has been stale for a long
time, the app's daily sync may be failing. Its Home page says why (for
example, a backup password that isn't saved, or the app having been removed
by antivirus).
