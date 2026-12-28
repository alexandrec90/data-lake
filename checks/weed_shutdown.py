"""Count the shutdowns `weed.exe` was running for, and every program that held any up.

The measurement behind `checks/weed-shutdown.toml`. The owner saw a program with no name,
which may be any program without a window, so each one Windows names counts, as
`syncthing_shutdown.in_the_way` reads them. Prints:

- `shutdowns`: those since the storage node was last installed that began with `weed.exe`
  running, which is when they test anything;
- `shutdowns_without_weed`: the others, for the reader;
- `programs_in_the_way`: every program Windows named, summed over the shutdowns, since the
  last install of what ends that program. One Windows named with no shutdown's start on
  record before it counts too;
- `weed_delays`: those of them that are `weed.exe`, or the `pythonw.exe` that runs it;
- `delayed_by`: their names;
- `hours_unread`: how long before this reading Windows' log had lost events never read.

The System log here holds a few days and does not say what was running, so each reading adds
to a record beside the storage node's logs: the events, and when `weed.exe` was seen. devkit
measures this check every half hour the PC is on, whether it has passed or not.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shutdown_delays
import syncthing_shutdown

WEED = "weed.exe"
# The storage node's own: weed, and the supervisor that runs it.
NODE_PROGRAMS = (WEED, "pythonw.exe")
SYNCTHING = "syncthing.exe"
# Three of the half-hourly readings: the last one before a shutdown says what was running.
SEEN_WITHIN = timedelta(minutes=90)
KEPT = timedelta(days=60)


def merge(record: dict, events: list[dict], oldest: str, running: bool, now: datetime) -> dict:
    """`record` with this reading added. `oldest` is the first event Windows' log still has."""
    known = {json.dumps(e, sort_keys=True): e for e in [*record.get("events", []), *events]}
    first = (now - KEPT).isoformat()
    last_read = record.get("read")
    lost = bool(last_read and oldest and _at(oldest) > _at(last_read))
    unread = (_at(oldest) - _at(last_read)).total_seconds() / 3600 if lost else 0
    seen = [*record.get("weed_seen", []), *([now.isoformat()] if running else [])]
    return {
        "read": now.isoformat(),
        "hours_unread": round(record.get("hours_unread", 0) + unread, 1),
        "weed_seen": [t for t in seen if t >= first],
        "events": sorted((e for e in known.values() if e["t"] >= first), key=lambda e: e["t"]),
    }


def _at(text: str) -> datetime:
    when = datetime.fromisoformat(text)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def weed_was_running(start: datetime, seen: list[str]) -> bool:
    return any(timedelta(0) <= start - _at(t) <= SEEN_WITHIN for t in seen)


def delays(events: list[dict], installed: dict[str, datetime]) -> list[str]:
    """Each program Windows named, once a shutdown, since what ends it was installed:
    `installed` by program, `""` for any other."""
    starts = syncthing_shutdown.shutdowns(events, datetime.min.replace(tzinfo=UTC))
    window = syncthing_shutdown.WINDOW
    for event in events:
        when = _at(event["t"])
        named = event["id"] in syncthing_shutdown.IN_THE_WAY
        if named and not any(timedelta(0) <= when - s <= window for s in starts):
            starts.append(when)  # no start on record: this event stands for it
    return [
        program
        for start in starts
        for program in sorted(syncthing_shutdown.in_the_way(start, events))
        if start >= installed.get(program, installed[""])
    ]


def report(record: dict, installed: dict[str, datetime]) -> list[str]:
    events = record["events"]
    starts = syncthing_shutdown.shutdowns(events, installed[WEED])
    tested = [s for s in starts if weed_was_running(s, record["weed_seen"])]
    named = delays(events, installed)
    return [
        f"shutdowns = {len(tested)}",
        f"shutdowns_without_weed = {len(starts) - len(tested)}",
        f"programs_in_the_way = {len(named)}",
        f"weed_delays = {sum(program in NODE_PROGRAMS for program in named)}",
        f"hours_unread = {record['hours_unread']}",
        f"delayed_by = {', '.join(sorted(set(named))) or 'nothing'}",
    ]


def weed_running() -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {WEED}", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    ).stdout
    return f'"{WEED}"' in out.lower()


def read_record(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def write_record(path: Path, record: dict) -> None:
    """Whole or not at all: a reading cut short must not lose the ones before it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{os.getpid()}")
    draft.write_text(json.dumps(record, indent=1), encoding="utf-8")
    draft.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("node", type=Path, help="the storage node's folder")
    parser.add_argument("--supervisor", type=Path, required=True, help="archive-sync.py")
    parser.add_argument("--helper", type=Path, required=True, help="the installed TvShell.exe")
    args = parser.parse_args(argv)
    node, syncthing, helper = (
        datetime.fromtimestamp(file.stat().st_mtime, tz=UTC)
        for file in (args.node / "storage-node.py", args.supervisor, args.helper)
    )
    # tvshell's helper goes first at a shutdown, and ends what never closes by itself.
    installed = dict.fromkeys(NODE_PROGRAMS, node) | {SYNCTHING: syncthing, "": helper}
    path = args.node / "logs" / "shutdown-record.json"
    oldest = shutdown_delays.oldest_event()
    events = shutdown_delays.read_events()
    record = merge(read_record(path), events, oldest, weed_running(), datetime.now(tz=UTC))
    write_record(path, record)
    print("\n".join(report(record, installed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
