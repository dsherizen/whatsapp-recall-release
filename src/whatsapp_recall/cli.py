"""whatsapp-recall CLI entry point.

Commands (see docs/pipeline.md):
  verify    -- Milestone 1: prove ChatStorage.sqlite extraction from the backup
  sync      -- Milestone 2: incremental upsert into the master store
  backup    -- back up the iPhone with Apple's own tool (ADR 0011)
  export    -- optional CSV copy for pasting into other AI tools (on demand)
  csv-folder -- a CSV copy rewritten in a chosen folder after every sync
  csv-chats  -- which chats go in CSV copies (chosen in the app)
  status    -- last sync, counts, staleness
  merge     -- fold an older archive (e.g. from a previous PC) into this one
  schedule / unschedule -- the daily auto-sync task
  daily     -- what the scheduled task runs
  app       -- the desktop app

Hard rules (see `docs/design-rules.md`): backup dir is read-only; the backup password is
prompted, read from WHATSAPP_RECALL_BACKUP_PW, or (opt-in) from the Windows
Credential Manager, never a plaintext file; no network calls to WhatsApp
infrastructure, ever.
"""

import datetime
import logging
import shutil
import sys
from pathlib import Path

import click

from whatsapp_recall import __version__, credentials
from whatsapp_recall.devicebackup import (
    DeviceBackupError,
    describe,
    find_backup_tool,
    is_udid,
    run_backup,
    same_device,
)
from whatsapp_recall.discover import discover_backups
from whatsapp_recall.export import (
    CSV_LOCKED_NOTE,
    ExportError,
    auto_csv_folder,
    csv_chat_catalog,
    remove_stale_csv,
    run_export,
    save_csv_chats,
    set_auto_csv_folder,
    update_auto_csv,
)
from whatsapp_recall.logging_setup import log_uncaught, setup_logging
from whatsapp_recall.merge import MergeError, merge_archive
from whatsapp_recall.paths import data_root, exports_root, logs_root, store_root
from whatsapp_recall.scheduler import (
    TASK_PREFIX,
    ScheduleError,
    schedule_daily,
    unschedule,
    write_daily_status,
)
from whatsapp_recall.store import connect_readonly, get_state, store_path
from whatsapp_recall.sync import SyncError, run_sync
from whatsapp_recall.verify import (
    APP_AUTO,
    APP_BUSINESS,
    APP_LABELS,
    APP_WHATSAPP,
    VerifyError,
    get_passphrase,
    run_verify,
)

# Data lives in %LOCALAPPDATA%\WhatsAppRecall on Windows, or WHATSAPP_RECALL_DATA_DIR
# if set (dev/tests). All resolution lives in paths.py so nothing drifts.
STORE_ROOT = store_root()
EXPORTS_ROOT = exports_root()
LOGS_ROOT = logs_root()

log = logging.getLogger("whatsapp_recall")
STALE_BACKUP_DAYS = 3

APP_CHOICE = click.Choice([APP_AUTO, APP_WHATSAPP, APP_BUSINESS])


def _utf8_console() -> None:
    """WhatsApp names contain characters cp1252 can't print (U+200E seen in
    the owner's real data); never let console encoding crash the tool."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _prompt_passphrase() -> str:
    return get_passphrase(
        lambda: click.prompt("Backup password", hide_input=True, err=True))


def _passphrase_for(user: str):
    """Passphrase provider for a known user: WHATSAPP_RECALL_BACKUP_PW, else a
    password saved in the Windows Credential Manager, else an interactive
    prompt. Lets an encrypted backup sync without re-typing once remembered."""
    def provider() -> str:
        saved = credentials.load_password(user)
        if saved:
            return saved
        return click.prompt("Backup password", hide_input=True, err=True)
    return lambda: get_passphrase(provider)


def _check_user(user: str) -> None:
    if not user or not user.isidentifier():
        raise click.UsageError(
            f"Archive name {user!r} must be a simple name (letters, digits, "
            "underscore).")


@click.group()
# Explicit version: the frozen app has no package metadata for click to find,
# so a bare version_option() crashed it (and windowed builds show that crash
# as a modal dialog).
@click.version_option(version=__version__, prog_name="whatsapp-recall")
def main() -> None:
    """Parse local iPhone backups into a searchable WhatsApp archive."""
    _utf8_console()


@main.command()
@click.option("--backup", required=True, type=click.Path(exists=True, file_okay=False),
              help="Path to the device backup folder (the long hex-named dir).")
@click.option("--app", "app", type=APP_CHOICE, default=APP_AUTO,
              show_default=True,
              help="Which WhatsApp: the regular app or WhatsApp Business.")
def verify(backup: str, app: str) -> None:
    """Milestone 1: open the backup, locate the WhatsApp domain, extract
    ChatStorage.sqlite to a temp dir, print counts. Read-only."""
    try:
        report = run_verify(Path(backup), _prompt_passphrase, app)
    except VerifyError as e:
        click.echo(f"VERIFY FAILED: {e}", err=True)
        sys.exit(1)

    click.echo(f"Backup:            {report.backup_path}")
    click.echo(f"Encrypted:         {'yes' if report.encrypted else 'no'}")
    if report.backup_date:
        click.echo(f"Backup date:       {report.backup_date}")
    click.echo(f"WhatsApp domains:  {', '.join(report.whatsapp_domains)}")
    click.echo(f"WhatsApp files:    {report.whatsapp_file_count}")
    click.echo("Apps with chats:   " + ", ".join(
        APP_LABELS[a] for a in report.available_apps))
    click.echo(f"Read:              {APP_LABELS[report.whatsapp_app]}")
    click.echo(f"ChatStorage:       domain={report.chatstorage_domain}")
    click.echo(f"                   path={report.chatstorage_relative_path}")
    click.echo(f"                   size={report.chatstorage_bytes:,} bytes")
    click.echo(f"WAL folded in:     {report.wal_bytes:,} bytes"
               + (f" ({report.wal_note})" if report.wal_note else ""))
    click.echo(f"Chats:             {report.chat_count:,}")
    click.echo(f"Messages:          {report.message_count:,}")
    click.echo(f"First message:     {report.first_message}")
    click.echo(f"Last message:      {report.last_message}")
    click.echo("VERIFY OK: ChatStorage.sqlite extracted and parsed. "
               "Extracted plaintext copy has been deleted.")


def _update_auto_csv(user: str) -> str | None:
    """Rewrite the CSV copy kept up to date after every sync, if the user
    picked a folder (ADR 0015), saying so on stderr. Returns why it failed,
    or None. The sync has committed: a failure here is only a warning."""
    path, error = update_auto_csv(STORE_ROOT, EXPORTS_ROOT, user)
    if path:
        click.echo(f"Updated the CSV copy: {path}", err=True)
    elif error:
        click.echo(f"Warning: the CSV copy wasn't updated: {error}", err=True)
    return error


def _clear_stale_csv(user: str) -> bool | None:
    """Delete the CSV copies a purge left holding chats that are now out
    (export.remove_stale_csv), saying so on stderr. Returns its result."""
    removed = remove_stale_csv(STORE_ROOT, EXPORTS_ROOT, user)
    if removed:
        click.echo("Removed old CSV copies (they held chats now left out).",
                   err=True)
    elif removed is None:
        click.echo(f"Warning: {CSV_LOCKED_NOTE}", err=True)
    return removed


@main.command()
@click.option("--backup", required=True, type=click.Path(exists=True, file_okay=False),
              help="Path to the device backup folder.")
@click.option("--user", required=True, help="Store owner, e.g. alex.")
@click.option("--full", "full", is_flag=True, default=False,
              help="Re-read the entire history instead of only new messages "
                   "(safe: existing rows are updated in place, not duplicated).")
@click.option("--app", "app", type=APP_CHOICE, default=APP_AUTO,
              show_default=True,
              help="Which WhatsApp. 'auto' keeps what this archive already "
                   "holds (new archives prefer regular WhatsApp).")
def sync(backup: str, user: str, full: bool, app: str) -> None:
    """Milestone 2: upsert the backup's messages into the user's master
    store (full parse first time, incremental afterwards)."""
    _check_user(user)
    try:
        report = run_sync(Path(backup), STORE_ROOT, user,
                          _passphrase_for(user), force_full=full, app=app)
    except SyncError as e:
        _clear_stale_csv(user)       # its clean-up may still have purged
        click.echo(f"SYNC FAILED: {e}", err=True)
        sys.exit(1)
    _clear_stale_csv(user)
    _update_auto_csv(user)

    mode = "full" if report.full_sync else "incremental"
    click.echo(f"Store:             {report.store_file}")
    click.echo(f"App:               {APP_LABELS[report.whatsapp_app]}")
    click.echo(f"Mode:              {mode}")
    if report.reset_reason:
        click.echo(f"Full re-sync:      {report.reset_reason}")
    click.echo(f"Chats upserted:    {report.chats_upserted:,}")
    click.echo(f"Messages upserted: {report.messages_upserted:,}")
    if report.messages_skipped_no_chat:
        click.echo(f"Skipped (no chat): {report.messages_skipped_no_chat:,} "
                   f"(kept for retry: {report.pending_retry:,})")
    if report.wal_note:
        click.echo(f"Warning:           {report.wal_note}", err=True)
    click.echo(f"Contacts known:    {report.contacts_known:,}")
    click.echo(f"High-water mark:   {report.high_water_before} -> "
               f"{report.high_water_after}")
    click.echo(f"Store total:       {report.store_message_count:,} messages")
    click.echo("SYNC OK")


@main.command()
@click.option("--user", required=True, help="The archive whose iPhone to "
              "back up.")
@click.option("--udid", default=None, help="Back up this device instead "
              "(a new archive doesn't know its phone yet).")
def backup(user: str, udid: str | None) -> None:
    """Back up the archive's iPhone with Apple's own backup tool (ADR 0011),
    without opening Apple Devices. Plug the phone in and unlock it: it asks
    for its passcode, as on every backup since iOS 16.1. Then sync."""
    _check_user(user)
    target = udid
    if target is None and store_path(STORE_ROOT, user).is_file():
        conn = connect_readonly(store_path(STORE_ROOT, user))
        try:
            target = get_state(conn, "backup_udid")
        finally:
            conn.close()
    if not is_udid(target):
        click.echo("BACKUP FAILED: no iPhone to back up. A new archive doesn't "
                   "know its phone yet: pass --udid.", err=True)
        sys.exit(2)
    tool = find_backup_tool()
    if tool is None:
        click.echo("BACKUP FAILED: Apple's backup tool wasn't found. Install "
                   "Apple Devices from the Microsoft Store.", err=True)
        sys.exit(1)
    click.echo(f"Backing up {target}. Unlock the iPhone and enter its "
               "passcode on it when it asks...", err=True)
    shown = {"stage": None, "at": -30}

    def show(p) -> None:
        # Each new stage, and a line every 30 seconds within one.
        if p.stage == shown["stage"] and p.elapsed - shown["at"] < 30:
            return
        shown.update(stage=p.stage, at=p.elapsed)
        stage, detail = describe(p)
        click.echo(f"  [{p.elapsed // 60}:{p.elapsed % 60:02d}] {stage}: "
                   f"{detail}", err=True)
    try:
        result = run_backup(tool, target, LOGS_ROOT / "iphone-backup",
                            progress=show)
    except DeviceBackupError as e:
        click.echo(f"BACKUP FAILED: {e}", err=True)
        sys.exit(1)
    s = result["seconds"]
    click.echo(f"BACKUP OK in {s // 60}:{s % 60:02d}.")
    folder = next((b.path for b in discover_backups()
                   if same_device(b.udid, target)), None)
    if folder:
        click.echo(f'Sync it: whatsapp-recall sync --user {user} --backup '
                   f'"{folder}" (or open the app).')


@main.command()
@click.option("--user", required=True, help="Store owner, e.g. alex.")
@click.option("--window", default="all", show_default=True,
              help="How far back to export: 90d, 12w, 6m, 1y, or "
                   "'all' for full history.")
def export(user: str, window: str) -> None:
    """Write the optional CSV copy for pasting into other AI tools. Claude
    Cowork doesn't need it: it reads the archive folder directly."""
    _check_user(user)
    try:
        report = run_export(STORE_ROOT, EXPORTS_ROOT, user, window)
    except ExportError as e:
        click.echo(f"EXPORT FAILED: {e}", err=True)
        sys.exit(1)

    click.echo(f"Export:            {report.export_file}")
    click.echo(f"Window:            {report.window} (since {report.cutoff_utc})")
    click.echo(f"Times:             {report.timezone}")
    click.echo(f"Chats:             {report.chats:,}")
    click.echo(f"Messages:          {report.messages:,}")
    click.echo(f"Size:              {report.size_bytes / 1e6:.1f} MB")
    click.echo("EXPORT OK")


@main.command()
@click.option("--backup", required=True, type=click.Path(exists=True, file_okay=False))
@click.option("--user", required=True)
@click.option("--export", "do_export", is_flag=True, default=False,
              help="Also rewrite the CSV copy after syncing.")
@click.option("--window", default="all", show_default=True,
              help="CSV window when --export is given.")
@log_uncaught("daily")
def daily(backup: str, user: str, do_export: bool, window: str) -> None:
    """Scheduled-task entry point: sync (and optionally export), no prompting.

    An encrypted backup needs its password saved in Windows Credential Manager
    (tick "Remember" in the app once) or WHATSAPP_RECALL_BACKUP_PW; otherwise
    this fails loudly rather than hanging. The outcome is written to
    logs/daily-<user>.json for the app to show."""
    _check_user(user)
    setup_logging(LOGS_ROOT)
    log.info("daily start: user=%s export=%s backup=%s", user, do_export,
             backup)

    def no_prompt() -> str:
        # A scheduled task can't prompt. Use a saved Credential-Manager
        # password if the user ticked "remember" in the app; otherwise fail
        # loudly with a fix.
        saved = credentials.load_password(user)
        if saved:
            return saved
        raise VerifyError(
            "Backup is encrypted and no password is available (none saved in "
            "Windows Credential Manager, WHATSAPP_RECALL_BACKUP_PW not set). "
            "Save it in WhatsApp Recall (Settings, Backup password, Save "
            "password), then the daily task can run unattended.")

    try:
        sync_report = run_sync(Path(backup), STORE_ROOT, user,
                               lambda: get_passphrase(no_prompt))
    except (SyncError, VerifyError) as e:
        log.error("daily failed: %s", e)
        remove_stale_csv(STORE_ROOT, EXPORTS_ROOT, user)
        write_daily_status(LOGS_ROOT, user, False, str(e))
        click.echo(f"DAILY FAILED: {e}", err=True)
        sys.exit(1)
    except Exception as e:  # noqa: BLE001 — a bug, a corrupt store, a full disk
        # Never let an unexpected error escape a scheduled run. The windowed
        # exe would show it as a modal crash dialog that blocks the task until
        # someone clicks OK. Record it for the app's Home warning instead.
        log.exception("daily crashed")
        remove_stale_csv(STORE_ROOT, EXPORTS_ROOT, user)
        write_daily_status(LOGS_ROOT, user, False,
                           f"unexpected error: {type(e).__name__}: {e}")
        click.echo(f"DAILY FAILED: {type(e).__name__}: {e}", err=True)
        sys.exit(1)
    # The sync has committed. Nothing below may turn it into a failure.
    notes = []
    if sync_report.wal_note:
        notes.append(f"warning: {sync_report.wal_note}")
    if remove_stale_csv(STORE_ROOT, EXPORTS_ROOT, user) is None:
        notes.append(CSV_LOCKED_NOTE)
    export_note = ""
    if do_export:
        try:
            export_report = run_export(STORE_ROOT, EXPORTS_ROOT, user, window)
            export_note = (f", export {export_report.messages:,} msgs / "
                           f"{export_report.size_bytes / 1e6:.1f} MB")
        except (ExportError, OSError) as e:
            notes.append(f"CSV export skipped: {e}")
    auto, auto_error = update_auto_csv(STORE_ROOT, EXPORTS_ROOT, user)
    if auto:
        export_note += f", CSV copy updated in {auto}"
    elif auto_error:
        notes.append(f"CSV copy not updated: {auto_error}")
    notes += _daily_reminders(user)
    msg = f"+{sync_report.messages_upserted:,} messages{export_note}"
    if notes:
        msg += " (" + "; ".join(notes) + ")"
    log.info("daily ok: %s", msg)
    write_daily_status(LOGS_ROOT, user, True, msg,
                       sync_report.messages_upserted)
    click.echo(f"DAILY OK: {msg}")


def _daily_reminders(user: str) -> list[str]:
    """What a quiet daily run should still say: the iPhone hasn't been
    backed up for days (2026-11-04 to 11-08: "ok: +0 messages" five nights
    running), or chats are waiting to be let into the CSV copy."""
    found = []
    try:
        conn = connect_readonly(store_path(STORE_ROOT, user))
        try:
            backed_up = get_state(conn, "backup_date")
        finally:
            conn.close()
        when = datetime.datetime.fromisoformat(backed_up) if backed_up \
            else None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=datetime.timezone.utc)
            days = (datetime.datetime.now(datetime.timezone.utc) - when).days
            if days >= STALE_BACKUP_DAYS:
                found.append(f"your iPhone was last backed up {days} days "
                             "ago: plug it in and back it up to bring in "
                             "newer messages")
        new = csv_chat_catalog(STORE_ROOT, EXPORTS_ROOT, user)["new"]
        if new:
            found.append(f"{new} new chat{'' if new == 1 else 's'} not in "
                         "the CSV copy yet: open WhatsApp Recall to choose")
    except Exception:  # noqa: BLE001 — a reminder never fails the run
        log.exception("daily reminders")
    return found


@main.command("csv-chats")
@click.option("--user", required=True)
@click.option("--all", "every", is_flag=True, default=False,
              help="Go back to every chat, new ones included.")
def csv_chats(user: str, every: bool) -> None:
    """Show which chats go in CSV copies (ADR 0016). They're chosen in the
    app (Home or Settings, Choose chats); --all goes back to every chat."""
    _check_user(user)
    if every:
        save_csv_chats(EXPORTS_ROOT, user, None)
        if _update_auto_csv(user):
            sys.exit(1)
    catalog = csv_chat_catalog(STORE_ROOT, EXPORTS_ROOT, user)
    if not catalog["chosen"]:
        click.echo("Chats in CSV copies: every chat")
        return
    click.echo(f"Chats in CSV copies: {catalog['included']:,} of "
               f"{catalog['total']:,}"
               + ("; new chats go in by themselves" if catalog["include_new"]
                  else f"; {catalog['new']:,} new, waiting for an answer"))


@main.command("csv-folder")
@click.option("--user", required=True)
@click.option("--folder", type=click.Path(file_okay=False),
              help="Keep a CSV copy up to date in this folder after every "
                   "sync (Google Drive included).")
@click.option("--off", is_flag=True, default=False,
              help="Stop updating it. The file already there is kept.")
def csv_folder(user: str, folder: str | None, off: bool) -> None:
    """Show, set or turn off the folder a CSV copy is rewritten in after
    every sync, the daily one included (ADR 0015)."""
    _check_user(user)
    if folder and off:
        click.echo("Give --folder or --off, not both.", err=True)
        sys.exit(2)
    if off:
        set_auto_csv_folder(EXPORTS_ROOT, user, None)
    elif folder:
        target = Path(folder).resolve()
        if not target.is_dir():
            click.echo(f"No such folder: {target}", err=True)
            sys.exit(1)
        set_auto_csv_folder(EXPORTS_ROOT, user, target)
        if _update_auto_csv(user):
            sys.exit(1)
    current = auto_csv_folder(EXPORTS_ROOT, user)
    click.echo(f"CSV copy after every sync: {current or 'off'}")


@main.command()
@log_uncaught("app")
def app() -> None:
    """Launch the WhatsApp Recall desktop app (native Qt window).

    Single-instance: a second launch hands off to the running window (Qt
    local-pipe IPC) and exits. There is no HTTP server and no port."""
    setup_logging(LOGS_ROOT)
    log.info("app start")
    from whatsapp_recall.qtapp import run_app
    sys.exit(run_app(STORE_ROOT, EXPORTS_ROOT))


@main.command()
@click.option("--user", required=True, help="The archive to merge INTO.")
@click.option("--from", "source", required=True,
              type=click.Path(exists=True, dir_okay=False),
              help="The older whatsapp.db to merge FROM (read-only).")
def merge(user: str, source: str) -> None:
    """Fold an older archive from a previous PC into this one.

    Adds only what's missing: messages, chats, contacts and tags already in
    the archive are left as they are. The old file is opened read-only and
    never changed. In selected mode only included chats are merged."""
    _check_user(user)
    try:
        r = merge_archive(STORE_ROOT, user, Path(source),
                          progress=lambda m: click.echo(m, err=True))
    except MergeError as e:
        _clear_stale_csv(user)       # its clean-up may still have purged
        click.echo(f"MERGE FAILED: {e}", err=True)
        sys.exit(1)
    _clear_stale_csv(user)
    click.echo(f"Source:            {r.source} ({r.source_messages:,} msgs)")
    click.echo(f"Messages added:    {r.messages_added:,}")
    click.echo(f"Chats added:       {r.chats_added:,}")
    click.echo(f"Contacts added:    {r.contacts_added:,}")
    click.echo(f"Tags added:        {r.tags_added:,}")
    if r.skipped_excluded_chats:
        click.echo(f"Skipped (not included in selected mode): "
                   f"{r.skipped_excluded_chats:,} chats")
    click.echo(f"Store total:       {r.store_message_count:,} messages")
    click.echo("MERGE OK")


@main.command()
@click.option("--user", required=True)
@click.option("--backup", required=True,
              type=click.Path(exists=True, file_okay=False))
@click.option("--time", "start_time", default="21:00", show_default=True,
              help="Local time of day, HH:MM.")
@click.option("--export", "do_export", is_flag=True, default=False,
              help="Also rewrite the CSV copy after each daily sync.")
def schedule(user: str, backup: str, start_time: str, do_export: bool) -> None:
    """Create (or replace) the daily auto-sync task for USER. It also runs
    on battery, and a missed run happens as soon as the PC is back."""
    _check_user(user)
    try:
        name = schedule_daily(user, backup, start_time, export=do_export)
    except ScheduleError as e:
        click.echo(f"SCHEDULE FAILED: {e}", err=True)
        sys.exit(1)
    click.echo(f"Scheduled {name} daily at {start_time}.")


@main.command(name="unschedule")
@click.option("--user", required=True)
def unschedule_cmd(user: str) -> None:
    """Remove the daily auto-sync task for USER."""
    _check_user(user)
    try:
        removed = unschedule(user)
    except ScheduleError as e:
        click.echo(f"UNSCHEDULE FAILED: {e}", err=True)
        sys.exit(1)
    click.echo("Removed." if removed else "There was no daily task.")



@main.command(name="uninstall-cleanup", hidden=True)
@click.option("--delete-data", is_flag=True, default=False,
              help="Also delete the archive folder (%LOCALAPPDATA%\\"
                   "WhatsAppRecall).")
def uninstall_cleanup(delete_data: bool) -> None:
    """Run by the uninstaller: forget saved backup passwords and remove the
    daily tasks for every archive; optionally delete the data folder."""
    users = set(credentials.saved_users())
    users_dir = STORE_ROOT / "users"
    if users_dir.is_dir():
        users |= {p.name for p in users_dir.iterdir() if p.is_dir()}
    for u in sorted(users):
        credentials.delete_password(u)
        try:
            unschedule(u)
        except ScheduleError:
            pass
    click.echo(f"Forgot saved passwords and daily tasks for "
               f"{len(users)} archive(s) ({TASK_PREFIX}*).")
    if delete_data:
        root = data_root()
        # Only ever delete our own default folder: never a custom
        # WHATSAPP_RECALL_DATA_DIR, which could point anywhere.
        if root.name != "WhatsAppRecall" or not root.is_dir():
            click.echo(f"Not deleting {root}: not the standard data folder.",
                       err=True)
            sys.exit(1)
        shutil.rmtree(root, ignore_errors=True)
        if root.exists():
            click.echo(f"Some files in {root} couldn't be deleted (in use?). "
                       "Delete the folder by hand.", err=True)
            sys.exit(1)
        click.echo(f"Deleted {root}.")


@main.command()
@click.option("--user", required=True, help="Store owner, e.g. alex.")
def status(user: str) -> None:
    """Last sync time, message counts, staleness warning."""
    _check_user(user)
    db_path = store_path(STORE_ROOT, user)
    if not db_path.is_file():
        click.echo(f"No store for user {user!r} at {db_path}. Run sync first.",
                   err=True)
        sys.exit(1)
    conn = connect_readonly(db_path)
    try:
        msgs = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        chats = conn.execute("SELECT count(*) FROM chats").fetchone()[0]
        last_sync = get_state(conn, "last_sync_at")
        backup_date = get_state(conn, "backup_date")
        schema = get_state(conn, "schema_version")
        newest = conn.execute(
            "SELECT max(ts) FROM messages WHERE ts IS NOT NULL").fetchone()[0]
    finally:
        conn.close()

    click.echo(f"Store:        {db_path}")
    click.echo(f"Schema:       v{schema}")
    click.echo(f"Chats:        {chats:,}")
    click.echo(f"Messages:     {msgs:,}")
    click.echo(f"Last sync:    {last_sync}")
    click.echo(f"Backup from:  {backup_date or 'unknown'}")
    # Stale = the DATA is old: the backup it came from (a nightly sync of an
    # old backup refreshes last_sync but not the data), else the last sync.
    as_of = backup_date or last_sync
    if as_of:
        try:
            dt = datetime.datetime.fromisoformat(as_of)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            age = datetime.datetime.now(datetime.timezone.utc) - dt
            if age.days >= 3:
                what = "phone backup" if backup_date else "sync"
                click.echo(f"STALE: the last {what} was {age.days} days ago "
                           "-- back up the phone and sync.", err=True)
        except (ValueError, TypeError):
            pass
    if newest:
        try:
            newest_dt = datetime.datetime.fromtimestamp(
                newest, tz=datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            newest_dt = None
        if newest_dt is not None:
            age = datetime.datetime.now(datetime.timezone.utc) - newest_dt
            click.echo(f"Newest msg:   {newest_dt:%Y-%m-%d %H:%M UTC} "
                       f"({age.days} days ago)")


if __name__ == "__main__":
    main()
