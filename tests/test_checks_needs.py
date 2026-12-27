"""A check that reads another project's database names the container it needs."""

from __future__ import annotations

import tomllib
from pathlib import Path

CHECKS = Path(__file__).resolve().parent.parent / "checks"


def test_every_check_of_ibkr_traders_database_needs_its_container():
    """On 2026-12-27 that database was off for its move to PostgreSQL 18, and the checks
    that read it failed as if this dashboard were broken."""
    readers = {}
    for path in CHECKS.glob("*.toml"):
        check = tomllib.loads(path.read_text(encoding="utf-8"))
        if any("ibkr_trader\\.env" in command for command in check["run"]):
            readers[path.stem] = check.get("needs")
    assert readers, "no check reads ibkr_trader's database any more: this test can go"
    assert all(needs == ["ibkr_trader-db-1"] for needs in readers.values()), readers
