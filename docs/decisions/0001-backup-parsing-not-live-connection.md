# 0001 — Parse local iPhone backups; never connect to WhatsApp servers

**Status:** Accepted
**Date:** 2026-06-10

## Context

The original idea was a live WhatsApp MCP server built on whatsmeow (the
established open-source path: lharries/whatsapp-mcp and forks). That approach
works and is feature-rich (read + send, near-real-time), but every unofficial
client violates Meta's ToS, and Meta bans accounts for using them. Ban
enforcement rates against low-volume personal use are unknown and unknowable
from outside Meta. A ban hits the phone number itself with no reliable appeal
path. The eventual users are firm principals (Alex, Sam) whose numbers
carry live deal communications — an unacceptable thing to gamble.

## Decision

whatsapp-recall reads WhatsApp data exclusively from standard local iPhone
backups (Apple Devices / iTunes on Windows). It never opens a connection to
WhatsApp infrastructure. Read-only, search/recall only.

## Consequences

Enables: zero ban risk, zero ToS network exposure, fully local data, simple
trust story for principal sign-off.

Constrains: no sending messages; data freshness limited to backup cadence
(target: monthly plug-in, 90-day export window); dependent on Apple backup
format and WhatsApp's on-device schema, both of which can drift.

## Alternatives considered

- **Live whatsmeow MCP** — rejected for ban risk on principals' numbers.
- **WhatsApp Business API** — official, but does not apply to personal
  accounts, which is what everyone involved uses.
- **whatsapp-web.js / Baileys** — same ToS exposure as whatsmeow; rejected for
  the same reason.
