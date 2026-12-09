"""The daily task (scheduler.py): registered from XML so it runs on battery
and catches up after a missed start, and its real outcome is surfaced. A
deleted program (antivirus) or a failing sync used to fail silently for
weeks."""

import subprocess
import sys
import uuid

import pytest

from whatsapp_recall import scheduler
from whatsapp_recall.scheduler import (
    ScheduleError,
    describe_result,
    read_daily_status,
    schedule_info,
    task_xml,
    write_daily_status,
)


def test_task_xml_settings_and_escaping():
    xml = task_xml(r"C:\Apps & Co\whatsapp-recall.exe",
                   'daily --backup "C:\\B" --user dana', "07:05")
    assert "<DisallowStartIfOnBatteries>false" in xml
    assert "<StopIfGoingOnBatteries>false" in xml
    assert "<StartWhenAvailable>true" in xml
    assert "<LogonType>InteractiveToken" in xml
    assert "T07:05:00</StartBoundary>" in xml
    assert r"C:\Apps &amp; Co\whatsapp-recall.exe" in xml
    assert "&quot;" not in xml or "--user dana" in xml


@pytest.mark.parametrize("bad", ["25:00", "7", "ab:cd", "12:60"])
def test_task_xml_rejects_bad_times(bad):
    with pytest.raises(ScheduleError):
        task_xml("x.exe", "", bad)


def test_describe_result():
    assert describe_result(0) == "succeeded"
    assert "has not run" in describe_result(0x41303)
    assert "program file is missing" in describe_result(-2147024894)
    assert describe_result(0x12345).startswith("failed (code 0x00012345")


def _fake_query(monkeypatch, row, command):
    line = ",".join('"' + c.replace('"', '""') + '"' for c in row) + "\n"
    xml =("<?xml version=\"1.0\"?><Task><Actions><Exec>"
           f"<Command>{command}</Command><Arguments>daily</Arguments>"
           "</Exec></Actions></Task>")

    def fake(*args):
        out = xml if "/XML" in args else line
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
    monkeypatch.setattr(scheduler, "_schtasks", fake)


def test_schedule_info_spots_a_deleted_program(monkeypatch, tmp_path):
    # A path with a space, like the real install dir "WhatsApp Recall".
    gone = tmp_path / "WhatsApp Recall" / "whatsapp-recall.exe"
    _fake_query(monkeypatch, [
        "PC", r"\whatsapp-recall-daily-dana", "10/7/2026 9:00:00 PM",
        "Ready", "Interactive only", "10/6/2026 9:00:00 PM", "-2147024894",
        "dana", f"{gone} daily --backup C:\\B --user dana"], str(gone))
    info = schedule_info("dana")
    assert info["program"] == str(gone)
    assert info["program_exists"] is False
    assert info["last_result"] == -2147024894
    assert "missing" in info["last_result_text"]


def test_schedule_info_program_with_space_that_exists(monkeypatch, tmp_path):
    here = tmp_path / "WhatsApp Recall" / "whatsapp-recall.exe"
    here.parent.mkdir()
    here.write_bytes(b"MZ")
    _fake_query(monkeypatch, [
        "PC", r"\whatsapp-recall-daily-dana", "10/7/2026 9:00:00 PM",
        "Ready", "Interactive only", "N/A", "267011", "dana",
        f"{here} daily"], str(here).replace("&", "&amp;"))
    info = schedule_info("dana")
    assert info["program_exists"] is True
    assert "has not run" in info["last_result_text"]


def test_schedule_info_when_absent(monkeypatch):
    monkeypatch.setattr(
        scheduler, "_schtasks",
        lambda *a: subprocess.CompletedProcess(a, 1, stdout="",
                                               stderr="ERROR: not found"))
    assert schedule_info("nobody") is None


def test_daily_status_roundtrip(tmp_path):
    assert read_daily_status(tmp_path, "u") is None
    write_daily_status(tmp_path, "u", False, "no password saved")
    st = read_daily_status(tmp_path, "u")
    assert st["ok"] is False and st["message"] == "no password saved"
    assert st["finished_at"]


@pytest.mark.skipif(sys.platform != "win32", reason="Task Scheduler only")
def test_real_registration_roundtrip(monkeypatch, tmp_path):
    """Registers a uniquely named throwaway task with the real Task
    Scheduler, reads it back, deletes it."""
    user = "pytest_" + uuid.uuid4().hex[:8]
    monkeypatch.setattr(scheduler, "cli_exe",
                        lambda: __import__("pathlib").Path(sys.executable))
    try:
        scheduler.schedule_daily(user, str(tmp_path), "21:30")
        info = schedule_info(user)
        assert info is not None
        assert info["program_exists"] is True
        assert "has not run" in info["last_result_text"]
    finally:
        scheduler.unschedule(user)
    assert schedule_info(user) is None
