"""Back up the iPhone from WhatsApp Recall, with Apple's own tool (ADR 0011).

Apple Devices (and iTunes) ship AppleMobileBackup, the command-line engine
behind their Back Up Now button. This module finds it and runs exactly one of
its actions, `--backup --target <udid>`. The same tool can also restore and
erase a phone, so nothing else is ever passed, and the UDID must match the
UDID format before it reaches a command line. The backup lands where Apple
Devices puts it (MobileSync\\Backup); our own code never writes there.

Since iOS 16.1 the iPhone asks for its passcode on every backup to a
computer, so a backup waits for the user to type it on the phone. Backups
therefore start only when the user is there (a button, or plugging the phone
in), never unattended.

The Store version of Apple Devices keeps the tool inside its package, which
Windows won't let another program start. Windows'
Invoke-CommandInDesktopPackage runs it inside the package instead, through a
small batch file that records the tool's output and exit code in a work
folder. A desktop iTunes install runs it directly.

The tool prints nothing until it ends, so how far a backup has got is read
from the backup folder itself (BackupWatch), by listing it only.
"""

import base64
import ctypes
import datetime
import json
import logging
import os
import re
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("whatsapp_recall")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TOOL_NAME = "AppleMobileBackup.exe"
# Store apps that carry the tool, best first.
STORE_PACKAGES = ("AppleInc.AppleDevices", "AppleInc.iTunes")
START_TIMEOUT = 60      # seconds for the tool to show any sign of life
GONE_AFTER = 15         # seconds without the tool or its exit code: it died
# What to ask an antivirus to leave alone (ADR 0018).
ANTIVIRUS_FOLDER = r"Apple\MobileSync\Backup in your user folder"
VANISHED = -1           # poll()'s code for a tool that went away like that
# Apple's device process: every tool reaches the iPhone through it. Apple
# Devices starts it at sign-in (its startup task runs the launcher); when it
# isn't running, the tool fails in seconds with kAMDMuxCreateListenerError.
DEVICE_PROCESS = "AppleMobileDeviceProcess.exe"
DEVICE_LAUNCHER = "AppleMobileDeviceLauncher.exe"
ATTEMPTS = 4            # tries at one backup while the iPhone doesn't answer
RETRY_WAIT = 6          # seconds between them
QUICK = 90              # a failure this early, before the phone said yes,
                        # is worth another try

# New UDIDs are 8 + 16 hex digits with a dash; older ones 40 hex digits.
_UDID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40}")
# A plugged-in iPhone or iPad, as Windows lists it: the composite device,
# whose serial is the UDID with or without its dash. Its interfaces
# (…&MI_00\…) and recovery mode don't match.
_APPLE_USB = re.compile(r"USB\\VID_05AC&PID_12[0-9A-F]{2}\\([0-9A-F-]+)$",
                        re.I)


class DeviceBackupError(Exception):
    """The backup couldn't start or didn't finish; message is user-facing."""


class BackupCancelled(DeviceBackupError):
    """The user stopped the backup."""


def is_udid(text) -> bool:
    return isinstance(text, str) and bool(_UDID.fullmatch(text))


def same_device(a: str | None, b: str | None) -> bool:
    """Whether two UDIDs name one device: USB serials drop the dash."""
    return bool(a and b) and (a.replace("-", "").upper()
                              == b.replace("-", "").upper())


def udid_from_serial(serial: str) -> str | None:
    s = (serial or "").strip()
    if _UDID.fullmatch(s):
        return s
    if re.fullmatch(r"[0-9A-Fa-f]{24}", s):
        return f"{s[:8]}-{s[8:]}"
    return None


def iphones_in(device_ids) -> set[str]:
    """The UDIDs of the iPhones and iPads among Windows device IDs."""
    found = set()
    for dev in device_ids:
        m = _APPLE_USB.match(dev or "")
        udid = udid_from_serial(m.group(1)) if m else None
        if udid:
            found.add(udid)
    return found


def connected_iphones() -> set[str]:
    """UDIDs of the iPhones (and iPads) plugged in by USB right now. One
    Configuration Manager call, so it's cheap enough for every device
    change."""
    if sys.platform != "win32":
        return set()
    try:
        cfg = ctypes.WinDLL("cfgmgr32")
    except OSError:
        return set()
    flags = 0x100 | 0x1      # CM_GETIDLIST_FILTER_PRESENT | _ENUMERATOR
    for _ in range(3):       # the list can grow between the two calls
        size = ctypes.c_ulong(0)
        if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), "USB", flags):
            return set()
        buf = ctypes.create_unicode_buffer(size.value + 1)
        rc = cfg.CM_Get_Device_ID_ListW("USB", buf, size.value + 1, flags)
        if rc == 0:
            return iphones_in(buf[:size.value].split("\0"))
        if rc != 0x1A:       # anything but CR_BUFFER_SMALL
            return set()
    return set()


# --------------------------------------------------------------------------
# finding Apple's tool
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class BackupTool:
    exe: str
    package_family: str | None = None    # the Store app it lives in
    app_id: str | None = None


def _ps(script: str, timeout: float = 120) -> subprocess.CompletedProcess:
    """Run a PowerShell script, passed encoded so no quoting can break it."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
         encoded], capture_output=True, text=True, timeout=timeout,
        creationflags=NO_WINDOW)


def _ps_str(value: str) -> str:
    """A PowerShell single-quoted literal."""
    return "'" + value.replace("'", "''") + "'"


def find_backup_tool() -> BackupTool | None:
    """Apple's backup tool: from desktop iTunes, else from Apple Devices (or
    iTunes) from the Microsoft Store. Blocking (it asks PowerShell about the
    Store apps): call it off the UI thread."""
    if sys.platform != "win32":
        return None
    for var in ("CommonProgramW6432", "CommonProgramFiles",
                "CommonProgramFiles(x86)"):
        base = os.environ.get(var)
        exe = Path(base, "Apple", "Mobile Device Support", TOOL_NAME) \
            if base else None
        if exe and exe.is_file():
            return BackupTool(str(exe))
    names = ", ".join(_ps_str(n) for n in STORE_PACKAGES)
    tool = _ps_str(TOOL_NAME)
    script = (
        f"foreach ($n in @({names})) {{"
        " $p = Get-AppxPackage -Name $n | Select-Object -First 1;"
        " if (-not $p) { continue };"
        " $exe = @('AMDS32', 'AMDS') | ForEach-Object {"
        f" Join-Path (Join-Path $p.InstallLocation $_) {tool} }} |"
        " Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1;"
        " if (-not $exe) {"
        " $exe = Get-ChildItem -LiteralPath $p.InstallLocation -Recurse"
        f" -File -Filter {tool} -ErrorAction SilentlyContinue |"
        " Select-Object -First 1 -ExpandProperty FullName };"
        " if (-not $exe) { continue };"
        " $id = (Get-AppxPackageManifest -Package $p).Package.Applications."
        "Application | Select-Object -First 1 -ExpandProperty Id;"
        " $p.PackageFamilyName + [char]9 + $id + [char]9 + $exe; break }")
    try:
        result = _ps(script)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        family, _, rest = line.partition("\t")
        app_id, _, exe = rest.partition("\t")
        if family and app_id and exe.strip().lower().endswith(
                TOOL_NAME.lower()):
            return BackupTool(exe.strip(), family.strip(), app_id.strip())
    return None


# --------------------------------------------------------------------------
# what the running tool is doing: Windows' I/O counters for a process
# --------------------------------------------------------------------------

class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "read_ops", "write_ops", "other_ops", "read", "write", "other")]


class _ProcessEntry(ctypes.Structure):     # PROCESSENTRY32W
    _fields_ = [("size", ctypes.c_ulong), ("usage", ctypes.c_ulong),
                ("pid", ctypes.c_ulong), ("heap", ctypes.c_size_t),
                ("module", ctypes.c_ulong), ("threads", ctypes.c_ulong),
                ("parent", ctypes.c_ulong), ("priority", ctypes.c_long),
                ("flags", ctypes.c_ulong), ("exe", ctypes.c_wchar * 260)]


QUERY_LIMITED = 0x1000      # PROCESS_QUERY_LIMITED_INFORMATION: look, never touch


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = (ctypes.c_void_p,)
    k32.GetProcessIoCounters.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    k32.GetProcessTimes.argtypes = (ctypes.c_void_p,) * 5
    k32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    for fn in (k32.Process32FirstW, k32.Process32NextW):
        fn.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    return k32


def process_io(pid: int | None) -> tuple[int, int] | None:
    """Bytes a process has read from files, and exchanged with sockets and
    devices, so far; None if Windows won't say."""
    if sys.platform != "win32" or not pid:
        return None
    try:
        k32 = _kernel32()
    except OSError:
        return None
    handle = k32.OpenProcess(QUERY_LIMITED, False, pid)
    if not handle:
        return None
    try:
        io = _IoCounters()
        if not k32.GetProcessIoCounters(handle, ctypes.byref(io)):
            return None
        return io.read, io.other
    finally:
        k32.CloseHandle(handle)


def _start_time(k32, pid: int) -> float | None:
    handle = k32.OpenProcess(QUERY_LIMITED, False, pid)
    if not handle:
        return None
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        # FILETIME: 100-ns ticks since 1601.
        return times[0].value / 1e7 - 11_644_473_600
    finally:
        k32.CloseHandle(handle)


def _pids(k32, image: str) -> list[int]:
    """The processes named `image` right now."""
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)       # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    found = []
    try:
        entry = _ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.exe.lower() == image.lower():
                found.append(entry.pid)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return found


def find_process(image: str, since: float) -> int | None:
    """The newest process named `image` (e.g. AppleMobileBackup.exe) that
    started at or after `since` (epoch seconds)."""
    if sys.platform != "win32":
        return None
    try:
        k32 = _kernel32()
    except OSError:
        return None
    best = None
    for pid in _pids(k32, image):
        began = _start_time(k32, pid)
        if began is not None and began >= since - 5 and (
                best is None or began > best[0]):
            best = (began, pid)
    return best[1] if best else None


def process_running(image: str) -> bool | None:
    """Whether a process named `image` is running; None if Windows won't
    say."""
    if sys.platform != "win32":
        return None
    try:
        return bool(_pids(_kernel32(), image))
    except OSError:
        return None


def process_alive(pid: int) -> bool:
    """Whether this process is still running (looked at, never touched)."""
    if sys.platform != "win32" or not pid:
        return False
    try:
        k32 = _kernel32()
    except OSError:
        return False
    handle = k32.OpenProcess(QUERY_LIMITED, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) \
            and code.value == 259                     # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


# --------------------------------------------------------------------------
# Apple's device process
# --------------------------------------------------------------------------

def device_process_running(tool: BackupTool) -> bool:
    """Whether the process Apple's tools reach the iPhone through is up.
    Desktop iTunes uses a Windows service instead, which Windows keeps
    running, so that counts as yes; so does "can't tell"."""
    if not tool.package_family:
        return True
    return process_running(DEVICE_PROCESS) is not False


def _wait_for_device_process(tool: BackupTool, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if device_process_running(tool):
            return True
        time.sleep(0.5)
    return device_process_running(tool)


def start_device_process(tool: BackupTool) -> bool:
    """Bring Apple's device process up when it isn't running: first Apple's
    own launcher inside the package (what its startup task runs, no window),
    then by opening Apple Devices, which starts it too. True once it runs."""
    if device_process_running(tool):
        return True
    family, app = tool.package_family, tool.app_id or "App"
    launcher = Path(tool.exe).parent.parent / DEVICE_LAUNCHER
    try:
        if launcher.is_file():
            _ps("Invoke-CommandInDesktopPackage"
                f" -PackageFamilyName {_ps_str(family)}"
                f" -AppId {_ps_str(app)} -Command {_ps_str(str(launcher))}")
            if _wait_for_device_process(tool, 10):
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    if re.fullmatch(r"[\w.\-]+", family) and re.fullmatch(r"[\w.\-]+", app):
        try:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{family}!{app}"],
                creationflags=NO_WINDOW)
        except OSError:
            return False
        return _wait_for_device_process(tool, 30)
    return False


# --------------------------------------------------------------------------
# one backup
# --------------------------------------------------------------------------

class BackupRun:
    """One backup of one iPhone, running in the background: start(), then
    poll() until it returns the tool's exit code."""

    def __init__(self, tool: BackupTool, udid: str, work_dir: Path):
        if not is_udid(udid):
            raise DeviceBackupError(f"“{udid}” isn't an iPhone ID.")
        self.tool, self.udid, self.work = tool, udid, Path(work_dir)
        self.output_file = self.work / "backup-output.txt"
        self.exit_file = self.work / "backup-exit.txt"
        self.started_at = 0.0
        self.started_wall = 0.0
        self._proc = None
        self._pid: int | None = None
        self._gone_at: float | None = None

    def args(self) -> list[str]:
        # Exactly this, ever (ADR 0011): the tool can also restore, erase
        # and remove.
        return ["--backup", "--target", self.udid]

    def start(self) -> None:
        self.work.mkdir(parents=True, exist_ok=True)
        for f in (self.output_file, self.exit_file):
            f.unlink(missing_ok=True)
        self.started_at = time.monotonic()
        self.started_wall = time.time()
        if self.tool.package_family is None:      # desktop iTunes
            with open(self.output_file, "wb") as out:
                self._proc = subprocess.Popen(
                    [self.tool.exe, *self.args()], stdout=out,
                    stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
            return
        batch = self.work / "backup.cmd"
        # UTF-8 after chcp, so a work folder under a non-ASCII user name
        # works. "(echo %ERRORLEVEL%)>" because "echo 1>" would redirect.
        batch.write_bytes((
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            f'call "{self.tool.exe}" {" ".join(self.args())}'
            f' > "{self.output_file}" 2>&1\r\n'
            f'(echo %ERRORLEVEL%)> "{self.exit_file}"\r\n').encode("utf-8"))
        cmd = str(Path(os.environ.get("SystemRoot", r"C:\Windows"),
                       "System32", "cmd.exe"))
        script = ("Invoke-CommandInDesktopPackage"
                  f" -PackageFamilyName {_ps_str(self.tool.package_family)}"
                  f" -AppId {_ps_str(self.tool.app_id or 'App')}"
                  f" -Command {_ps_str(cmd)}"
                  f" -Args {_ps_str('/c ' + chr(34) + str(batch) + chr(34))}")
        try:
            result = _ps(script)
        except (OSError, subprocess.SubprocessError) as e:
            raise DeviceBackupError(
                f"Couldn't start Apple's backup tool: {e}") from e
        if result.returncode != 0:
            why = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
            raise DeviceBackupError(f"Couldn't start Apple's backup tool: "
                                    f"{why}")

    def poll(self) -> int | None:
        """The tool's exit code once it has finished, else None. VANISHED
        when the tool went away without leaving one: on 2026-11-09 that left
        the app "backing up" for a day."""
        if self._proc is not None:
            return self._proc.poll()
        try:
            text = self.exit_file.read_text(encoding="utf-8",
                                            errors="replace").strip()
        except OSError:
            if not self.output_file.exists():
                if time.monotonic() - self.started_at > START_TIMEOUT:
                    raise DeviceBackupError(
                        "Apple's backup tool didn't start. Open Apple "
                        "Devices once, then try again.") from None
                return None
            return VANISHED if self._gone() else None
        try:
            return int(text)
        except ValueError:
            return None              # still being written

    def _gone(self) -> bool:
        """The tool ran and is no longer there, and its exit code still
        hasn't been written GONE_AFTER seconds later."""
        if self._pid is None:
            self._pid = find_process(Path(self.tool.exe).name,
                                     self.started_wall)
        if self._pid is None or process_alive(self._pid):
            self._gone_at = None
            return False
        now = time.monotonic()
        if self._gone_at is None:
            self._gone_at = now
        return now - self._gone_at > GONE_AFTER

    def output(self) -> str:
        try:
            return self.output_file.read_text(encoding="utf-8",
                                              errors="replace")
        except OSError:
            return ""

    def io(self) -> tuple[int, int] | None:
        """What the tool has read and exchanged with the phone so far, when
        Windows says (see BackupWatch). Inside the Store package it isn't our
        child, so it's found by name and start time."""
        if self._proc is not None:
            return process_io(self._proc.pid)
        if self._pid is None:
            self._pid = find_process(Path(self.tool.exe).name,
                                     self.started_wall)
        return process_io(self._pid)

    def cancel(self) -> None:
        """Stop the backup: like unplugging the phone part-way through."""
        if self._proc is not None:
            self._proc.kill()
            return
        # It runs inside the Store package, outside our process tree, so stop
        # it by name: the tool's own name, never anything wider.
        subprocess.run(["taskkill", "/F", "/IM", Path(self.tool.exe).name],
                       capture_output=True, creationflags=NO_WINDOW)


# --------------------------------------------------------------------------
# how far a backup has got
# --------------------------------------------------------------------------
#
# One backup of the owner's iPhone 12 (iOS 26), recorded on 2026-10-22:
#   15:12:24  the tool starts; nothing moves until the passcode is entered
#   15:12:48  the iPhone takes the passcode: the tool reads the last
#             backup's index (Manifest.db, 290 MB) and talks with the phone,
#             which then works out what changed (6.5 minutes)
#   15:19:13  copying: Status.plist rewritten, a Snapshot folder fills up
#             (2.2 GB in two minutes)
#   15:21:17  finishing: the snapshot moved into place (a new Manifest.db,
#             Snapshot gone; Status.plist.upload while it moves), then two
#             more minutes with the phone before the tool ends.
# The tool prints nothing until it ends. So waiting and preparing are told
# apart by Windows' I/O counters for the tool (it moves data only once the
# phone has said yes), and copying and finishing by listing the backup
# folder. No file there is opened: opening one Apple is about to replace
# could make the replace fail. The time left comes from this phone's own
# earlier backups; with none, or once a stage runs past them, there is no
# estimate rather than an invented one.

WAITING, PREPARING, COPYING, FINISHING = (
    "waiting", "preparing", "copying", "finishing")
STEP = {WAITING: 1, PREPARING: 2, COPYING: 3, FINISHING: 4}
TALKING = 1_000_000         # bytes the tool moves once the phone has said yes
HISTORY_FILE = "history.json"
HISTORY_KEEP = 10           # backups per phone the estimate learns from
DEFAULT_FINISH = 15         # seconds to move the snapshot, before any history


@dataclass
class BackupProgress:
    stage: str = WAITING
    elapsed: int = 0            # seconds since the tool started
    stage_elapsed: int = 0      # seconds in this stage
    files: int = 0              # files the iPhone has sent so far
    bytes: int = 0
    eta: int | None = None      # seconds left, from this phone's past backups
    fraction: float | None = None   # of the backup after the passcode
    over: bool = False          # running past what its past backups took
    io_known: bool = False      # Windows says what the tool is doing
    attempt: int = 1            # tries so far while the iPhone didn't answer


def backup_folders(udid: str, roots) -> list[Path]:
    """Where this phone's backup is (or will be): an existing folder first."""
    folders = [Path(r) / udid for r in roots]
    return sorted(folders, key=lambda f: not f.is_dir())


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _median(values, default=None):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else default


class BackupWatch:
    """Follows one running backup: which stage it's in, how many files the
    iPhone has sent, and how long is probably left."""

    def __init__(self, folders, started: float | None = None,
                 history=()):
        self.folders = [Path(f) for f in folders]
        self.started = time.time() if started is None else started
        self.history = [h for h in history if h.get("copy_s") is not None]
        self.prep_at: float | None = None
        self.copy_at: float | None = None
        self.finish_at: float | None = None
        self.io_known = False
        self.files = self.bytes = 0
        self._dirs: dict[str, tuple] = {}
        self._saw_snapshot = False

    def _folder(self) -> Path | None:
        return next((f for f in self.folders if f.is_dir()), None)

    def _count(self, snap: Path) -> None:
        """Files written into Snapshot since this backup started, and their
        size. A subfolder is listed again only when its own time changed.
        Files a stopped backup left behind are older, so they don't count."""
        since = self.started - 2
        files = size = 0
        try:
            entries = list(os.scandir(snap))
        except OSError:
            return
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
                if e.is_dir(follow_symlinks=False):
                    cached = self._dirs.get(e.name)
                    if cached is None or cached[0] != st.st_mtime:
                        n = b = 0
                        for x in os.scandir(e.path):
                            xs = x.stat(follow_symlinks=False)
                            if x.is_file(follow_symlinks=False) and \
                                    xs.st_mtime >= since:
                                n += 1
                                b += xs.st_size
                        cached = (st.st_mtime, n, b)
                        self._dirs[e.name] = cached
                    files += cached[1]
                    size += cached[2]
                elif e.is_file(follow_symlinks=False) and st.st_mtime >= since:
                    files += 1
                    size += st.st_size
            except OSError:
                continue
        # Moving the snapshot into place empties it: keep the most seen.
        self.files, self.bytes = max(self.files, files), max(self.bytes, size)

    def check(self, now: float | None = None,
              io: tuple[int, int] | None = None) -> BackupProgress:
        """Where the backup is. `io` is what the tool has read and exchanged
        so far (BackupRun.io), when Windows says."""
        now = time.time() if now is None else now
        if io is not None:
            self.io_known = True
            if self.prep_at is None and max(io) >= TALKING:
                self.prep_at = now
        folder = self._folder()
        if folder is not None:
            since = self.started - 2
            snap = folder / "Snapshot"
            if self.copy_at is None:
                marks = [m for m in (_mtime(folder / "Status.plist"),
                                     _mtime(snap)) if m and m >= since]
                if marks:
                    self.copy_at = max(min(marks), self.started)
            if self.copy_at is not None:
                present = snap.is_dir()
                if present:
                    self._saw_snapshot = True
                    self._count(snap)
                if self.finish_at is None:
                    marks = [m for m in (
                        _mtime(folder / "Status.plist.upload"),
                        _mtime(folder / "Manifest.db"))
                        if m and m >= self.copy_at]
                    if self._saw_snapshot and not present:
                        marks.append(now)
                    if marks:
                        self.finish_at = max(min(marks), self.copy_at)
        p = BackupProgress(elapsed=int(now - self.started), files=self.files,
                           bytes=self.bytes, io_known=self.io_known)
        for stage, at in ((FINISHING, self.finish_at),
                          (COPYING, self.copy_at), (PREPARING, self.prep_at)):
            if at is not None:
                p.stage, p.stage_elapsed = stage, int(now - at)
                break
        else:
            p.stage_elapsed = p.elapsed
        self._estimate(p)
        return p

    def _estimate(self, p: BackupProgress) -> None:
        """Time left after the passcode: the medians of this phone's earlier
        backups, with what has really happened in place of finished stages.
        Older records have no separate preparing time: their wait (passcode
        and preparing) stands in for it, a little long."""
        if p.stage == WAITING or not self.history:
            return
        prep = _median(h.get("prep_s") if h.get("prep_s") is not None
                       else h.get("wait_s") for h in self.history)
        copy = _median(h.get("copy_s") for h in self.history)
        finish = _median((h.get("finish_s") or DEFAULT_FINISH)
                         for h in self.history)
        if prep is None or copy is None:
            return
        if p.stage == PREPARING:
            done, total, usual = p.stage_elapsed, prep + copy + finish, prep
        else:
            prepped = self.copy_at - self.prep_at if self.prep_at else prep
            if p.stage == COPYING:
                done = prepped + p.stage_elapsed
                total, usual = prepped + copy + finish, copy
            else:
                copied = self.finish_at - self.copy_at
                done = prepped + copied + p.stage_elapsed
                total, usual = prepped + copied + finish, finish
        p.over = p.stage_elapsed > usual
        p.fraction = min(max(done / total, 0.0), 0.95) if total else None
        if not p.over:
            p.eta = max(int(round(total - done)), 1)

    def timings(self, ended: float | None = None) -> dict | None:
        """This backup's stages in seconds, for the history; None when it
        never got to copying (nothing to learn from)."""
        if self.copy_at is None:
            return None
        ended = time.time() if ended is None else ended
        finish_at = self.finish_at or ended
        prep = self.prep_at
        return {"date": datetime.datetime.now(datetime.timezone.utc)
                .isoformat(timespec="seconds"),
                "passcode_s": round(prep - self.started) if prep else None,
                "prep_s": round(self.copy_at - prep) if prep else None,
                "wait_s": round(self.copy_at - self.started),
                "copy_s": round(finish_at - self.copy_at),
                "finish_s": round(ended - finish_at),
                "files": self.files, "bytes": self.bytes}


def backup_history(work_dir: Path, udid: str) -> list[dict]:
    """This phone's recorded backups, oldest first."""
    try:
        data = json.loads((Path(work_dir) / HISTORY_FILE).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return []
    runs = data.get(udid.replace("-", "").upper()) if isinstance(data, dict) \
        else None
    return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) \
        else []


def _replace(tmp: Path, path: Path, tries: int = 6) -> None:
    """os.replace, tried again for a moment: on a PC whose antivirus looks at
    every new file, a file written a moment ago can't always be renamed yet
    (seen 2026-11-10, about one time in five)."""
    for i in range(tries):
        try:
            os.replace(tmp, path)
            return
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(0.1 * (i + 1))


def record_backup(work_dir: Path, udid: str, timing: dict | None) -> None:
    """Remember one finished backup's stages (the last HISTORY_KEEP)."""
    if not timing:
        return
    path = Path(work_dir) / HISTORY_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    key = udid.replace("-", "").upper()
    runs = [r for r in data.get(key, []) if isinstance(r, dict)]
    data[key] = (runs + [timing])[-HISTORY_KEEP:]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        _replace(tmp, path)
    except OSError:
        pass


# What Apple's tool logs. It prints nothing, but DeviceLink keeps its errors
# in a log in Apple's settings folder, e.g. on 2026-10-22 when the iPhone was
# unplugged mid-copy:
#   2026-10-22 15:09:20.428|AppleMobileBackup.exe|58616:13903448|
#     socketstreamhandler.c:_SocketLogCallback| ERROR: SocketRecv (data):
#     return of 0 bytes
_LOG_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+\|AppleMobileBackup\.exe\|"
    r"[^|]*\|[^|]*\|\s*ERROR:\s*(.*)$")
_DROPPED = ("return of 0 bytes", "broken pipe", "lost connection")
# 2026-11-03, about 20 failures in five seconds each:
#   devicelinklistener.c:DLDeviceListenerCreateWithCallbacks| ERROR: Can't
#     listen for mobile devices, error -402653085: kAMDMuxCreateListenerError
# Apple's device process wasn't running. Once it was, the next backup worked.
_NO_SERVICE = "kamdmuxcreatelistenererror"


def apple_log_folder(tool: BackupTool) -> Path:
    """DeviceLink's log folder for this tool: inside the Store package's
    redirected AppData for Apple Devices, roaming AppData for iTunes."""
    if tool.package_family:
        base = Path(os.environ.get("LOCALAPPDATA", ""), "Packages",
                    tool.package_family, "LocalCache", "Roaming")
    else:
        base = Path(os.environ.get("APPDATA", ""))
    return base / "Apple Computer" / "Logs" / "DeviceLink"


def apple_log_errors(folder: Path, since: datetime.datetime) -> list[str]:
    """The errors Apple's backup tool logged at or after `since` (local
    time, as the log writes it). Read only from the end of each log."""
    found = []
    try:
        logs = sorted(Path(folder).glob("AppleMobileBackup.exe.*.log"))
    except OSError:
        return found
    for path in logs:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(f.tell() - 65536, 0))
                text = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = _LOG_LINE.match(line.strip())
            if not m:
                continue
            try:
                when = datetime.datetime.strptime(m.group(1),
                                                  "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if when >= since:
                found.append(m.group(2).strip())
    return found


BUSY, UNREACHABLE, REFUSED, DROPPED, NO_SERVICE, GONE, SILENT, OTHER = (
    "busy", "unreachable", "refused", "dropped", "no-service", "gone",
    "silent", "other")


def failure_kind(code: int, output: str, logged=()) -> str:
    """Why the tool failed, from what it printed and the errors it logged."""
    low = output.strip().lower()
    logs = " ".join(logged).lower()
    if "another instance" in low:
        return BUSY
    if any(s in low for s in ("no suitable attached device",
                              "could not connect", "not connected",
                              "no device", "unable to find")):
        return UNREACHABLE
    if "refused" in low or "passcode" in low:
        return REFUSED
    if _NO_SERVICE in logs:
        return NO_SERVICE
    if any(s in logs for s in _DROPPED):
        return DROPPED
    if code == VANISHED:
        return GONE
    return OTHER if low else SILENT


def explain_failure(code: int, output: str, logged=(),
                    answered: bool = True) -> str:
    """What to tell the user when the tool failed. `answered` is False when
    it gave up early, before the iPhone had said yes."""
    kind = failure_kind(code, output, logged)
    if kind == BUSY:
        return ("Apple Devices is already syncing or backing up this iPhone. "
                "Try again when it's done.")
    if kind == UNREACHABLE:
        return ("Couldn't reach your iPhone. Connect it with its cable, "
                "unlock it, and try again.")
    if kind == REFUSED:
        return ("Your iPhone didn't allow the backup. Unlock it, enter its "
                "passcode when it asks, and try again.")
    if kind == NO_SERVICE:
        return ("Apple's software on this PC couldn't connect to iPhones. "
                "Open Apple Devices once, wait for your iPhone to show up "
                "there, then back up again.")
    if kind == DROPPED:
        return ("The connection to your iPhone dropped during the backup: it "
                "was unplugged, or the cable lost contact. Plug it back in, "
                "keep it connected until the backup is done, and try again.")
    if kind == GONE:
        return ("Apple's backup tool stopped before the backup was done. "
                "Keep your iPhone plugged in and back up again to finish it.")
    if kind == SILENT and not answered:
        return ("Your iPhone didn't answer. Unlock it, tap Trust if it asks, "
                "keep it plugged in, and back up again.")
    last = next((line.strip() for line in reversed(output.splitlines())
                 if line.strip()), "")
    if last:
        return f"The iPhone backup didn't finish: {last}"
    # Apple's tool quit and said nothing. On 2026-11-10 that was antivirus
    # (antivirus) getting in the way of the files it had just written.
    return (f"The iPhone backup didn't finish (code {code}). Back up again. "
            "If it keeps happening, this PC's antivirus may be stopping "
            "Apple's backup program: ask for the iPhone backup folder "
            f"({ANTIVIRUS_FOLDER}) and {TOOL_NAME} to be excluded.")


def backup_roots_for(tool: BackupTool) -> list[Path]:
    """The MobileSync backup folders this tool may write to, its own first:
    Apple Devices (Store) uses the profile's, desktop iTunes AppData's."""
    roots = []
    for var, parts in (("USERPROFILE", ("Apple", "MobileSync", "Backup")),
                       ("APPDATA", ("Apple Computer", "MobileSync",
                                    "Backup"))):
        base = os.environ.get(var)
        if base:
            roots.append(Path(base, *parts))
    return roots if tool.package_family else roots[::-1]


class _Unanswered(DeviceBackupError):
    """The tool gave up before the iPhone said yes: worth another try."""

    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.kind = kind


def _nothing_backed_up(watch: "BackupWatch") -> bool:
    """The tool said it succeeded, but this phone's backup folder is there
    and wasn't touched (2026-11-03 14:16: "ok" in 4 seconds)."""
    folder = watch._folder()
    if folder is None or watch.copy_at is not None:
        return False
    since = watch.started - 2
    return not any((_mtime(folder / name) or 0) >= since for name in (
        "Status.plist", "Manifest.db", "Manifest.plist", "Snapshot"))


def _folder_state(watch: "BackupWatch") -> str:
    """Which of the backup's marker files are there and how old, for the
    log. Listed, never opened."""
    folder = watch._folder()
    if folder is None:
        return "none"
    now = time.time()
    found = []
    for name in ("Status.plist", "Status.plist.upload", "Snapshot",
                 "Manifest.db"):
        m = _mtime(folder / name)
        if m is not None:
            found.append(f"{name} {int(now - m)} s old")
    return ", ".join(found) or "empty"


def _one_try(tool, udid, work_dir, folders, progress, cancelled, poll_every,
             log_folder, attempt) -> dict:
    run = BackupRun(tool, udid, work_dir)
    watch = BackupWatch(folders, history=backup_history(work_dir, udid))
    began = datetime.datetime.now() - datetime.timedelta(seconds=2)
    run.start()
    stage = None
    p = BackupProgress()
    while True:
        code = run.poll()
        if code is not None:
            break
        if cancelled and cancelled():
            run.cancel()
            deadline = time.monotonic() + 30
            while run.poll() is None and time.monotonic() < deadline:
                time.sleep(0.5)
            raise BackupCancelled("The backup was stopped.")
        p = watch.check(io=run.io())
        p.attempt = attempt
        if p.stage != stage:
            stage = p.stage
            log.info("backup try %d: %s after %d s", attempt, stage,
                     p.elapsed)
        if progress:
            progress(p)
        time.sleep(poll_every)
    seconds = int(time.monotonic() - run.started_at)
    last_io = p.io_known
    p = watch.check()
    logged = apple_log_errors(log_folder or apple_log_folder(tool), began)
    # The tool prints and logs nothing for some failures (2026-11-10: code 1
    # as copying began), so what the app saw is all there is to go on.
    log.info("backup try %d ended: code %s after %d s, at %s, %d files "
             "(%d bytes), counters %s, printed %r, Apple logged %r, "
             "folder %s", attempt, code, seconds, p.stage, p.files, p.bytes,
             "seen" if last_io else "not seen", run.output()[-400:],
             logged[-5:], _folder_state(watch))
    if code == 0 and (_NO_SERVICE in " ".join(logged).lower()
                      or _nothing_backed_up(watch)):
        code = 1                    # it said yes and backed nothing up
    if code != 0:
        kind = failure_kind(code, run.output(), logged)
        unanswered = watch.prep_at is None and watch.copy_at is None \
            and seconds < QUICK
        message = explain_failure(code, run.output(), logged,
                                  answered=not unanswered)
        if unanswered and kind in (NO_SERVICE, SILENT, UNREACHABLE):
            raise _Unanswered(message, kind)
        raise DeviceBackupError(message)
    timing = watch.timings()
    record_backup(work_dir, udid, timing)
    return {"udid": udid, "seconds": seconds, "timing": timing,
            "attempts": attempt}


def run_backup(tool: BackupTool, udid: str, work_dir: Path, progress=None,
               cancelled=None, poll_every: float = 2.0, roots=None,
               log_folder=None, attempts: int = ATTEMPTS,
               retry_wait: float = RETRY_WAIT) -> dict:
    """Back up one iPhone and wait for it. `progress` gets a BackupProgress
    every poll; `cancelled()` is checked between polls. A finished backup's
    stages are added to this phone's history. Raises DeviceBackupError
    (BackupCancelled when stopped).

    Apple's device process is started first when it isn't running. A try
    that ends within QUICK seconds without the iPhone having answered (the
    phone locked, not trusted yet, only just plugged in) is repeated, up to
    `attempts` in all, as long as the phone is still plugged in."""
    folders = backup_folders(udid, backup_roots_for(tool) if roots is None
                             else roots)
    started = time.monotonic()
    attempt = 1
    while True:
        up = start_device_process(tool)
        try:
            result = _one_try(tool, udid, work_dir, folders, progress,
                              cancelled, poll_every, log_folder, attempt)
            result["seconds"] = int(time.monotonic() - started)
            return result
        except _Unanswered as e:
            plugged = any(same_device(udid, u) for u in connected_iphones())
            if e.kind == NO_SERVICE and not up:
                raise DeviceBackupError(str(e)) from None
            if not plugged and e.kind != NO_SERVICE:
                raise DeviceBackupError(
                    "Your iPhone isn't plugged in. Connect it with its "
                    "cable, unlock it, and back up again.") from None
            if attempt >= attempts or not plugged:
                raise DeviceBackupError(str(e)) from None
        attempt += 1
        deadline = time.monotonic() + retry_wait
        while True:
            if cancelled and cancelled():
                raise BackupCancelled("The backup was stopped.")
            if progress:
                progress(BackupProgress(attempt=attempt))
            if time.monotonic() >= deadline:
                break
            time.sleep(min(0.5, retry_wait))


def describe(p: BackupProgress) -> tuple[str, str]:
    """The stage and the detail line for a backup in progress, in words."""
    if p.stage == WAITING and p.attempt > 1 and p.elapsed < 20:
        return ("Waiting for your iPhone",
                "It hasn't answered yet. Unlock it, and tap Trust if it "
                f"asks. Trying again ({p.attempt} of {ATTEMPTS})…")
    if p.stage == WAITING:
        if not p.io_known:          # waiting and preparing look the same
            return ("Waiting for your iPhone",
                    "Unlock it and enter its passcode if it asks. It then "
                    "gets the backup ready, which can take a few minutes.")
        return ("Waiting for your passcode",
                "Unlock your iPhone and enter its passcode when it asks.")
    if p.stage == PREPARING:
        stage = "Your iPhone is preparing the backup"
        detail = ("It's working out what changed. Keep it plugged in; you "
                  "can put it down")
    else:
        copied = (f"{p.files:,} file{'' if p.files == 1 else 's'}, "
                  f"{_size(p.bytes)}")
        if p.stage == COPYING:
            stage, detail = "Copying from your iPhone", f"{copied} so far"
        else:
            stage, detail = "Finishing the backup", f"{copied} copied"
    if p.over:
        detail += " · taking longer than your last backups"
    elif p.eta is not None:
        detail += f" · {_left(p.eta)}"
    elif p.fraction is None and p.stage in (PREPARING, COPYING):
        detail += " · the time left shows once this PC has timed a backup"
    return stage, detail


def _size(n: int) -> str:
    if n < 1_000_000:
        return f"{max(n, 0) / 1000:.0f} KB"
    if n < 1_000_000_000:
        return f"{n / 1_000_000:.0f} MB"
    return f"{n / 1_000_000_000:.1f} GB"


def _left(seconds: int) -> str:
    if seconds < 60:
        return "less than a minute left"
    minutes = round(seconds / 60)
    return f"about {minutes} minute{'' if minutes == 1 else 's'} left"
