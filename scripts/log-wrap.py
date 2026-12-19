"""Task failure-artifact wrapper.

Runs a command, streams its output to the terminal as it arrives, and persists that
output to a parseable file under `logs/` when the command fails. Exits with the
wrapped command's code, so the caller -- `devkit_project.py`'s dispatcher or a
scheduled job -- still reads the right verdict.

Usage:
  python scripts/log-wrap.py [--always] "Task Name" -- <command> [args...]

Example:
  python scripts/log-wrap.py "Devkit: Upgrade Projects" --
    python scripts/upgrade-project.py --all

A script that already writes its own artifact (`run-tests.py`, `lint-all.py`) does not
need this one, and wrapping it anyway would produce a second, redundant file.

**The artifact is the point, per `.claude/rules/engineering.md`:** a task's failure has
to survive the terminal it scrolled past. `logs/<slug>.log` is overwritten per run and
**emptied on success**, so a stale report can never outlive the failure it describes.
For a clicked task the run takes it over as it starts (`open_progress`), so one that is
killed leaves what it printed under a `not finished` line, never the last run's report.

**`--always` keeps the passing run too, and is for the unattended caller.** For a task
someone clicked, an empty file is unambiguous -- they watched it pass. Nobody watches a
scheduled job, and there "empty" covers three different states: it passed, it ran and
declined to do anything, or it has not run since the last time it passed. A prune that
skips every night because containers are up is *working as designed* and looks
identical to one that stopped being scheduled at all, which is the failure
`scripts/schedule_health.py` was written after. So a job on a schedule records its
passes as well; the file is still overwritten per run and still capped, so the cost is
one bounded file rather than a growing one.

**Every failure is also recorded on the harness-events ledger**, which is the half the
artifact cannot cover. The artifact is overwritten per run, so a job that fails every
night keeps only its most recent evidence and nothing anywhere says it has been failing
since Tuesday. That is not hypothetical: the nightly release failed three nights
running, each run erasing the previous one's reason, and the first anyone knew of it
was a person trying to cut a release by hand and finding a stale branch. A
`scheduled-job-failed` event is append-only and survives the next run, so the fix pass
sends it to the devkit session. **A clicked task records too**, its message saying it
was run by hand: it once did not, on the theory that the person had watched it fail,
but watching is not fixing. Failures share causes, so every routine one goes to the one
place they are aggregated, triaged and fixed together. **Bar one a machine without DNS
caused** (`harness_events.cut_off`): it is kept as `OFFLINE_EVENT`, off the backlog,
since no session can act on it and the job's next run on a network files the rest.
**And bar one a sign-out or shutdown ended** (`SESSION_ENDED`), kept as `ENDED_EVENT`.
**And bar one whose program was off PATH and is back** (`back_on_path`), kept as
`UNSTARTED_EVENT`.

**And the event needs evidence still on disk when it is triaged**, which is the half
that was missing. The ledger entry survived; the file it pointed at did not. `Scheduled:
Devkit Release` failed on 2026-09-18 with exit 2, the next night's run passed and
overwrote `logs/scheduled-devkit-release.log` with its own success, and the sweep that
reached the event a day later could say only that it no longer reproduced -- no PR was
opened, so the failure was somewhere in `release.prepare`, and which branch of it is now
unknowable. So a failure is kept a second time, at `logs/<slug>.failed.log`, and
**that** is the path the event names -- a click retried until green empties the per-run
file just as a passing night does. It is written only on a failure, so a pass never
clears it and the next failure is the only thing that replaces it; the header says so,
because a file whose mtime is a week old is evidence for the event a week old, not for
this morning's run. One extra bounded file per task that has ever failed. **The event
names a third copy**, that failure's own under `logs/failed/` (`archive_artifact`): the
per-job one is the next failure's by the time a sweep reaches an older group of the job.

**Every run, passed or failed, is one line of `logs/job-runs.jsonl`** (`record_run`):
when it started, how long it took, its exit, how much it printed and, failed, its cause.
The artifact keeps one run and the ledger keeps failures, so that line is the only record
of a job's duration and recent history; `devkit_dashboard.py` draws it.

Colour survives the wrapping. A captured child is talking to a pipe rather than a
terminal, and most tools drop their colour the moment they notice -- so `FORCE_COLOR`
and `PY_COLORS` are set (when the caller has not) to keep the live view readable, and
the escape sequences are stripped back out of the file, which wants to be greppable.

Pure and stdlib-only; every decision is an importable function tested in
`scripts/hooks/tests/test_log_wrap.py`.
"""

from __future__ import annotations

import datetime as _dt
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO

LOGS_DIR = "logs"

# The ledger event an unattended failure leaves behind. Read by `harness_triage.py`,
# which lists it in `TRIAGE_EVENTS`.
FAILED_EVENT = "scheduled-job-failed"
# The same row, for a run that failed because this machine could not look a name up and
# still cannot (`harness_events.cut_off`). Kept, as every row is, and not in
# `TRIAGE_EVENTS`: no session can fix a night without DNS, and the 32 rows one filed on
# 2026-11-12 sent fixers that died on the same outage. The job's next run on a network
# files whatever else is wrong with it.
OFFLINE_EVENT = "scheduled-job-offline"
# The same again, for a run Windows ended because the session was: `DBG_TERMINATE_PROCESS`,
# what a console process exits with at a sign-out or a shutdown, and no code a job picks.
# A power-off on 2026-11-24 filed all three jobs then running, with no output to read
# (29db2b4e, d7745ac7, 3016ebec). `STATUS_CONTROL_C_EXIT` is not here: a job can be ended
# that way by its own child or a closed console, so it stays a failure.
ENDED_EVENT = "scheduled-job-ended"
SESSION_ENDED = 0x40010004
# The same again, for a run that failed because a program it starts was off PATH and is
# back by the time it ended: the elevated worker's nightly `winget upgrade Git.Git`
# takes `git` off PATH for minutes, and the Ship job that started inside that window on
# 2026-12-14 filed `ProgramMissing: 'git' could not be started` for triage (8b05784f),
# with nothing on disk for a session to fix. `fix_findings.present` drops the fix pass's
# own finding the same way. A job that crashes at once ends inside the same upgrade --
# Ship on 2026-12-16, a second after it started (e22aeb74) -- so an unattended run waits
# `PATH_WAIT` for the program before asking (`await_path`). One still missing is filed.
UNSTARTED_EVENT = "scheduled-job-unstarted"
# Longer than Git's installer takes, a minute or two, and short enough that the shortest
# task limit (`install-fix-trigger.TIME_LIMIT`, five minutes) does not end the wrapper
# before it files.
PATH_WAIT = 180
PATH_POLL = 5
# `sweep.ProgramMissing`'s own words, quoted program and all.
OFF_PATH = re.compile(r"'([^'\r\n]+)' could not be started: it is not on PATH")

# Suffix of the kept copy an unattended failure leaves beside its per-run artifact, and
# the path the ledger event names. See the docstring: the event outlives the artifact,
# and a triage sweep that reaches it a day later needs the reason, not the next run's.
FAILED_SUFFIX = ".failed"

# Each failure's own copy, under `logs/failed/`, which is what its ledger row names. The
# `.failed.log` above is per job, so on 2026-10-08 five groups of one job, each a
# different cause, were all handed the newest failure's copy as their own evidence
# (96d2638e, e711daa0). `ARCHIVE_KEEP` newest per job are kept, so the directory is
# bounded; a row whose copy aged out names a file that is not there, which the fix pass
# reports as absent rather than as someone else's.
ARCHIVE_DIR = "failed"
ARCHIVE_KEEP = 20
ARCHIVE_STAMP = "%Y%m%d-%H%M%S"

# One JSON line per run, passed or failed, appended to `logs/job-runs.jsonl`
# (`record_run`). The artifact is one run and the ledger is failures only, so neither
# could say how long a job ran, how much it printed, or how its last ten runs went;
# `devkit_dashboard.py` reads this to show it. Started over at the newest `RUNS_KEEP`
# once it passes `RUNS_MAX_BYTES`, so it is bounded like everything else here.
RUNS_FILE = "job-runs.jsonl"
RUNS_MAX_BYTES = 2_000_000
RUNS_KEEP = 4000

# The head and tail kept when a run is too long to store whole. Both ends matter and
# the middle rarely does: the head carries what was run and the first thing to go
# wrong, the tail carries the summary every test runner and linter prints last. A
# single head-only cap drops exactly the part an agent reads first.
HEAD_LINES = 80
TAIL_LINES = 240

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# The line an unattended failure's `cause=` is read from, most telling first: the
# exception a traceback ends on, pytest's first failed test, a tool's `error:` line.
# Without it every failure of one job was one ledger group, so a new cause read as
# `RECURRED` and quoted an unrelated earlier fix as what not to repeat (950c4a96).
# A `logging` record at ERROR or above, then at WARNING, is read from its level on, so
# its timestamp is not part of the cause. A line pointing at an artifact ("FAILED --
# details in logs\scrape-run.json") names no cause, so it is never a match: as one, every
# failure of the social-scraper collector was one group, and a WinError 32 read as
# `RECURRED` over an unrelated fix (6ba2230e). It is still the fallback when nothing
# else was said, since it says where to look.
CAUSE_LINES = (
    (re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit)\b(?::.*)?$"), "last"),
    (re.compile(r"^(?:FAILED|ERROR)\s"), "first"),
    (re.compile(r"^(?:error|fatal)\b", re.I), "last"),
    (re.compile(r"\b(?:CRITICAL|ERROR)[\s:]+[\w.]+:"), "last"),
    (re.compile(r"\bWARNING[\s:]+[\w.]+:"), "last"),
)
POINTER = re.compile(r"\bdetails in\b", re.I)
CAUSE_WIDTH = 120
# The same line unfolded rides beside it as `said=`, outside the signature: folding read
# a transient `unable to access 'https://github.com/<owner>/<repo>.git/' ... error: 403`
# as `'https:/<repo>.git/' ... error: N`, and the status that said
# what happened cost a sweep a turn in the kept log to find (718f71c4).
SAID_WIDTH = 300
# What differs between two runs failing for one reason: where, which commit, how long.
ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][^\s'\"\\/:]+)+[\\/]([^\s'\"\\/:]+)")
HEX_ID = re.compile(r"\b[0-9a-f]{7,40}\b")
NUMBER = re.compile(r"\d+(?:\.\d+)?")
# A status line plus a path -- the failure-artifact rule's own shape, `<tool>: FAILED --
# details in <file>` -- names where the cause is, not what it is: filed as the cause, every
# failure of the job was one group (6d11553e). Such a line is followed into the file.
DEFERS_TO = re.compile(r"\bdetails in\s+(\S+?)\.?$", re.I)
STATUS_ONLY = re.compile(r"^(?:[\w.-]+:)?\W*(?:FAILED|ERROR)?\W*(?:\(exit \d+\))?\W*$", re.I)
ARTIFACT_BYTES = 1 << 20
# Where a JSON artifact keeps what went wrong; the first such string, in document order.
ERROR_KEYS = re.compile(r"^(?:errors?|failures?|cause|reason|exception)$", re.I)

# Set on the child only when the caller has not, so `FORCE_COLOR=0` still wins.
# `PYTHONIOENCODING` matches what `stream` decodes: a Python child writing to a pipe
# otherwise encodes with the locale's code page, cp1252 on Windows, and dies with
# `UnicodeEncodeError` on the first character outside it. `PYTHONUNBUFFERED` keeps the
# merged output in the order the child wrote it: piped, its stdout is block-buffered and
# flushed at exit while stderr goes out at once, so a stderr warning landed *before* the
# stdout lines printed ahead of it, and the last line `cause_said` falls back to was a
# bystander's -- "social-scraper is already on devkit vN.N" for an owed release (583d8e80).
COLOR_ENV = {
    "FORCE_COLOR": "1",
    "PY_COLORS": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUNBUFFERED": "1",
}

# Set, the same way, on an unattended (`--always`) child only: nobody is there to answer
# a prompt, so a tool that would ask must fail instead, and a transfer that stalls must
# end. fb1f5465: every Worktree Reconcile run from 01:15 to 05:00 on 2026-10-08 was held
# to the scheduler's one-hour kill, writing nothing, until a fire was skipped as an
# overlap. A pass with no boxes spawns only `git fetch` and `gh`, unbounded, and git asks
# Git Credential Manager, which can wait on a sign-in window. Git aborts a transfer slower
# than `GIT_HTTP_LOW_SPEED_LIMIT` bytes/s for `GIT_HTTP_LOW_SPEED_TIME` seconds.
UNATTENDED_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "GH_PROMPT_DISABLED": "1",
    "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
    "GIT_HTTP_LOW_SPEED_TIME": "120",
}

# The label this run is filed under, told to the child so what it publishes can name
# the job that started it. This wrapper's record lands in the `logs/` of the machine it
# ran on, and nowhere else: release/v0.11.58 was cut at 2026-10-11 06:00 UTC by a run
# that left none on the machine that read the ledger, so nothing could say who started it.
JOB_ENV = "DEVKIT_JOB"

# Windows only. This wrapper has two kinds of caller and the flag is for the unattended
# one: a scheduled task runs it under `pythonw.exe`, which has no console, and Windows
# answers that by allocating a brand new console **window** for every console child. The
# wrapped command is a console program by definition, so without this the job it wraps
# announces itself on the desktop -- which is the opposite of unattended.
#
# It costs the clicked caller nothing. `stream` pipes stdout and stderr either way, so
# the child was never writing to a console of its own; what changes is only that Windows
# stops creating one. The window-less console is inherited by the child's own children,
# so a wrapped script does not have to know about any of this.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# The cost of that flag, and what pays it. A console of its own means the child never
# hears its task's terminal close, so closing it killed this wrapper and orphaned the
# command: ec0274d1, a `ui-task.py` server and its `uv` still answering on the port. So
# the child is put in a job object that kills every process in it when its last handle
# closes, which is this wrapper's, however it dies (`contain`) -- and the kill is
# disarmed once the command exits on its own (`release`), so a process it launched to
# outlive it, Docker Desktop from `docker-maint.py`, still does. A job is inherited by
# every descendant; `BREAKAWAY_OK` leaves `CREATE_BREAKAWAY_FROM_JOB` to one that must
# survive even a killed wrapper.
ON_WINDOWS = os.name == "nt"
JOB_KILL_ON_CLOSE = 0x2000
JOB_BREAKAWAY_OK = 0x800
JOB_EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001

# Seconds `head_stamp` waits on git before filing no `head_at=`: it runs ahead of the job,
# so a git that hangs must not hold the job back.
GIT_TIMEOUT = 10


def split_argv(argv: list[str]) -> tuple[str, list[str]] | None:
    """`(title, command)` from `<title...> -- <command...>`, or None when malformed.

    The title may be several words, unquoted: everything before the first `--`.
    """
    if "--" not in argv:
        return None
    separator = argv.index("--")
    title = " ".join(argv[:separator]).strip()
    command = argv[separator + 1 :]
    if not title or not command:
        return None
    return title, command


ALWAYS_FLAG = "--always"


def _now() -> str:
    """Local wall-clock, to the second. Local rather than UTC because the reader is
    comparing it against "did this run last night", not against another machine."""
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_argv(argv: list[str]) -> tuple[str, list[str], bool] | None:
    """`(title, command, always)`, or None when malformed.

    The flag is consumed **only from the front**, ahead of the title. Everything after
    the `--` belongs to the wrapped command, and a title is free-form text that could
    itself contain the word; scanning the whole argv would let a task called
    `Deploy --always` change this wrapper's behaviour by accident.
    """
    rest = argv[1:] if argv[:1] == [ALWAYS_FLAG] else argv
    parsed = split_argv(rest)
    if parsed is None:
        return None
    title, command = parsed
    return title, command, rest is not argv


def slug(title: str) -> str:
    """`"Devkit: Upgrade Projects"` -> `"devkit-upgrade-projects"`, the artifact's stem.

    Derived from the task label rather than from the command, so the file is named
    after the thing the operator clicked. Falls back to `task` for a title that is
    entirely punctuation -- an empty stem would silently write `logs/.log`.
    """
    cleaned = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return cleaned or "task"


def strip_ansi(text: str) -> str:
    """Drop the colour the child was asked to emit. The terminal wanted it; a log
    file being read by `grep`, or by an agent, does not."""
    return ANSI.sub("", text)


def _named(line: str) -> str:
    """`line` up to a "details in <file>" pointer, or `""` when nothing comes before the
    pointer but a status word (`STATUS_ONLY`).

    A status line that leads with its error -- social-scraper's `FAILED -- export posts:
    StoreError: ... -- details in <file>` -- names the cause; skipped whole as a pointer,
    it lost to the last logged warning, and ecf22e00 filed an export deferred for want of
    time, the consequence, in place of the store refusing every write."""
    pointer = POINTER.search(line)
    if pointer is None:
        return line
    head = line[: pointer.start()]
    return "" if STATUS_ONLY.match(head) else head.rstrip(" -;,(")


def cause_said(output: str) -> str:
    """The line of a failed run's output that names why, as the run said it: the
    exception, the first failed test, the `error:` line or a logged error or warning,
    else the last line; `""` for no output. A line's pointer to a file is no part of
    it (`_named`). Colour stripped, whitespace folded, bounded by `SAID_WIDTH`."""
    lines = [line.strip() for line in strip_ansi(output).splitlines() if line.strip()]
    found = lines[-1] if lines else ""
    for pattern, which in CAUSE_LINES:
        hits = [
            named[match.start() :]
            for line in lines
            if (named := _named(line)) and (match := pattern.search(named))
        ]
        if hits:
            found = hits[0] if which == "first" else hits[-1]
            break
    return " ".join(found.split())[:SAID_WIDTH]


def _first_error(node: object, under_error_key: bool = False) -> str:
    """The first string a JSON document keeps under an `ERROR_KEYS` key, else `""`."""
    if isinstance(node, str):
        return node if under_error_key else ""
    if isinstance(node, list):
        children = [(item, under_error_key) for item in node]
    elif isinstance(node, dict):
        children = [(v, under_error_key or bool(ERROR_KEYS.match(str(k)))) for k, v in node.items()]
    else:
        return ""
    for child, flagged in children:
        found = _first_error(child, flagged)
        if found.strip():
            return found
    return ""


def cause_source(output: str, root: Path) -> str:
    """The text a failure's cause is read from: `output`, unless the line `cause_said`
    picks only points at a file (`DEFERS_TO`, `STATUS_ONLY`) -- then that file, relative to
    `root`, read as JSON (`_first_error`) or as text. `output` whenever the file is not
    there or names nothing, since the status line still beats an empty cause."""
    said = cause_said(output)
    pointer = DEFERS_TO.search(said)
    if pointer is None or not STATUS_ONLY.match(said[: pointer.start()]):
        return output
    try:
        with (root / pointer.group(1).replace("\\", "/")).open(
            encoding="utf-8", errors="replace"
        ) as f:
            text = f.read(ARTIFACT_BYTES)
    except OSError:
        return output
    try:
        text = _first_error(json.loads(text))
    except ValueError:
        pass
    return text if cause_said(text) else output


def failure_cause(output: str) -> str:
    """`cause_said` with what varies run to run (paths, shas, numbers) folded out -- so
    the same cause on two nights is one ledger group and a different cause is another."""
    found = ABSOLUTE_PATH.sub(r"\1", cause_said(output))
    found = NUMBER.sub("N", HEX_ID.sub("<sha>", found))
    return " ".join(found.split())[:CAUSE_WIDTH]


def cap(text: str, head: int = HEAD_LINES, tail: int = TAIL_LINES) -> str:
    """Keep both ends of an over-long run, saying how much went.

    Pure, so the truncation is tested without running anything that produces 10,000
    lines of output.
    """
    lines = text.splitlines()
    if len(lines) <= head + tail:
        return text.strip("\n")
    dropped = len(lines) - head - tail
    kept = [
        *lines[:head],
        f"... ({dropped} lines omitted; {len(lines)} in total) ...",
        *lines[-tail:],
    ]
    return "\n".join(kept)


def artifact_body(
    title: str, command: list[str], code: int, output: str, always: bool = False, kept: bool = False
) -> str:
    """The file's full text -- **empty when the command succeeded**, unless `always`.

    Empty rather than absent: `logs/` keeps one file per task that has failed since it
    last passed, and a run that passes has to retract its own previous report.

    The header carries the command verbatim, because the reader of this file is
    usually not the person who clicked the task, and "re-run the task" is not something
    an agent can do. Under `always` it also carries the timestamp, which is the whole
    question for an unattended job: a passing report with no clock on it cannot be told
    apart from the same report written a fortnight ago.

    `kept` writes the `<slug>.failed.log` copy instead of the per-run one, and the only
    thing that changes is the `# fix:` line -- which has to stop saying "overwritten per
    run", because that is exactly what this copy is not. A reader who believes it is
    looking at this morning's run when the file is from Tuesday is worse off than one
    with no file at all.
    """
    if code == 0 and not always:
        return ""
    stamped = f"# when: {_now()}\n" if always or kept else ""
    freshness = (
        "kept until the NEXT failure -- a pass does not clear it, so read `# when:` above"
        if kept
        else "this file is overwritten per run"
    )
    verdict = (
        f"# fix: re-run `{' '.join(command)}` -- {freshness}\n"
        if code
        else "# result: passed -- kept because this task runs unattended\n"
    )
    return (
        "# source: devkit scripts/log-wrap.py\n"
        f"# task: {title}\n"
        f"{stamped}"
        f"# exit: {code}\n"
        f"{verdict}" + cap(strip_ansi(output)) + "\n"
    )


def write_artifact(root: Path, name: str, body: str, since: float = 0.0) -> Path | None:
    """Persist under `root/logs/<name>.log`. Best-effort: a `logs/` that cannot be
    written is not a reason to change what the task itself reported.

    `since` is when THIS run started, and it exists because a task can now run more than
    one instance at a time (`runOptions.instanceLimit` in the workspace file, added so
    two previews can be brought up at once). One artifact per task then has two writers,
    and the losing order is not the obvious one: an *empty* body is a passing run
    retracting its own earlier report, so a short pass that finishes after a long run
    already failed would delete a failure nobody has read yet.

    The retraction is therefore skipped when the file on disk was written *after* this
    run began -- that content cannot be the report this run is retracting. A failure
    body is never held back: the last failure to finish is the one worth keeping, and
    the terminal still holds the other one.

    `since` must be a reading of the filesystem's clock (`artifact_stamp`,
    `close_progress`), never `time.time()`: Windows dates a file from a tick-based clock
    that drifts either side of the precise one, so a failure written just before a run
    began could read as written after it, and a retry run at once kept it (d770b03a).
    """
    path = root / LOGS_DIR / f"{name}.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not body and since and path.is_file() and path.stat().st_mtime > since:
            return path
        path.write_text(body, encoding="utf-8")
    except OSError:
        return None
    return path


def artifact_stamp(root: Path, name: str) -> float:
    """`logs/<name>.log`'s mtime as a run starts, the `since` a run that writes no
    progress file hands `write_artifact`; below any mtime when there is no file, so a
    file another run writes meanwhile is held."""
    try:
        return (root / LOGS_DIR / f"{name}.log").stat().st_mtime
    except OSError:
        return -1.0


def run_row(
    title: str, started: float, ended: float, code: int, output: str, unattended: bool
) -> dict:
    """The `RUNS_FILE` line for one run: when, how long, its exit, how much it printed,
    and for a failure the cause its ledger row would carry (`failure_cause`)."""
    plain = strip_ansi(output)
    return {
        "task": title,
        "slug": slug(title),
        "started": _dt.datetime.fromtimestamp(started, _dt.timezone.utc).isoformat(
            timespec="seconds"
        ),
        "seconds": round(max(ended - started, 0.0), 1),
        "exit": code,
        "unattended": unattended,
        "output_bytes": len(plain.encode("utf-8", "replace")),
        "output_lines": len(plain.splitlines()),
        "cause": failure_cause(plain) if code else "",
    }


def record_run(root: Path, row: dict) -> Path | None:
    """Append `row` to `logs/RUNS_FILE`, starting it over at its newest `RUNS_KEEP` lines
    once it passes `RUNS_MAX_BYTES`. Best-effort, as `write_artifact` is: a history that
    cannot be written changes nothing the task reports."""
    path = root / LOGS_DIR / RUNS_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
        if path.stat().st_size > RUNS_MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[-RUNS_KEEP:]) + "\n", encoding="utf-8")
    except OSError:
        return None
    return path


def archive_artifact(
    root: Path, name: str, body: str, now: _dt.datetime | None = None
) -> str | None:
    """Keep `body` as this failure's own copy, `logs/failed/<name>-<stamp>.log`, and prune
    `name`'s older copies past `ARCHIVE_KEEP`; the path relative to `root`, or None when it
    could not be written. Best-effort, like `write_artifact`: the copy is evidence, never a
    reason to change what the job reported."""
    folder = root / LOGS_DIR / ARCHIVE_DIR
    stem = f"{name}-{(now or _dt.datetime.now()).strftime(ARCHIVE_STAMP)}"
    mine = re.compile(rf"^{re.escape(name)}-(\d{{8}}-\d{{6}})(?:-(\d+))?\.log$")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stem}.log"
        n = 1
        while path.exists():
            n += 1
            path = folder / f"{stem}-{n}.log"
        path.write_text(body, encoding="utf-8")
        # Ordered by the name, stamp then its same-second count, not by mtime: copies
        # written within one tick of the filesystem's clock tie on mtime, and Windows
        # then pruned whichever `sorted` left first, the newest included.
        found = ((p, mine.match(p.name)) for p in folder.iterdir())
        copies = sorted((m[1], int(m[2] or 1), p) for p, m in found if m)
        for *_, old in copies[:-ARCHIVE_KEEP]:
            old.unlink(missing_ok=True)
    except OSError:
        return None
    return f"{LOGS_DIR}/{ARCHIVE_DIR}/{path.name}"


def child_env(
    base: dict[str, str] | None = None, unattended: bool = False, title: str = ""
) -> dict[str, str]:
    """The child's environment, with colour, UTF-8 and unbuffered output forced unless
    the caller decided -- and, for an `unattended` child, no prompts (`UNATTENDED_ENV`).

    `title` is set as `JOB_ENV` unconditionally: an outer wrapper's label is not the job
    that ran, the innermost one is.

    A double quote left open in a Windows PATH is dropped. An installer left one in a
    machine PATH, and past it `cmd.exe` found no program and `gh` no git, so jobs failed
    on tools the PC has (aaf27352). devkit's `sweep.closed_path` is the same rule, not
    imported because this file is vendored and that one is not."""
    env = dict(os.environ if base is None else base)
    for key in [key for key in env if key.upper() == "PATH"]:
        if sys.platform == "win32" and env[key].count('"') % 2:
            env[key] = env[key].replace('"', "")
    for key, value in (COLOR_ENV | (UNATTENDED_ENV if unattended else {})).items():
        env.setdefault(key, value)
    if title:
        env[JOB_ENV] = title
    return env


def echo(line: str, out=None) -> None:
    """Mirror one captured line to the terminal, when there is one to mirror to.

    `sys.stdout` is **None**, not a discarded stream, under `pythonw.exe` -- which is
    how every unattended devkit job runs, precisely so no console window flashes up on
    each fire. `sys.stdout.write` then raises `AttributeError` on the first line the
    child prints, killing the wrapper whose entire job is to keep that output. The
    scheduled run would exit non-zero having written no artifact, which is the exact
    failure this file exists to prevent, in the one context where nobody is watching.

    A closed or detached stream (`ValueError`) is the same case arriving later, so it
    is swallowed here too: a task's output is never a reason to fail the task.
    """
    target = sys.stdout if out is None else out
    if target is None:
        return
    try:
        target.write(line)
        target.flush()
    except (ValueError, OSError):
        return


def open_progress(root: Path, name: str, title: str, command: list[str]) -> IO[str] | None:
    """`logs/<name>.log` opened for a clicked task's run, saying what is running; None when
    it cannot be written, which is no reason to change what the task reports.

    Everything else here happens once the child has exited, so a run killed with its
    terminal left nothing, and the previous run's report sat where this run's should be.
    2026-11-03: "Project: New from devkit" died in `git_init` for homelab, its session
    found the log productivity-tracker's run had left six days before, and read it as
    this failure's until it checked the date (525ec1bc); skinamp's run had done the same.
    So the run takes the file over as it starts, and what it prints is on disk as it
    arrives. An unattended (`--always`) job needs none of it: the scheduler says when one
    stopped, and `schedule_health` reads this file's time as a finished run's."""
    path = root / LOGS_DIR / f"{name}.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("w", encoding="utf-8", errors="replace")
        handle.write(f"# {title}: started {_now()}, not finished -- {' '.join(command)}\n")
        handle.flush()
    except OSError:
        return None
    return handle


def close_progress(handle: IO[str] | None, before: float) -> float:
    """Close what `open_progress` opened; the time `write_artifact` should take for this
    run's own last word, so that only *another* run's newer write holds a retraction back.
    `before` (`artifact_stamp`) when there was no progress file to read it from."""
    if handle is None:
        return before
    handle.close()
    try:
        return Path(handle.name).stat().st_mtime
    except OSError:
        return before


def stream(
    command: list[str], env: dict[str, str] | None = None, progress: IO[str] | None = None
) -> tuple[int, str]:
    """Run `command`, echoing output live while keeping a copy. `(exit code, output)`.
    `env` is the child's whole environment, `child_env()` when None; `progress` is a
    file the output is also written to as it arrives (`open_progress`).

    stderr is merged into stdout on purpose. Two pipes would need two readers to avoid
    deadlocking on a full buffer, and the artifact wants the interleaving the operator
    saw far more than it wants to know which stream a line came from.

    Read with `iter(readline, "")` rather than `for line in pipe`, because iterating a
    pipe object buffers ahead -- which is invisible in a test and turns a long task's
    terminal into a stall followed by a flood.
    """
    env = child_env() if env is None else env
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=NO_WINDOW,
        )
    except FileNotFoundError:
        # Windows cannot CreateProcess a batch launcher (npm, npx, vite) directly --
        # they are .cmd shims, so the shell resolves them. The command is the caller's
        # own argv (the dispatcher's plan or a scheduled job's), not outside input.
        process = subprocess.Popen(  # noqa: S602 - see above; the caller's argv is trusted
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            shell=True,
            creationflags=NO_WINDOW,
        )
    job = contain(process.pid)
    captured: list[str] = []
    assert process.stdout is not None  # noqa: S101 - PIPE above guarantees it
    for line in iter(process.stdout.readline, ""):
        captured.append(line)
        echo(line)
        if progress is not None:
            echo(line, progress)
    process.stdout.close()
    code = process.wait()
    release(job)
    return code, "".join(captured)


@functools.cache
def _kernel32():
    """kernel32, typed for the job-object calls `contain` and `release` make."""
    import ctypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword = ctypes.c_void_p, ctypes.c_uint32
    k.CreateJobObjectW.restype = handle
    k.CreateJobObjectW.argtypes = (handle, ctypes.c_wchar_p)
    k.SetInformationJobObject.argtypes = (handle, ctypes.c_int, handle, dword)
    k.OpenProcess.restype = handle
    k.OpenProcess.argtypes = (dword, ctypes.c_int, dword)
    k.AssignProcessToJobObject.argtypes = (handle, handle)
    k.CloseHandle.argtypes = (handle,)
    return k


def _limit(job: int, flags: int) -> bool:
    """Set `job`'s limit flags to `flags`; whether Windows took them."""
    import ctypes

    size, large = ctypes.c_size_t, ctypes.c_int64

    class Limits(ctypes.Structure):
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION: the basic limits, IO_COUNTERS, four sizes.
        _fields_ = [
            ("process_time", large),
            ("job_time", large),
            ("flags", ctypes.c_uint32),
            ("min_ws", size),
            ("max_ws", size),
            ("processes", ctypes.c_uint32),
            ("affinity", size),
            ("priority", ctypes.c_uint32),
            ("scheduling", ctypes.c_uint32),
            ("io", ctypes.c_uint64 * 6),
            ("memory", size * 4),
        ]

    limits = Limits(flags=flags)
    return bool(
        _kernel32().SetInformationJobObject(
            job, JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
        )
    )


def contain(pid: int) -> int | None:
    """A job holding process `pid`, armed to kill it and all it starts when this
    wrapper's handle to it closes; None off Windows or wherever Windows refuses one --
    best-effort, since no job is no reason to fail the task. See `JOB_KILL_ON_CLOSE`."""
    if not ON_WINDOWS:
        return None
    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    process = k.OpenProcess(PROCESS_SET_QUOTA_AND_TERMINATE, False, pid)
    held = bool(process) and _limit(job, JOB_KILL_ON_CLOSE | JOB_BREAKAWAY_OK)
    held = held and bool(k.AssignProcessToJobObject(job, process))
    if process:
        k.CloseHandle(process)
    if not held:
        k.CloseHandle(job)
        return None
    return job


def release(job: int | None) -> None:
    """Disarm `job` and let it go, for a command that exited on its own: what it left
    running was left on purpose. A job that will not disarm is kept open instead, so
    closing it does not kill what disarming was meant to spare."""
    if job is not None and _limit(job, JOB_BREAKAWAY_OK):
        _kernel32().CloseHandle(job)


def execute(
    title: str, command: list[str], always: bool, root: Path, before: float, run=None
) -> tuple[int, str, float]:
    """`(exit code, output, last progress write)` of one run of `command`.

    `before` is the artifact's stamp as the run starts (`artifact_stamp`). `run(command)`
    stands in for `stream` when given, and writes no progress file, so its last write is
    `before`. Otherwise a run a person clicked keeps a progress file while it streams; an
    unattended one (`always`) has nobody to read it and keeps none."""
    if run is not None:
        code, output = run(command)
        return code, output, before
    progress = None if always else open_progress(root, slug(title), title, command)
    code, output = stream(command, child_env(unattended=always, title=title), progress)
    return code, output, close_progress(progress, before)


def main(argv: list[str] | None = None, run=None, root: Path | None = None) -> int:
    """`run(command)` is `stream` when None, in the environment `--always` asks for."""
    parsed = parse_argv(sys.argv[1:] if argv is None else argv)
    if parsed is None:
        print(
            'log-wrap: usage: python scripts/log-wrap.py [--always] "Task Name" '
            "-- <command> [args...]",
            file=sys.stderr,
        )
        return 2
    title, command, always = parsed

    started = time.time()
    here = root or Path.cwd()
    head = head_stamp(here)
    name = slug(title)
    # The artifact's own stamp, not `started`: `write_artifact` compares it with an mtime.
    before = artifact_stamp(here, name)
    code, output, last_write = execute(title, command, always, here, before, run)
    record_run(here, run_row(title, started, time.time(), code, output, always))

    path = write_artifact(
        here,
        name,
        artifact_body(title, command, code, output, always),
        since=last_write,
    )
    if code != 0 and path is not None:
        # One line, and only the path -- the failure text is already above, and
        # repeating it here is what buries the pointer to the file that keeps it.
        print(
            f"\nlog-wrap: FAILED (exit {code}) -- details in {LOGS_DIR}/{name}.log", file=sys.stderr
        )
    if code != 0:
        # The kept copy first, so the event never names a path that is not there yet.
        # `since` is not passed: this file is only ever written by a failure, so it has
        # no retraction to hold back and the concurrency case `write_artifact` guards
        # cannot arise.
        body = artifact_body(title, command, code, output, always, kept=True)
        kept = write_artifact(here, name + FAILED_SUFFIX, body)
        archived = archive_artifact(here, name, body)
        artifact = archived or artifact_ref(name, kept=kept is not None)
        source = cause_source(output, here)
        if always:
            await_path(source)
        failure = Failure(
            failure_message(title, always), command, code, artifact, source, started, head
        )
        record_failure(failure, root)
    return code


def failure_message(title: str, unattended: bool) -> str:
    """The ledger row's message: which task, and whether a schedule or a person ran it --
    two groups, since a job failing nightly and a click failing once rarely share why."""
    return f"{'unattended ' if unattended else ''}task {title!r} failed"


def artifact_ref(name: str, kept: bool = True) -> str:
    """The artifact a failure's ledger row names: the **kept** copy, not the per-run one,
    because the two have different lifetimes and only one of them outlives the event: a
    sweep reaching this row tomorrow finds the reason there and finds the next run's
    output in the other. `kept=False` falls back to the per-run path -- a `logs/` that
    could not be written is not a reason to file no event, and a pointer to the ordinary
    artifact is still better than none."""
    return f"{LOGS_DIR}/{name}{FAILED_SUFFIX if kept else ''}.log"


@dataclass(frozen=True)
class Failure:
    """One failed run, as its ledger row files it.

    `started` (epoch seconds) is when the run began, filed as `started=` beside the row's
    own stamp, which is when it ended: the code a job ran is the code on disk when it
    started, so a run that began before a fix merged and failed after it is the defect
    the fix was waiting on, not a recurrence (`fix_verify.covered`). 1fad5675: a 04:00Z
    scrape failed at 04:13Z on code from before social-scraper #68 merged at 04:04Z.

    `head_at` (`head_stamp`) is when the checkout the job ran from was last committed to,
    filed as `head_at=`: a run that began after a fix merged still ran the code before it
    until that checkout pulled the merge. d7b9c8c4: the Worktree Reconcile begun at
    05:15Z, five minutes after devkit #659 merged, ran from a devkit checkout two commits
    behind and failed exactly as #659 had stopped it failing.
    """

    message: str
    command: list[str]
    code: int
    artifact: str
    output: str = ""
    started: float | None = None
    head_at: str = ""


def record_failure(failure: Failure, root: Path | None = None) -> None:
    """Leave `failure` on the harness-events ledger under its `message`
    (`failure_message`), naming its `artifact` (`artifact_ref`) as the file that holds
    its `output`.

    Best-effort twice over. `harness_events` swallows its own errors by contract, and
    the import is guarded because this module is vendored into projects that may hold a
    copy of `log-wrap.py` newer than their `scripts/hooks/` tier -- a wrapper that
    crashed on a missing ledger would take the job's exit code with it, turning a
    reporting gap into a broken job.

    The message is deliberately stable across runs: `Item.signature` groups by its first
    `SIGNATURE_WIDTH` characters, so a job failing nightly reads as one defect recurring
    rather than as a new one every morning. The exit code and artifact path ride in
    their own fields, where they do not disturb that grouping. `cause` (`failure_cause`)
    does, deliberately: `harness_triage.Item.signature` keys on it, so one cause failing
    nightly is one group and a new cause is a new one rather than a false recurrence.
    `said` (`cause_said`) is that line unfolded, filed only where folding changed it.
    """
    cause, said = failure_cause(failure.output), cause_said(failure.output)
    started = failure.started
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
        import harness_events
    except ImportError:
        # Specifically the module not being there. Anything else -- a `harness_events`
        # that imports but is broken -- is a defect worth a traceback rather than a
        # scheduled job that reports nothing and looks fine.
        return
    # An older `scripts/hooks/` tier has no `cut_off`: it files as before.
    offline = getattr(harness_events, "cut_off", None)
    event = FAILED_EVENT
    if failure.code == SESSION_ENDED:
        event = ENDED_EVENT
    elif offline is not None and offline(failure.output):
        event = OFFLINE_EVENT
    elif back_on_path(failure.output):
        event = UNSTARTED_EVENT
    harness_events.record(
        event,
        (
            ("project", harness_events.project_name(root or Path.cwd())),
            ("command", " ".join(failure.command)),
            ("artifact", failure.artifact),
            ("exit", failure.code),
            ("message", failure.message),
            ("cause", cause or "-"),
            *((("said", said),) if said and said != cause else ()),
            *((("started", started_stamp(started)),) if started is not None else ()),
            *((("head_at", failure.head_at),) if failure.head_at else ()),
        ),
        root=root,
    )


def back_on_path(output: str, which: Callable[[str], str | None] | None = None) -> bool:
    """Whether `output` says a program could not be started for being off PATH
    (`OFF_PATH`), and every program it names resolves again now (`UNSTARTED_EVENT`).
    `which` is `shutil.which` when None, looked up at the call."""
    which = which or shutil.which
    missing = set(OFF_PATH.findall(output))
    return bool(missing) and all(which(program) is not None for program in missing)


def await_path(
    output: str,
    which: Callable[[str], str | None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Wait until every program `output` names as off PATH is back (`back_on_path`), for
    `PATH_WAIT` at most; at once when it names none. Bounded by count, not clock."""
    if not OFF_PATH.search(output):
        return
    for _poll in range(PATH_WAIT // PATH_POLL):
        if back_on_path(output, which):
            return
        (sleep or time.sleep)(PATH_POLL)


def started_stamp(started: float) -> str:
    """`started` as the ledger spells a moment: UTC ISO 8601 to the second."""
    return _dt.datetime.fromtimestamp(started, _dt.UTC).isoformat(timespec="seconds")


def head_stamp(root: Path) -> str:
    """When HEAD of the checkout at `root` was committed, spelled as `started_stamp`
    spells a moment; "" when `root` is no checkout or git cannot say in `GIT_TIMEOUT`.

    Read before the job runs, since a job may pull its own checkout (`worktree.py
    reconcile` does). A merge is committed when it merges, so a HEAD committed before a
    fix merged is a checkout without it (`fix_verify.ran_from`)."""
    try:
        done = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
        when = _dt.datetime.fromisoformat(done.stdout.strip()) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return when.astimezone(_dt.UTC).isoformat(timespec="seconds") if when else ""


if __name__ == "__main__":
    sys.exit(main())
