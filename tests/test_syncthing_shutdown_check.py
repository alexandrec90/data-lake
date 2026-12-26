"""Tests for `checks/syncthing_shutdown.py`, the measurement behind the syncthing-shutdown check."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "checks" / "syncthing_shutdown.py"
_spec = importlib.util.spec_from_file_location("syncthing_shutdown", _PATH)
assert _spec and _spec.loader
ss = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ss)

START = datetime(2026, 12, 26, 5, 0, 0, tzinfo=UTC)
ASKED = "the session is ending: asking Syncthing to exit"


def _event(seconds: float, id_: int, message: str = "") -> dict:
    provider = "User32" if id_ == 1074 else "Microsoft-Windows-winsrvext"
    when = (START + timedelta(seconds=seconds)).isoformat()
    return {"t": when, "provider": provider, "id": id_, "message": message}


def _log(*lines: tuple[float, str]) -> list[tuple[datetime, str]]:
    """Lines as the supervisor writes them: local time, whole seconds."""
    return ss.read_log(
        "\n".join(
            f"{(START + timedelta(seconds=s)).astimezone():%Y-%m-%d %H:%M:%S} {text}"
            for s, text in lines
        )
    )


def test_two_events_of_one_shutdown_count_once_and_older_ones_not_at_all():
    events = [_event(-500, 1074), _event(0, 1074), _event(3, 1074), _event(900, 1074)]
    assert ss.shutdowns(events, START) == [START, START + timedelta(seconds=900)]


def test_only_syncthing_named_during_the_shutdown_is_a_delay():
    named = r"Process C:\x\syncthing.exe is delaying system shutdown after 5000 milliseconds."
    assert ss.delayed(START, [_event(6, 100, named)])
    assert not ss.delayed(START, [_event(6, 100, named.replace("syncthing", "steam"))])
    assert not ss.delayed(START, [_event(900, 100, named)])


@pytest.mark.parametrize("gone", ["Syncthing exited", "still running after 3 s: ending it"])
def test_syncthing_gone_by_itself_or_ended_is_in_time(gone):
    assert ss.ended_in_time(START, _log((1, ASKED), (4, gone)))


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [(1, ASKED)],
        [(1, ASKED), (9, "Syncthing exited")],
        [(-300, ASKED), (-299, "Syncthing exited")],
    ],
    ids=["never told", "never gone", "too late", "an earlier rehearsal"],
)
def test_a_shutdown_without_a_timely_end_is_counted(lines):
    assert not ss.ended_in_time(START, _log(*lines))


def test_an_undated_line_is_skipped():
    assert ss.read_log("Traceback\n") == []


def test_main_prints_each_measure(tmp_path, monkeypatch, capsys):
    (tmp_path / "archive-sync.py").write_text("", encoding="utf-8")
    later = datetime.now(UTC) + timedelta(seconds=60)
    event = {"t": later.isoformat(), "provider": "User32", "id": 1074, "message": ""}
    monkeypatch.setattr(ss.shutdown_delays, "read_events", lambda: [event])
    assert ss.main([str(tmp_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "shutdowns = 1",
        "syncthing_delays = 0",
        "not_ended_in_time = 1",
    ]
