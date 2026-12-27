"""Count this PC's shutdowns, those Syncthing held up, and those its supervisor did not end it in.

The measurement behind `checks/syncthing-shutdown.toml`. A shutdown is Windows' own event
for one starting (User32 1074); several within `WINDOW_S` are one shutdown. Against each:

- `syncthing_delays`: Windows named `syncthing.exe` as still running 5 s in (winsrvext 100);
- `not_ended_in_time`: `archive-sync.log` does not show the supervisor being told and
  Syncthing gone, by itself or ended, within `ALLOWED_S`;
- `programs_in_the_way`: every program Windows named, whichever it was, summed over the
  shutdowns: still running 5 s in or longer (winsrvext 100, 101), or refusing the shutdown or
  ended as hung (Winsrv 10001, 10002). `delayed_by` names them for the reader.

Counted from the last change to the supervisor or to tvshell's helper, whichever is later:
the helper goes before every other program at a shutdown and ends what never closes by itself.

Standard library only; the events are read as `shutdown_delays.py` beside this reads them.
"""

from __future__ import annotations

import argparse
import re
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
IN_THE_WAY = (100, 101, 10001, 10002)
PROGRAM = re.compile(
    r"Process (?P<delays>.+?)(?: from package .+?)? is delaying system shutdown"
    r"|(?:veto the shutdown|because it was hung): (?P<refuses>.+?)\.?\s*$",
    re.IGNORECASE,
)
# tvshell's helper, named while it waits for Steam to close, under a label of its own that
# goes by itself. tvshell's `steam-shutdown` check judges that wait.
WAITS_FOR_STEAM = "tvshell.exe"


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


def in_the_way(start: datetime, events: list[dict]) -> set[str]:
    """Every program Windows named during the shutdown begun at `start`."""
    found = set()
    for event in events:
        during = timedelta(0) <= datetime.fromisoformat(event["t"]) - start <= WINDOW
        if event["id"] not in IN_THE_WAY or not during:
            continue
        named = PROGRAM.search(event.get("message") or "")
        path = (named["delays"] or named["refuses"]) if named else "a program not named"
        found.add(path.replace("/", "\\").rsplit("\\", 1)[-1].lower())
    return found - {WAITS_FOR_STEAM}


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
    parser.add_argument("--helper", type=Path, required=True, help="the installed TvShell.exe")
    args = parser.parse_args(argv)
    home = args.home
    installed = [home / "archive-sync.py", args.helper]
    since = datetime.fromtimestamp(max(f.stat().st_mtime for f in installed), tz=UTC)
    log_file = home / "archive-sync.log"
    log = read_log(log_file.read_text(encoding="utf-8")) if log_file.is_file() else []
    events = shutdown_delays.read_events()
    starts = shutdowns(events, since)
    named = [in_the_way(start, events) for start in starts]
    print(f"shutdowns = {len(starts)}")
    print(f"syncthing_delays = {sum('syncthing.exe' in programs for programs in named)}")
    print(f"not_ended_in_time = {sum(not ended_in_time(start, log) for start in starts)}")
    print(f"programs_in_the_way = {sum(map(len, named))}")
    print(f"delayed_by = {', '.join(sorted(set().union(*named))) or 'nothing'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
