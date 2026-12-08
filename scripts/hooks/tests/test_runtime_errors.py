"""Unit tests for `runtime_errors.py` -- a program's errors recorded in one shape, and read
back as the `scripts/health.py` contract devkit's runtime health check runs.

**This file is vendored into every consuming project**, so every log it writes is under
`tmp_path`, and every hook it installs is put back.
"""

from __future__ import annotations

import datetime as _dt
import io
import json
import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import load_module

re_ = load_module("scripts/hooks/runtime_errors.py")

NOON = _dt.datetime(2026, 12, 7, 12, 0)


@pytest.fixture
def hooks(monkeypatch):
    """`install` replaces process-wide hooks; each test's are its own."""
    monkeypatch.setattr(sys, "excepthook", lambda *_a: None)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for handler in root.handlers[:]:
        if handler not in before:
            root.removeHandler(handler)


def tune(message: str):
    raise ValueError(message)


def seek(message: str):
    raise ValueError(message)


def _raise_in(function_name: str, message: str):
    """`sys.exc_info()` of a ValueError raised in `tune` or `seek`: a frame's name is its
    code object's, so each needs a function of its own."""
    try:
        {"tune": tune, "seek": seek}[function_name](message)
    except ValueError:
        return sys.exc_info()
    raise AssertionError("unreachable")


# --- where -----------------------------------------------------------------------------


def test_the_log_lives_in_the_users_local_state_or_where_the_env_says(tmp_path):
    windows = re_.log_dir("tv", {"LOCALAPPDATA": "C:/L"}, "win32")
    assert windows == Path("C:/L") / "tv"
    assert re_.log_dir("tv", {"XDG_STATE_HOME": "/s"}, "linux") == Path("/s") / "tv"
    assert re_.log_dir("tv", {re_.DIR_ENV: str(tmp_path)}, "win32") == tmp_path
    assert re_.log_path("tv", {re_.DIR_ENV: str(tmp_path)}) == tmp_path / re_.LOG_NAME


# --- one id per cause ------------------------------------------------------------------


def test_a_crash_is_named_by_its_type_and_frames_never_its_message_or_time():
    one = re_.from_exception("tv", re_.CRASH, *_raise_in("tune", "channel 4"), time="t1")
    two = re_.from_exception("tv", re_.CRASH, *_raise_in("tune", "channel 9"), time="t2")
    other = re_.from_exception("tv", re_.CRASH, *_raise_in("seek", "channel 4"))
    assert one.fingerprint == two.fingerprint, "forty of the same crash are one fixer"
    assert one.fingerprint != other.fingerprint
    assert (one.type, one.message) == ("ValueError", "channel 4")
    assert one.where.startswith(f"{Path(__file__).name}:tune")
    assert "ValueError: channel 4" in one.trace
    assert [func for _name, func in re_.frames_of(_raise_in("tune", "x")[2])][-1] == "tune"


def test_the_kind_is_part_of_the_name():
    info = _raise_in("tune", "x")
    crash = re_.from_exception("tv", re_.CRASH, *info)
    thread = re_.from_exception("tv", re_.THREAD_CRASH, *info)
    assert crash.fingerprint != thread.fingerprint
    assert re_.fingerprint("a", "b") == re_.fingerprint("a", "b") != re_.fingerprint("a", "c")


def test_a_logged_error_is_named_by_its_template_not_its_arguments():
    log = logging.getLogger("tv.player")

    def record(*args):
        return log.makeRecord(
            "tv.player", logging.ERROR, __file__, 1, "lost %s", args, None, "play"
        )

    one, two = re_.from_record("tv", record("stream 1")), re_.from_record("tv", record("stream 2"))
    assert one.fingerprint == two.fingerprint
    assert (one.kind, one.type, one.message) == (re_.ERROR, "ERROR", "lost stream 1")
    assert one.where == f"tv.player at {Path(__file__).name}:play"


def test_a_logged_exception_is_named_by_the_exception():
    info = _raise_in("tune", "x")
    log = logging.getLogger("tv")
    record = log.makeRecord("tv", logging.ERROR, __file__, 1, "failed", (), info, "f")
    event = re_.from_record("tv", record)
    assert event.kind == re_.ERROR and event.type == "ValueError"
    assert event.message == "failed: x"


# --- recording -------------------------------------------------------------------------


def test_install_records_crashes_and_logged_errors_and_keeps_the_earlier_hooks(hooks, tmp_path):
    earlier: list = []
    sys.excepthook = lambda *a: earlier.append(a[0])
    path = re_.install("tv", tmp_path / re_.LOG_NAME)
    sys.excepthook(*_raise_in("tune", "boom"))
    logging.getLogger("tv").error("lost %s", "stream")
    logging.getLogger("tv").warning("below the level")
    kinds = [event.kind for event in re_.read(path)]
    assert kinds == [re_.CRASH, re_.ERROR]
    assert earlier == [ValueError], "the program's own hook still runs"


def test_a_thread_that_dies_is_recorded_as_its_own_kind(hooks, tmp_path, monkeypatch):
    """The hook is called as `threading` calls it, rather than from a real thread: pytest
    installs a catcher of its own around each test, which would report the death too."""
    earlier: list = []
    monkeypatch.setattr(threading, "excepthook", earlier.append)
    path = re_.install("tv", tmp_path / re_.LOG_NAME)
    exc_type, exc, tb = _raise_in("tune", "worker died")
    args = SimpleNamespace(exc_type=exc_type, exc_value=exc, exc_traceback=tb, thread=None)
    threading.excepthook(args)
    [event] = re_.read(path)
    assert (event.kind, event.type) == (re_.THREAD_CRASH, "ValueError")
    assert earlier == [args]
    threading.excepthook(SimpleNamespace(exc_type=SystemExit, exc_value=None, exc_traceback=None))
    assert len(re_.read(path)) == 1, "a thread that exits is no crash"


def test_a_person_pressing_ctrl_c_is_no_crash(hooks, tmp_path):
    path = re_.install("tv", tmp_path / re_.LOG_NAME)
    try:
        raise KeyboardInterrupt
    except KeyboardInterrupt:
        sys.excepthook(*sys.exc_info())
    assert re_.read(path) == []


def test_installing_twice_records_each_error_once(hooks, tmp_path):
    path = tmp_path / re_.LOG_NAME
    re_.install("tv", path)
    re_.install("tv", path)
    logging.getLogger("tv").error("once")
    assert len(re_.read(path)) == 1
    assert sum(isinstance(h, re_.Handler) for h in logging.getLogger().handlers) == 1


def test_a_write_that_cannot_happen_never_raises_into_the_program(tmp_path):
    blocked = tmp_path / "a-directory"
    blocked.mkdir()
    event = re_.from_exception("tv", re_.CRASH, *_raise_in("tune", "x"))
    re_.append(event, blocked)  # a directory where the file should be
    handler = re_.Handler("tv", blocked)
    handler.emit(logging.getLogger("tv").makeRecord("tv", logging.ERROR, "f", 1, "m", (), None))


def test_the_log_keeps_its_newer_half_past_its_limit(tmp_path):
    path = tmp_path / re_.LOG_NAME
    path.write_text("".join(f"line {n}\n" for n in range(1000)), encoding="utf-8")
    re_.trim(path, limit=1000)
    kept = path.read_text(encoding="utf-8").splitlines()
    assert kept[-1] == "line 999" and len(path.read_bytes()) <= 500
    assert all(line.startswith("line ") for line in kept), "cut at a line boundary"


# --- reading back ----------------------------------------------------------------------


def _event(time: str, message: str = "boom", kind: str = re_.CRASH, mark: str = "abc") -> object:
    return re_.Event(time, "tv", kind, "ValueError", message, "tv.py:tune", mark)


def test_read_keeps_what_happened_since_and_passes_over_a_broken_line(tmp_path):
    path = tmp_path / re_.LOG_NAME
    re_.append(_event("2026-12-07T10:00:00"), path)
    with path.open("a", encoding="utf-8") as out:
        out.write("{not json\n")
    re_.append(_event("2026-12-07T12:30:00"), path)
    assert [e.time for e in re_.read(path, NOON)] == ["2026-12-07T12:30:00"]
    assert len(re_.read(path)) == 2
    aware = NOON.astimezone()
    assert len(re_.read(path, aware)) == 1, "a zoned window reads local stamps"
    assert re_.read(tmp_path / "none.jsonl") == []


def test_one_finding_per_cause_with_how_often_and_the_newest_detail():
    found = re_.findings(
        [
            _event("2026-12-07T12:01:00", "first"),
            _event("2026-12-07T12:09:00", "newest"),
            _event("2026-12-07T12:05:00", "middle"),
            _event("2026-12-07T12:02:00", "other", mark="def"),
        ]
    )
    assert [f.id for f in found] == ["health::tv::crash::abc", "health::tv::crash::def"]
    crash = found[0]
    assert (crash.count, crash.first, crash.last) == (
        3,
        "2026-12-07T12:01:00",
        "2026-12-07T12:09:00",
    )
    assert crash.summary == "ValueError: newest"
    assert re_.finding_id("my app", "error", "x") == "health::my-app::error::x", "no whitespace"


def test_report_says_each_problem_as_a_failed_line_and_writes_the_evidence(tmp_path):
    out = io.StringIO()
    artifact = tmp_path / "logs" / "runtime-health.json"
    found = re_.findings([_event("2026-12-07T12:01:00")])
    assert re_.report(found, NOON, artifact, notes=["kodi exits dirty"], out=out) == 1
    [line] = out.getvalue().splitlines()
    assert line.startswith("FAILED health::tv::crash::abc - ValueError: boom")
    record = json.loads(artifact.read_text(encoding="utf-8"))
    assert record["since"] == "2026-12-07T12:00:00" and record["notes"] == ["kodi exits dirty"]
    assert record["findings"][0]["id"] == "health::tv::crash::abc"


def test_a_program_in_another_language_reports_findings_it_built_itself(tmp_path):
    """The rule's road for a non-Python program: its script reads its own log and hands
    `report` a `Finding` it built, with no `Event` behind it."""
    out = io.StringIO()
    artifact = tmp_path / "runtime-health.json"
    built = re_.Finding(
        "health::kodi::crash::kodi.exe",
        "kodi.exe stopped (0xc0000005)",
        count=3,
        last="2026-12-07T12:05:00",
        evidence={"dump": "kodi_crashlog.txt"},
    )
    assert re_.report([built], NOON, artifact, out=out) == 1
    assert out.getvalue().splitlines() == [
        "FAILED health::kodi::crash::kodi.exe - kodi.exe stopped (0xc0000005)"
        " (x3, last 2026-12-07T12:05:00)"
    ]
    [kept] = json.loads(artifact.read_text(encoding="utf-8"))["findings"]
    assert kept["evidence"] == {"dump": "kodi_crashlog.txt"} and kept["first"] == ""


def test_nothing_found_is_healthy_and_says_since_when(tmp_path):
    out = io.StringIO()
    assert re_.report([], NOON, tmp_path / "a.json", out=out) == 0
    assert out.getvalue().startswith("healthy: nothing recorded since 2026-12-07T12:00:00")


def test_the_window_is_the_install_devkit_hands_over(monkeypatch):
    assert re_.since_from_env({re_.SINCE_ENV: "2026-12-07T11:00:00"}) == _dt.datetime(
        2026, 12, 7, 11
    )
    assert re_.since_from_env({re_.SINCE_ENV: "not a time"}) is None
    assert re_.since_from_env({}) is None


def test_the_whole_contract_in_one_call(tmp_path, monkeypatch):
    """What a project's `scripts/health.py` can be, end to end."""
    log = tmp_path / re_.LOG_NAME
    re_.append(_event("2026-12-07T10:00:00", "before the install"), log)
    re_.append(_event("2026-12-07T12:30:00", "since", mark="new"), log)
    monkeypatch.setenv(re_.SINCE_ENV, "2026-12-07T12:00:00")
    artifact = tmp_path / "evidence.json"
    assert re_.main(["--app", "tv", "--log", str(log), "--artifact", str(artifact)]) == 1
    [finding] = json.loads(artifact.read_text(encoding="utf-8"))["findings"]
    assert finding["id"] == "health::tv::crash::new"
    out = io.StringIO()
    assert re_.check("tv", tmp_path / "empty.jsonl", NOON, artifact, out=out) == 0
