"""How many survey rounds the deployed lake dashboard showed `price_bars`' stale estimate.

The measurement behind `checks/dashboard-rows-under-load.toml`. When the exact count of a
compressed hypertable's rows cannot be read in a round, the dashboard shows TimescaleDB's
`approximate_row_count` instead (699,178 of ibkr_trader's 6,537,259 on 2026-12-20) and says
so on stderr, which devkit's gateway writes to its log of the dashboard's current run:
`<devkit>/logs/dashboards/data-lake.log`. A round that a load on the database outlasts
(ibkr_trader's hourly sentiment scoring, for one) is rare enough that one page read
misses it, and that line is the only record of it.

Prints `estimate_rounds = N`, the lines in that log saying a round showed TimescaleDB's
estimate, and `rows_error_pct = N`, how far the row the page shows now is from
`count(*)` (`checks/dashboard_hypertable.py` reads both). Standard library only.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dashboard_hypertable as page  # noqa: E402 - a sibling script, found by the path above

# What the dashboard writes when a round shows TimescaleDB's estimate for a hypertable.
ESTIMATE_SHOWN = "showing TimescaleDB's estimate"
# The dashboard's first line, so a log that is not the dashboard's is never counted as 0.
STARTED = "lake dashboard on http://"


def estimate_rounds(log: str) -> int:
    """Lines of the dashboard's log saying a round showed TimescaleDB's estimate."""
    if STARTED not in log:
        raise SystemExit("the log holds no lake dashboard run: nothing to count")
    return sum(ESTIMATE_SHOWN in line for line in log.splitlines())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True, help="the dashboard's gateway log")
    parser.add_argument("--env", type=Path, required=True, help="ibkr_trader's .env")
    parser.add_argument("--dashboard", default=page.DASHBOARD)
    args = parser.parse_args(argv)
    rows, updated = page.shown(page.read_page(args.dashboard, page.WAIT_S))
    true_rows, true_newest = page.read_truth(page.database_url(args.env))
    error = page.measure(rows, updated, true_rows, true_newest)["rows_error_pct"]
    # Read after the page, so the run the page woke is the run counted.
    count = estimate_rounds(args.log.read_text(encoding="utf-8", errors="replace"))
    print(f"estimate_rounds = {count}")
    print(f"rows_error_pct = {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
