# 0017 — A backup that doesn't answer is tried again, and none waits for ever

**Status:** Accepted
**Date:** 2026-11-10
**Refines:** 0011 (the app starts Apple's backup tool), 0014 (failures
explained from Apple's log).

## Context

From 2026-10-22 to 2026-11-09 the app started about 38 backups of the owner's
iPhone; 10 finished. From the app's log and Apple's logs (read-only):

| What happened | How often | Cause |
|---|---|---|
| Failed in ~5 s, "code 1" | ~20, all on 2026-11-03 | `kAMDMuxCreateListenerError`: Apple's `AppleMobileDeviceProcess.exe` wasn't running. It came up at 15:46:10 (the owner opened Apple Devices); the 15:46:53 backup worked. |
| Failed in ~30 s, nothing logged | 5 | The tool gave up waiting for the phone. The next try often worked. The exact reason isn't known (locked, not yet trusted, only just plugged in). |
| "ok in 4 s", nothing copied | 1 | Exit code 0 with the listener error logged. |
| Never ended in the app | 1 (2026-11-09 11:14) | The tool went away without the batch file writing its exit code. `poll()` waited for that file for ever: the app showed "backing up" for a day, the folder stayed `uploading`, and the daily sync refused it. |

The tool always gets exactly `--backup --target <udid>` (ADR 0011). Nothing
here changes that.

## Decision

1. **Apple's device process is started first when it isn't running**
   (Store install only; desktop iTunes uses a Windows service). First Apple's
   own launcher inside the package, `AppleMobileDeviceLauncher.exe`, the
   program its startup task runs: no window. Checked on 2026-11-10: with the
   process stopped, the launcher had it back in one second. If that doesn't
   work, Apple Devices is opened, which starts it too.
2. **A try that ends within 90 seconds, before the iPhone has said yes, is
   repeated**: up to 4 tries, 6 seconds apart, as long as the phone is still
   plugged in. Home says "It hasn't answered yet. Unlock it, and tap Trust if
   it asks. Trying again (2 of 4)…". "Before the phone said yes" means the
   tool moved no data (ADR 0014's I/O counters) and the folder didn't change.
   Other failures (already backing up, refused, dropped mid-copy) are not
   repeated.
3. **Exit code 0 counts only if something was backed up**: the phone's
   backup folder changed, or it can't be found to check. Otherwise it's a
   failure like the others.
4. **A tool that has gone away ends the backup.** Once the tool's process
   was seen and is no longer running, and its exit code still isn't there 15
   seconds later, the backup fails with "Apple's backup tool stopped before
   the backup was done."
5. **Each failure says what to do**: not plugged in, didn't answer, Apple's
   software can't connect, dropped, stopped. "code N" is left for failures
   nobody has seen yet.
6. **A backup that didn't finish is said in words** to the daily task and
   Home ("Your last iPhone backup didn't finish … back it up again"), and a
   quiet daily run still notes an iPhone not backed up for 3 days or more.

## Consequences

- A backup can take up to about two minutes longer to fail when the phone
  really isn't answering.
- Opening Apple Devices is a fallback the user will see. The launcher makes
  it rare.
- The phone still asks for its passcode every time, and a backup still takes
  about ten minutes. Both are Apple's.

## Alternatives rejected

- **Keep the device process running ourselves** (a watchdog). Apple's
  startup task already does that; starting it when a backup needs it is
  enough.
- **Repeat every failure.** A dropped cable or a refusal needs the user.
