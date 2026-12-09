"""Milestone 1: prove ChatStorage.sqlite extraction from an encrypted backup.

Opens the backup read-only, decrypts the Manifest, discovers the WhatsApp
domain(s) actually present (never assumed), extracts ChatStorage.sqlite to a
temp dir, reports chat/message counts and date range, then deletes the
extracted plaintext. The backup directory itself is never written to.
"""

import datetime
import os
import plistlib
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from iphone_backup_decrypt import EncryptedBackup

# Core Data timestamps count seconds from 2001-01-01 00:00:00 UTC.
APPLE_EPOCH_OFFSET = 978307200

# Decrypted copies of WhatsApp's database live in temp folders named like
# this, one per run, which deletes its own on the way out.
EXTRACT_KINDS = ("sync", "peek", "verify")
STALE_EXTRACT_HOURS = 6


def new_extract_dir(kind: str) -> Path:
    """A new temp folder for a decrypted copy of WhatsApp's database. A run
    that was killed (the app quit mid-sync) can't delete its own, so first
    any older than STALE_EXTRACT_HOURS, which no live run owns, go."""
    root = Path(tempfile.gettempdir())
    cutoff = time.time() - STALE_EXTRACT_HOURS * 3600
    for k in EXTRACT_KINDS:
        for old in root.glob(f"whatsapp-recall-{k}-*"):
            try:
                if old.is_dir() and old.stat().st_mtime < cutoff:
                    shutil.rmtree(old, ignore_errors=True)
            except OSError:
                pass
    return Path(tempfile.mkdtemp(prefix=f"whatsapp-recall-{kind}-"))

# Tables we expect in a WhatsApp iOS ChatStorage.sqlite. If these are absent
# the schema has drifted and we must fail loudly, not guess.
EXPECTED_TABLES = {"ZWACHATSESSION", "ZWAMESSAGE"}

# Which WhatsApp app an archive comes from (ADR 0009). Both apps can live on
# one iPhone, each with its own ChatStorage.sqlite in its own app-group
# domain: ...WhatsApp.shared and ...WhatsAppSMB.shared (Business). An archive
# holds exactly one of them.
APP_WHATSAPP = "whatsapp"
APP_BUSINESS = "business"
APP_AUTO = "auto"
APP_LABELS = {APP_WHATSAPP: "WhatsApp", APP_BUSINESS: "WhatsApp Business"}


def app_of_domain(domain: str) -> str:
    return APP_BUSINESS if "whatsappsmb" in domain.lower() else APP_WHATSAPP


class VerifyError(Exception):
    """Verification failed; message is user-facing."""


class PasswordError(VerifyError):
    """The backup is encrypted and its password is missing or wrong. A
    separate type so the app can ask for the password again instead of
    showing a dead-end error."""


@dataclass
class VerifyReport:
    backup_path: str
    encrypted: bool | None = None
    backup_state: str | None = None
    snapshot_state: str | None = None
    backup_date: str | None = None
    whatsapp_domains: list[str] = field(default_factory=list)
    chatstorage_domain: str | None = None
    chatstorage_relative_path: str | None = None
    chatstorage_bytes: int | None = None
    whatsapp_file_count: int | None = None
    chat_count: int | None = None
    message_count: int | None = None
    first_message: str | None = None
    last_message: str | None = None
    whatsapp_app: str | None = None          # APP_WHATSAPP | APP_BUSINESS
    available_apps: list[str] = field(default_factory=list)
    wal_bytes: int = 0                       # size of ChatStorage.sqlite-wal
    wal_note: str | None = None              # set if a WAL could not be used


def check_backup_dir(backup_dir: Path) -> tuple[str | None, str | None, str | None]:
    """Validate the backup folder looks like a complete backup.

    Returns (backup_state, snapshot_state, backup_date) from Status.plist.
    Raises VerifyError with a diagnosis if the backup is unusable.
    """
    if not backup_dir.is_dir():
        raise VerifyError(f"Backup directory does not exist: {backup_dir}")

    backup_state = snapshot_state = backup_date = None
    status_plist = backup_dir / "Status.plist"
    if status_plist.is_file():
        with status_plist.open("rb") as f:
            status = plistlib.load(f)
        backup_state = status.get("BackupState")
        snapshot_state = status.get("SnapshotState")
        date = status.get("Date")
        backup_date = date.isoformat() if isinstance(date, datetime.datetime) else None

    missing = [name for name in ("Manifest.db", "Manifest.plist")
               if not (backup_dir / name).is_file()]
    if missing:
        detail = ", ".join(missing)
        state = (f" Status.plist reports BackupState={backup_state!r}, "
                 f"SnapshotState={snapshot_state!r}." if backup_state or snapshot_state else "")
        raise VerifyError(
            f"Backup at {backup_dir} is missing {detail} -- it is incomplete or "
            f"still in progress, not a finished backup.{state} "
            f"Let the Apple Devices backup run to completion, then re-run verify."
        )

    if snapshot_state not in (None, "finished"):
        raise VerifyError(
            "Your last iPhone backup didn't finish, so there's nothing new "
            "to read. Plug in your iPhone and back it up again (if a backup "
            f"is running right now, wait for it). SnapshotState="
            f"{snapshot_state!r}."
        )

    return backup_state, snapshot_state, backup_date


def backup_is_encrypted(backup_dir: Path) -> bool:
    """Read the IsEncrypted flag from Manifest.plist."""
    with (backup_dir / "Manifest.plist").open("rb") as f:
        manifest = plistlib.load(f)
    return bool(manifest.get("IsEncrypted"))


def core_data_ts_to_iso(value: float) -> str:
    """Convert a Core Data timestamp to an ISO date string, loudly flagging
    values outside a plausible range rather than silently mis-parsing."""
    try:
        dt = datetime.datetime.fromtimestamp(value + APPLE_EPOCH_OFFSET,
                                             tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return f"UNPARSEABLE(raw={value!r})"
    if not (2008 <= dt.year <= 2035):
        return f"IMPLAUSIBLE(raw={value!r}, parsed={dt.isoformat()})"
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def inspect_chatstorage(db_path: Path, report: VerifyReport) -> None:
    """Open the extracted ChatStorage.sqlite read-only and fill in counts.

    Raises VerifyError if the schema does not match the expected WhatsApp
    layout — never guesses at unknown schemas.
    """
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = EXPECTED_TABLES - tables
        if missing:
            raise VerifyError(
                "ChatStorage.sqlite extracted, but its schema is not the "
                f"expected WhatsApp layout. Missing tables: {sorted(missing)}. "
                f"Tables present: {sorted(tables)}. WhatsApp may have changed "
                "its schema; do not proceed to sync until this is understood."
            )
        report.chat_count = conn.execute(
            "SELECT count(*) FROM ZWACHATSESSION").fetchone()[0]
        report.message_count = conn.execute(
            "SELECT count(*) FROM ZWAMESSAGE").fetchone()[0]
        row = conn.execute(
            "SELECT min(ZMESSAGEDATE), max(ZMESSAGEDATE) FROM ZWAMESSAGE "
            "WHERE ZMESSAGEDATE IS NOT NULL").fetchone()
        if row and row[0] is not None:
            report.first_message = core_data_ts_to_iso(row[0])
            report.last_message = core_data_ts_to_iso(row[1])
    finally:
        conn.close()


def discover_whatsapp(cur, report: VerifyReport,
                      app: str = APP_AUTO) -> tuple[str, str | None]:
    """Find the WhatsApp ChatStorage.sqlite to read in a Manifest.db cursor.
    Fills the report; returns (fileID, wal_fileID or None).

    `app` picks which app when the phone has both WhatsApp and WhatsApp
    Business: APP_AUTO prefers WhatsApp and falls back to Business. Two
    candidates for the *same* app still refuse rather than guess."""
    cur.execute("SELECT DISTINCT domain FROM Files "
                "WHERE domain LIKE '%net.whatsapp.%' ORDER BY domain")
    report.whatsapp_domains = [r[0] for r in cur.fetchall()]
    if not report.whatsapp_domains:
        raise VerifyError(
            "Manifest readable, but no WhatsApp domains found in "
            "Manifest.db. Is WhatsApp installed on this device, and was "
            "it included in the backup?"
        )
    cur.execute("SELECT count(*) FROM Files "
                "WHERE domain LIKE '%net.whatsapp.%'")
    report.whatsapp_file_count = cur.fetchone()[0]
    cur.execute("SELECT fileID, domain, relativePath FROM Files "
                "WHERE relativePath LIKE '%ChatStorage.sqlite' "
                "AND domain LIKE '%net.whatsapp.%' AND flags=1")
    matches = cur.fetchall()
    if not matches:
        raise VerifyError(
            "WhatsApp domains exist in the backup but no ChatStorage.sqlite "
            f"was found. Domains present: {report.whatsapp_domains}"
        )
    by_app: dict[str, list] = {}
    for m in matches:
        by_app.setdefault(app_of_domain(m[1]), []).append(m)
    report.available_apps = sorted(by_app)
    for a, ms in by_app.items():
        if len(ms) > 1:
            raise VerifyError(
                f"Multiple {APP_LABELS[a]} ChatStorage.sqlite candidates "
                f"found: {ms}. Refusing to pick one silently."
            )
    if app in (None, APP_AUTO):
        chosen = APP_WHATSAPP if APP_WHATSAPP in by_app else APP_BUSINESS
    elif app in by_app:
        chosen = app
    else:
        have = " and ".join(APP_LABELS[a] for a in sorted(by_app))
        raise VerifyError(
            f"This backup has no {APP_LABELS.get(app, app)} chats "
            f"(it has: {have}).")
    file_id, domain, rel = by_app[chosen][0]
    report.whatsapp_app = chosen
    report.chatstorage_domain = domain
    report.chatstorage_relative_path = rel
    # The SQLite write-ahead log. Core Data keeps WhatsApp's database in WAL
    # mode, so the newest messages can sit in ChatStorage.sqlite-wal until
    # SQLite checkpoints them into the main file. Reading the main file alone
    # would silently miss them.
    cur.execute("SELECT fileID FROM Files WHERE domain = ? AND "
                "relativePath = ? AND flags=1", (domain, rel + "-wal"))
    wal = cur.fetchone()
    return file_id, (wal[0] if wal else None)


def _settle_wal(out_path: Path, report: VerifyReport) -> None:
    """Fold an extracted -wal into the extracted copy, so the rest of the
    pipeline reads one self-contained, up-to-date file. This only ever runs
    on our temp copy, never on anything in the backup folder. SQLite ignores
    WAL frames that don't belong to this database, so a stale or unrelated
    WAL is harmless."""
    wal = Path(str(out_path) + "-wal")
    if not wal.is_file():
        return
    report.wal_bytes = wal.stat().st_size
    try:
        conn = sqlite3.connect(out_path)
        try:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        report.wal_note = (f"could not apply ChatStorage.sqlite-wal ({e}); "
                           "the newest messages may be missing until the "
                           "next backup")
    for suffix in ("-wal", "-shm"):
        leftover = Path(str(out_path) + suffix)
        try:
            leftover.unlink()
        except FileNotFoundError:
            pass


def materialize_chatstorage(backup_dir: Path, passphrase_provider,
                            out_path: Path,
                            app: str = APP_AUTO) -> VerifyReport:
    """Extract ChatStorage.sqlite (and its WAL, if the backup has one) from
    the backup to out_path. Read-only on the backup; handles encrypted and
    unencrypted backups.

    passphrase_provider is called only for encrypted backups, and only after
    the backup folder passes the structural check, so an incomplete backup
    fails before any prompt. Returns a report with backup/discovery fields
    filled in (counts are not — see inspect_chatstorage).
    """
    report = VerifyReport(backup_path=str(backup_dir))
    report.backup_state, report.snapshot_state, report.backup_date = \
        check_backup_dir(backup_dir)
    report.encrypted = backup_is_encrypted(backup_dir)
    wal_out = Path(str(out_path) + "-wal")

    if report.encrypted:
        backup = EncryptedBackup(backup_directory=str(backup_dir),
                                 passphrase=passphrase_provider())
        try:
            backup.test_decryption()
        except ValueError as e:
            raise PasswordError(f"Could not decrypt backup: {e}") from e
        with backup.manifest_db_cursor() as cur:
            _, wal_id = discover_whatsapp(cur, report, app)
        backup.extract_file(
            relative_path=report.chatstorage_relative_path,
            domain_like=report.chatstorage_domain,
            output_filename=str(out_path),
        )
        if wal_id:
            try:
                backup.extract_file(
                    relative_path=report.chatstorage_relative_path + "-wal",
                    domain_like=report.chatstorage_domain,
                    output_filename=str(wal_out),
                )
            except (FileNotFoundError, ValueError, AssertionError) as e:
                report.wal_note = (f"could not extract ChatStorage.sqlite-wal "
                                   f"({type(e).__name__}); the newest "
                                   "messages may be missing until the next "
                                   "backup")
    else:
        manifest = backup_dir / "Manifest.db"
        conn = sqlite3.connect(f"file:{manifest.as_posix()}?mode=ro",
                               uri=True)
        try:
            file_id, wal_id = discover_whatsapp(conn.cursor(), report, app)
        finally:
            conn.close()
        shard = backup_dir / file_id[:2] / file_id
        if not shard.is_file():
            raise VerifyError(
                f"Manifest lists ChatStorage.sqlite as fileID {file_id} "
                f"but {shard} does not exist on disk."
            )
        shutil.copyfile(shard, out_path)
        if wal_id:
            wal_shard = backup_dir / wal_id[:2] / wal_id
            if wal_shard.is_file():
                shutil.copyfile(wal_shard, wal_out)
            else:
                report.wal_note = ("the backup lists ChatStorage.sqlite-wal "
                                   "but the file is missing; the newest "
                                   "messages may be missing until the next "
                                   "backup")

    _settle_wal(out_path, report)
    report.chatstorage_bytes = out_path.stat().st_size
    return report


def check_password(backup_dir: Path, password: str) -> None:
    """Raise PasswordError unless `password` opens this encrypted backup.
    Read-only on the backup; slow (key derivation plus decrypting the
    manifest), so callers run it off the UI thread."""
    check_backup_dir(backup_dir)
    if not backup_is_encrypted(backup_dir):
        return
    backup = EncryptedBackup(backup_directory=str(backup_dir),
                             passphrase=password)
    try:
        backup.test_decryption()
    except ValueError as e:
        raise PasswordError("That password didn't open the backup. Use the "
                            "one you set for encrypted backups in Apple "
                            "Devices (or iTunes).") from e


def run_verify(backup_dir: Path, passphrase_provider,
               app: str = APP_AUTO) -> VerifyReport:
    """Execute the full Milestone 1 verification. Read-only on the backup."""
    temp_dir = new_extract_dir("verify")
    try:
        out_path = temp_dir / "ChatStorage.sqlite"
        report = materialize_chatstorage(backup_dir, passphrase_provider,
                                         out_path, app)
        inspect_chatstorage(out_path, report)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    return report


def get_passphrase(prompt_fn) -> str:
    """Password from WHATSAPP_RECALL_BACKUP_PW or an interactive prompt.
    Never read from disk, never written anywhere."""
    pw = os.environ.get("WHATSAPP_RECALL_BACKUP_PW")
    if pw:
        return pw
    return prompt_fn()
