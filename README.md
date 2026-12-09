<div align="center">

# WhatsApp Recall

**Your whole WhatsApp history, searchable on your own PC. Backed up from your
iPhone, kept private, never connected to WhatsApp.**

[![CI](https://github.com/dsherizen/whatsapp-recall-release/actions/workflows/ci.yml/badge.svg)](https://github.com/dsherizen/whatsapp-recall-release/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/dsherizen/whatsapp-recall-release)](https://github.com/dsherizen/whatsapp-recall-release/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
![Windows](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-blue)

<img src="docs/screenshots/messages-light.png" alt="The Messages page: chats on the left, a conversation with replies on the right" width="860">

</div>

WhatsApp Recall is a Windows app that backs up your iPhone with Apple's own
tool, reads WhatsApp's database out of that backup, and keeps it as a
private archive you can browse and search like WhatsApp itself, years back,
in any language. It can also keep a CSV copy of the chats you choose up to
date in any folder you pick (a local folder, a USB drive, or a
synced folder like OneDrive or Google Drive), split by month.

It **never talks to WhatsApp's servers**. No web session, no unofficial
client, no account-ban risk: it only reads files that are already on your
PC.

## Features

- **Back up the iPhone from the app.** Plug in, click *Back up & sync*. A
  progress bar in four real steps (passcode, preparing, copying, finishing)
  with the time left learned from your past backups. Retries a phone that
  doesn't answer.
- **Read and search everything.** Chats on the left, the conversation on
  the right, one search box with person, chat and date filters. A search
  hit opens the chat at that message. Right-to-left text and emoji just
  work.
- **Replies, like WhatsApp.** A reply shows the message it answers; click
  the quote to jump to the original.
- **Photo and video captions** and document names are searchable.
- **Keeps what the phone lost.** Messages deleted on the phone stay in the
  archive; re-syncs update in place and never duplicate.
- **A CSV copy that keeps itself current**, one file per month, rewritten
  after every sync, holding only the chats you choose, with an
  `in reply to` column.
- **Daily auto-sync** through Windows Task Scheduler (catches up after the
  PC was off).
- **Leave chats out.** Switch a chat off and it's wiped from the archive
  file, not just hidden. An undo copy is kept for 30 days.
- **Encrypted backups supported.** The password is asked for, or (opt-in)
  kept in Windows Credential Manager. Never in a file.
- **Native, light and dark.** A Qt window with no web server and no open
  network port.

<p align="center">
<img src="docs/screenshots/messages-dark.png" alt="The Messages page in dark mode" width="420">
<img src="docs/screenshots/chats-light.png" alt="The Chats page: switch chats in or out of the archive" width="420">
</p>

## Install

1. Download `WhatsAppRecall-Setup.exe` from the
   [latest release](https://github.com/dsherizen/whatsapp-recall-release/releases/latest).
2. Run it. No admin rights needed. It installs Apple's **Apple Devices**
   app if it's missing.
3. In Apple Devices, tick **Encrypt local backup** once (recommended), then
   follow WhatsApp Recall: plug in the iPhone, back it up, build your
   archive.

> **Not code-signed.** Windows SmartScreen will say "Windows protected your
> PC": click **More info → Run anyway**. Check the SHA-256 in the release
> notes if you want to be sure the file is the one built here.

> **Antivirus.** Antivirus that inspects every new file can make Apple's
> backup tool quit part-way ("The iPhone backup didn't finish (code 1)").
> If that happens, exclude `%USERPROFILE%\Apple\MobileSync\Backup` and
> `AppleMobileBackup.exe` from real-time scanning.

**Requirements:** Windows 10 or 11, an iPhone, and WhatsApp or WhatsApp
Business on it. Android isn't supported.

## Run from source

```powershell
# needs uv: https://docs.astral.sh/uv/
git clone https://github.com/dsherizen/whatsapp-recall-release
cd whatsapp-recall-release
uv sync
uv run whatsapp-recall app          # the window
uv run whatsapp-recall --help       # the CLI
```

The CLI does everything the app does: `verify`, `backup`, `sync`,
`status`, `export`, `csv-folder`, `csv-chats`, `merge`, `schedule`,
`unschedule`, `daily`, `app`. Each has `--help`.

Tests (about a minute, all headless):

```powershell
$env:QT_QPA_PLATFORM = "offscreen"; uv run pytest
```

Build the installer: `.\installer\build.ps1` (needs
[Inno Setup 6](https://jrsoftware.org/isinfo.php)).

## How it works

```
iPhone ──(Apple's backup tool)──► MobileSync\Backup\<udid>\     read-only
                                        │
             iphone_backup_decrypt ◄────┘  (encrypted or not)
                     │
           ChatStorage.sqlite (temp copy, deleted after)
                     │
             sync: upsert by message id ──► whatsapp.db   SQLite + FTS5
                                               │
                 Messages page · search · CSV copy · daily sync
```

- The backup folder is never written to. The only thing that writes there
  is Apple's tool, started with `--backup` and nothing else.
- Data lives in `%LOCALAPPDATA%\WhatsAppRecall\` (override with
  `WHATSAPP_RECALL_DATA_DIR`), one archive per person.
- Each design choice has a short decision record in
  [`docs/decisions/`](docs/decisions/), and the hard rules are in
  [`docs/design-rules.md`](docs/design-rules.md).

## Privacy

- Nothing is uploaded. The archive stays on your PC. The app makes no
  network calls of its own: no server, no telemetry, nothing to WhatsApp or
  Meta.
- A CSV copy goes only where you put it, and only with the chats you chose.
  The app writes a plain file to that folder; it has no Google Drive or
  other cloud account connection of its own.
- Switching a chat off deletes its rows and scrubs the file (SQLite
  `secure_delete`, FTS optimize, `VACUUM`), so it can't be recovered from
  the archive.
- The optional Claude plugin in [`cowork-plugin/`](cowork-plugin/) (off by
  default) lets Claude answer questions about your archive; only the rows a
  question returns are sent to Anthropic.

## Disclaimer

Not affiliated with, endorsed by, or connected to WhatsApp, Meta or Apple.
"WhatsApp" and "iPhone" are trademarks of their owners. Use it for your own
messages. It reads WhatsApp's internal database format, which can change
with any WhatsApp update; when it does, sync stops with a clear error
rather than guessing.

## License

[MIT](LICENSE) © 2026 David Sherizen
