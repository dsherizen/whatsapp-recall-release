# 0009 — One WhatsApp app per archive (WhatsApp or WhatsApp Business)

**Status:** Accepted
**Date:** 2026-10-06

## Context

WhatsApp and WhatsApp Business can both be installed on one iPhone. Each keeps
its own `ChatStorage.sqlite` in its own app-group domain:
`AppDomainGroup-group.net.whatsapp.WhatsApp.shared` and
`...WhatsAppSMB.shared`. Discovery matched both, saw "multiple candidates" and
refused, so anyone with both apps couldn't sync at all. That's a rollout
blocker for exactly the colleagues who use Business for work. Separately, the
two databases have independent Core Data primary keys, so one high-water mark
can't track both.

## Decision

- **An archive holds one app's chats.** It's chosen when the archive is
  created and recorded as `source_app` (`whatsapp` | `business`) in
  `sync_state`. Later syncs of that archive read the same app automatically.
- **Default (`auto`):** regular WhatsApp if present, else Business. Business
  is chosen explicitly: `--app business` on the CLI, or the "WhatsApp app"
  choice in the app, which can only be changed for a new archive.
- To archive both apps, use two archives (e.g. `me` and `me_business`).
  Per-user isolation (`docs/design-rules.md`) already makes archives independent.
- Asking an existing archive for the other app is refused with that advice.
  The archive is never silently mixed. Archives from before this change have
  no `source_app`; their next sync uses `auto` and records what it read.
- Two candidates for the **same** app still refuse: never guess.

## Consequences

Business-only and both-apps phones sync. One archive's chats, contacts,
high-water mark and selection all describe one database. Anyone wanting both
apps in one Cowork answer attaches the parent folder holding both archives.

## Alternatives considered

- **Merge both apps into one archive.** Each app needs its own high-water
  mark, and chats and contacts would collide or cross-attribute (the same
  person in both apps). It's also harder to explain what Claude can see.
  Rejected.
- **Always prefer WhatsApp and ignore Business.** Simple, but leaves Business
  users with no path at all.
