"""Tests for `checks/shutdown_delays.py`, the measurement behind the weed-shutdown check."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

_PATH = Path(__file__).resolve().parent.parent / "checks" / "shutdown_delays.py"
_spec = importlib.util.spec_from_file_location("shutdown_delays", _PATH)
assert _spec and _spec.loader
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)

SINCE = datetime(2026, 12, 17, tzinfo=UTC)
WEED = r"Process C:\Users\x\AppData\Local\seaweedfs\4.48\weed.exe is delaying system shutdown after 5000 milliseconds."
STEAM = r"Process C:\Program Files (x86)\Steam\steamwebhelper.exe is delaying system shutdown after 5000 milliseconds."


def _shutdown(t: str) -> dict:
    return {"t": t, "provider": "User32", "id": 1074, "message": "initiated the restart"}


def _delay(t: str, message: str) -> dict:
    return {"t": t, "provider": "Microsoft-Windows-winsrvext", "id": 100, "message": message}


def test_a_shutdown_weed_held_up_counts_as_delayed():
    events = [_shutdown("2026-12-17T23:19:45+00:00"), _delay("2026-12-17T23:19:57+00:00", WEED)]
    assert sd.count(events, SINCE) == (1, 1)


def test_another_program_delaying_does_not_count_against_weed():
    events = [_shutdown("2026-12-17T23:19:45+00:00"), _delay("2026-12-17T23:19:51+00:00", STEAM)]
    assert sd.count(events, SINCE) == (1, 0)


def test_events_before_the_deploy_are_ignored():
    """The two reported shutdowns predate the fix and must not keep the check red."""
    events = [_shutdown("2026-12-16T23:19:45+00:00"), _delay("2026-12-16T23:19:57+00:00", WEED)]
    assert sd.count(events, SINCE) == (0, 0)


def test_a_weed_delay_outside_the_window_belongs_to_no_shutdown():
    events = [_shutdown("2026-12-17T10:00:00+00:00"), _delay("2026-12-17T10:30:00+00:00", WEED)]
    assert sd.count(events, SINCE) == (1, 0)


def test_the_delays_are_read_under_the_name_windows_gives_their_provider():
    """Plain `winsrvext` on the owner's PC: only the full name was let through, so no delay
    was ever seen."""
    assert "'winsrvext'" in sd.QUERY
    assert "Id=1074,100,101" in sd.QUERY


def test_a_longer_delay_counts_too():
    held = _delay("2026-12-17T23:19:57+00:00", WEED.replace("5000", "10016")) | {"id": 101}
    assert sd.count([_shutdown("2026-12-17T23:19:45+00:00"), held], SINCE) == (1, 1)


def test_no_events_is_no_shutdown():
    assert sd.count([], SINCE) == (0, 0)
