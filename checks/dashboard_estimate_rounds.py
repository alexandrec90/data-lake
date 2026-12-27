"""How many survey rounds the deployed lake dashboard showed `price_bars`' stale estimate.

The measurement behind `checks/dashboard-rows-under-load.toml`. When the exact count of a
compressed hypertable's rows cannot be read in a round, the dashboard shows TimescaleDB's
`approximate_row_count` instead (699,178 of ibkr_trader's 6,537,259 on 2026-12-20) and
keeps a dated line saying so in its checkout's `logs/lake-dashboard-rounds.log`
(`note_round` in scripts/lake-dashboard.py). A round that a load on the database outlasts
(ibkr_trader's hourly sentiment scoring, for one) is rare enough that one page read
misses it, and that line is the only record of it.

**The log outlives a restart**, and both counts are taken over every run in it. devkit's
gateway starts its own log of the dashboard over at each wake, so counting there lost, on
2026-12-27, a sum counted in 38.1 s to the very wake this check had caused.

Prints `estimate_rounds = N`, the lines in that log saying a round showed TimescaleDB's
estimate; `loaded_counts = N`, the tries at `price_bars`' compressed-row sum that ran
under a load on the database, so a log that never met one is not read as passing it; and
`rows_error_pct = N`, how far the row the page shows now is from `count(*)`
(`checks/dashboard_hypertable.py` reads both). Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dashboard_hypertable as page  # noqa: E402 - a sibling script, found by the path above

# What the dashboard writes when a round shows TimescaleDB's estimate for a hypertable.
ESTIMATE_SHOWN = "showing TimescaleDB's estimate"
# The first line of each run, so a log that is not the dashboard's is never counted as 0.
STARTED = "lake dashboard on http://"
# When this machine last installed this project, local time (devkit's `acceptance.py`).
SINCE_ENV = "DEVKIT_ACCEPTANCE_SINCE"

# What the dashboard writes for each try at `price_bars`' compressed-row sum
# (`compressed_rows` in scripts/lake-dashboard.py): counted in N s, or not counted after
# N s and why.
SUM_TRY = "lake-dashboard: public.price_bars: compressed rows of "
COUNTED_IN = re.compile(r" counted in (\d+(?:\.\d+)?) s,")
# Postgres's words when it cancels the sum at its statement timeout: load, unlike a refusal.
CANCELLED = "canceling statement"
# A try this slow ran under a load: the sum is 1 s warm and 4.3 s read cold from disk, and
# took 18.8 and 25.1 s inside ibkr_trader's hourly sentiment scoring on 2026-12-20.
LOADED_S = 10.0

Line = tuple[datetime, str]


def rounds(log: str) -> list[Line]:
    """`(when, what)` for each dated line of the dashboard's rounds log."""
    if STARTED not in log:
        raise SystemExit("the log holds no lake dashboard run: nothing to count")
    found = []
    for raw in log.splitlines():
        stamp, _, text = raw.partition(" ")
        try:
            found.append((datetime.fromisoformat(stamp).astimezone(), text))
        except ValueError:
            continue
    return found


def counted_from(lines: list[Line], since: str) -> list[Line]:
    """The lines both counts are taken over: all of them, or, once an estimate was shown
    before the code running now was installed at `since`, only those after that install.

    The two halves go together. An estimate a fix has since ended must not hold the check
    red for good; and dropping it alone would leave the load it was shown under counting
    as a load met without one."""
    if not since:
        return lines
    installed = datetime.fromisoformat(since).astimezone()
    if not any(when < installed and ESTIMATE_SHOWN in text for when, text in lines):
        return lines
    return [line for line in lines if line[0] >= installed]


def estimate_rounds(lines: list[Line]) -> int:
    """Lines saying a round showed TimescaleDB's estimate."""
    return sum(ESTIMATE_SHOWN in text for _when, text in lines)


def loaded_counts(lines: list[Line]) -> int:
    """Tries at `price_bars`' compressed-row sum that ran under a load on the database:
    those that took `LOADED_S` or more, and those Postgres cancelled at its timeout."""
    loaded = 0
    for _when, text in lines:
        if not text.startswith(SUM_TRY):
            continue
        took = COUNTED_IN.search(text)
        loaded += CANCELLED in text or (took is not None and float(took[1]) >= LOADED_S)
    return loaded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True, help="the dashboard's rounds log")
    parser.add_argument("--env", type=Path, required=True, help="ibkr_trader's .env")
    parser.add_argument("--dashboard", default=page.DASHBOARD)
    args = parser.parse_args(argv)
    rows, updated = page.shown(page.read_page(args.dashboard, page.WAIT_S))
    true_rows, true_newest = page.read_truth(page.database_url(args.env))
    error = page.measure(rows, updated, true_rows, true_newest)["rows_error_pct"]
    # Read after the page, so the round the page woke is counted too.
    lines = counted_from(
        rounds(args.log.read_text(encoding="utf-8", errors="replace")),
        os.environ.get(SINCE_ENV, ""),
    )
    print(f"estimate_rounds = {estimate_rounds(lines)}")
    print(f"loaded_counts = {loaded_counts(lines)}")
    print(f"rows_error_pct = {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
