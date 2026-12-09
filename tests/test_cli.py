"""CLI commands added or changed in Phase 20: merge, daily's status file,
uninstall-cleanup, archive-name validation, status staleness."""

import datetime

from click.testing import CliRunner
from test_merge import _current, _old_v1

from whatsapp_recall import cli
from whatsapp_recall.scheduler import read_daily_status
from whatsapp_recall.store import open_store, set_state, store_path


def _roots(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "STORE_ROOT", tmp_path / "store")
    monkeypatch.setattr(cli, "EXPORTS_ROOT", tmp_path / "exports")
    monkeypatch.setattr(cli, "LOGS_ROOT", tmp_path / "logs")


def test_merge_command(tmp_path, monkeypatch):
    _roots(monkeypatch, tmp_path)
    _current(tmp_path / "store", "dana")
    old = tmp_path / "june" / "whatsapp.db"
    _old_v1(old)
    res = CliRunner().invoke(cli.main, ["merge", "--user", "dana",
                                        "--from", str(old)])
    assert res.exit_code == 0, res.output
    assert "Messages added:    2" in res.output
    assert "MERGE OK" in res.output


def test_merge_command_failure_exits_1(tmp_path, monkeypatch):
    _roots(monkeypatch, tmp_path)
    old = tmp_path / "june.db"
    _old_v1(old)
    res = CliRunner().invoke(cli.main, ["merge", "--user", "nobody",
                                        "--from", str(old)])
    assert res.exit_code == 1
    assert "MERGE FAILED" in res.output


def test_bad_archive_name_is_a_usage_error(tmp_path, monkeypatch):
    _roots(monkeypatch, tmp_path)
    res = CliRunner().invoke(cli.main, ["status", "--user", "../evil"])
    assert res.exit_code == 2


def test_daily_failure_is_recorded_for_the_app(tmp_path, monkeypatch):
    _roots(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "setup_logging", lambda root: None)
    not_a_backup = tmp_path / "empty"
    not_a_backup.mkdir()
    res = CliRunner().invoke(cli.main, ["daily", "--backup",
                                        str(not_a_backup), "--user", "dana"])
    assert res.exit_code == 1
    st = read_daily_status(tmp_path / "logs", "dana")
    assert st["ok"] is False
    assert "Manifest" in st["message"]


def test_status_flags_an_old_sync(tmp_path, monkeypatch):
    _roots(monkeypatch, tmp_path)
    conn = open_store(store_path(tmp_path / "store", "dana"))
    set_state(conn, "last_sync_at", (datetime.datetime.now(
        datetime.timezone.utc) - datetime.timedelta(days=22)).isoformat())
    conn.commit()
    conn.close()
    res = CliRunner().invoke(cli.main, ["status", "--user", "dana"])
    assert res.exit_code == 0
    assert "STALE: the last sync was 22 days ago" in res.output


def test_status_judges_the_backup_not_the_nightly_sync(tmp_path, monkeypatch):
    """A daily task re-syncing an old backup refreshes last_sync_at every
    night; the data is still as old as the backup."""
    _roots(monkeypatch, tmp_path)
    now = datetime.datetime.now(datetime.timezone.utc)
    conn = open_store(store_path(tmp_path / "store", "dana"))
    set_state(conn, "last_sync_at", now.isoformat())
    set_state(conn, "backup_date", (now - datetime.timedelta(days=40))
              .replace(tzinfo=None).isoformat())     # plist dates are naive
    conn.commit()
    conn.close()
    res = CliRunner().invoke(cli.main, ["status", "--user", "dana"])
    assert "STALE: the last phone backup was 40 days ago" in res.output


def test_uninstall_cleanup(tmp_path, monkeypatch):
    _roots(monkeypatch, tmp_path)
    (tmp_path / "store" / "users" / "bob").mkdir(parents=True)
    forgot, unscheduled = [], []
    monkeypatch.setattr(cli.credentials, "saved_users", lambda: ["alice"])
    monkeypatch.setattr(cli.credentials, "delete_password", forgot.append)
    monkeypatch.setattr(cli, "unschedule", unscheduled.append)

    # Refuses to delete anything but the standard data folder.
    monkeypatch.setattr(cli, "data_root", lambda: tmp_path / "custom")
    (tmp_path / "custom").mkdir()
    res = CliRunner().invoke(cli.main, ["uninstall-cleanup", "--delete-data"])
    assert res.exit_code == 1 and (tmp_path / "custom").is_dir()
    assert sorted(forgot) == ["alice", "bob"]
    assert sorted(unscheduled) == ["alice", "bob"]

    std = tmp_path / "WhatsAppRecall"
    (std / "store").mkdir(parents=True)
    monkeypatch.setattr(cli, "data_root", lambda: std)
    res = CliRunner().invoke(cli.main, ["uninstall-cleanup", "--delete-data"])
    assert res.exit_code == 0 and not std.exists()


def test_version_works_without_package_metadata(monkeypatch):
    """The frozen app has no dist-info, and a bare version_option() crashed
    it there. The version must come from the package itself."""
    from whatsapp_recall import __version__
    res = CliRunner().invoke(cli.main, ["--version"])
    assert res.exit_code == 0 and __version__ in res.output


def test_daily_never_crashes_on_unexpected_errors(tmp_path, monkeypatch):
    """A scheduled run must record the failure and exit 1: an escaping
    exception becomes a modal dialog in the windowed exe and blocks the task."""
    _roots(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "setup_logging", lambda root: None)

    def boom(*a, **kw):
        raise RuntimeError("disk full")
    monkeypatch.setattr(cli, "run_sync", boom)
    backup = tmp_path / "b"
    backup.mkdir()
    res = CliRunner().invoke(cli.main, ["daily", "--backup", str(backup),
                                        "--user", "dana"])
    assert res.exit_code == 1 and res.exception is None or \
        isinstance(res.exception, SystemExit)
    st = read_daily_status(tmp_path / "logs", "dana")
    assert st["ok"] is False and "disk full" in st["message"]


def test_backup_command_prints_each_stage(tmp_path, monkeypatch):
    """The CLI shows the same stages as the app, once each (plus a line every
    30 seconds within a long stage), never a bare elapsed clock."""
    from whatsapp_recall.devicebackup import (
        COPYING,
        FINISHING,
        BackupProgress,
        BackupTool,
    )
    _roots(monkeypatch, tmp_path)
    udid = "00008101-000A1B2C3D4E5F60"
    monkeypatch.setattr(cli, "find_backup_tool",
                        lambda: BackupTool(r"C:\fake\FakeBackup.exe", "F", "A"))
    monkeypatch.setattr(cli, "discover_backups", lambda: [])

    def fake_run(tool, target, work, progress=None, **kw):
        for p in (BackupProgress(elapsed=2), BackupProgress(elapsed=4),
                  BackupProgress(stage=COPYING, elapsed=300, files=5,
                                 bytes=9_000_000),
                  BackupProgress(stage=COPYING, elapsed=312, files=9,
                                 bytes=9_500_000),
                  BackupProgress(stage=COPYING, elapsed=331, files=12,
                                 bytes=12_000_000),
                  BackupProgress(stage=FINISHING, elapsed=340, files=12,
                                 bytes=12_000_000)):
            progress(p)
        return {"udid": target, "seconds": 345, "timing": None}
    monkeypatch.setattr(cli, "run_backup", fake_run)
    res = CliRunner().invoke(cli.main, ["backup", "--user", "dana",
                                        "--udid", udid])
    assert res.exit_code == 0, res.output
    lines = [x.strip() for x in res.output.splitlines() if x.startswith("  [")]
    assert lines == [
        "[0:02] Waiting for your iPhone: Unlock it and enter its passcode if "
        "it asks. It then gets the backup ready, which can take a few "
        "minutes.",
        "[5:00] Copying from your iPhone: 5 files, 9 MB so far · the time "
        "left shows once this PC has timed a backup",
        "[5:31] Copying from your iPhone: 12 files, 12 MB so far · the time "
        "left shows once this PC has timed a backup",
        "[5:40] Finishing the backup: 12 files, 12 MB copied"]
    assert "BACKUP OK in 5:45." in res.output
