# 0013 — Backup progress is read from the backup folder's listing

**Status:** Accepted
**Date:** 2026-10-22
**Refines:** 0011 (points 4 and 5). Nothing in 0011 is superseded.

## Context

During a backup Home showed a spinner, a clock and "Unlock your iPhone and
enter its passcode". the owner, four minutes in: "does this mean that it thinks my
iPhone is not unlocked yet? And why does this take so long?" Then: "I want to
make sure that the progress bar is actually in, the ETA is legit."

Apple's tool (0011) prints nothing until it exits, and `--help` lists no
progress option. Found on the owner's PC (read-only):
- A hidden `--pipe` mode reports progress to a parent program over Apple's
  private "process link" protocol (`AMSProcessLink…` in MobileDevice.dll).
- DeviceLink reads a `LogLevel` preference from a per-program plist in Apple
  Devices' app data. With it raised, the tool might log more, perhaps
  progress.
- **The backup folder shows the stages.** While the iPhone waits for its
  passcode and then prepares (minutes), nothing changes. When it starts
  sending, Status.plist is rewritten and a `Snapshot` folder fills with
  files, the new Manifest.db (~290 MB here) last. `Status.plist.upload`
  appears while the tool moves the snapshot into place.
- Two real problems found on the way. A second automatic backup started 17
  seconds after one finished: the "over an hour old" check used state from
  before the finished backup was re-read, and a device-change event came in
  between. And the app's folder watcher re-read Status.plist during its own
  backups. Windows refuses to replace a file someone has open, even with full
  sharing (tested), so a read at the wrong moment can make Apple's tool fail.

## Decision

1. **Progress is read from the backup folder by listing it** (directory
   entries, sizes and times). No file in it is opened while a backup runs.
   The stages are: waiting for the iPhone (passcode, then preparing; the two
   can't be told apart from outside), copying (files and bytes written into
   `Snapshot` since the start, so what a stopped backup left there doesn't
   count), and finishing.
2. **The time left comes from this phone's own past backups**: the median
   copying and finishing times of its last 10 backups, in
   `logs\iphone-backup\history.json` (stage times, file counts and sizes;
   nothing from the phone). There is no estimate while the iPhone waits for a
   person, and none before this PC has timed a backup. Past its usual time,
   the app says "taking longer than your last backups" instead of counting
   down. The bar fills only when there's an estimate; otherwise it's a busy
   bar.
3. **Not used:** `--pipe`, which means speaking a private protocol and
   passing more than 0011's exact `--backup --target <udid>`. Nor the
   `LogLevel` preference, which writes into Apple Devices' own settings. It
   was blocked pending the owner's OK and stays a possible upgrade if he wants
   Apple's own percentages.
4. **Hands off a backup being written.** While the app's own backup runs it
   doesn't re-read the backup folders at all. A backup whose `Snapshot` or
   `Status.plist.upload` changed in the last 2 minutes (someone else's, say
   Apple Devices') is judged from the listing alone.
5. **Automatic backups wait 15 minutes after any backup ends** (finished,
   failed or stopped), and a backup this window saw finish counts as recent
   even before the state shows it. Clicking "Back up" works any time.
6. **Every backup start (automatic or by hand), finish, failure and stop is
   logged**, so a surprise backup can be explained afterwards.

## Consequences

- The bar is honest: the real stage, real counts, and an estimate that is
  this phone's own and says when it no longer holds.
- The first backup timed on a PC shows counts but no time left; later ones
  show both.
- "Waiting for your iPhone" can last minutes after the passcode while the
  phone prepares. The app shows the elapsed time and says it can take a few
  minutes, not a guess.
- If Apple changes the folder's layout, the stages stay on "waiting" until the
  end: no progress, but no wrong numbers either.
- A backup stopped part-way (marked "uploading", quiet for over 10 minutes)
  is shown as "didn't finish" with a button to back up again. Before, Home
  said "Your iPhone is backing up…" indefinitely.

## Alternatives considered

- **A bar driven by elapsed time against the last backup's total time**:
  simple, but the total includes how long a person took to type a passcode,
  so it would mislead from the first second.
- **`--pipe` / the `LogLevel` preference**: see point 3.
- **libimobiledevice**, which reports the device's own percentage: ruled out
  in 0011, and that still holds.
