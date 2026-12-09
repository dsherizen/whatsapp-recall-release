---
name: ask-messages
description: This skill should be used when the user asks to "search my WhatsApp", "what did someone say about a topic", "find messages about X", "read my chat with someone", "when did I talk to someone", "how often do I message someone", "show my conversation with X", or otherwise wants to look something up in their WhatsApp archive.
version: 0.3.0
allowed-tools:
  - Read
  - Bash
---

# Ask your WhatsApp archive

Answer questions about the local WhatsApp Recall archive by running targeted
queries against it — never by loading the whole archive into context.

The archive is a SQLite database `whatsapp.db` inside the attached WhatsApp
Recall folder. All queries go through the bundled read-only script:

```
python "${CLAUDE_SKILL_DIR}/../../scripts/whatsapp_query.py" <command> --db <path-to-whatsapp.db> [options]
```

Pass `--root <attached folder>` instead of `--db` to auto-find `whatsapp.db`.
Every command prints JSON and carries a `freshness` block.

## Choosing a command

- **Resolve a name first when the user names a person.** Names vary (nicknames,
  transliterations, spelling): run `resolve "<name>"` to get candidate direct
  chats, contacts, and the `chat_jid` to use in later commands.
- **search** — words/topics across messages:
  `search "<words>" [--chat JID] [--sender NAME] [--from-me | --to-me]
  [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--tag TAG] [--order newest]
  [--limit N]`. Each hit returns a `snippet` plus a `chat_jid` and `stanza_id`.
- **around** — read the messages surrounding a hit before quoting it:
  `around --chat JID --stanza <stanza_id> [--before N] [--after N]`.
- **thread** — read a chat in chronological order:
  `thread --chat JID [--since ...] [--until ...] [--limit N]`. If the result's
  `truncated` is true, narrow the date range and re-run.
- **chat-info** — one chat's overview: `chat-info --chat JID`
  (message count, date range, participants).
- **list-chats** — `list-chats [--kind individual|group|all] [--query NAME]
  [--tag TAG] [--order recent|name|count]`. Each chat also reports its `tags`.
- **activity** — counts over time: `activity [--chat JID] [--tag TAG]
  [--granularity month|week] [--since ...] [--until ...]`. Good for finding
  when a topic or relationship was most active, then searching that window.
- **tags** — `tags`: lists the labels the user has put on chats (work,
  family, ...) with a chat count each. Run this when the user scopes a
  request to a category so you know which tag name to pass.

### Scoping to a category of chats (tags)

The user can label chats in the WhatsApp Recall app (work, family, shul, ...).
When they say things like "only my work chats" / "in my family chats", pass
`--tag <name>` to `search`, `list-chats`, or `activity` to restrict the answer
to chats carrying that tag. Repeat `--tag` for OR across several tags. If you
are unsure of the exact tag name, run `tags` first. Tags are set only in the
app, never here.

## Rules

- Keep queries narrow and rely on each command's caps; do not try to pull whole
  conversations into context. Read `around`/`thread` slices only as needed.
- Render `is_from_me` results as "Me". Times are already in the user's
  local time zone (`freshness.timezone`); report them as given, and pass
  `--since`/`--until` dates as the user's local dates.
- If `freshness.stale` is true (no sync for 3+ days), tell the user the
  archive may be missing recent messages and give `freshness.last_sync_at`.
- For "who should I call back / who am I ignoring", use the who-to-call-back
  skill instead.
- The archive is read-only; never write to it.

## Schema

For questions the commands above do not cover, consult
`references/schema.md` and query the database directly in read-only mode.
