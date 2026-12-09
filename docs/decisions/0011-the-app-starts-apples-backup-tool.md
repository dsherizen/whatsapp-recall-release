# 0011 — The app starts Apple's own backup tool

**Status:** Accepted
**Date:** 2026-10-22
**Refines:** the `docs/design-rules.md` hard rule "the backup directory is read-only".
Our code still never writes there.

## Context

The archive is only as fresh as the last iPhone backup, and making one meant
plugging the phone in, opening Apple Devices and clicking Back Up Now. In
practice backups were rare: from Oct 8 to Oct 17 every daily sync found
nothing new. the owner (2026-10-22): "I want the app to be able to back up the
iPhone itself, or at least just back up the WhatsApp part."

Facts, checked on the owner's PC:
- Apple's backup protocol is whole-device. A computer can't request one
  app's data; WhatsApp keeps its database in a shared app-group container
  that no outside tool can reach on its own. "Only WhatsApp" isn't available.
- Apple Devices (and iTunes) ship `AppleMobileBackup`, the command-line engine
  behind Back Up Now. Its actions include `--backup`, but also `--restore`,
  `--erase` (wipes the phone) and `--remove`.
- In the Store version it lives inside the app's package. Windows refuses to
  start it from outside; `Invoke-CommandInDesktopPackage` (built into Windows
  10 1809+) runs a command inside the package.
- Apple's device service runs in the background without Apple Devices open.
- Since iOS 16.1 (2022) the iPhone asks for its passcode on every backup to a
  computer, over cable or Wi-Fi, whatever the software.

## Decision

1. **WhatsApp Recall starts Apple's backup tool itself**, so the user never
   opens Apple Devices. It runs exactly `--backup --target <udid>`, nothing
   else ever. The UDID is checked against the UDID format before it reaches a
   command line, so nothing else can ride along.
2. **The backup goes where Apple Devices puts it** (`MobileSync\Backup`), the
   same incremental backup the user would make by hand, so it also stays the
   phone's restore point. Our code still never writes, moves or deletes
   anything there; Apple's tool does the writing, as with Back Up Now.
3. **Only this archive's own phone is backed up automatically**, matched by
   UDID. Plugging in any other phone does nothing.
4. **Backups happen when the user is there:** a "Back up & sync" button, or
   plugging the phone in while the app runs (a setting, on by default). The
   phone asks for its passcode each time, and the app says so. There are no
   unattended overnight backups; the daily task keeps syncing from the latest
   backup.
5. **A finished backup is synced straight away.** The app waits for Apple to
   mark it finished (`Status.plist`) and never syncs from a backup in
   progress.
6. **Setting up encryption stays in Apple Devices (once).** The tool could
   set a backup password, but keeping that in Apple's own UI keeps the
   password out of our process.

## Consequences

- One click (or just plugging in), then the passcode on the phone. Apple
  Devices stays installed (it provides the driver and the tool) but never
  needs opening after first-time setup.
- If Apple renames or moves the tool, the app finds it by searching the
  package, and says so plainly if it can't, falling back to "open Apple
  Devices".
- The app now causes writes to the backup folder, through Apple's tool only.
  Anything that bypasses it (our own backup code, libimobiledevice) still
  needs a new ADR.

## Alternatives considered

- **libimobiledevice (`idevicebackup2`)**: open source, scriptable. But it's
  a third-party reimplementation of Apple's protocol that iOS updates break,
  it's a second driver stack to ship, and the passcode prompt applies anyway.
- **Apple Devices' own "sync when connected" / Wi-Fi sync**: no code, but it
  runs inside Apple's app, with no way for us to know when a backup started,
  finished or failed.
- **Reading WhatsApp Desktop's local database instead**: no iPhone at all, but
  the format is undocumented and encrypted, it holds only what WhatsApp
  Desktop has synced, and it would put the archive on a moving target.
