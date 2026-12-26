"""Count this PC's shutdowns, those Syncthing held up, and those its supervisor did not end it in.

The measurement behind `checks/syncthing-shutdown.toml`. A shutdown is Windows' own event
for one starting (User32 1074); several within `WINDOW_S` are one shutdown. Against each:

- `syncthing_delays`: Windows named `syncthing.exe` as still running 5 s in (winsrvext 100);
- `not_ended_in_time`: `archive-sync.log` does not show the supervisor being told and
  Syncthing gone, by itself or ended, within `ALLOWED_S`.

Standard library only; the events are read as `shutdown_delays.py` beside this reads them.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shutdown_delays

WINDOW = timedelta(seconds=shutdown_delays.WINDOW_S)
# What Windows gives a program before it calls it one that is delaying the shutdown.
ALLOWED_S = 5
TOLD = "the session is ending"
GONE = ("Syncthing exited", "ending it")


def read_log(text: str) -> list[tuple[datetime, str]]:
    """The supervisor's dated lines, their local times made aware."""
    lines = []
    for line in text.splitlines():
        try:
            when = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").astimezone()
        except ValueError:
            continue
        lines.append((when, line[20:]))
    return lines


def shutdowns(events: list[dict], since: datetime) -> list[datetime]:
    """When each shutdown at or after `since` started."""
    starts: list[datetime] = []
    for event in sorted(events, key=lambda e: e["t"]):
        when = datetime.fromisoformat(event["t"])
        if event["provider"] != "User32" or event["id"] != 1074 or when < since:
            continue
        if not starts or when - starts[-1] > WINDOW:
            starts.append(when)
    return starts


def delayed(start: datetime, events: list[dict]) -> bool:
    return any(
        event["id"] == 100
        and "syncthing.exe" in (event.get("message") or "").lower()
        and timedelta(0) <= datetime.fromisoformat(event["t"]) - start <= WINDOW
        for event in events
    )


def ended_in_time(start: datetime, log: list[tuple[datetime, str]]) -> bool:
    # The log's times are whole seconds, so a line can read up to one before the start.
    first = start - timedelta(seconds=1)
    told = [when for when, line in log if TOLD in line and first <= when <= start + WINDOW]
    return any(
        line.endswith(GONE) and 0 <= (when - told[0]).total_seconds() <= ALLOWED_S
        for when, line in log
        if told
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("home", type=Path, help="Syncthing's folder: its supervisor and log")
    home = parser.parse_args(argv).home
    since = datetime.fromtimestamp((home / "archive-sync.py").stat().st_mtime, tz=UTC)
    log_file = home / "archive-sync.log"
    log = read_log(log_file.read_text(encoding="utf-8")) if log_file.is_file() else []
    events = shutdown_delays.read_events()
    starts = shutdowns(events, since)
    print(f"shutdowns = {len(starts)}")
    print(f"syncthing_delays = {sum(delayed(start, events) for start in starts)}")
    print(f"not_ended_in_time = {sum(not ended_in_time(start, log) for start in starts)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
