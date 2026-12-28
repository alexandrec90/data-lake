"""Tests for `checks/weed_shutdown.py`, the measurement behind the weed-shutdown check."""

from __future__ import annotations

import importlib.util
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "checks" / "weed_shutdown.py"
_spec = importlib.util.spec_from_file_location("weed_shutdown", _PATH)
assert _spec and _spec.loader
ws = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ws)

START = datetime(2026, 12, 25, 5, 58, 1, tzinfo=UTC)
LONG_AGO = START - timedelta(days=20)
INSTALLED = {"weed.exe": LONG_AGO, "pythonw.exe": LONG_AGO, "syncthing.exe": LONG_AGO, "": LONG_AGO}


def _event(seconds: float, id_: int, message: str = "") -> dict:
    provider = "User32" if id_ == 1074 else "winsrvext"
    when = (START + timedelta(seconds=seconds)).isoformat()
    return {"t": when, "provider": provider, "id": id_, "message": message}


def _held_by(program: str, seconds: float = 10) -> dict:
    said = rf"Process C:\x\{program} is delaying system shutdown after 5000 milliseconds."
    return _event(seconds, 100, said)


def _report(*events: dict, seen: float | None = -600, installed: dict = INSTALLED) -> dict:
    at = [] if seen is None else [(START + timedelta(seconds=seen)).isoformat()]
    record = {"events": list(events), "weed_seen": at, "hours_unread": 0}
    return dict(row.split(" = ") for row in ws.report(record, installed))


def test_a_clean_shutdown_with_weed_running_is_the_case():
    found = _report(_event(0, 1074))
    assert (found["shutdowns"], found["programs_in_the_way"]) == ("1", "0")


@pytest.mark.parametrize("seen", [None, 30, -6 * 3600])
def test_a_shutdown_weed_was_not_seen_running_before_tests_nothing(seen):
    found = _report(_event(0, 1074), seen=seen)
    assert (found["shutdowns"], found["shutdowns_without_weed"]) == ("0", "1")


@pytest.mark.parametrize("program", ["weed.exe", "pythonw.exe"])
def test_the_storage_nodes_own_programs_are_weeds_delays(program):
    found = _report(_event(0, 1074), _held_by(program))
    assert (found["weed_delays"], found["programs_in_the_way"]) == ("1", "1")


def test_any_other_program_is_red_too():
    """Windows named syncthing.exe on 2026-12-25, and the check called that shutdown clean."""
    found = _report(_event(0, 1074), _held_by("syncthing.exe"))
    assert (found["weed_delays"], found["programs_in_the_way"]) == ("0", "1")
    assert found["delayed_by"] == "syncthing.exe"


def test_one_only_the_application_log_names_counts():
    refused = "The following application attempted to veto the shutdown: weed.exe."
    assert _report(_event(0, 1074), _event(5, 10001, refused))["weed_delays"] == "1"


def test_a_delay_with_no_start_on_record_counts():
    assert _report(_held_by("weed.exe"), _held_by("weed.exe", 15))["weed_delays"] == "1"
    late = _held_by("weed.exe", 900)
    assert _report(_event(0, 1074), late)["weed_delays"] == "1"


def test_a_delay_is_history_only_once_what_ends_that_program_is_installed_again():
    events = [_event(0, 1074), _held_by("weed.exe"), _held_by("syncthing.exe")]
    after = START + timedelta(hours=1)
    found = _report(*events, installed=INSTALLED | {"syncthing.exe": after, "": after})
    assert found["delayed_by"] == "weed.exe"


def test_the_record_keeps_what_windows_log_has_lost():
    now = START + timedelta(hours=1)
    old = _held_by("weed.exe")
    first = ws.merge({}, [_event(0, 1074), old], "", True, now)
    later = now + timedelta(days=5)
    record = ws.merge(first, [_event(9000, 1074)], now.isoformat(), False, later)
    assert old in record["events"] and len(record["events"]) == 3
    assert record["weed_seen"] == [now.isoformat()]
    assert record["hours_unread"] == 0
    assert ws.merge(record, [_event(9000, 1074)], "", False, later)["events"] == record["events"]


def test_events_windows_lost_before_they_were_read_are_said():
    now = START + timedelta(days=9)
    first = ws.merge({}, [], "", False, START)
    record = ws.merge(first, [], (START + timedelta(hours=30)).isoformat(), False, now)
    assert record["hours_unread"] == 30


def test_what_is_older_than_the_record_keeps_goes():
    now = START + ws.KEPT + timedelta(days=1)
    record = ws.merge({"weed_seen": [START.isoformat()]}, [_event(0, 1074)], "", False, now)
    assert record["events"] == [] and record["weed_seen"] == []


def test_a_reading_is_written_whole_and_printed(tmp_path, monkeypatch, capsys):
    files = [tmp_path / name for name in ("storage-node.py", "archive-sync.py", "TvShell.exe")]
    for file in files:
        file.write_text("", encoding="utf-8")
        os.utime(file, (LONG_AGO.timestamp(),) * 2)
    now = datetime.now(tz=UTC)
    monkeypatch.setattr(ws.shutdown_delays, "read_events", lambda: [])
    monkeypatch.setattr(ws.shutdown_delays, "oldest_event", lambda: now.isoformat())
    monkeypatch.setattr(ws, "weed_running", lambda: True)
    argv = [str(tmp_path), "--supervisor", str(files[1]), "--helper", str(files[2])]
    assert ws.main(argv) == 0 and ws.main(argv) == 0
    record = ws.read_record(tmp_path / "logs" / "shutdown-record.json")
    assert len(record["weed_seen"]) == 2
    assert os.listdir(tmp_path / "logs") == ["shutdown-record.json"]
    assert "shutdowns = 0" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("said", "running"),
    [('"weed.exe","1","Console","1","1 K"\r\n', True), ("INFO: No tasks are running", False)],
)
def test_weed_is_looked_for_by_its_image(monkeypatch, said, running):
    done = ws.subprocess.CompletedProcess([], 0, said, "")
    monkeypatch.setattr(ws.subprocess, "run", lambda *_a, **_k: done)
    assert ws.weed_running() is running
