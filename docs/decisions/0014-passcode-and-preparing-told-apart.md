# 0014 — Waiting for the passcode and preparing are told apart

**Status:** Accepted
**Date:** 2026-10-22
**Refines:** 0013 (points 1 and 2). Nothing in 0013 is superseded.

## Context

0013 read a backup's stages from the backup folder only, so "waiting for
the passcode" and "the iPhone preparing the backup" looked the same: one
"Waiting for your iPhone" step that lasts minutes. the owner, 3:22 into it: "I've
already unlocked it a while ago."

A real backup, recorded read-only on 2026-10-22 (the backup folder's
listing, and Windows' I/O counters for Apple's tool):
- 15:12:24 the tool starts and moves almost nothing.
- 15:12:48 it reads the last backup's index (Manifest.db, 290 MB) and
  exchanges data with the phone: the phone has taken the passcode.
- 15:12:48–15:19:13 the phone prepares: busy, then quiet.
- 15:19:13 copying: Status.plist rewritten and `Snapshot` fills up, 2.2 GB
  in two minutes.
- 15:21:17 the snapshot is moved into place: a new Manifest.db, `Snapshot`
  gone. `Status.plist.upload` didn't show between two looks this time.
- 15:23:20 the tool ends, after two more minutes with the phone.

An earlier attempt failed at 15:09:20 when the phone was unplugged. The tool
printed nothing ("didn't finish (code 1)"), but its DeviceLink error log in
Apple's settings folder said `SocketRecv … return of 0 bytes`,
`Broken pipe`.

## Decision

1. **Four stages:** waiting for the passcode, the iPhone preparing, copying,
   finishing. Preparing begins once Windows' I/O counters for Apple's tool
   show it has moved 1 MB, which it does only after the phone has said yes.
   The counters come from `GetProcessIoCounters` with query-only access. The
   process is found by name and start time, since inside the Store package
   it isn't ours. Without the counters, the first stage keeps 0013's
   combined wording.
2. **Finishing** also shows when the new Manifest.db lands in the backup
   folder or `Snapshot` goes away, not only by `Status.plist.upload`.
3. **The time left starts at preparing.** It's the medians of this phone's
   preparing, copying and finishing times, with real times in place of
   finished stages. An older record, whose passcode and preparing are one
   "wait", stands in for preparing, a little long.
4. **A failed backup is explained from Apple's own error log**: the tail of
   DeviceLink's `AppleMobileBackup.exe.*.log`, read-only, lines since the
   backup started. A dropped connection says so ("plug it back in"), not
   "code 1".

## Consequences

- Step 1 says what's needed (the passcode), and once it's given, the bar and
  time left run to the end.
- One more read-only Windows call per poll. If Windows refuses it, the
  stages fall back to 0013's.
- The app reads a log file in Apple Devices' folder, read-only.

## Alternatives considered

- **The DeviceLink `LogLevel` preference** or **`--pipe`** for Apple's own
  percentages: still not used (0013, point 3).
- **Guessing the passcode moment from elapsed time**: people take anywhere
  from seconds to minutes.
