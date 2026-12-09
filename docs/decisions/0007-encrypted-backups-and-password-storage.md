# 0007 — Encrypted backups forward + secure password storage

**Status:** Accepted
**Date:** 2026-07-17

## Context

The corporate concern: a user's *entire* WhatsApp history sits on a work PC
(both the raw iPhone backup and this tool's archive), and those PCs are
imaged/backed up on a schedule. People have personal chats they don't want
swept into corporate backups.

Three levers were considered (see the project history): moving the archive out of
backup scope (rejected — the owner: the archive stays where it is), encrypting the
archive at rest (rejected — it fights the Cowork "attach the folder" model and
selective sync solves the personal-data problem better), and encrypting the
**iPhone backup** itself (chosen). The remaining tension: an encrypted backup
needs a password to sync, and daily auto-sync can't prompt — but the standing
rule is "the backup password is never persisted."

## Decision

The corporate posture is the combination of three things, and this tool is
built to make it the guided default:

1. **Encrypted iPhone backup (forward default).** The raw full-phone data in
   `MobileSync\Backup` is then ciphertext at rest — safe even when the machine
   is imaged. The app **detects an unencrypted backup and warns**, with in-app
   steps to turn on Apple's backup encryption.
2. **Selective sync as the privacy boundary (ADR 0005).** Only chosen chats
   are ever extracted; excluded chats never enter `whatsapp.db`, the CSV
   export, or anything Claude reads. So the archive can safely stay in
   `%LOCALAPPDATA%` and be backed up — it holds only what the user chose.
3. **Secure password storage for auto-sync.** The backup password may be
   stored in the **Windows Credential Manager** (`credentials.py`, via
   `CredWrite`/`CredRead`), which encrypts it at rest with DPAPI, tied to the
   user's Windows account, per-user. This is **opt-in** ("Remember" checkbox),
   used only to let an encrypted backup auto-sync. The daily task and the CLI
   read it from there.

This **refines the "never persisted" hard rule**: the password is still never
written to the repo, a config file, a log, or any plaintext file, and a manual
sync still falls back to prompting. The one sanctioned store is the OS
credential vault, opt-in, encrypted by the OS. A machine backup that captures
the vault blob cannot decrypt it without that user's Windows credentials.

A privacy "forget" is also provided: **purge the recovery stash**
(`core.purge_recovery`) so excluded chats leave no trace on disk (the trade-off
is that an exclude can no longer be undone).

## Consequences

Enables: a coherent, defensible story for work machines — personal data is
either encrypted (raw backup) or never imported (selective sync); encrypted
backups still get hands-off daily sync. No plaintext password anywhere.

Constrains: relies on Windows Credential Manager (per-user, this machine); a
scheduled task must run as that same user to read it. If the user forgets the
Apple backup password there is no reset (Apple reuses the first one set) — the
app says so at the point of encrypting. Selective sync governs extraction and
visibility, not the raw backup — the backup still contains every chat, which
is exactly why encrypting it (lever 1) matters.

## Alternatives considered

- **`WHATSAPP_RECALL_BACKUP_PW` env var** (already supported) — fine for a
  power user, but a plaintext env value in a scheduled-task definition or
  system environment is worse than the OS vault. Kept as an escape hatch.
- **Encrypt `whatsapp.db` at rest (DPAPI/SQLCipher)** — Cowork reads the folder
  as plain SQLite, so the app would have to present plaintext at query time,
  which is ~always for a daily driver. Not a real win; dropped.
- **Relocate the archive out of backup scope** — rejected by the owner; the whole
  point is it can safely be in scope given encryption + selective sync.
