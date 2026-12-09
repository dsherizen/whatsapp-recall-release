"""Daily auto-sync via Windows Task Scheduler.

The task runs `whatsapp-recall daily --backup ... --user ...` as the logged-in
user. It runs as that user, not SYSTEM, so it can read the backup password
saved in that user's Windows Credential Manager (ADR 0007). Unencrypted
backups need no password.

It's registered from a task XML rather than plain `schtasks /SC DAILY`,
because the plain form inherits Task Scheduler defaults that quietly break a
laptop's daily sync: it won't start on battery, it stops if the laptop
unplugs, and a run missed while asleep is never made up. The XML turns all
three off and sets "run as soon as possible after a missed start."

Did it work? Two signals, both surfaced in the app:
* `daily` writes logs/daily-<user>.json after every run (ok, message, time).
* the task's own Last Result, which also catches failures that happen before
  our code runs, like the program having been deleted (by antivirus, say).
"""

import csv
import datetime
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

TASK_PREFIX = "whatsapp-recall-daily-"

# Task Scheduler result codes worth naming (others are shown as hex).
_RESULTS = {
    0: "succeeded",
    1: "failed (the sync reported an error, see the details below)",
    0x41300: "ready",
    0x41301: "running now",
    0x41303: "has not run yet",
    0x41306: "was stopped",
    0x8007010B: "failed: the program's folder is missing",
    0x80070002: "failed: the program file is missing (reinstall, and "
                "allowlist it in your antivirus)",
    0x800710E0: "was refused by Windows (operator or policy)",
}


class ScheduleError(Exception):
    """Scheduling failed; message is user-facing."""


def task_name(user: str) -> str:
    return f"{TASK_PREFIX}{user}"


def cli_exe() -> Path:
    """The whatsapp-recall.exe to run: the frozen app itself when installed,
    else the console script next to this interpreter (dev venv)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable)
    exe = Path(sys.executable).parent / "whatsapp-recall.exe"
    if not exe.is_file():
        raise ScheduleError(
            f"Cannot find whatsapp-recall.exe at {exe}; is the package "
            "installed into this environment?")
    return exe


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    # Piped schtasks output is 8-bit in the console's OEM code page, not
    # UTF-8. Characters outside that code page come back as '?' (see
    # schedule_info, which then reports the program as unknown, not missing).
    return subprocess.run(["schtasks", *args], capture_output=True,
                          text=True,
                          encoding="oem" if sys.platform == "win32"
                          else "utf-8",
                          errors="replace",
                          creationflags=getattr(subprocess,
                                                "CREATE_NO_WINDOW", 0))


def task_xml(command: str, arguments: str, start_time: str,
             today: datetime.date | None = None) -> str:
    """Task Scheduler 1.2 XML for a daily run at start_time (HH:MM, local)."""
    try:
        hh, mm = (int(x) for x in start_time.split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError
    except ValueError as e:
        raise ScheduleError(f"Bad time {start_time!r}; use HH:MM.") from e
    day = (today or datetime.date.today()).isoformat()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>WhatsApp Recall daily sync: reads the local iPhone backup into the archive. No network access.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{day}T{hh:02d}:{mm:02d}:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>
      <Arguments>{escape(arguments)}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def schedule_daily(user: str, backup_dir: str, start_time: str = "21:00",
                   export: bool = False) -> str:
    """Create/replace the daily task. Returns the task name."""
    # list2cmdline quotes for Windows argv rules. A hand-built
    # '--backup "C:\B\"' turns the trailing \" into a literal quote and
    # swallows the rest. Path() also drops any trailing separator.
    # resolve(): the task starts in system32, so a relative path would
    # never be found there.
    argv = ["daily", "--backup", str(Path(backup_dir).resolve()), "--user",
            user]
    if export:
        argv.append("--export")
    xml = task_xml(str(cli_exe()), subprocess.list2cmdline(argv), start_time)
    fd, tmp = tempfile.mkstemp(suffix=".xml", prefix="whatsapp-recall-task-")
    os.close(fd)
    try:
        # schtasks wants UTF-16 (the "utf-16" codec writes the BOM).
        Path(tmp).write_text(xml, encoding="utf-16")
        result = _schtasks("/Create", "/F", "/TN", task_name(user),
                           "/XML", tmp)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if result.returncode != 0:
        raise ScheduleError(
            "schtasks /Create failed: "
            f"{result.stderr.strip() or result.stdout.strip()}")
    return task_name(user)


def unschedule(user: str) -> bool:
    """Delete the daily task. Returns False if it didn't exist."""
    result = _schtasks("/Delete", "/F", "/TN", task_name(user))
    if result.returncode != 0:
        if schedule_info(user) is None:
            return False
        raise ScheduleError(
            "schtasks /Delete failed: "
            f"{result.stderr.strip() or result.stdout.strip()}")
    return True


def describe_result(code: int | None) -> str:
    if code is None:
        return "unknown"
    code &= 0xFFFFFFFF
    return _RESULTS.get(code, f"failed (code 0x{code:08X})")


def _task_program(user: str) -> str | None:
    """The program the task runs, read from its XML definition. Not from
    'Task To Run', which Windows prints unquoted, so a path with a space
    (the install folder is 'WhatsApp Recall') can't be split from its
    arguments there."""
    result = _schtasks("/Query", "/TN", task_name(user), "/XML", "ONE")
    if result.returncode != 0:
        return None
    m = re.search(r"<Command>(.*?)</Command>", result.stdout, re.S)
    if not m:
        return None
    return html.unescape(m.group(1)).strip().strip('"') or None


def schedule_info(user: str) -> dict | None:
    """None if no task, else {'next_run', 'status', 'last_run',
    'last_result', 'last_result_text', 'program', 'program_exists'}.

    Parses `schtasks /Query /V /FO CSV` by column position. The column
    headers are localized, but their order is fixed, so this works on
    non-English Windows too."""
    result = _schtasks("/Query", "/TN", task_name(user), "/FO", "CSV", "/V",
                       "/NH")
    if result.returncode != 0:
        return None
    rows = [r for r in csv.reader(io.StringIO(result.stdout)) if len(r) > 6]
    info: dict = {"status": "scheduled"}
    if rows:
        r = rows[0]
        try:
            code = int(r[6])
        except ValueError:
            code = None
        info = {"next_run": r[2], "status": r[3], "last_run": r[5],
                "last_result": code, "last_result_text": describe_result(code)}
    program = _task_program(user)
    info["program"] = program
    # None = can't tell (no path, or one mangled to '?' by the code page):
    # the app only warns on a definite False.
    info["program_exists"] = (Path(program).is_file()
                              if program and "?" not in program else None)
    return info


# ---------------------------------------------------------------------------
# what the last `daily` run reported (written by cli.daily)
# ---------------------------------------------------------------------------

def daily_status_path(logs_root: Path, user: str) -> Path:
    return logs_root / f"daily-{user}.json"


def write_daily_status(logs_root: Path, user: str, ok: bool, message: str,
                       messages_added: int = 0) -> None:
    """Record the outcome of a daily run. Never raises: losing this record
    must not fail the sync itself."""
    try:
        logs_root.mkdir(parents=True, exist_ok=True)
        daily_status_path(logs_root, user).write_text(json.dumps({
            "finished_at": datetime.datetime.now(
                datetime.timezone.utc).isoformat(),
            "ok": bool(ok),
            "message": message,
            "messages_added": int(messages_added),
        }), encoding="utf-8")
    except OSError:
        pass


def read_daily_status(logs_root: Path, user: str) -> dict | None:
    try:
        data = json.loads(daily_status_path(logs_root, user).read_text(
            encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
