"""Tests for `scripts/archive-sync.py`, the task that keeps Syncthing running.

No Syncthing and no scheduled task: every command runs against a faked subprocess.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from test_project_scripts import REPO_ROOT, load_script

sync = load_script("archive-sync.py")


@pytest.fixture
def ran(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake(argv, **_kwargs):
        calls.append([str(arg) for arg in argv])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sync.subprocess, "run", fake)
    return calls


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A PC Syncthing is set up on."""
    exe = tmp_path / "syncthing.exe"
    exe.touch()
    monkeypatch.setattr(sync, "SYNCTHING", exe)
    home = tmp_path / "Syncthing"
    home.mkdir()
    (home / "config.xml").touch()
    return home


def test_the_manifest_claims_the_task_the_script_registers():
    """devkit judges a task by its name in `[schedule]`; a rename of one is of both."""
    manifest = tomllib.loads((REPO_ROOT / ".devkit.toml").read_text(encoding="utf-8"))
    assert sync.TASK_NAME in manifest["schedule"]["tasks"]


def test_serve_neither_opens_a_browser_nor_upgrades_itself(tmp_path):
    args = sync.serve_args(tmp_path)
    assert args[1] == "serve"
    assert {"--no-browser", "--no-upgrade", f"--home={tmp_path}"} <= set(args)


def test_the_task_starts_on_events_alone():
    """A repeating trigger finds the resident supervisor running and is recorded as a
    refused start, which reads as a failing job."""
    script = sync.task_script(Path("C:/py/pythonw.exe"), Path("C:/s/archive-sync.py"))
    assert "-AtLogOn" in script and "EventID=1073" in script
    assert "Repetition" not in script and "-Once" not in script
    assert "IgnoreNew" in script and "-ExecutionTimeLimit 0" in script
    assert "'\"" + str(Path("C:/s/archive-sync.py")) + "\" run'" in script


def test_install_deploys_registers_then_restarts(home, ran):
    sync.install(home)
    assert (home / sync.SCRIPT_NAME).read_bytes() == Path(sync.__file__).read_bytes()
    register, end, shutdown, start = ran
    assert "Register-ScheduledTask" in register[-1]
    assert end[:2] == ["schtasks", "/End"]
    assert shutdown[-2:] == ["operations", "shutdown"]
    assert start[:2] == ["schtasks", "/Run"]


def test_update_installs_again_only_where_it_is_installed(home, ran, capsys):
    sync.update(home)
    assert ran == [] and "nothing to update" in capsys.readouterr().out
    (home / sync.SCRIPT_NAME).write_text("an older copy", encoding="utf-8")
    sync.update(home)
    assert (home / sync.SCRIPT_NAME).read_bytes() == Path(sync.__file__).read_bytes()
    assert ran[-1][:2] == ["schtasks", "/Run"]


@pytest.mark.parametrize("missing", ["config.xml", "syncthing.exe"])
def test_install_refuses_a_pc_syncthing_is_not_set_up_on(home, ran, missing):
    target = sync.SYNCTHING if missing == "syncthing.exe" else home / missing
    target.unlink()
    with pytest.raises(RuntimeError, match="not set up"):
        sync.install(home)
    assert ran == []


def test_a_refused_registration_stops_nothing(home, monkeypatch):
    calls: list[list[str]] = []

    def refused(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "Access is denied.")

    monkeypatch.setattr(sync.subprocess, "run", refused)
    with pytest.raises(RuntimeError, match="Access is denied"):
        sync.install(home)
    assert len(calls) == 1, "Syncthing is left running under the task it had"


class Serving:
    """A Syncthing that has run and, unless it `hangs`, exits when waited for."""

    pid = 41

    def __init__(self, hangs: bool = False, exited: bool = False) -> None:
        self.hangs, self.exited = hangs, exited
        self.waits: list[float | None] = []

    def poll(self):
        return 0 if self.exited else None

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.hangs:
            raise subprocess.TimeoutExpired("syncthing", timeout)
        return 0


def test_run_ends_an_orphan_then_restarts_syncthing_whenever_it_exits(home, ran, monkeypatch):
    monkeypatch.setattr(sync, "RESTART_DELAY_S", 0)
    monkeypatch.setattr(sync, "job_of_this_process", lambda: lambda _pid: None)
    told: list = []
    monkeypatch.setattr(sync, "watch_session", told.append)

    def start(argv, **_kwargs):
        ran.append(argv)
        if len(ran) == 3:
            told[0]()  # the session ends while this one starts
        return Serving()

    monkeypatch.setattr(sync.subprocess, "Popen", start)
    sync.run(home)
    assert ran[0][-2:] == ["operations", "shutdown"]
    assert [call[1] for call in ran[1:]] == ["serve", "serve"]


def test_a_syncthing_started_as_the_session_ended_is_ended_too(home, monkeypatch):
    ended: list[int] = []
    supervisor = sync.Supervisor(home, ended.append)

    def start(_argv, **_kwargs):
        supervisor.session_ending()
        return Serving()

    monkeypatch.setattr(sync.subprocess, "Popen", start)
    supervisor.keep_up()
    assert ended == [Serving.pid]


def test_the_supervisor_outlives_the_thread_that_ends_syncthing(home, monkeypatch):
    """Rehearsed on DESKTOP-ML5F3PJ, Syncthing left in 0.2 s and the log never said so: the
    supervisor had returned first, and its process took the thread with it."""
    supervisor = sync.Supervisor(home, lambda _pid: None)
    exited = threading.Event()

    class Slow(Serving):
        def wait(self, timeout=None):
            if timeout is None:  # the supervisor's own wait
                supervisor.ending.wait()
                return 0
            exited.wait(0.3)
            return 0

    monkeypatch.setattr(sync.subprocess, "Popen", lambda *_a, **_k: Slow())
    main = threading.Thread(target=supervisor.keep_up)
    main.start()
    while supervisor.serving is None:
        pass
    ending = threading.Thread(target=supervisor.session_ending)
    ending.start()
    main.join(5)
    assert "Syncthing exited" in (home / sync.LOG_NAME).read_text(encoding="utf-8")
    ending.join(5)


CONFIG = (
    '<configuration><gui enabled="true" tls="{tls}"><address>127.0.0.1:{port}</address>'
    "<apikey>{key}</apikey></gui></configuration>"
)


def configure(home: Path, port: int = 1, tls: str = "false", key: str = "made-up") -> None:
    (home / "config.xml").write_text(CONFIG.format(port=port, tls=tls, key=key), encoding="utf-8")


def test_the_session_ending_asks_syncthing_to_exit_and_starts_no_other(home):
    asked: list[tuple[str, str | None]] = []

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append((self.path, self.headers["X-API-Key"]))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Api) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        configure(home, server.server_port)
        ended: list[int] = []
        supervisor = sync.Supervisor(home, ended.append)
        supervisor.serving = Serving()
        supervisor.session_ending()
    assert asked == [("/rest/system/shutdown", "made-up")]
    assert ended == [] and supervisor.ending.is_set()
    assert supervisor.serving.waits[0] <= sync.GRACE_S
    log = (home / sync.LOG_NAME).read_text(encoding="utf-8")
    assert "asking Syncthing to exit" in log and "Syncthing exited" in log


def test_a_syncthing_that_does_not_exit_is_ended_inside_windows_grace(home):
    """2026-12-25 00:58: it never began to exit, and the shutdown stopped on it at 5 s."""
    configure(home)  # nothing listens there
    ended: list[int] = []
    supervisor = sync.Supervisor(home, ended.append)
    supervisor.serving = Serving(hangs=True)
    supervisor.session_ending()
    assert ended == [Serving.pid]
    assert sync.GRACE_S + 1 < 5, "Windows names a program at 5 s"
    log = (home / sync.LOG_NAME).read_text(encoding="utf-8")
    assert "did not take the request" in log and "ending it" in log


def test_a_syncthing_already_gone_is_not_asked(home):
    supervisor = sync.Supervisor(home, lambda _pid: pytest.fail("nothing to end"))
    supervisor.session_ending()
    supervisor.serving = Serving(exited=True)
    supervisor.session_ending()
    assert not (home / sync.LOG_NAME).exists()


def test_a_note_is_one_dated_line_after_the_last(home):
    sync.note(home, "first")
    sync.note(home, "second")
    first, second = (home / sync.LOG_NAME).read_text(encoding="utf-8").splitlines()
    assert first.endswith(" first") and second.endswith(" second")
    assert first[:2] == "20" and first[4] == "-"


def test_no_exit_request_without_a_plain_address_and_a_key(home):
    assert sync.exit_request(home) is None, "an empty config"
    configure(home, tls="true")
    assert sync.exit_request(home) is None
    configure(home, key="")
    assert sync.exit_request(home) is None
    (home / "config.xml").write_text("<configuration/>", encoding="utf-8")
    assert sync.exit_request(home) is None


def test_only_a_shutdown_that_goes_through_ends_the_session():
    assert sync.session_over(sync.WM_ENDSESSION, 1)
    assert not sync.session_over(sync.WM_ENDSESSION, 0), "called off by another program"
    assert not sync.session_over(0x0011, 1), "WM_QUERYENDSESSION only asks"


# What Windows does at a shutdown, done to a supervisor of its own: a parent whose child
# starts a grandchild, as Syncthing does, and a window sent the message Windows sends.
REHEARSAL = """
import ctypes, importlib.util, subprocess, sys
spec = importlib.util.spec_from_file_location("archive_sync", sys.argv[1])
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)
end = sync.job_of_this_process()
nap = "import time; time.sleep(60)"
inner = "import subprocess, sys; print('up', flush=True); subprocess.run([sys.executable, '-c', %r])"
child = subprocess.Popen([sys.executable, "-c", inner % nap], stdout=subprocess.PIPE)
child.stdout.readline()
sync.watch_session(lambda: (print("told", flush=True), end(child.pid)))
user = ctypes.windll.user32
user.FindWindowW.restype = ctypes.c_void_p
window = ctypes.c_void_p(user.FindWindowW(sync.WINDOW_CLASS, None))
user.SendMessageW(window, sync.WM_ENDSESSION, 0, 0)
print("kept on", flush=True)
user.SendMessageW(window, sync.WM_ENDSESSION, 1, 0)
print("outlived it", flush=True)
"""


def test_windows_ending_the_session_reaches_the_window_and_ends_the_tree():
    """Run for real, in a process of its own: the pipe closes only once every process that
    held it is gone, so the call returning at all is the grandchild ended."""
    if sys.platform != "win32":
        assert sync.watch_session(lambda: None) is None, "no Windows, no window"
        return
    argv = [sys.executable, "-c", REHEARSAL, str(sync.__file__)]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    assert done.stderr == ""
    assert done.stdout.splitlines() == ["kept on", "told"]


def test_a_window_windows_refuses_leaves_syncthing_kept_up(home, ran, monkeypatch):
    def refused(_on_end):
        raise OSError("no window station")

    monkeypatch.setattr(sync, "job_of_this_process", lambda: lambda _pid: None)
    monkeypatch.setattr(sync, "watch_session", refused)
    monkeypatch.setattr(sync.Supervisor, "keep_up", lambda _self: ran.append(["kept up"]))
    sync.run(home)
    assert ran[-1] == ["kept up"]
    assert "no window station" in (home / sync.LOG_NAME).read_text(encoding="utf-8")


def test_a_shutdown_that_hangs_is_not_fatal(home, monkeypatch):
    def hang(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(sync.subprocess, "run", hang)
    sync.shut_down(home)


def test_stop_ends_the_supervisor_before_syncthing(home, ran):
    sync.stop(home)
    assert [call[-1] for call in ran] == [sync.TASK_NAME, "shutdown"]


def test_main_reports_a_refusal_and_fails(monkeypatch, capsys):
    def refuse():
        raise RuntimeError("not set up")

    monkeypatch.setattr(sync, "install", refuse)
    assert sync.main(["install"]) == 1
    assert "error: not set up" in capsys.readouterr().err
    monkeypatch.setattr(sync, "stop", lambda: None)
    assert sync.main(["stop"]) == 0
