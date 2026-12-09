# 0015 — A CSV copy kept up to date after every sync

**Status:** Accepted
**Date:** 2026-11-03
**Supersedes:** 0012's rejected alternative "Keep a copy in Google Drive up
to date after every sync".
**Refines:** 0008 / 0010 point 6 (purges still follow every copy).

## Context

Since Phase 20 the CSV copy is written only on demand: Settings → "Save a CSV
copy…", picking a file each time. ADR 0012 let that file go anywhere, Google
Drive included, and listed keeping a copy there up to date after every sync
as a rejected alternative: "Nobody asked for it … It would need its own ADR."

the owner (2026-11-03): "Every time that it backs up, it's going to automatically
export it as CSV … and I can choose where I want it to back up moving
forward." Asked to choose, he picked: after every sync, one file overwritten
each time (not a dated file per sync).

## Decision

1. **Opt-in, off by default.** Settings → "Update a CSV copy after every
   sync": the switch asks for a folder; "Change folder…" picks another. CLI:
   `whatsapp-recall csv-folder --user U --folder PATH` (or `--off`).
2. **The folder is kept in `exports/<user>/auto-csv.json`**, not the app's
   Qt settings, so the daily scheduled task (`daily`), the CLI `sync` and the
   app all see it. It holds a path, nothing secret.
3. **After every successful sync** (the app's, automatic or by hand, the one
   after the app's own backup, the daily task, the CLI) the full history is
   rewritten to `<folder>\WhatsApp <user>.csv`. One file, replaced each time,
   so a synced folder doesn't fill with full copies. Turning it on writes the
   first copy right away.
4. **Written beside it, then swapped in** (`<name>.partial`, then
   `os.replace`), for every CSV the app writes: a cloud folder never uploads a
   half-written file, and a copy open in Excel is left whole and reported
   ("is it open (in Excel?)") instead of truncated.
5. **A failed copy never fails the sync.** The sync has committed; the
   reason shows on Home ("The CSV copy wasn't updated: …"), in the daily
   status and on the CLI's stderr. A folder that isn't there (a drive not
   connected) is reported, never created.
6. **Purges still follow it** (0010 point 6). The file is remembered in
   `locations.json` like any saved copy. A sync that purges deletes it, then
   rewrites it without the chats left out. Leaving a chat out between syncs
   deletes it; the next sync writes it again. Turning the switch off keeps
   the file ("Delete copies" removes it).

## Consequences

- With a cloud folder picked, the app now refreshes a plaintext copy there
  every day without being asked each time. That is the user's standing
  choice, and the same terms as 0012 apply: the copy sits in that service
  under the user's account, outside the Team plan's terms and the app's
  control. The archive itself (`whatsapp.db`) still never leaves the PC, and
  the app still talks to no cloud service: it writes a local file and the
  user's sync client does the rest.
- 0008's gap for cloud copies grows: each rewrite may leave a version in the
  service's history (Google Drive keeps old versions for 30 days). The app
  can't reach those.
- The daily task now writes outside `%LOCALAPPDATA%` when this is on.

## Alternatives considered

- **A new dated file per sync.** the owner chose one overwritten file: dated
  full copies pile up fast and multiply what a purge has to chase.
- **A fixed folder for the manual button only, nothing automatic.** Not what
  was asked.
- **The setting in QSettings.** The daily task runs without the app and
  couldn't read it.
