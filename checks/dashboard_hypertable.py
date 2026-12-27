"""How far the lake dashboard's `price_bars` row is from what ibkr_trader's database holds.

The measurement behind `checks/dashboard-hypertable.toml`. `price_bars` is a TimescaleDB
hypertable, most of it in compressed chunks: the case #176 set out to show properly. This
reads the row the owner sees on the dashboard's `ibkr_trader` page and compares it with
`count(*)` and `max(ts)` taken from the database itself, through the container that
publishes the port in ibkr_trader's `DATABASE_URL`.

Prints `rows_error_pct = N` (how far the shown row count is from the real one, 100 when it
shows `?`) and `updated_lag_hours = N` (how far the shown "updated" date trails the real
newest `ts`, `MISSING_HOURS` when it shows `?`). Standard library only.
"""

from __future__ import annotations

import argparse
import html
import re
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

DASHBOARD = "http://127.0.0.1:8791/db/ibkr_trader"
TABLE = "price_bars"
# A woken dashboard needs one survey round before the page has numbers.
WAIT_S = 600
MISSING_HOURS = 9999.0


def row_cells(page: str, table: str) -> list[str] | None:
    """The text of each cell in `table`'s row of a database page, or None when the page
    has no such row (or is still surveying)."""
    for row in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        cells = [
            html.unescape(re.sub(r"<[^>]+>", "", cell)).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        ]
        if cells and cells[0] == table:
            return cells
    return None


def shown(cells: list[str]) -> tuple[int | None, datetime | None]:
    """(rows, updated) from a `table | rows | size | updated` row; None where it says `?`."""
    rows_text, updated_text = cells[1], cells[3]
    rows = int(rows_text.replace(",", "")) if rows_text.replace(",", "").isdigit() else None
    try:
        updated = datetime.fromisoformat(updated_text)
    except ValueError:
        updated = None
    if updated is not None and updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return rows, updated


def measure(
    rows: int | None, updated: datetime | None, true_rows: int, true_newest: datetime | None
) -> dict[str, float]:
    """The two numbers the check bounds."""
    if rows is None or true_rows <= 0:
        error = 100.0 if rows is None or rows != true_rows else 0.0
    else:
        error = abs(rows - true_rows) / true_rows * 100
    if true_newest is None:
        lag = 0.0 if updated is None else MISSING_HOURS
    elif updated is None:
        lag = MISSING_HOURS
    else:
        lag = max(0.0, (true_newest - updated).total_seconds() / 3600)
    return {"rows_error_pct": round(error, 2), "updated_lag_hours": round(lag, 2)}


def database_url(env_file: Path) -> str:
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit(f"no DATABASE_URL in {env_file}")


def read_truth(url: str) -> tuple[int, datetime | None]:
    """`count(*)` and `max(ts)` of the table, read inside the database's container."""
    parts = urlsplit(url.replace("+psycopg", "").replace("+asyncpg", ""))
    names = subprocess.run(
        ["docker", "ps", "--filter", f"publish={parts.port}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    if not names:
        raise SystemExit(f"no running container publishes port {parts.port}")
    query = f"SELECT count(*), extract(epoch FROM max(ts)) FROM {TABLE}"
    out = subprocess.run(
        ["docker", "exec", names[0], "psql", "-U", parts.username or "postgres"]
        + ["-d", parts.path.lstrip("/"), "-Atc", query],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    count, epoch = out.split("|")
    newest = datetime.fromtimestamp(float(epoch), tz=UTC) if epoch else None
    return int(count), newest


def read_page(url: str, wait_s: float) -> list[str]:
    """`TABLE`'s row, asked for until the page has one or `wait_s` has passed.

    An asleep dashboard is started by the first request. Asked as a browser asks, devkit's
    gateway answers at once with a 503 page to watch the start on; a request that accepts
    no HTML it holds for the whole wake, 31.3 s on 2026-12-27, past the 30 s given here. So
    a refused or timed-out read is a dashboard not up yet, like a page with no row.
    """
    request = urllib.request.Request(url, headers={"Accept": "text/html"})  # noqa: S310 - loopback
    deadline = time.monotonic() + wait_s
    while True:
        why = "the page has no such row"
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - loopback
                page = response.read().decode("utf-8")
        except OSError as exc:  # HTTPError, URLError and a timed-out read are all one
            page, why = "", str(exc)
        cells = row_cells(page, TABLE)
        if cells is not None and len(cells) >= 4:
            return cells
        if time.monotonic() > deadline:
            raise SystemExit(f"{url} has no surveyed {TABLE} row after {wait_s:.0f} s: {why}")
        time.sleep(10)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, required=True, help="ibkr_trader's .env")
    parser.add_argument("--dashboard", default=DASHBOARD)
    args = parser.parse_args(argv)
    rows, updated = shown(read_page(args.dashboard, WAIT_S))
    true_rows, true_newest = read_truth(database_url(args.env))
    for name, value in measure(rows, updated, true_rows, true_newest).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
