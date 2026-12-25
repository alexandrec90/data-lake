#!/usr/bin/env python3
"""Keep Syncthing up on a PC that mirrors its archive to the other PCs.

Each PC owns one send-only folder, its own `data/archive`, and receives each other PC's
into `%USERPROFILE%/pool/<host>/archive`. Syncthing's own configuration -- devices,
folders, the Tailscale listen address -- lives in `HOME/config.xml` and is not this
script's: `install` refuses a PC that has none, so it never starts an unconfigured
Syncthing, whose defaults announce it and use public relays.

    install     deploy this script, register the task, restart Syncthing under it
    update      install again where it is installed, and nothing on any other PC
    run         the supervisor the task starts: Syncthing, restarted whenever it exits
    stop        end the supervisor and Syncthing

The task's triggers are a logon and a called-off shutdown, and the supervisor does the
restarting. A repeating trigger is what it had when it was made by hand, and every one of
those fires found the last run going and was recorded by the scheduler as refused.

**The supervisor ends Syncthing when Windows shuts down.** Left to Windows, Syncthing
usually leaves in a second, but on 2026-12-25 it never began to, and the owner's shutdown
stopped on a nameless program: `syncthing.exe` runs with no window, so the screen had no
title to show. So the supervisor owns a hidden window Windows asks first (`GOES_FIRST`),
asks Syncthing to exit over its own API, and ends it if it is still there after `GRACE_S`,
inside the 5 s Windows allows. `archive-sync.log` beside the config says when each step ran.

Standard library only: the task runs it under the machine's Python.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

_LOCAL = Path(os.environ.get("LOCALAPPDATA", Path.home()))
HOME = _LOCAL / "Syncthing"
SYNCTHING = _LOCAL / "Microsoft" / "WinGet" / "Links" / "syncthing.exe"
TASK_NAME = "Syncthing pool"
SCRIPT_NAME = "archive-sync.py"
RESTART_DELAY_S = 30
SHUTDOWN_TIMEOUT_S = 30
# The System log's "the attempt to restart/shutdown computer failed" (User32, 1073): a
# shutdown ends the supervisor before an application vetoes it, and no logon follows.
# `storage-node.py` has the incident.
SHUTDOWN_ABORTED_QUERY = (
    "<QueryList><Query Id='0' Path='System'><Select Path='System'>"
    "*[System[Provider[@Name='User32'] and EventID=1073]]"
    "</Select></Query></QueryList>"
)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Windows calls a program still running 5 s into a shutdown one that is delaying it.
GRACE_S = 3.0
ASK_TIMEOUT_S = 1.0
# The shutdown level a program may take: every one starts at 0x280, and a higher one is
# asked sooner, so Syncthing is gone before Windows gets to it.
GOES_FIRST = 0x300
WM_ENDSESSION = 0x0016
LOG_NAME = "archive-sync.log"
WINDOW_CLASS = "ArchiveSyncShutdown"


def serve_args(home: Path) -> list[str]:
    """Syncthing's command line: no browser, no self-upgrade, its log beside its config."""
    return [
        str(SYNCTHING),
        "serve",
        f"--home={home}",
        "--no-browser",
        "--no-upgrade",
        f"--log-file={home / 'syncthing.log'}",
    ]


def task_script(pythonw: Path, script: Path) -> str:
    """PowerShell registering the task that starts the supervisor, hidden."""
    return "; ".join(
        [
            f"$a = New-ScheduledTaskAction -Execute '{pythonw}' -Argument '\"{script}\" run'",
            '$t = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\\$env:USERNAME"',
            # New-ScheduledTaskTrigger has no event trigger; the CIM class is the cmdlet's.
            "$e = Get-CimClass -ClassName MSFT_TaskEventTrigger"
            " -Namespace Root/Microsoft/Windows/TaskScheduler | New-CimInstance -ClientOnly",
            "$e.Enabled = $true",
            f'$e.Subscription = "{SHUTDOWN_ABORTED_QUERY}"',
            "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew",
            f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Trigger @($t, $e) "
            "-Settings $s -Force | Out-Null",
        ]
    )


def shut_down(home: Path) -> None:
    """Ask the Syncthing on `home` to exit; none running is the usual case, not an error."""
    argv = [str(SYNCTHING), "cli", f"--home={home}", "operations", "shutdown"]
    try:
        subprocess.run(
            argv, capture_output=True, timeout=SHUTDOWN_TIMEOUT_S, creationflags=NO_WINDOW
        )
    except subprocess.TimeoutExpired:
        pass  # the supervisor's loop tries its start again until the old one is gone


def stop(home: Path = HOME) -> None:
    subprocess.run(["schtasks", "/End", "/TN", TASK_NAME], capture_output=True)
    shut_down(home)


def note(home: Path, message: str) -> None:
    """One dated line in the supervisor's own log."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with (home / LOG_NAME).open("a", encoding="utf-8") as log:
        log.write(f"{stamp} {message}\n")


def exit_request(home: Path) -> urllib.request.Request | None:
    """The API call that makes the Syncthing on `home` exit; None when its config names no
    plain-http address and key. Not the `cli` of `shut_down`: that is a new program, and
    starting one while the session is ending may fail."""
    try:
        gui = ET.parse(home / "config.xml").getroot().find("gui")
    except (OSError, ET.ParseError):
        return None
    if gui is None or gui.get("tls") == "true":
        return None
    address, key = gui.findtext("address"), gui.findtext("apikey")
    if not address or not key:
        return None
    url = f"http://{address}/rest/system/shutdown"
    return urllib.request.Request(url, method="POST", headers={"X-API-Key": key})


class Supervisor:
    """Syncthing on `home`, restarted whenever it exits, until the session ends."""

    def __init__(self, home: Path, end_tree: Callable[[int], None]) -> None:
        self.home = home
        self.end_tree = end_tree
        self.ending, self.ended = threading.Event(), threading.Event()
        self.serving: subprocess.Popen | None = None

    def keep_up(self) -> None:
        while not self.ending.is_set():
            self.serving = subprocess.Popen(serve_args(self.home), creationflags=NO_WINDOW)
            if self.ending.is_set():  # the session ended while it was starting
                self.end_tree(self.serving.pid)
            self.serving.wait()
            self.ending.wait(RESTART_DELAY_S)
        # Returning ends the process, and with it the thread still writing how it went.
        self.ended.wait(GRACE_S)

    def session_ending(self) -> None:
        """Have Syncthing gone within `GRACE_S`, and start no other."""
        self.ending.set()
        try:
            self._end_serving(time.monotonic() + GRACE_S)
        finally:
            self.ended.set()

    def _end_serving(self, deadline: float) -> None:
        serving = self.serving
        if serving is None or serving.poll() is not None:
            return
        note(self.home, "the session is ending: asking Syncthing to exit")
        if request := exit_request(self.home):
            try:
                urllib.request.urlopen(request, timeout=ASK_TIMEOUT_S).close()  # noqa: S310 - http, built above
            except OSError as exc:
                note(self.home, f"it did not take the request: {exc}")
        try:
            serving.wait(max(0.0, deadline - time.monotonic()))
            note(self.home, "Syncthing exited")
        except subprocess.TimeoutExpired:
            note(self.home, f"still running after {GRACE_S:g} s: ending it")
            self.end_tree(serving.pid)


def session_over(message: int, wparam: int) -> bool:
    """Whether a window message says the session really ends: Windows sends the same one
    with 0 when another program has called the shutdown off."""
    return message == WM_ENDSESSION and bool(wparam)


def job_of_this_process() -> Callable[[int], None]:
    """Put this process in a job, which everything it starts joins, and return what ends
    the lot: Syncthing is two processes, and ending the first leaves the second running."""
    if sys.platform != "win32":
        return lambda pid: os.kill(pid, 15)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    job = kernel.CreateJobObjectW(None, None)
    if not job or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())
    return lambda _pid: kernel.TerminateJobObject(job, 0)


def watch_session(on_end: Callable[[], None]) -> threading.Thread | None:
    """Call `on_end` when Windows ends the session, before Windows asks other programs to
    close. Returns once the hidden window is up; None where there is no Windows."""
    if sys.platform != "win32":
        return None
    ready, failed = threading.Event(), []
    watcher = threading.Thread(target=_own_window, args=(on_end, ready, failed), daemon=True)
    watcher.start()
    ready.wait()
    if failed:
        raise failed[0]
    return watcher


def _own_window(on_end: Callable[[], None], ready: threading.Event, failed: list) -> None:
    """Own the hidden window and serve its messages. A plain top-level window: a
    message-only one is never told of a shutdown."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    message_args = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    procedure = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, *message_args)
    user.DefWindowProcW.argtypes = message_args
    user.DefWindowProcW.restype = ctypes.c_ssize_t

    class WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("procedure", procedure),
            ("class_extra", ctypes.c_int),
            ("window_extra", ctypes.c_int),
            ("instance", wintypes.HINSTANCE),
            ("icon", wintypes.HANDLE),
            ("cursor", wintypes.HANDLE),
            ("background", wintypes.HANDLE),
            ("menu", wintypes.LPCWSTR),
            ("name", wintypes.LPCWSTR),
        ]

    @procedure
    def on_message(window, message, wparam, lparam):
        if session_over(message, wparam):
            on_end()
            return 0
        return user.DefWindowProcW(window, message, wparam, lparam)

    user.CreateWindowExW.restype = wintypes.HWND
    user.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        *[ctypes.c_int] * 4,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, *[wintypes.UINT] * 2]
    window_class = WindowClass(procedure=on_message, name=WINDOW_CLASS)
    up = (
        kernel.SetProcessShutdownParameters(GOES_FIRST, 0)
        and user.RegisterClassW(ctypes.byref(window_class))
        and user.CreateWindowExW(
            0, WINDOW_CLASS, "Syncthing pool", 0, 0, 0, 0, 0, None, None, None, None
        )
    )
    if not up:
        failed.append(ctypes.WinError(ctypes.get_last_error()))
    ready.set()
    message = wintypes.MSG()
    while up and user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        user.DispatchMessageW(ctypes.byref(message))


def run(home: Path = HOME) -> None:
    """Keep Syncthing running until the task is stopped or the session ends.

    One already running is an orphan -- the task starts one supervisor at a time -- and
    holds the database lock the new one needs, so it is shut down first.
    """
    shut_down(home)
    supervisor = Supervisor(home, job_of_this_process())
    try:
        watch_session(supervisor.session_ending)
    except OSError as exc:  # a mirror with a slow shutdown beats no mirror
        note(home, f"Windows will not say when the session ends: {exc}")
    supervisor.keep_up()


def install(home: Path = HOME) -> None:
    for needed in (home / "config.xml", SYNCTHING):
        if not needed.is_file():
            raise RuntimeError(f"{needed} is missing: Syncthing is not set up on this PC")
    script = home / SCRIPT_NAME
    if Path(__file__).resolve() != script.resolve():
        shutil.copyfile(__file__, script)
    pythonw = Path(sys.base_prefix) / "pythonw.exe"
    argv = ["powershell", "-NoProfile", "-Command", task_script(pythonw, script)]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode != 0:
        detail = (out.stderr or out.stdout or "").strip()
        raise RuntimeError(f"Register-ScheduledTask exited {out.returncode}: {detail}")
    # Re-registering leaves the old instance running, and the task ignores a start while
    # one runs.
    stop(home)
    subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], check=True, capture_output=True)
    print(f"task '{TASK_NAME}' registered and started, running {script}")


def update(home: Path = HOME) -> None:
    """`install` again where it has run before, so one command serves every PC."""
    if not (home / SCRIPT_NAME).is_file():
        print("Syncthing is not set up on this PC: nothing to update")
        return
    install(home)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = {"install": install, "update": update, "run": run, "stop": stop}
    parser.add_argument("command", choices=tuple(commands))
    command = parser.parse_args(argv).command
    try:
        commands[command]()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
