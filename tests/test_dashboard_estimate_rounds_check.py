"""Tests for `checks/dashboard_estimate_rounds.py`, the measurement behind the
dashboard-rows-under-load check."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "checks" / "dashboard_estimate_rounds.py"
_spec = importlib.util.spec_from_file_location("dashboard_estimate_rounds", _PATH)
assert _spec and _spec.loader
der = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(der)

STARTED = "lake dashboard on http://127.0.0.1:61198/ reading C:\\Users\\alexa\\vs-code"
# What the deployed dashboard printed for a cancelled round before 2026-12-20's fix.
FELL_BACK = (
    "lake-dashboard: compressed rows of 791 compressed table(s) not counted, showing "
    "TimescaleDB's estimate: OperationalError: canceling statement due to statement timeout"
)


def test_a_run_without_a_fallback_counts_none():
    log = "\n".join([STARTED, '127.0.0.1 "GET /db/ibkr_trader HTTP/1.1" 200 -'])
    assert der.estimate_rounds(log) == 0


def test_each_round_that_showed_the_estimate_counts():
    log = "\n".join([STARTED, FELL_BACK, '127.0.0.1 "GET / HTTP/1.1" 200 -', FELL_BACK])
    assert der.estimate_rounds(log) == 2


def test_a_log_that_is_not_the_dashboards_stops_rather_than_reading_zero():
    with pytest.raises(SystemExit):
        der.estimate_rounds("Downloading ruff (10.0MiB)\n")


def test_the_runner_waits_longer_than_the_check_waits_for_a_survey():
    toml = tomllib.loads(_PATH.with_name("dashboard-rows-under-load.toml").read_text("utf-8"))
    assert toml["timeout"] >= der.page.WAIT_S + 120
