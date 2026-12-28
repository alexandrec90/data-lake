"""Windows' own record of shutdowns and the programs that held them up.

Read by the two shutdown checks beside it, `weed_shutdown.py` and `syncthing_shutdown.py`.
Windows writes one System-log event when a shutdown or restart starts (User32 1074) and
another for each program still running 5 s into it (winsrvext 100, "Process <path> is
delaying system shutdown after 5000 milliseconds.") or longer (101). One that refuses the
shutdown, or is ended as hung, is in the Application log (Winsrv 10001, 10002).

Standard library only; the logs are read through PowerShell's Get-WinEvent, which needs no
elevation for them.
"""

from __future__ import annotations

import json
import subprocess

# A shutdown's programs are all asked to close within its first minute; two leave room.
WINDOW_S = 120

# Get-WinEvent fails when nothing matches, a usual case: the System log here keeps only
# days, so that is "no events", and the catch keeps the exit code for a real failure.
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
OLDEST = (
    "(Get-WinEvent -ErrorAction Stop -LogName System -Oldest -MaxEvents 1)"
    ".TimeCreated.ToUniversalTime().ToString('o')"
)


def _powershell(command: str) -> str:
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def read_events() -> list[dict]:
    """Each event as `{"t": ISO-8601 UTC, "provider", "id", "message"}`."""
    out = _powershell(QUERY)
    if not out:
        return []
    parsed = json.loads(out)
    return parsed if isinstance(parsed, list) else [parsed]


def oldest_event() -> str:
    """When the System log's first event still held was written, as `read_events` gives it."""
    return _powershell(OLDEST)
