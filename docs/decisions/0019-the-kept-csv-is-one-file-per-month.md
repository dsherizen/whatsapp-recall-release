# 0019 — The kept CSV copy is one file per month

**Status:** Accepted
**Date:** 2026-12-03
**Refines:** 0015 (a CSV copy after every sync), 0016 (the chats you choose).

## Context

The copy kept up to date in `G:\My Drive\WhatsApp\` had grown to one
27.7 MB file (218,366 messages). the owner adds that folder to connectors
(Google Drive and the like) so Claude can read it, and they don't read a
file that big. He asked for nothing over 5 MB, split by date or at least by
month, as readable by AI as possible.

## Decision

The after-every-sync copy is a folder, `<picked folder>\WhatsApp <user>\`:

- One CSV per month, `WhatsApp <user> 2026-11.csv`. A past year whose
  messages fit in 5 MB is one file, `WhatsApp <user> 2019.csv`. A month over
  5,000,000 bytes is split into `... 2026-11 part 1.csv`, `part 2`, ....
  Messages with no date go in `... undated.csv`.
- Each file has the usual header. Inside a file the rows go chat by chat,
  each chat in time order, so a reader sees a conversation whole instead of
  interleaved with every other chat that month.
- `WhatsApp <user> index.md` says what the files hold and, per file, its
  dates, message count and chats (busiest first), so a search or Claude
  opens the right file.
- A file whose content hasn't changed isn't rewritten, so Drive re-uploads
  only the months that changed. Files of ours no longer produced are
  deleted; anything else in the folder is left alone.
- The old single `WhatsApp <user>.csv` beside the folder is deleted at the
  first split write (it is ours: checked by its header).
- The folder is remembered like any copy, so a purge deletes its files.

A CSV saved by hand ("Save CSV") stays one file.

## Consequences

the owner's archive today: 34 files, the largest 4.35 MB (2026-11). A busier
month will split into parts by itself.
