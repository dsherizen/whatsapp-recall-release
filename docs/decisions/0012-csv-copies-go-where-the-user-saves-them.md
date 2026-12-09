# 0012 — A CSV copy goes wherever the user saves it

**Status:** Accepted
**Date:** 2026-10-22
**Supersedes:** the "never into a cloud-synced folder" clause of 0010 point 6.
**Refines:** 0004 point 2 ("only query answers leave the machine").

## Context

The app refused to save the optional CSV copy into any folder that syncs to
the cloud (OneDrive, Google Drive, Dropbox and the like), per 0010 point 6 and
`docs/design-rules.md` "`store/` and `exports/` must never be bulk-uploaded or
cloud-synced". The CSV is a full plaintext copy of the archive, made for
other AI tools. A cloud folder is often exactly where people want it: Google
Drive, for one, is how Claude and other tools on the web or a phone can reach
a file.

the owner (2026-10-22), told the CSV is plaintext history that Google Drive would
sync off the PC: "As far as the CSV, save it to Google Drive. They can save it
wherever they want."

## Decision

1. **"Save a CSV copy…" saves wherever the user picks,** cloud-synced folders
   included. The app doesn't check the folder and doesn't warn: the user chose
   it. The next save starts in the same folder.
2. **The archive itself doesn't move.** `whatsapp.db`, the undo copies, the
   selection sidecar, the logs and `exports\` stay in `%LOCALAPPDATA%`, and the
   app uploads nothing by itself. A copy leaves this PC only when the user
   saves it into a folder that syncs, and only to that folder.
3. **Purges still follow every copy** (0010 point 6). A copy in a cloud folder
   is remembered in `exports/<user>/locations.json` like any other and deleted
   when a chat is left out.
4. The cloud-folder detection (`paths.cloud_folder`: OneDrive variables, Cloud
   Files sync roots, the Google Drive volume label, folder names) had no other
   use and is removed. It's in git history (commit `948b232`).

## Consequences

- A CSV saved to a cloud folder sits in that service under the user's account
  and its terms. That's outside the Team plan's no-training terms, which cover
  only what Claude reads, and outside the app's control: sharing, retention,
  who else can open it.
- "Excluded means gone" (0008) has a gap for those copies. Deleting a file in a
  synced folder sends it to the service's trash (Google Drive keeps it 30
  days), and earlier versions the service kept aren't touched. The app can't
  reach either; the user empties them in the service if it matters.
- `docs/design-rules.md` hard rule now reads: the archive stays on the machine, the app
  never uploads it, and a CSV copy goes where the user saves it.
- The CSV text in Settings says so ("Save it wherever you like, Google Drive
  included").

## Alternatives considered

- **Keep refusing cloud folders** (0010 point 6). the owner overruled it.
- **Allow, with a warning first** ("This folder syncs to Google Drive. Save
  anyway?"). That's one more click for a choice the user has already made, and
  the owner asked for "wherever they want".
- **Keep a copy in Google Drive up to date after every sync.** Nobody asked
  for it, and it would make the app an uploader. It would need its own ADR.
