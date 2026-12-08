#!/usr/bin/env python3
"""Record a program's runtime errors in one shape, and read them back as its health check.

A program that crashes in use breaks no test, so the fix pass never heard of it. devkit's
`runtime_health.py` runs each project's `scripts/health.py` on the machine the program
runs on and sends the project's fixer at what it reports (`.claude/rules/local-e2e.md`
has the contract). This module is both halves of that for a Python program:

    import runtime_errors
    runtime_errors.install("myapp")      # once, at startup

records every unhandled exception, in the main thread (`crash`) or any other
(`thread-crash`), and every log record at `ERROR` or above (`error`), one JSON line each,
in `log_path(app)` -- under the user's local state directory, so an installed copy and a
checkout write the same file. And a whole `scripts/health.py` can be:

    sys.exit(runtime_errors.main(["--app", "myapp"]))

which reads that file since `DEVKIT_HEALTH_SINCE` (when this machine last installed the
code, which devkit hands over), or the last `DEFAULT_WINDOW` without it, prints one
pytest-style `FAILED <id>` line per distinct problem, and writes the evidence to
`logs/runtime-health.json`. A health check that watches more than this -- another
program's crash dumps, a process that should be up -- builds its own `Finding`s and
hands them all to `report`.

**One id per cause, never per occurrence** (`fingerprint`): the kind, the exception's
type and the innermost frames' file and function -- no line numbers, no message, no
time -- or for a logged error the logger, the call site and the message *template*. A
crash seen forty times is one fixer, and an edit elsewhere in the file does not make an
old crash new.

**It never raises into the program it watches.** A write that fails is dropped; the
log is trimmed to its newer half past `MAX_BYTES`. Stdlib only: it is imported by
programs devkit does not control, before any virtualenv. Vendored from devkit
(`sync-devkit.py`'s MANIFEST). Tested in `scripts/hooks/tests/test_runtime_errors.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sys
import threading
import traceback
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TextIO

LOG_NAME = "runtime-errors.jsonl"
# Where the log goes instead of the user's state directory: a test, or a program that
# keeps its logs somewhere of its own.
DIR_ENV = "DEVKIT_RUNTIME_LOG_DIR"
# When the code installed now was installed; set by devkit's `runtime_health.py`.
SINCE_ENV = "DEVKIT_HEALTH_SINCE"
# The window read when nothing says when the code was installed.
DEFAULT_WINDOW = _dt.timedelta(hours=24)
# The evidence file, relative to the checkout the check runs in.
ARTIFACT = Path("logs") / "runtime-health.json"

CRASH = "crash"
THREAD_CRASH = "thread-crash"
ERROR = "error"

# How many of the innermost frames name a crash. Enough to tell two call paths into one
# helper apart, few enough that a refactor far up the stack is not a new crash.
FRAMES = 3
MAX_BYTES = 1_000_000
MESSAGE_LIMIT = 500
TRACE_LIMIT = 8000
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Event:
    """One error, as one line of the log."""

    time: str
    app: str
    kind: str
    type: str
    message: str
    where: str
    fingerprint: str
    trace: str = ""


@dataclass
class Finding:
    """One distinct problem a health check reports. `id` is stable across recurrences
    and holds no whitespace: the fix pass reads it up to the first space."""

    id: str
    summary: str
    count: int = 1
    first: str = ""
    last: str = ""
    evidence: dict = field(default_factory=dict)


# --- where -------------------------------------------------------------------------------


def log_dir(app: str, env: Mapping[str, str] | None = None, platform: str = sys.platform) -> Path:
    """The directory `app`'s log lives in: `DIR_ENV`, else the user's local state."""
    env = os.environ if env is None else env
    if env.get(DIR_ENV):
        return Path(env[DIR_ENV])
    if platform == "win32":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = env.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / app


def log_path(app: str, env: Mapping[str, str] | None = None) -> Path:
    return log_dir(app, env) / LOG_NAME


# --- what --------------------------------------------------------------------------------


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def fingerprint(*parts: str) -> str:
    """A short stable hash of what names a cause."""
    digest = hashlib.sha1("|".join(parts).encode("utf-8"), usedforsecurity=False)
    return digest.hexdigest()[:12]


def frames_of(tb) -> list[tuple[str, str]]:
    """`(file name, function)` of each frame, outermost first."""
    return [(Path(frame.filename).name, frame.name) for frame in traceback.extract_tb(tb)]


def from_exception(app: str, kind: str, exc_type, exc, tb, time: str = "") -> Event:
    """An unhandled exception as an event."""
    frames = frames_of(tb)
    innermost = frames[-FRAMES:]
    where = " < ".join(f"{name}:{func}" for name, func in reversed(innermost))
    trace = "".join(traceback.format_exception(exc_type, exc, tb))
    return Event(
        time=time or _now(),
        app=app,
        kind=kind,
        type=exc_type.__name__,
        message=str(exc)[:MESSAGE_LIMIT],
        where=where,
        fingerprint=fingerprint(kind, exc_type.__name__, *(f"{n}:{f}" for n, f in innermost)),
        trace=trace[-TRACE_LIMIT:],
    )


def from_record(app: str, record: logging.LogRecord, time: str = "") -> Event:
    """A log record at `ERROR` or above as an event. With an exception attached it is
    named by that exception, else by the call site and the message's template, which
    stays the same whatever its arguments were."""
    if record.exc_info and record.exc_info[0] is not None:
        exc_type, exc, tb = record.exc_info
        event = from_exception(app, ERROR, exc_type, exc, tb, time)
        message = f"{record.getMessage()}: {exc}"[:MESSAGE_LIMIT]
        return Event(**{**asdict(event), "message": message})
    where = f"{Path(record.pathname).name}:{record.funcName}"
    template = str(record.msg)[:200]
    return Event(
        time=time or _now(),
        app=app,
        kind=ERROR,
        type=record.levelname,
        message=record.getMessage()[:MESSAGE_LIMIT],
        where=f"{record.name} at {where}",
        fingerprint=fingerprint(ERROR, record.name, where, template),
    )


# --- writing -----------------------------------------------------------------------------


def append(event: Event, path: Path) -> None:
    """One line on the log; nothing raised, whatever stops the write."""
    with contextlib.suppress(OSError, ValueError):
        path.parent.mkdir(parents=True, exist_ok=True)
        trim(path)
        with path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(asdict(event)) + "\n")


def trim(path: Path, limit: int = MAX_BYTES) -> None:
    """Keep the newer half of a log past `limit`, from a line boundary."""
    with contextlib.suppress(OSError):
        if path.stat().st_size <= limit:
            return
        data = path.read_bytes()[-(limit // 2) :]
        cut = data.find(b"\n")
        path.write_bytes(data[cut + 1 :] if cut >= 0 else b"")


class Handler(logging.Handler):
    """Every record at its level or above, appended to `path`."""

    def __init__(self, app: str, path: Path, level: int = logging.ERROR):
        super().__init__(level)
        self.app, self.path = app, path

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            append(from_record(self.app, record), self.path)


def install(app: str, path: Path | None = None, level: int = logging.ERROR) -> Path:
    """Record `app`'s unhandled exceptions and its log records at `level` and above; the
    log's path. Each earlier hook still runs, and a second call adds nothing."""
    path = path or log_path(app)
    root = logging.getLogger()
    if any(isinstance(h, Handler) and h.path == path for h in root.handlers):
        return path
    root.addHandler(Handler(app, path, level))
    before = sys.excepthook

    def crashed(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            append(from_exception(app, CRASH, exc_type, exc, tb), path)
        before(exc_type, exc, tb)

    sys.excepthook = crashed
    before_thread = threading.excepthook

    def thread_crashed(args):
        if args.exc_type is not None and not issubclass(args.exc_type, SystemExit):
            event = from_exception(
                app, THREAD_CRASH, args.exc_type, args.exc_value, args.exc_traceback
            )
            append(event, path)
        before_thread(args)

    threading.excepthook = thread_crashed
    return path


# --- reading -----------------------------------------------------------------------------


def _naive(moment: _dt.datetime) -> _dt.datetime:
    """Local time with no zone, the way events are stamped."""
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


def read(path: Path, since: _dt.datetime | None = None) -> list[Event]:
    """The events on the log at or after `since`; a line that will not read is passed over."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    cut = _naive(since) if since else None
    found = []
    for line in lines:
        try:
            event = Event(**json.loads(line))
            stamp = _naive(_dt.datetime.fromisoformat(event.time))
        except (ValueError, TypeError):
            continue
        if cut is None or stamp >= cut:
            found.append(event)
    return found


def finding_id(app: str, kind: str, mark: str) -> str:
    return f"health::{_SPACE.sub('-', app)}::{kind}::{mark}"


def findings(events: Iterable[Event]) -> list[Finding]:
    """One finding per cause, with how often and when, and the newest occurrence's detail."""
    grouped: dict[str, Finding] = {}
    for event in events:
        key = finding_id(event.app, event.kind, event.fingerprint)
        summary = _SPACE.sub(" ", f"{event.type}: {event.message}").strip()[:200]
        evidence = {"where": event.where, "message": event.message, "trace": event.trace}
        if key not in grouped:
            grouped[key] = Finding(key, summary, 1, event.time, event.time, evidence)
            continue
        found = grouped[key]
        found.count += 1
        found.first, found.last = min(found.first, event.time), max(found.last, event.time)
        if event.time >= found.last:
            found.summary, found.evidence = summary, evidence
    return sorted(grouped.values(), key=lambda finding: finding.id)


def since_from_env(env: Mapping[str, str] | None = None) -> _dt.datetime | None:
    """`SINCE_ENV` as a time; None when absent or unreadable."""
    raw = (os.environ if env is None else env).get(SINCE_ENV, "")
    try:
        return _dt.datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def report(
    found: Sequence[Finding],
    since: _dt.datetime,
    artifact: Path = ARTIFACT,
    notes: Sequence[str] = (),
    out: TextIO | None = None,
) -> int:
    """Write the evidence, say each problem as a `FAILED` line, and the contract's exit
    code: 0 healthy, 1 not."""
    out = out or sys.stdout
    record = {
        "since": since.isoformat(timespec="seconds"),
        "checked": _now(),
        "findings": [asdict(finding) for finding in found],
        "notes": list(notes),
    }
    with contextlib.suppress(OSError):
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    for finding in found:
        print(
            f"FAILED {finding.id} - {finding.summary} (x{finding.count}, last {finding.last})",
            file=out,
        )
    if not found:
        print(f"healthy: nothing recorded since {record['since']}", file=out)
    return 1 if found else 0


def check(
    app: str,
    path: Path | None = None,
    since: _dt.datetime | None = None,
    artifact: Path = ARTIFACT,
    out: TextIO | None = None,
) -> int:
    """`app`'s own log read as a health check, since `since`, `SINCE_ENV` or a day ago."""
    since = since or since_from_env() or _dt.datetime.now() - DEFAULT_WINDOW
    events = read(path or log_path(app), since)
    return report(findings(events), since, artifact, out=out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", required=True, help="the name the program passed to install")
    parser.add_argument("--log", type=Path, help="the log to read instead of the app's own")
    parser.add_argument("--artifact", type=Path, default=ARTIFACT)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return check(args.app, args.log, artifact=args.artifact)


if __name__ == "__main__":
    sys.exit(main())
