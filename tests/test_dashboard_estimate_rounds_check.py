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


def _count(seconds: float, label: str = "public.price_bars") -> str:
    return (
        f"lake-dashboard: {label}: compressed rows of 791 compressed table(s) counted in "
        f"{seconds:.1f} s, try 1 of 2"
    )


CANCELLED = (
    "lake-dashboard: public.price_bars: compressed rows of 791 compressed table(s) not "
    "counted after 30.0 s, try 1 of 2: OperationalError: canceling statement due to "
    "statement timeout"
)
REFUSED = (
    "lake-dashboard: public.price_bars: compressed rows of 791 compressed table(s) not "
    "counted after 0.0 s, try 1 of 2: OperationalError: connection refused"
)


def test_a_run_of_quiet_counts_has_none_under_load():
    """The run the checker failed: the page read woke it, and no round met any load."""
    log = "\n".join([STARTED, _count(4.3), _count(1.0), '127.0.0.1 "GET / HTTP/1.1" 200 -'])
    assert der.loaded_counts(log) == 0


def test_a_slow_count_and_a_cancelled_one_are_under_load():
    """18.8 s and 25.1 s: psql's sum inside the hourly scoring job on 2026-12-20."""
    log = "\n".join([STARTED, _count(18.8), _count(25.1), CANCELLED, _count(1.0)])
    assert der.loaded_counts(log) == 3


def test_the_threshold_sits_between_a_cold_read_and_a_loaded_one():
    assert 4.3 < der.LOADED_S < 18.8
    assert der.loaded_counts("\n".join([STARTED, _count(der.LOADED_S)])) == 1


def test_a_refused_count_is_not_load():
    assert der.loaded_counts("\n".join([STARTED, REFUSED])) == 0


def test_only_price_bars_counts_are_read():
    log = "\n".join([STARTED, _count(30.0, "public.option_quotes")])
    assert der.loaded_counts(log) == 0


def test_loaded_counts_also_refuse_a_log_that_is_not_the_dashboards():
    with pytest.raises(SystemExit):
        der.loaded_counts(_count(20.0))


def test_the_check_waits_for_a_loaded_count_and_bounds_it_from_below():
    toml = tomllib.loads(_PATH.with_name("dashboard-rows-under-load.toml").read_text("utf-8"))
    assert toml["case"] == "loaded_counts"
    assert toml["measure"]["loaded_counts"] == {"min": 1}
    assert toml["measure"]["estimate_rounds"] == {"max": 0}
    assert toml["measure"]["rows_error_pct"] == {"max": 10}


def test_main_prints_every_measure(monkeypatch, tmp_path, capsys):
    log = tmp_path / "data-lake.log"
    log.write_text("\n".join([STARTED, _count(25.1), FELL_BACK]), encoding="utf-8")
    monkeypatch.setattr(der.page, "read_page", lambda url, wait: ["cells"])
    monkeypatch.setattr(der.page, "shown", lambda cells: (6_537_115, None))
    monkeypatch.setattr(der.page, "database_url", lambda env: "postgresql://")
    monkeypatch.setattr(der.page, "read_truth", lambda url: (6_537_115, None))
    monkeypatch.setattr(der.page, "measure", lambda *args: {"rows_error_pct": 0})
    assert der.main(["--log", str(log), "--env", str(tmp_path / ".env")]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["estimate_rounds = 1", "loaded_counts = 1", "rows_error_pct = 0"]


def test_the_runner_waits_longer_than_the_check_waits_for_a_survey():
    toml = tomllib.loads(_PATH.with_name("dashboard-rows-under-load.toml").read_text("utf-8"))
    assert toml["timeout"] >= der.page.WAIT_S + 120
