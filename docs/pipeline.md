# Pipeline Design

End-to-end flow, as agreed in the planning conversation (2026-06-10).
This is the design of record; deviations get an ADR.

> **Note (updated 2026-07-17):** two things below have since changed and are
> tracked in the progress log. **(1)** The export is now a **CSV**
> (`whatsapp-recent.csv`), not SQLite — Phase 7. **(2)** The primary delivery
> is no longer "drag a file into claude.ai" but the **Claude Cowork skills
> plugin** reading the attached `store/users/<user>/` folder on demand —
> Phase 11 (see ADR-to-be 0004 and `cowork-plugin/README.md`).
> The CSV export remains as an optional paste-into-any-AI convenience. The
> extract → sync → master-store stages ([1] and [2]) are unchanged.
>
> **Phase 20 (2026-10-06):** the CSV is now written **on demand only**, and a
> purge deletes any existing one (ADR 0008). Extraction picks WhatsApp or
> WhatsApp Business (ADR 0009) and folds in `ChatStorage.sqlite-wal`. Each sync
> records the owner's time zone. `merge` folds an older archive into the
> current one. Archives must be merged, never rebuilt, when moving machines.
>
> **Phase 21 (2026-10-21):** a chat can be switched off in either mode; the
> mode only decides chats nobody has decided on (ADR 0010). The app saves a
> CSV copy where the user picks it (since Phase 24 a cloud folder too, ADR
> 0012) and
> remembers each place, so a later purge deletes every copy. The CLI's
> `export` still writes `exports/<user>/whatsapp-recent.csv`.
>
> **Phase 23 (2026-10-22):** stage [0] can run from the app: it starts
> Apple's own backup tool (`--backup --target <udid>` only) when the user
> clicks "Back up & sync" or plugs the phone in, then syncs the finished
> backup (ADR 0011). A backup's date is the newer of Info.plist's and
> Status.plist's: the command-line tool updates only the latter.
>
> **Phase 24 (2026-10-22):** the CSV copy goes wherever the user saves it,
> Google Drive included (ADR 0012). The archive itself still never leaves
> the PC, and the app uploads nothing.
>
> **Phase 26 (2026-11-03):** opt-in, the CSV copy is rewritten after every
> sync in a folder the user picks once (`exports/<user>/auto-csv.json`,
> `<folder>\WhatsApp <user>.csv`), the daily task included (ADR 0015).
>
> **Phase 25 (2026-10-22):** stage [0] shows real progress (ADR 0013): waiting
> for the iPhone / copying N files, X MB / finishing, read from the backup
> folder's listing (`Snapshot\`, `Status.plist.upload`), with the time left
> taken from this phone's past backups (`logs\iphone-backup\history.json`).
> Nothing in the backup folder is opened while a backup is being written.
> Since ADR 0014 there are four stages: Windows' I/O counters for Apple's
> tool tell "waiting for the passcode" from "the iPhone preparing", and
> a failed backup is explained from Apple's DeviceLink error log.

## Why this architecture

A live unofficial WhatsApp connection (whatsmeow/Baileys MCP servers) risks an
account ban — unofficial clients violate Meta's ToS and enforcement is
opaque. This tool instead parses data already on the user's own device via
standard iPhone backups. Zero network contact with WhatsApp. See ADR 0001.

## The flow

```
iPhone --USB--> Apple Devices app --> encrypted local backup
                                          |
                              [1] verify / extract
                                          |
                          ChatStorage.sqlite + media refs
                                          |
                              [2] sync (incremental upsert)
                                          |
                       store/users/<user>/whatsapp.db  (master, FTS5)
                                          |
                              [3] export (default: all history)
                                          |
                       exports/<user>/whatsapp-recent.db
                                          |
                   dragged into claude.ai chat + companion skill
```

## CLI surface (planned)

- `whatsapp-recall verify --backup <path>` — Milestone 1. Opens the encrypted
  backup (password prompted), locates the WhatsApp domain in Manifest.db,
  extracts ChatStorage.sqlite to a temp location, prints row counts
  (chats, messages, date range). Proves feasibility. Read-only.
- `whatsapp-recall sync --backup <path> --user <name>` — full parse on first
  run; subsequent runs upsert only messages newer than the stored high-water
  mark. Populates the master store with FTS5 index.
- `whatsapp-recall export --user <name> [--window 90d|12w|6m|1y|all]` — writes
  a compact, text-only SQLite (no media blobs) covering the window (default
  `all`, i.e. full history; 2026-06-11 decision), to
  `exports/<user>/whatsapp-recent.db`. Overwrites in place so the user always
  drags the same filename into claude.ai.
- `whatsapp-recall status --user <name>` — last sync time, message counts,
  staleness warning.

## Master store schema (sketch — finalize during Milestone 2)

- `chats(chat_id, jid, name, is_group, last_message_at)`
- `messages(msg_id, chat_id, sender_jid, sender_name, ts, text, media_type, media_path)`
- `contacts(jid, name, phone)`
- `messages_fts` — FTS5 virtual table over `text`, contentless or external-content.
- `sync_state(key, value)` — high-water mark, backup UDID, schema version.

Do NOT design this in detail before Milestone 1 — the real ChatStorage schema
on the owner's phone dictates the mapping. WhatsApp changes its schema across app
versions; the extraction layer must check schema version and fail loudly on
unknown layouts rather than silently mis-parsing.

## Export + claude.ai skill (Milestone 3)

The export is sized to fit claude.ai upload limits (verify current limit
empirically — do not trust remembered numbers). The companion skill (built
later, in claude.ai, not in this repo) knows the export schema and instructs
Claude to query it with code execution rather than reading rows into context.

## Multi-user rollout (Phase 1–2, after the owner's pipeline works)

- Concierge model: the owner runs sync for Alex and Sam on a per-user basis.
- Written sign-off email from each user BEFORE first extraction, acknowledging
  the tool captures their complete personal WhatsApp history.
- Each user's store lives on their own machine or a per-user encrypted
  container — never commingled, never on the owner's daily driver permanently.
- Cadence assumption: monthly plug-in. (The original 90-day default export
  window existed for this reason; since 2026-06-11 the default is `all` —
  full history — after the owner's measured full export came in at 31 MB,
  workable for claude.ai upload.)

## Known risks / open questions

1. Does the local backup reliably include ChatStorage.sqlite when WhatsApp's
   own iCloud chat backup is enabled? Believed yes; Milestone 1 confirms.
2. WhatsApp iOS schema drift across app updates — mitigated by failing loudly.
3. Real data volumes unknown until first sync (affects export window sizing).
4. claude.ai upload size limit — verify empirically at Milestone 3.
5. LID/JID handling for contact name resolution — investigate during
   Milestone 2 using whatever is actually present in the backup's databases.
