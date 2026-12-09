# 0004 — Ask the local archive through Claude; nothing listens on a network

**Status:** Accepted. Point 2 refined by 0012 (2026-10-22): a CSV copy the
user saves may go into a cloud-synced folder.
**Date:** 2026-10-06 (records the Phase 11 decision of 2026-07-15; the
number was reserved then)

## Context

ADR 0001 says this tool never talks to WhatsApp. That says nothing about how
the archive *is* queried. Phase 10 built a local MCP server. Phase 11 found
that Claude Cowork, the friendly GUI for non-technical colleagues, can't use
local MCP. It can, however, run a plugin's skills against a folder the user
attaches. The data policy changed at the same time, from "never leaves the
machine" to "the full archive stays on the machine; only query answers may
leave" (`docs/design-rules.md`, the project history).

## Decision

1. **Delivery is a Claude Cowork skills plugin** (`cowork-plugin/`). Its
   skills run one bundled, stdlib-only, read-only query script against
   `whatsapp.db` in the folder the user attaches. Each command returns a
   small, capped slice. Nothing bulk-loads the archive into context.
2. **Only query answers leave the machine**, for inference on a Claude Team
   plan, which doesn't use the data for training. The archive itself is
   never uploaded or cloud-synced.
3. **Nothing listens on a network.** No HTTP server (ADR 0006 removed the last
   one), no MCP server, no tunnel or remote access to the archive. Adding any
   of those needs a new ADR.
4. The shelved MCP server (`mcp_server.py`) was **removed in Phase 20**. It
   was no longer the delivery path but still shipped its dependency tree
   (pydantic, jsonschema, ...) inside the installed app, and it was a second
   query engine to keep in step with the plugin's. It lives in git history
   (last at commit `48d6e8b`) if a future decision wants it back.

## Consequences

The archive's exposure is exactly "what the plugin's commands return when the
user asks something." The plugin must stay read-only and capped. The folder
the user attaches must contain only what they chose (ADRs 0005 and 0008).

## Alternatives considered

- **Local MCP server** (Phase 10). Works in Claude Desktop's chat, not in
  Cowork. Rejected as the delivery path; now removed.
- **Uploading an export into a claude.ai project** (Phase 4–7). It puts the
  whole archive in the cloud. Superseded; the CSV is now only an on-demand
  convenience (ADR 0008).
