"""Backing up the iPhone with Apple's own tool (ADR 0011), without a phone:
device IDs and their USB serials, the one action ever passed to the tool,
launching it inside the Store package through a batch file, polling, the
start timeout, cancelling, and the messages a failed backup shows."""

import subprocess
import sys

import pytest

from whatsapp_recall import core, devicebackup
from whatsapp_recall.devicebackup import (
    BackupCancelled,
    BackupRun,
    BackupTool,
    DeviceBackupError,
)

UDID = "00008101-000A1B2C3D4E5F60"          # made up, the iPhone 12 era shape
OLD_UDID = "a" * 40                          # the pre-2018 shape
STORE_TOOL = BackupTool(r"C:\fake\AMDS32\FakeBackup.exe",
                        "Apple.Fake_8wekyb3d8bbwe", "App")


# --- device IDs --------------------------------------------------------------

def test_only_udids_reach_the_command_line():
    assert devicebackup.is_udid(UDID) and devicebackup.is_udid(OLD_UDID)
    for bad in ("", None, "--restore", f"{UDID} --erase", f"{UDID}&del x",
                UDID.replace("-", ""), "g" * 40):
        assert not devicebackup.is_udid(bad)
    with pytest.raises(DeviceBackupError):
        BackupRun(STORE_TOOL, f"{UDID} --erase", "w")


def test_usb_serials_map_to_udids():
    assert devicebackup.udid_from_serial(UDID.replace("-", "")) == UDID
    assert devicebackup.udid_from_serial(UDID) == UDID
    assert devicebackup.udid_from_serial(OLD_UDID) == OLD_UDID
    assert devicebackup.udid_from_serial("SDOM:01_CPID:8120") is None
    assert devicebackup.same_device(UDID, UDID.replace("-", "").lower())
    assert not devicebackup.same_device(UDID, None)


def test_plugged_in_iphones_from_the_device_list():
    """As Windows lists them: the composite device carries the serial; its
    interfaces and recovery mode don't count."""
    serial = UDID.replace("-", "")
    ids = [rf"USB\VID_05AC&PID_12A8\{serial}",
           r"USB\VID_05AC&PID_12A8&MI_00\6&2BE8F89C&0&0000",
           r"USB\VID_05AC&PID_1281\SDOM:01_CPID:8120_ECID:001E",
           r"USB\VID_05AC&PID_12AC\00008120-00112233445566AA",
           r"USB\VID_046D&PID_C52B\5&1A2B3C4D&0&2",
           ""]
    assert devicebackup.iphones_in(ids) == {UDID,
                                            "00008120-00112233445566AA"}


# --- one run -------------------------------------------------------------------

def test_the_tool_only_ever_gets_the_backup_action(tmp_path):
    assert BackupRun(STORE_TOOL, UDID, tmp_path).args() == [
        "--backup", "--target", UDID]


def test_store_launch_runs_a_batch_inside_the_package(tmp_path, monkeypatch):
    scripts = []
    monkeypatch.setattr(devicebackup, "_ps", lambda s, timeout=120: (
        scripts.append(s) or subprocess.CompletedProcess([], 0, "", "")))
    run = BackupRun(STORE_TOOL, UDID, tmp_path)
    run.start()
    batch = (tmp_path / "backup.cmd").read_bytes().decode("utf-8")
    assert (f'call "{STORE_TOOL.exe}" --backup --target {UDID} > '
            f'"{run.output_file}" 2>&1') in batch
    assert f'(echo %ERRORLEVEL%)> "{run.exit_file}"' in batch
    assert "--restore" not in batch and "--erase" not in batch
    (script,) = scripts
    assert script.startswith("Invoke-CommandInDesktopPackage")
    assert "-PackageFamilyName 'Apple.Fake_8wekyb3d8bbwe'" in script
    assert "-AppId 'App'" in script
    assert run.poll() is None                    # running
    run.exit_file.write_text("0 \r\n", encoding="utf-8")
    assert run.poll() == 0


def test_a_package_that_wont_start_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(devicebackup, "_ps", lambda s, timeout=120: (
        subprocess.CompletedProcess([], 1, "", "Access is denied.")))
    with pytest.raises(DeviceBackupError, match="Access is denied"):
        BackupRun(STORE_TOOL, UDID, tmp_path).start()


def test_a_tool_that_never_starts_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(devicebackup, "_ps", lambda s, timeout=120: (
        subprocess.CompletedProcess([], 0, "", "")))
    monkeypatch.setattr(devicebackup, "START_TIMEOUT", 0)
    run = BackupRun(STORE_TOOL, UDID, tmp_path)
    run.start()
    run.started_at -= 1
    with pytest.raises(DeviceBackupError, match="didn't start"):
        run.poll()


def test_a_desktop_itunes_tool_runs_directly(tmp_path):
    """Desktop iTunes isn't packaged: the tool is started as is. Python
    stands in for it here and rejects the arguments, as a failing tool
    would."""
    run = BackupRun(BackupTool(sys.executable), UDID, tmp_path)
    run.start()
    assert run._proc.wait(30) != 0
    assert run.poll() != 0 and "backup" in run.output()


def test_run_backup_waits_for_the_tool(tmp_path, monkeypatch):
    def launched(script, timeout=120):
        work = tmp_path / "work"
        (work / "backup-output.txt").write_text("Backup Success\n")
        (work / "backup-exit.txt").write_text("0\n")
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(devicebackup, "_ps", launched)
    seen = []
    result = devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                     progress=seen.append, poll_every=0)
    assert result["udid"] == UDID and result["seconds"] >= 0


def test_a_failed_backup_says_why(tmp_path, monkeypatch):
    def launched(script, timeout=120):
        work = tmp_path / "work"
        (work / "backup-output.txt").write_text(
            "Another instance of sync or backup/restore is currently running")
        (work / "backup-exit.txt").write_text("1\n")
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(devicebackup, "_ps", launched)
    with pytest.raises(DeviceBackupError, match="already syncing"):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                poll_every=0)


def test_stopping_kills_only_this_tool(tmp_path, monkeypatch):
    def launched(script, timeout=120):          # started, still running
        (tmp_path / "work" / "backup-output.txt").write_text("")
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(devicebackup, "_ps", launched)
    killed = []

    def taskkill(args, **kw):
        killed.append(args)
        (tmp_path / "work" / "backup-exit.txt").write_text("1\n")
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(devicebackup.subprocess, "run", taskkill)
    with pytest.raises(BackupCancelled):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                cancelled=lambda: True, poll_every=0)
    assert killed == [["taskkill", "/F", "/IM", "FakeBackup.exe"]]


def test_failure_messages():
    explain = devicebackup.explain_failure
    assert "Couldn't reach your iPhone" in explain(
        1, "No suitable attached device found to run this tool.")
    assert "passcode" in explain(1, "Device Agent refused to backup")
    assert explain(5, "").startswith(
        "The iPhone backup didn't finish (code 5). Back up again.")
    assert explain(5, "line one\nsomething new\n") == (
        "The iPhone backup didn't finish: something new")


def test_without_apples_tool_the_app_says_what_to_install(tmp_path):
    with pytest.raises(DeviceBackupError, match="Install Apple Devices"):
        core.backup_iphone(tmp_path / "store", UDID)


def test_a_backup_made_by_apples_tool_counts_as_new(tmp_path):
    """The command-line tool updates Status.plist, not Info.plist: read
    alone, Info.plist made the first real backup (2026-10-22) look a day
    old, so nothing synced it."""
    import datetime as dt
    import plistlib

    from whatsapp_recall.discover import inspect_backup
    folder = tmp_path / UDID
    folder.mkdir()
    (folder / "Manifest.db").write_bytes(b"")

    def plist(name, data):
        (folder / name).write_bytes(plistlib.dumps(data))
    plist("Info.plist", {"Last Backup Date": dt.datetime(2026, 10, 21, 13, 42)})
    plist("Status.plist", {"Date": dt.datetime(2026, 10, 22, 16, 26),
                           "SnapshotState": "finished"})
    b = inspect_backup(folder)
    assert b.complete and b.last_backup_iso.startswith("2026-10-22T16:26")
    # An unfinished snapshot's date doesn't count, and isn't ready.
    plist("Status.plist", {"Date": dt.datetime(2026, 10, 23, 9, 0),
                           "SnapshotState": "uploading"})
    b = inspect_backup(folder)
    assert not b.complete and b.last_backup_iso.startswith("2026-10-21T13:42")


# --- how far a backup has got (read from its folder) ------------------------

def _touch(path, when, data=b"x"):
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (when, when))


def test_a_backup_is_followed_through_its_stages(tmp_path):
    """The stages as recorded on the owner's iPhone on 2026-10-22: nothing until
    the passcode; then the tool moves data with the phone (Windows' I/O
    counters) while it prepares; then Status.plist rewritten and a Snapshot
    folder filling up; then the snapshot moved into place."""
    import os
    import time

    from whatsapp_recall.devicebackup import (
        COPYING,
        FINISHING,
        PREPARING,
        WAITING,
        BackupWatch,
    )
    t0 = time.time() + 10_000          # later than any real file time here
    folder = tmp_path / "Backup" / UDID
    _touch(folder / "Status.plist", t0 - 3600)            # the last backup's
    _touch(folder / "Manifest.db", t0 - 3600)
    _touch(folder / "Snapshot" / "ab" / "old", t0 - 600)  # a stopped one's
    for d in (folder / "Snapshot" / "ab", folder / "Snapshot"):
        os.utime(d, (t0 - 600, t0 - 600))
    watch = BackupWatch([tmp_path / "Elsewhere" / UDID, folder], started=t0)
    p = watch.check(now=t0 + 20, io=(0, 40_000))          # no passcode yet
    assert (p.stage, p.elapsed, p.files, p.eta, p.fraction, p.io_known) == (
        WAITING, 20, 0, None, None, True)
    p = watch.check(now=t0 + 24, io=(290_000_000, 2_000_000))
    assert (p.stage, p.stage_elapsed) == (PREPARING, 0)
    _touch(folder / "Status.plist", t0 + 300)
    _touch(folder / "Snapshot" / "01" / "a", t0 + 310, b"x" * 1000)
    _touch(folder / "Snapshot" / "02" / "b", t0 + 320, b"x" * 2000)
    p = watch.check(now=t0 + 330)
    assert (p.stage, p.stage_elapsed, p.files, p.bytes) == (COPYING, 30, 2,
                                                            3000)
    assert p.eta is None and p.fraction is None       # nothing to learn from
    _touch(folder / "Manifest.db", t0 + 400)          # moved into place
    assert watch.check(now=t0 + 405).stage == FINISHING
    timing = watch.timings(ended=t0 + 410)
    assert {k: v for k, v in timing.items() if k != "date"} == {
        "passcode_s": 24, "prep_s": 276, "wait_s": 300, "copy_s": 100,
        "finish_s": 10, "files": 2, "bytes": 3000}


def test_finishing_also_shows_as_the_snapshot_going_away(tmp_path):
    import shutil
    import time

    from whatsapp_recall.devicebackup import COPYING, FINISHING, BackupWatch
    t0 = time.time() + 10_000
    folder = tmp_path / UDID
    watch = BackupWatch([folder], started=t0)
    _touch(folder / "Status.plist", t0 + 60)
    _touch(folder / "Snapshot" / "01" / "a", t0 + 61)
    assert watch.check(now=t0 + 62).stage == COPYING
    shutil.rmtree(folder / "Snapshot")
    p = watch.check(now=t0 + 70)
    assert p.stage == FINISHING and p.files == 1      # the most seen stays


def test_without_windows_io_counters_waiting_says_both(tmp_path):
    from whatsapp_recall.devicebackup import WAITING, BackupWatch, describe
    p = BackupWatch([tmp_path], started=0).check(now=30)
    assert p.stage == WAITING and not p.io_known
    assert describe(p)[0] == "Waiting for your iPhone"


def test_time_left_comes_from_this_phones_past_backups():
    from whatsapp_recall.devicebackup import BackupWatch
    past = [{"prep_s": 380, "copy_s": 100, "finish_s": 110},
            {"prep_s": 400, "copy_s": 140, "finish_s": 130},
            {"prep_s": 390, "copy_s": 120, "finish_s": 120},
            {"wait_s": 30}]                     # unfinished: no copy_s
    watch = BackupWatch([], started=0, history=past)
    watch.prep_at = 20.0
    p = watch.check(now=20 + 90)                # preparing for 90 s
    total = 390 + 120 + 120
    assert (p.stage, p.eta, p.over) == ("preparing", total - 90, False)
    assert round(p.fraction, 3) == round(90 / total, 3)
    watch.copy_at = 20.0 + 400                  # prepared in 400 s, not 390
    p = watch.check(now=420 + 30)
    assert (p.stage, p.eta) == ("copying", 120 - 30 + 120)
    p = watch.check(now=420 + 125)              # past what copying ever took
    assert p.over and p.eta is None and p.fraction <= 0.95
    watch.finish_at = 420.0 + 125
    p = watch.check(now=545 + 100)              # finishing: 20 s to go
    assert (p.stage, p.eta, p.over) == ("finishing", 20, False)


def test_older_records_without_a_preparing_time_still_estimate():
    """The first record (2026-10-22, 0.5.0) has only wait_s: the passcode and
    preparing together. It stands in for preparing, a little long."""
    from whatsapp_recall.devicebackup import BackupWatch
    first = {"wait_s": 413, "copy_s": 246, "finish_s": 0, "files": 228}
    watch = BackupWatch([], started=0, history=[first])
    watch.prep_at = 24.0
    p = watch.check(now=24 + 60)
    assert p.eta == 413 + 246 + 15 - 60         # finish 0 counts as 15 s


def test_a_backup_never_seen_copying_teaches_nothing(tmp_path):
    from whatsapp_recall.devicebackup import BackupWatch
    watch = BackupWatch([tmp_path / "none"], started=0)
    watch.check(now=50)
    assert watch.timings(ended=60) is None


def test_the_history_keeps_the_last_ten_per_phone(tmp_path):
    from whatsapp_recall.devicebackup import backup_history, record_backup
    for i in range(12):
        record_backup(tmp_path, UDID, {"copy_s": i})
    record_backup(tmp_path, UDID, None)               # nothing to learn
    record_backup(tmp_path, OLD_UDID, {"copy_s": 99})
    assert [r["copy_s"] for r in backup_history(
        tmp_path, UDID.replace("-", "").lower())] == list(range(2, 12))
    assert backup_history(tmp_path, OLD_UDID) == [{"copy_s": 99}]
    (tmp_path / "history.json").write_text("not json", encoding="utf-8")
    assert backup_history(tmp_path, UDID) == []
    record_backup(tmp_path, UDID, {"copy_s": 1})      # starts over
    assert backup_history(tmp_path, UDID) == [{"copy_s": 1}]


def test_run_backup_reports_stages_and_learns_its_timing(tmp_path,
                                                        monkeypatch):
    import time

    from whatsapp_recall.devicebackup import (
        COPYING,
        FINISHING,
        PREPARING,
        WAITING,
        backup_history,
    )
    folder = tmp_path / "Backup" / UDID
    folder.mkdir(parents=True)
    polls = {"n": 0}

    def poll(self):
        polls["n"] += 1
        if polls["n"] == 3:                     # the iPhone starts sending
            _touch(folder / "Status.plist", time.time() + 1)
            _touch(folder / "Snapshot" / "01" / "a", time.time() + 1, b"x" * 9)
        elif polls["n"] == 4:                   # the tool moves it into place
            _touch(folder / "Status.plist.upload", time.time() + 2)
        return 0 if polls["n"] >= 5 else None

    def io(self):                               # passcode entered at poll 2
        return (0, 30_000) if polls["n"] < 2 else (290_000_000, 3_000_000)
    monkeypatch.setattr(BackupRun, "start", lambda self: setattr(
        self, "started_at", time.monotonic()))
    monkeypatch.setattr(BackupRun, "poll", poll)
    monkeypatch.setattr(BackupRun, "io", io)
    seen = []
    result = devicebackup.run_backup(
        STORE_TOOL, UDID, tmp_path / "work", progress=seen.append,
        poll_every=0, roots=[tmp_path / "Backup"])
    assert [p.stage for p in seen] == [WAITING, PREPARING, COPYING, FINISHING]
    assert seen[2].files == 1 and seen[2].bytes == 9
    assert result["timing"]["files"] == 1
    assert result["timing"]["prep_s"] is not None
    assert backup_history(tmp_path / "work", UDID) == [result["timing"]]


def test_a_dropped_connection_says_so(tmp_path, monkeypatch):
    """2026-10-22 15:09: the iPhone was unplugged mid-copy. The tool printed
    nothing and exited 1 ("didn't finish (code 1)"); its DeviceLink log had
    the reason."""
    import datetime as dt

    from whatsapp_recall.devicebackup import apple_log_errors
    logs = tmp_path / "DeviceLink"
    logs.mkdir()
    now = dt.datetime.now()
    old = (now - dt.timedelta(days=15)).strftime("%Y-%m-%d %H:%M:%S")
    new = (now + dt.timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
    (logs / "AppleMobileBackup.exe.00.log").write_text(
        f"{old}.079|AppleMobileBackup.exe|27580:86|devicelink.c:_X| ERROR: "
        "an old error\n"
        f"{new}.428|AppleMobileBackup.exe|58616:13|socketstreamhandler.c:"
        "_SocketLogCallback| ERROR: SocketRecv (data): return of 0 bytes\n"
        f"{new}.442|AppleMobileBackup.exe|58616:13|socketstreamhandler.c:"
        "_SocketLogCallback| ERROR: SocketSend (data): error 32: Broken pipe\n"
        "not a log line\n", encoding="utf-8")
    assert apple_log_errors(logs, now) == [
        "SocketRecv (data): return of 0 bytes",
        "SocketSend (data): error 32: Broken pipe"]

    def launched(script, timeout=120):
        (tmp_path / "work" / "backup-output.txt").write_text("")
        (tmp_path / "work" / "backup-exit.txt").write_text("1\n")
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(devicebackup, "_ps", launched)
    with pytest.raises(DeviceBackupError, match="connection to your iPhone "
                                                "dropped"):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                poll_every=0, roots=[tmp_path / "Backup"],
                                log_folder=logs)


def test_apples_log_folder_for_each_kind_of_install(monkeypatch):
    from pathlib import Path

    from whatsapp_recall.devicebackup import apple_log_folder
    monkeypatch.setenv("LOCALAPPDATA", r"C:\L")
    monkeypatch.setenv("APPDATA", r"C:\R")
    assert apple_log_folder(STORE_TOOL) == Path(
        r"C:\L\Packages\Apple.Fake_8wekyb3d8bbwe\LocalCache\Roaming"
        r"\Apple Computer\Logs\DeviceLink")
    assert apple_log_folder(BackupTool(r"C:\x.exe")) == Path(
        r"C:\R\Apple Computer\Logs\DeviceLink")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows I/O counters")
def test_windows_io_counters_of_a_running_process():
    """Query-only: the same calls the app makes for Apple's tool, here on
    this test's own process."""
    import os
    import time
    from pathlib import Path

    from whatsapp_recall.devicebackup import find_process, process_io
    read, other = process_io(os.getpid())
    assert read >= 0 and other >= 0
    me = Path(sys.executable).name
    assert find_process(me, since=0) is not None
    assert find_process(me, since=time.time() + 3600) is None
    assert find_process("NoSuchTool.exe", since=0) is None
    assert process_io(None) is None


def test_progress_in_words():
    from whatsapp_recall.devicebackup import (
        COPYING,
        FINISHING,
        BackupProgress,
        describe,
    )
    assert describe(BackupProgress())[0] == "Waiting for your iPhone"
    assert "passcode" in describe(BackupProgress())[1]
    assert describe(BackupProgress(
        stage=COPYING, files=1240, bytes=830_000_000, eta=95,
        fraction=0.4)) == ("Copying from your iPhone",
                           "1,240 files, 830 MB so far · about 2 minutes left")
    assert describe(BackupProgress(stage=COPYING, files=1, bytes=5000))[1] \
        == ("1 file, 5 KB so far · the time left shows once this PC has "
            "timed a backup")
    assert describe(BackupProgress(stage=FINISHING, files=3,
                                   bytes=2_500_000_000, eta=30,
                                   fraction=0.9))[1] == (
        "3 files, 2.5 GB copied · less than a minute left")
    assert describe(BackupProgress(stage=COPYING, over=True,
                                   fraction=0.95))[1].endswith(
        "taking longer than your last backups")


def test_waiting_and_preparing_in_words():
    """Dana, four minutes in: "does this mean that it thinks my iPhone is
    not unlocked yet?" With Windows' counters the two are told apart."""
    from whatsapp_recall.devicebackup import PREPARING, BackupProgress, describe
    assert describe(BackupProgress(io_known=True)) == (
        "Waiting for your passcode",
        "Unlock your iPhone and enter its passcode when it asks.")
    stage, detail = describe(BackupProgress(stage=PREPARING, io_known=True,
                                            eta=400, fraction=0.1))
    assert stage == "Your iPhone is preparing the backup"
    assert detail == ("It's working out what changed. Keep it plugged in; "
                      "you can put it down · about 7 minutes left")
    assert describe(BackupProgress(stage=PREPARING, io_known=True))[1] \
        .endswith("the time left shows once this PC has timed a backup")


def test_a_backup_folders_last_sign_of_life(tmp_path):
    """A backup marked in progress that has been quiet for long was stopped
    part-way (2026-10-22: Stop during the final move left it "uploading")."""
    import datetime as dt
    import os
    import plistlib

    from whatsapp_recall.discover import inspect_backup
    folder = tmp_path / UDID
    folder.mkdir()
    (folder / "Manifest.db").write_bytes(b"")
    (folder / "Status.plist").write_bytes(plistlib.dumps(
        {"SnapshotState": "uploading", "Date": dt.datetime(2026, 10, 22, 18)}))
    (folder / "Snapshot").mkdir()
    os.utime(folder / "Status.plist", (1_700_000_000, 1_700_000_000))
    os.utime(folder / "Snapshot", (1_700_000_600, 1_700_000_600))
    (folder / "Info.plist").write_bytes(b"\x00 not a plist")
    b = inspect_backup(folder)
    assert not b.complete and b.device_name is None
    assert b.activity_iso == dt.datetime.fromtimestamp(
        1_700_000_600, dt.timezone.utc).isoformat()


def test_a_backup_being_written_is_left_alone(tmp_path, monkeypatch):
    """Opening Status.plist just as Apple's tool replaces it would make the
    replace fail (Windows refuses to replace an open file), so while the
    folder shows the tool at work, only the listing is read."""
    import plistlib

    from whatsapp_recall import discover
    folder = tmp_path / UDID
    (folder / "Snapshot" / "01").mkdir(parents=True)     # being written now
    (folder / "Manifest.db").write_bytes(b"")
    (folder / "Status.plist").write_bytes(plistlib.dumps(
        {"SnapshotState": "finished"}))

    def must_not_open(path):
        raise AssertionError(f"opened {path.name} mid-backup")
    monkeypatch.setattr(discover, "_load_plist", must_not_open)
    b = discover.inspect_backup(folder)
    assert not b.complete and b.state_note == "backup in progress"
    assert b.activity_iso is not None


# --- Phase 27: backups that failed or hung for no good reason -----------------

def _tool_exits(tmp_path, codes, output=""):
    """A fake Store launch whose tool ends at once, with these exit codes in
    turn; returns the list of launches."""
    launches = []

    def launched(script, timeout=120):
        work = tmp_path / "work"
        (work / "backup-output.txt").write_text(output)
        (work / "backup-exit.txt").write_text(
            f"{codes[min(len(launches), len(codes) - 1)]}\n")
        launches.append(script)
        return subprocess.CompletedProcess([], 0, "", "")
    return launches, launched


def test_an_iphone_that_doesnt_answer_is_tried_again(tmp_path, monkeypatch):
    """2026-11-09 10:49 and 10:55: the tool gave up after 30 seconds, twice,
    with nothing logged; the third try by hand worked."""
    launches, launched = _tool_exits(tmp_path, [1, 1, 0])
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "connected_iphones", lambda: {UDID})
    seen = []
    result = devicebackup.run_backup(
        STORE_TOOL, UDID, tmp_path / "work", progress=seen.append,
        poll_every=0, retry_wait=0, roots=[tmp_path / "Backup"])
    assert len(launches) == 3 and result["attempts"] == 3
    assert [p.attempt for p in seen] == [2, 3]
    assert "Trying again (2 of 4)" in devicebackup.describe(seen[0])[1]


def test_it_gives_up_after_four_tries_and_says_what_to_do(tmp_path,
                                                          monkeypatch):
    launches, launched = _tool_exits(tmp_path, [1])
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "connected_iphones", lambda: {UDID})
    with pytest.raises(DeviceBackupError, match="didn't answer. Unlock it"):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                poll_every=0, retry_wait=0,
                                roots=[tmp_path / "Backup"])
    assert len(launches) == 4


def test_an_unplugged_iphone_isnt_tried_again(tmp_path, monkeypatch):
    launches, launched = _tool_exits(tmp_path, [1])
    monkeypatch.setattr(devicebackup, "_ps", launched)
    with pytest.raises(DeviceBackupError, match="isn't plugged in"):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                poll_every=0, retry_wait=0,
                                roots=[tmp_path / "Backup"])
    assert len(launches) == 1


def test_a_stopped_retry_stops(tmp_path, monkeypatch):
    launches, launched = _tool_exits(tmp_path, [1])
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "connected_iphones", lambda: {UDID})
    with pytest.raises(BackupCancelled):
        devicebackup.run_backup(
            STORE_TOOL, UDID, tmp_path / "work", poll_every=0, retry_wait=0,
            cancelled=lambda: True, roots=[tmp_path / "Backup"])
    assert len(launches) == 1


def _listener_error_log(tmp_path):
    import datetime as dt
    logs = tmp_path / "DeviceLink"
    logs.mkdir()
    when = (dt.datetime.now() + dt.timedelta(seconds=5)).strftime(
        "%Y-%m-%d %H:%M:%S")
    (logs / "AppleMobileBackup.exe.00.log").write_text(
        f"{when}.956|AppleMobileBackup.exe|59892:12964808|devicelinklistener"
        ".c:DLDeviceListenerCreateWithCallbacks| ERROR: Can't listen for "
        "mobile devices, error -402653085: kAMDMuxCreateListenerError\n",
        encoding="utf-8")
    return logs


def test_apples_device_process_is_started_and_the_backup_tried_again(
        tmp_path, monkeypatch):
    """2026-11-03: about 20 failures in five seconds each, "code 1", while
    Apple's device process wasn't running."""
    launches, launched = _tool_exits(tmp_path, [1])
    started = []
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "connected_iphones", lambda: {UDID})
    monkeypatch.setattr(devicebackup, "start_device_process",
                        lambda tool: started.append(tool) or True)
    with pytest.raises(DeviceBackupError, match="Open Apple Devices once"):
        devicebackup.run_backup(
            STORE_TOOL, UDID, tmp_path / "work", poll_every=0, retry_wait=0,
            roots=[tmp_path / "Backup"],
            log_folder=_listener_error_log(tmp_path))
    assert len(launches) == 4 and len(started) == 4


def test_a_device_process_that_wont_start_isnt_hammered(tmp_path,
                                                        monkeypatch):
    launches, launched = _tool_exits(tmp_path, [1])
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "start_device_process",
                        lambda tool: False)
    with pytest.raises(DeviceBackupError, match="Open Apple Devices once"):
        devicebackup.run_backup(
            STORE_TOOL, UDID, tmp_path / "work", poll_every=0, retry_wait=0,
            roots=[tmp_path / "Backup"],
            log_folder=_listener_error_log(tmp_path))
    assert len(launches) == 1


def test_a_success_that_backed_nothing_up_is_a_failure(tmp_path,
                                                       monkeypatch):
    """2026-11-03 14:16:25: "backup ok in 4 s", exit code 0, nothing
    written."""
    folder = tmp_path / "Backup" / UDID
    _touch(folder / "Status.plist", 1_700_000_000)
    _touch(folder / "Manifest.db", 1_700_000_000)
    launches, launched = _tool_exits(tmp_path, [0])
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "connected_iphones", lambda: {UDID})
    with pytest.raises(DeviceBackupError, match="didn't answer"):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                poll_every=0, retry_wait=0,
                                roots=[tmp_path / "Backup"])
    assert len(launches) == 4


def test_a_tool_that_vanishes_ends_the_backup(tmp_path, monkeypatch):
    """2026-11-09 11:14: Apple's tool went away without its exit code being
    written, and the app showed "backing up" for a day."""
    def launched(script, timeout=120):          # started, no exit code ever
        (tmp_path / "work" / "backup-output.txt").write_text("")
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(devicebackup, "_ps", launched)
    monkeypatch.setattr(devicebackup, "find_process", lambda image, since: 77)
    alive = iter([True, True])
    monkeypatch.setattr(devicebackup, "process_alive",
                        lambda pid: next(alive, False))
    monkeypatch.setattr(devicebackup, "process_io", lambda pid: None)
    monkeypatch.setattr(devicebackup, "GONE_AFTER", 0)
    with pytest.raises(DeviceBackupError, match="stopped before the backup "
                                                "was done"):
        devicebackup.run_backup(STORE_TOOL, UDID, tmp_path / "work",
                                poll_every=0.01, roots=[tmp_path / "Backup"])


def test_a_tool_still_running_isnt_given_up_on(tmp_path, monkeypatch):
    monkeypatch.setattr(devicebackup, "_ps", lambda s, timeout=120:
                        subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(devicebackup, "find_process", lambda image, since: 77)
    monkeypatch.setattr(devicebackup, "process_alive", lambda pid: True)
    monkeypatch.setattr(devicebackup, "GONE_AFTER", 0)
    run = BackupRun(STORE_TOOL, UDID, tmp_path)
    run.start()
    run.output_file.write_text("")
    assert run.poll() is None and run.poll() is None


def test_desktop_itunes_needs_no_device_process(monkeypatch):
    monkeypatch.setattr(devicebackup, "process_running", lambda image: False)
    assert devicebackup.device_process_running(BackupTool("C:/x/t.exe"))
    assert not devicebackup.device_process_running(STORE_TOOL)
    monkeypatch.setattr(devicebackup, "process_running", lambda image: None)
    assert devicebackup.device_process_running(STORE_TOOL)


def test_new_failure_messages():
    explain = devicebackup.explain_failure
    assert "didn't answer" in explain(1, "", answered=False)
    silent = explain(1, "")
    assert silent.startswith("The iPhone backup didn't finish (code 1).")
    assert "antivirus" in silent and "AppleMobileBackup.exe" in silent
    assert r"Apple\MobileSync\Backup" in silent
    assert "stopped before" in explain(devicebackup.VANISHED, "")
    assert "Open Apple Devices once" in explain(
        1, "", ["Can't listen for mobile devices, error -402653085: "
                "kAMDMuxCreateListenerError"])
