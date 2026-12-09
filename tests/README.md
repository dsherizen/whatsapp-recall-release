# Tests

Run the whole suite with
`QT_QPA_PLATFORM=offscreen uv run pytest` (339 tests as of 2026-10-22, about
40 s).

`conftest.py` keeps the run from hanging or crashing: every modal dialog a
test didn't answer is answered "no" and fails that test (one leftover
"unsaved changes?" question once froze the whole run), and garbage is
collected on the main thread after each Qt test (a closed window freed by a
worker thread corrupted the heap now and then). It also keeps every test
away from a real iPhone backup: no test finds Apple's backup tool or a
plugged-in phone unless it fakes one, and starting the real tool fails.

- **`test_verify.py`** — backup-folder diagnostics and ChatStorage inspection.
- **`test_extraction.py`** — WhatsApp vs WhatsApp Business selection (ADR
  0009) and folding in `ChatStorage.sqlite-wal`, through a real unencrypted
  backup layout.
- **`test_store.py`** — schema creation, migrations v1→v2→v3, chat-tag helpers.
- **`test_sync_export.py`** — full/incremental sync and name resolution against
  a synthetic ChatStorage, reset detection, orphans, the CSV export (windows,
  local time, robustness), and what a sync records in `sync_state`.
- **`test_auto_csv.py`** — ADR 0015: the folder setting, one file rewritten
  after every sync (app, purge, CLI `csv-folder`), a missing folder reported
  not created, a copy open in Excel left whole, and a failed copy never
  failing the sync.
- **`test_selection.py`** — selection sidecar, selected-mode import/purge/
  backfill/pending (ADR 0005), stash drop after restore, the switch back to
  "all" re-reading everything.
- **`test_leave_out.py`** — ADR 0010: a chat switched off in "all" mode is
  purged, scrubbed and kept out of every later sync and merge, while new
  chats still come in; switching it back on restores it.
- **`test_catalog.py`** — what the Chats page is built on: one list of every
  chat without reading the backup, the preview of what saving does, tags,
  the CSV saved where the user picks (a cloud folder too, ADR 0012), password errors.
- **`test_privacy.py`** — ADR 0008: purged chats leave no bytes in the file
  (with a negative control proving the check catches the old leak), contacts
  are pruned, and decisions made during a sync win.
- **`test_recovery.py`** — the undo stash: double-exclude safety, restore, the
  30-day expiry.
- **`test_merge.py`** — merging an older archive (machine moves).
- **`test_locks.py`** — cross-process archive locks, including a second
  process.
- **`test_scheduler.py`** — the task XML, status parsing, the daily status
  file, and one real register/delete roundtrip (Windows).
- **`test_credentials.py`** — Windows Credential Manager roundtrip.
- **`test_cli.py`** — merge, daily's status file, uninstall cleanup, name
  validation, staleness.
- **`test_core.py`** — the app's controller (selection, tags, sync password
  handling, default archive) and a headless window smoke test.
- **`test_qtapp.py`** — window behavior, headless: opens on the real archive,
  auto-syncs only the archive's own phone, health warnings, the Chats page
  (staged switches, the save preview, "Review chats"), passwords asked only
  when needed, background callbacks on the UI thread, settings that apply at
  once, the sidebar matching Home.
- **`test_review_fixes.py`** — one test per defect found by the two independent
  review passes of Phase 20 (data loss, privacy, locking, scheduling, UI).
- **`test_devicebackup.py`** — ADR 0011 without a phone: UDIDs and USB
  serials, the one action ever passed to Apple's tool, the launch inside the
  Store package, polling, the start timeout, stopping, failure messages, and
  backups dated by Status.plist. Since Phase 25 (ADR 0013): the stages read
  from a fake backup folder (files a stopped backup left don't count), the
  time left from a phone's past backups, the history file, progress in
  words, and backups being written left unopened. Since ADR 0014: the
  passcode and preparing told apart by I/O counters, finishing seen as the
  snapshot moving into place, older history records, Windows' counters on
  a real process, and a dropped connection explained from Apple's log.
- **`test_review_phase21.py`** — one test per defect found by the independent
  review of Phase 21 (old picker decisions, a lost sidecar re-armed by
  tagging, CSV copies outliving a purge, Google Drive folders, a tag row
  outliving its chat). Each was checked to fail with its fix reverted.
- **`test_browse.py`** — the Messages page's read-only queries: chat order
  and previews, paging older and newer and around a message, type labels,
  search (Hebrew, prefixes while typing, punctuation that must never raise,
  every filter, the newest-first cap), and the archive file left untouched.
- **`test_messages_page.py`** — the page itself, headless: loading, opening a
  chat, scrolling up keeps the place, a search result opens the chat at the
  message, the empty state, dark mode, Esc.
- **`test_plugin_query.py`** — the Cowork query script: commands, tags,
  freshness, local time, callback ignoring system notices.
