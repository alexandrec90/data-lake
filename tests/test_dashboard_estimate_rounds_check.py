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
FELL_BACK = "lake-dashboard: public.price_bars: showing TimescaleDB's estimate"


def _log(*texts: str, day: int = 20) -> str:
    """The rounds log holding `texts`, a minute apart on one day of December 2026."""
    return "\n".join(
        f"2026-12-{day}T12:{minute:02}:00+00:00 {text}" for minute, text in enumerate(texts)
    )


def _loaded(*texts: str) -> int:
    return der.loaded_counts(der.rounds(_log(*texts)))


def test_a_run_without_a_fallback_counts_none():
    assert der.estimate_rounds(der.rounds(_log(STARTED, _count(1.0)))) == 0


def test_each_round_that_showed_the_estimate_counts():
    log = _log(STARTED, FELL_BACK, _count(1.0), FELL_BACK)
    assert der.estimate_rounds(der.rounds(log)) == 2


def test_a_log_that_is_not_the_dashboards_stops_rather_than_reading_zero():
    with pytest.raises(SystemExit):
        der.rounds("Downloading ruff (10.0MiB)\n" + _log(_count(20.0)))


def test_a_line_with_no_date_is_passed_over():
    assert der.rounds(f"noise\n{_log(STARTED)}\n\n")[0][1] == STARTED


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
    assert _loaded(STARTED, _count(4.3), _count(1.0)) == 0


def test_a_sum_that_was_counted_never_met_the_symptom():
    """18.8 s and 25.1 s (psql, 2026-12-20) and 38.1 s (the dashboard, 2026-12-27) were all
    counted, so they show no estimate with the defect unfixed either."""
    assert _loaded(STARTED, _count(18.8), _count(25.1), _count(38.1)) == 0


def test_each_try_cancelled_at_the_statement_timeout_counts():
    assert _loaded(STARTED, CANCELLED, _count(18.8), CANCELLED, _count(1.0)) == 2


@pytest.mark.parametrize("why", ["user request", "lock timeout"])
def test_a_sum_cancelled_for_another_reason_is_not_load(why):
    assert _loaded(STARTED, CANCELLED.replace("statement timeout", why)) == 0


def test_a_refused_count_is_not_load():
    assert _loaded(STARTED, REFUSED) == 0


def test_only_price_bars_counts_are_read():
    assert _loaded(STARTED, CANCELLED.replace("price_bars", "option_quotes")) == 0


def test_a_restart_loses_neither_count():
    """2026-12-27: a loaded round was gone once the check's own page read had woken the
    dashboard again."""
    lines = der.rounds(_log(STARTED, CANCELLED, FELL_BACK, STARTED, _count(1.0)))
    assert der.loaded_counts(lines) == 1
    assert der.estimate_rounds(lines) == 1


def test_an_install_loses_no_load_met_without_an_estimate():
    log = "\n".join([_log(STARTED, CANCELLED, day=20), _log(STARTED, _count(1.0), day=22)])
    lines = der.counted_from(der.rounds(log), "2026-12-21T00:00:00+00:00")
    assert der.loaded_counts(lines) == 1


def test_an_estimate_older_than_the_install_goes_with_the_load_it_was_shown_under():
    """A fix must be able to turn the check green, and only over a load it has met itself."""
    old = _log(STARTED, CANCELLED, FELL_BACK, day=20)
    lines = der.counted_from(
        der.rounds("\n".join([old, _log(STARTED, day=22)])), "2026-12-21T00:00:00+00:00"
    )
    assert (der.estimate_rounds(lines), der.loaded_counts(lines)) == (0, 0)


def test_an_estimate_since_the_install_counts():
    lines = der.rounds(_log(STARTED, FELL_BACK, day=22))
    assert der.estimate_rounds(der.counted_from(lines, "2026-12-21T00:00:00+00:00")) == 1
    assert der.counted_from(lines, "") == lines


def test_the_check_waits_for_a_loaded_count_and_bounds_it_from_below():
    toml = tomllib.loads(_PATH.with_name("dashboard-rows-under-load.toml").read_text("utf-8"))
    assert toml["case"] == "loaded_counts"
    assert toml["measure"]["loaded_counts"] == {"min": 1}
    assert toml["measure"]["estimate_rounds"] == {"max": 0}
    assert toml["measure"]["rows_error_pct"] == {"max": 10}


def test_the_check_reads_the_log_that_outlives_a_restart():
    [run] = tomllib.loads(_PATH.with_name("dashboard-rows-under-load.toml").read_text("utf-8"))[
        "run"
    ]
    # The installed dashboard's log, which the worktree a fixer measures has none of.
    assert '--log "{home}\\vs-code\\data-lake\\logs\\lake-dashboard-rounds.log"' in run
    assert "{checkout}\\logs" not in run


def test_main_prints_every_measure(monkeypatch, tmp_path, capsys):
    log = tmp_path / "rounds.log"
    log.write_text(_log(STARTED, CANCELLED, FELL_BACK), encoding="utf-8")
    monkeypatch.setenv(der.SINCE_ENV, "2026-12-19T00:00:00")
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
