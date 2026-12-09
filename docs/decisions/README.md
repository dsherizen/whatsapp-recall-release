# Decision Records

Architecture Decision Records (ADRs) — short documents capturing significant
decisions, their context, and consequences.

## When to write one

- A choice between alternatives whose rationale should outlive the chat that
  produced it.
- A constraint future contributors should know exists.
- A "tried it, didn't work" lesson worth preserving.

Reversible-in-five-minutes choices don't need one.

## Naming

Sequential: `0001-short-kebab-title.md`, `0002-...`. Numbers never reused.

## Format

```markdown
# NNNN — Title

**Status:** Accepted | Superseded by NNNN | Deprecated
**Date:** YYYY-MM-DD

## Context
## Decision
## Consequences
## Alternatives considered
```

## Immutability

Once Accepted, never edit the body. Supersede with a new ADR; updating the
old one's Status header is the only allowed edit.

## Existing decisions

- **0001** — Parse local iPhone backups; never connect to WhatsApp servers.
- **0002** — Master store schema (per-user SQLite + FTS5).
- **0003** — Local web app (guided UI over the pipeline). *Superseded by 0006.*
- **0004** — Ask the local archive through Claude (Cowork plugin); only
  query answers leave the machine; nothing listens on a network. The MCP
  server was removed.
- **0005** — Selective sync (per-user include/exclude, sidecar selection).
- **0006** — Native Qt desktop app (replaces the web app; no HTTP server).
- **0007** — Encrypted backups forward + Windows Credential Manager password
  storage; selective sync as the privacy boundary (corporate posture).
- **0008** — Excluded means gone: scrubbed purges, pruned contacts, decisions
  made during a sync win, a 30-day undo window, CSV on demand.
- **0009** — One WhatsApp app per archive (WhatsApp or WhatsApp Business).
- **0010** — Leaving chats out works in every mode: decisions count in mode
  `all` too, the mode only decides undecided chats, sidecar format 2, and
  CSV copies follow every purge wherever they were saved. Supersedes 0005
  point 6.
- **0011** — The app starts Apple's own backup tool (`--backup --target
  <udid>`, nothing else), so the user never opens Apple Devices; the phone
  still asks for its passcode each time (iOS 16.1+).
- **0012** — A CSV copy goes wherever the user saves it, cloud-synced
  folders like Google Drive included; the archive itself still stays on
  the PC and the app uploads nothing. Supersedes 0010 point 6's "never
  into a cloud-synced folder".
- **0013** — Backup progress is read from the backup folder's listing (stages,
  files, size; no file opened mid-backup); the time left comes from this
  phone's own past backups, or isn't shown. No reads during the app's own
  backups; automatic backups wait 15 minutes after one ends.
- **0014** — Waiting for the passcode and the iPhone preparing are told
  apart by Windows' I/O counters for Apple's tool (four stages, the time
  left from the passcode on); a failed backup is explained from Apple's
  own DeviceLink error log.
- **0015** — Opt-in: a CSV copy rewritten after every sync (the daily one
  included) in a folder the user picks once, one file replaced each time,
  written then swapped in; a failed copy never fails the sync, and purges
  still follow it. Supersedes 0012's rejected alternative.
- **0016** — CSV copies hold only the chats the user chooses (the archive
  keeps every chat); a chat that turns up later stays out until answered,
  and the app asks once. The Claude part (plugin, Home card, installing
  Claude) is hidden behind `core.CLAUDE_ENABLED` for now; 0004 stands.
- **0017** — Apple's device process is started before a backup when it
  isn't running; a try the iPhone never answered is repeated (4 in all); a
  "success" that backed nothing up is a failure; a tool that went away ends
  the backup instead of leaving the app waiting for ever.
- **0018** — Antivirus that inspects new files made Apple's backup tool
  quit at a rename; the backup folder and `AppleMobileBackup.exe` are
  excluded from it, the app names that when the tool ends without a word,
  and every backup try's stages are logged.
- **0019** — The CSV copy kept after every sync is one file per month (a
  quiet past year one file, a month over 5 MB in parts), rows chat by chat,
  with an index, so connectors and Claude can read it.
- **0020** — Photo, video and document captions are imported (into `text`);
  replies record what they quote (schema v4, a one-time full re-read) and
  show it in the Messages page and a new CSV column; Status updates never
  show as chats with new messages.
