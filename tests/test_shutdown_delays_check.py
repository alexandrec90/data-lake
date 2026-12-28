"""Tests for `checks/shutdown_delays.py`, what the two shutdown checks read Windows' logs with."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "checks" / "shutdown_delays.py"
_spec = importlib.util.spec_from_file_location("shutdown_delays", _PATH)
assert _spec and _spec.loader
sd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sd)


def test_the_delays_are_read_under_the_name_windows_gives_their_provider():
    """Plain `winsrvext` on the owner's PC: only the full name was let through, so no delay
    was ever seen."""
    assert "'winsrvext'" in sd.QUERY
    assert "Id=1074,100,101" in sd.QUERY


@pytest.mark.parametrize(
    ("said", "read"), [("", []), ('{"id":1}', [{"id": 1}]), ('[{"id":1}]', [{"id": 1}])]
)
def test_powershell_prints_one_event_bare_and_none_as_nothing(monkeypatch, said, read):
    monkeypatch.setattr(sd, "_powershell", lambda command: said if command == sd.QUERY else "x")
    assert sd.read_events() == read
    assert sd.oldest_event() == "x"
