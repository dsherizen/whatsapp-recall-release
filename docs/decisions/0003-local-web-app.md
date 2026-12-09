# 0003 — Local web app on stdlib http.server, localhost-only

**Status:** Superseded by 0006 (native Qt app, 2026-07-17)
**Date:** 2026-06-11

## Context

the owner's directive (2026-06-10): make this usable by anybody on Windows — a
guided "HTML app" that onboards a non-technical person from nothing
(install Apple Devices, make a backup) through sync, daily auto-sync with
visible per-chat updates, and the drag-into-AI export. The engine (verify/
sync/export) already handles encrypted and unencrypted backups.

## Decision

- `whatsapp-recall app` serves a single-page HTML UI from the installed
  package (`static/index.html`) over **stdlib `http.server`**, bound to
  **127.0.0.1 only**, default port 8470. No new runtime dependencies, no
  build tooling, no JS framework — one embedded-everything HTML file that
  polls a small JSON API (`/api/state`, `/api/sync`, `/api/schedule`,
  `/api/reveal`).
- Backups are **auto-discovered** in both standard MobileSync locations
  (`%USERPROFILE%\Apple\MobileSync\Backup`, `%APPDATA%\Apple Computer\
  MobileSync\Backup`) by `discover.py`; the UI shows device name, date, and
  encryption status, and the user just picks one.
- For encrypted backups the password arrives in the `/api/sync` POST body,
  lives in the job thread's memory, and is dropped when the job ends —
  the no-persistence hard rule is unchanged.
- **Daily auto-sync** uses Windows Task Scheduler (`schtasks`) running
  `whatsapp-recall daily --backup … --user … --window …`. Offered **only
  for unencrypted backups**: a scheduled task cannot answer a prompt and we
  will not store a password. (Escape hatch for power users: the task honors
  `WHATSAPP_RECALL_BACKUP_PW` if they set it themselves, accepting that
  trade-off.)
- One sync job at a time, run on a background thread; the UI polls job
  state and shows phase lines plus a per-chat "what's new" list (counts of
  upserted messages per chat, added to `SyncReport`).

## Consequences

Enables: zero-dependency GUI; works on any Windows box with Python+uv; the
whole privacy story ("everything stays on this PC") is structurally true —
the server is unreachable from the network.

Constrains: no HTTPS/auth on localhost (any local process can hit the API —
same trust boundary as the files themselves); single concurrent job;
polling rather than push. A packaged .exe installer (PyInstaller etc.) is a
possible future ADR if distribution beyond "clone + uv sync" is needed.

## Alternatives considered

- **Flask/FastAPI** — nicer routing, but a new dependency tree for four
  endpoints is not worth it.
- **Electron/Tauri desktop shell** — heavy build pipeline, contradicts the
  one-file simplicity; the browser is already on every Windows machine.
- **Static HTML + CLI copy-paste** — no live progress, no scheduling toggle;
  fails the "working for anybody" goal.
