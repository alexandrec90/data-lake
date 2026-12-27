"""Count this PC's shutdowns, and those `weed.exe` held up, since a given file changed.

The measurement behind `checks/weed-shutdown.toml`. Windows writes one System-log event
when a shutdown or restart starts (User32 1074) and another for each program still
running 5 s into it (winsrvext 100, "Process <path> is delaying system shutdown after
5000 milliseconds."). A shutdown counts as delayed by weed when such an event names
`weed.exe` within `WINDOW_S` of the shutdown's start.

Prints `shutdowns = N` and `weed_delays = N`. Standard library only; the System log is
read through PowerShell's Get-WinEvent, which needs no elevation for it.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

# A shutdown's programs are all asked to close within its first minute; two leave room.
WINDOW_S = 120

# Get-WinEvent fails when nothing matches, the usual case: the System log here keeps only
# hours, so that is "no events", and the catch keeps the exit code for a real failure.
# Windows calls the delay's provider plain `winsrvext`, or by its full name: a filter on the
# full one alone passed over syncthing.exe holding up the shutdown of 2026-12-25.
QUERY = (
    "try { $e = @(Get-WinEvent -ErrorAction Stop -FilterHashtable "
    "@{LogName='System';Id=1074,100,101},"
    "@{LogName='Application';ProviderName='Microsoft-Windows-Winsrv';Id=10001,10002}) } "
    "catch [System.Exception] { if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') "
    "{ $e = @() } else { throw } }; "
    "@($e | Where-Object { $_.ProviderName -in 'User32','winsrvext',"
    "'Microsoft-Windows-winsrvext','Microsoft-Windows-Winsrv' } | "
    "ForEach-Object { [pscustomobject]@{ t = $_.TimeCreated.ToUniversalTime().ToString('o'); "
    "provider = $_.ProviderName; id = $_.Id; message = $_.Message } }) | ConvertTo-Json -Compress"
)


def count(events: list[dict], since: datetime) -> tuple[int, int]:
    """(shutdowns, shutdowns weed delayed) among `events` at or after `since`.

    Each event is `{"t": ISO-8601 UTC, "provider", "id", "message"}`.
    """
    starts: list[datetime] = []
    weed: list[datetime] = []
    for event in events:
        when = datetime.fromisoformat(event["t"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        if when < since:
            continue
        if event["provider"] == "User32" and event["id"] == 1074:
            starts.append(when)
        elif event["id"] in (100, 101) and "weed.exe" in (event.get("message") or "").lower():
            weed.append(when)
    delayed = sum(any(0 <= (w - s).total_seconds() <= WINDOW_S for w in weed) for s in starts)
    return len(starts), delayed


def read_events() -> list[dict]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", QUERY],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not out:
        return []
    parsed = json.loads(out)
    return parsed if isinstance(parsed, list) else [parsed]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since-file",
        type=Path,
        required=True,
        help="count from this file's last change: the deployed storage-node.py",
    )
    args = parser.parse_args(argv)
    since = datetime.fromtimestamp(args.since_file.stat().st_mtime, tz=UTC)
    shutdowns, delayed = count(read_events(), since)
    print(f"shutdowns = {shutdowns}")
    print(f"weed_delays = {delayed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
