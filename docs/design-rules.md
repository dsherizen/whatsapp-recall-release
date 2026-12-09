# Design rules

The rules every change to WhatsApp Recall keeps. The decision records in
[`decisions/`](decisions/) explain how each came about.

- **Never connect to WhatsApp servers.** No whatsmeow, no Baileys, no web
  protocol, no network call to anything WhatsApp-owned. The tool only reads
  local backup files; that is what keeps accounts safe from bans (ADR 0001).
- **The backup directory is read-only.** Nothing under `MobileSync\Backup\`
  is written, moved or deleted: a corrupted backup can't be recovered. The
  one writer is Apple's own backup tool, started with exactly
  `--backup --target <udid>` and no other action (ADR 0011).
- **No secrets on disk.** The backup password is asked for, read from
  `WHATSAPP_RECALL_BACKUP_PW`, or (opt-in, so an encrypted backup can sync
  unattended) kept in Windows Credential Manager, OS-encrypted and per user
  (ADR 0007). Never in the repo, a config file, a log or any plain file.
- **The archive stays on the machine.** The app never uploads it. The only
  ways out are the user's own: a CSV copy saved where they choose (ADRs
  0012, 0015), or, with the optional Claude plugin, the rows a question
  returns (ADR 0004).
- **One archive per person.** Everything lives under `store/users/<user>/`.
  No shared tables, no cross-user queries.
- **Schema drift fails loudly.** A missing WhatsApp table or column stops a
  sync with its name; the code never guesses (ADR 0002).
- **stdout for output, stderr for diagnostics. Exit codes:** 0 success,
  1 failure, 2 usage error.
- **Decision records are immutable once Accepted.** A new one supersedes;
  an old one is never edited.
