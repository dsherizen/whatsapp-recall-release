# 0018 — Antivirus leaves the iPhone backup folder alone

**Status:** Accepted
**Date:** 2026-11-10
**Refines:** 0011 (the app starts Apple's backup tool), 0017 (failures).

## Context

Three backups through the app in a row failed on the owner's PC (2026-11-09
11:14, 2026-11-10 10:48 and 12:06). Each time Apple's
`AppleMobileBackup.exe` ended (code 1, or gone) having printed and logged
nothing, within a second of writing a status file:

- 10:48: `Status.plist.upload` written, never renamed over `Status.plist`.
- 12:06 (0.6.1, which logs each stage): 271 files copied and moved into
  place; `Status.plist` (`moving`) written at 12:06:52.508,
  `Status.plist.upload` (`removing`) at 12:06:52.840, never renamed.

Apple Devices' own Back Up Now finished in between (11:21). Measured on the
same PC, outside the backup folder: writing a small file and renaming it
over another failed 5 times in 300 with access denied, and one of the app's
own tests failed the same way about one run in five. antivirus software
(Active Protection) is the antivirus there. Apple's tool doesn't retry a
rename that fails; it quits.

the owner then excluded the backup folder and `AppleMobileBackup.exe` in
antivirus. The next backup through the app (14:21) finished and synced. One
run: likely the cause, not proven.

## Decision

1. **On a PC with antivirus that inspects new files, the iPhone backup
   folder (`%USERPROFILE%\Apple\MobileSync\Backup`) and
   `AppleMobileBackup.exe` are excluded from real-time protection.** the owner,
   2026-11-10: "If we have to exclude it, we'll exclude it." It's in the
   README's install notes.
2. **When Apple's tool ends without a word after the iPhone had answered,
   the app says so and names the exclusion**, instead of only "didn't
   finish (code 1)".
3. **Every try's stages and ending are logged** (stage reached, files, what
   was printed, Apple's logged errors, the age of the folder's marker
   files: listed, never opened), so the next failure shows where it
   stopped.
4. The app's own small files are renamed with a few retries
   (`history.json`; `selection.py` already did).

## Not done

- **Another program to make the backup** (an open-source one that could
  retry the rename): it would be a second writer in the backup folder,
  which ADR 0011 and the hard rules rule out, and a large change.
- **Driving Apple Devices' window** to press Back Up Now: fragile.
- **Syncing from a backup left at `moving`/`removing`** with every file in
  place: possible, loosens a safety check, and doesn't help a failure at
  the start. Open if the exclusion turns out not to be enough.
