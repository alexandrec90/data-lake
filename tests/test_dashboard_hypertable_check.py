"""Tests for `checks/dashboard_hypertable.py`, the measurement behind the dashboard-hypertable check."""

from __future__ import annotations

import importlib.util
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "checks" / "dashboard_hypertable.py"
_spec = importlib.util.spec_from_file_location("dashboard_hypertable", _PATH)
assert _spec and _spec.loader
dh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dh)

# The row as the live dashboard drew it on 2026-12-19.
PAGE = (
    "<table><tr><th>table</th><th>rows</th><th>size</th><th>updated</th></tr>"
    '<tr><td><a href="/db/ibkr_trader/public/orders">orders</a></td><td class="num">1</td>'
    '<td class="num">32.0 KB</td><td title="newest placed_at">2026-11-05T00:09:05+00:00</td></tr>'
    '<tr><td><a href="/db/ibkr_trader/public/price_bars">price_bars</a></td>'
    '<td class="num">699,178</td><td class="num">613.9 MB</td>'
    '<td title="newest ts">?</td></tr></table>'
)
NEWEST = datetime(2026, 12, 19, tzinfo=UTC)


# devkit's `acceptance.py` ends a check's run past its `timeout`, 300 s when unset.
ACCEPTANCE_DEFAULT_TIMEOUT_S = 300


def test_the_runner_waits_longer_than_the_check_waits_for_a_survey():
    # 2026-12-19: the toml set no timeout, so `acceptance.py measure` ended the run at
    # 300 s while this script still had up to `WAIT_S` to wait for a woken dashboard's
    # first survey round, and the measurement read as a failure.
    toml = tomllib.loads(_PATH.with_name("dashboard-hypertable.toml").read_text("utf-8"))
    budget = toml.get("timeout", ACCEPTANCE_DEFAULT_TIMEOUT_S)
    assert budget >= dh.WAIT_S + 120  # the database reads after the wait need time too


def test_the_tables_row_is_read_from_the_page():
    assert dh.row_cells(PAGE, "price_bars") == ["price_bars", "699,178", "613.9 MB", "?"]


def test_a_page_still_surveying_has_no_row():
    page = '<tr><td><a href="/db/x">ibkr_trader</a></td><td>surveying…</td></tr>'
    assert dh.row_cells(page, "price_bars") is None


def test_a_question_mark_is_unknown():
    assert dh.shown(["price_bars", "699,178", "613.9 MB", "?"]) == (699_178, None)
    assert dh.shown(["price_bars", "?", "?", "2026-12-19T00:00:00+00:00"]) == (None, NEWEST)


def test_the_measurement_that_failed_qa_is_red():
    """699,178 shown of 6,537,115 real, and no date: both bounds in the toml are broken."""
    measured = dh.measure(699_178, None, 6_537_115, NEWEST)
    assert measured["rows_error_pct"] == pytest.approx(89.3, abs=0.01)
    assert measured["updated_lag_hours"] == dh.MISSING_HOURS


def test_a_true_row_is_green():
    measured = dh.measure(6_537_115, NEWEST, 6_537_115, NEWEST)
    assert measured == {"rows_error_pct": 0.0, "updated_lag_hours": 0.0}


def test_a_stale_date_counts_its_lag():
    lag = dh.measure(100, datetime(2026, 12, 18, 12, tzinfo=UTC), 100, NEWEST)
    assert lag["updated_lag_hours"] == 12.0


def test_an_empty_table_shown_empty_is_green():
    assert dh.measure(0, None, 0, None) == {"rows_error_pct": 0.0, "updated_lag_hours": 0.0}


def test_the_database_url_is_read_from_the_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "A=1\nDATABASE_URL=postgresql+psycopg://u:p@127.0.0.1:5433/db\n", encoding="utf-8"
    )
    assert dh.database_url(env) == "postgresql+psycopg://u:p@127.0.0.1:5433/db"


def test_an_env_file_without_a_database_url_stops(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        dh.database_url(env)
