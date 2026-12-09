# 0006 — Native Qt desktop app (supersedes 0003)

**Status:** Accepted
**Date:** 2026-07-17

## Context

ADR 0003 built the guided GUI as a stdlib `http.server` on `127.0.0.1:8470`
rendered by a pywebview (WebView2) window. It worked, but it carried a
localhost HTTP server, and a Phase-17 audit found that server was reachable
by any page in the user's browser: a visited web page could POST
`/api/selection` to poison the selection sidecar so the next auto-sync purged
every chat, and DNS rebinding could read the full chat roster off `/api/chats`
and `/api/peek-chats`. A request guard (loopback Host + same-origin checks)
was added to close it. Separately, the owner's directive: it should "look like a
regular computer application," not a browser in a box.

## Decision

Replace the web-app UI with a **native PySide6 (Qt) desktop application**
(`qtapp.py`), backed by a UI-agnostic controller module (`core.py`) that both
the GUI and any future front-end call in-process.

- **No HTTP server, no port, no browser engine.** The window is native Qt
  widgets calling `core.py` directly. This *eliminates* the entire class of
  localhost-server vulnerabilities by construction — there is nothing to
  guard because there is nothing bound to a socket.
- **Single-instance + activation** use Qt's local named-pipe IPC
  (`QLocalServer`/`QLocalSocket`), which is local-only. A second launch hands
  off to the running window and exits (replaces the old port-bind trick and
  `/api/activate`).
- **X quits the app** (`closeEvent` → `QApplication.quit`), matching the
  Phase-16 decision. A running sync commits atomically, so an interrupted run
  simply reruns.
- Long work (sync, backup "peek", the Apple-Devices probe) runs on a
  `QThread` worker that reports progress via Qt signals — the UI never blocks.
- The engine, store, selection/recovery, tagging, discovery, scheduler, and
  CSV export are unchanged; only the presentation layer changed. `webapp.py`,
  `desktop.py`, and `static/index.html` were deleted.

## Consequences

Enables: a genuinely native Windows app (native title bar, menus, file
dialogs, system-standard widgets); zero network attack surface; simpler mental
model (no server, no CSRF/rebinding to reason about); responsive UI via real
threads instead of HTTP polling.

Costs: PySide6 adds ~100–120 MB to the PyInstaller bundle (accepted — the owner
weighed "looks like a real app" over installer size); Qt is a real dependency
tree (vs the old stdlib-only server); a GUI is harder to test than HTTP
endpoints, so the endpoint tests were re-expressed as `core.py` tests plus a
headless (`QT_QPA_PLATFORM=offscreen`) window-construction and launch smoke.

## Alternatives considered

- **Keep pywebview, drop only the HTTP server (JS↔Python bridge).** Would have
  killed the server while keeping the HTML UI, for ~1 day of work. Rejected on
  the owner's explicit call: he wanted native widgets, not WebView2 rendering HTML.
- **Tkinter (stdlib, tiny bundle).** No new dependency, but a clear visual
  downgrade — would not read as a "regular computer application."
- **Electron/Tauri.** Heavier build pipeline than Qt and still web tech in a
  shell; contradicts the goal.
