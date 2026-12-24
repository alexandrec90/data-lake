"""What a freshly woken lake dashboard shows its reader when Postgres answers slowly.

The measurement behind `checks/dashboard-slow-connect.toml`. It starts this checkout's
`scripts/lake-dashboard.py` the way devkit's gateway does, over a root holding one project
whose `DATABASE_URL` is ibkr_trader's with the port of a loopback `Relay`. The relay holds
each new connection for `--connect-seconds` and each reply for `--reply-seconds`, and
changes no byte, so the database, its tables and the page are the real ones.

The page is read as the owner's browser reads it: opened once, then again only when the
page itself asks to be refreshed. A page that asks for no refresh is the one the owner is
left with, so the visit ends there, whatever a later request would have been given.

Prints `whole = 1` when the page the visit ended on lists every table, with no error (else
0); `growing_lists = N`, how many unfinished lists of different lengths were shown, each
saying correctly how many tables were left; `error_pages = N`; `tables_lost = N`; and
`first_table_seconds = N` (`NEVER_S` when none was listed). Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

CHECKOUT = Path(__file__).resolve().parents[1]
PROJECT = "ibkr_trader"
START_S = 300  # `uv run` may have to sync the extras first
WATCH_S = 100
NEVER_S = 9999.0


def tables_listed(page: str) -> int:
    return len(re.findall(r'<tr><td><a href="/db/', page))


def tables_left(page: str) -> int | None:
    """How many tables the page says are still to come, or None when it says nothing."""
    said = re.search(r"surveying[^<]*</span> (\d+) more", page)
    return int(said[1]) if said else None


def refresh_seconds(page: str) -> float | None:
    """How long a browser waits before it loads this page again; None for never."""
    asked = re.search(r'<meta http-equiv="refresh" content="(\d+)">', page)
    return float(asked[1]) if asked else None


def has_error(page: str) -> bool:
    return 'class="err"' in page


def is_whole(page: str) -> bool:
    """Whether the page lists tables, shows no error and is waiting for nothing."""
    return bool(tables_listed(page)) and not has_error(page) and "surveying" not in page


def measure(seen: Iterable[tuple[float, str]]) -> dict[str, float]:
    """The numbers the check bounds, from each page and the seconds it was read at."""
    first, lost, before, errors, whole = NEVER_S, 0, 0, 0, False
    unfinished: set[tuple[int, int]] = set()
    for at, page in seen:
        listed, left = tables_listed(page), tables_left(page)
        if listed and first == NEVER_S:
            first = at
        if listed and left:
            unfinished.add((listed, left))
        lost += max(0, before - listed)
        errors += has_error(page)
        before, whole = listed, is_whole(page)
    # A count of tables left is right when it adds up to the list the visit ended on.
    growing = sum(listed + left == before for listed, left in unfinished) if whole else 0
    return {
        "whole": int(whole),
        "growing_lists": growing,
        "error_pages": errors,
        "tables_lost": lost,
        "first_table_seconds": round(first, 1),
    }


def database_url(env_file: Path) -> str:
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit(f"no DATABASE_URL in {env_file}")


def through(url: str, port: int) -> str:
    """The same database URL, by way of `port` on this PC."""
    parts = urlsplit(url)
    login = parts.netloc.rpartition("@")[0]
    return urlunsplit(parts._replace(netloc=f"{login}@127.0.0.1:{port}"))


class Relay:
    """A loopback TCP relay that holds each new connection for `hold` seconds, and each
    piece of a reply for `reply_hold`."""

    def __init__(self, target: tuple[str, int], hold: float, reply_hold: float = 0.0) -> None:
        self.target, self.hold, self.reply_hold = target, hold, reply_hold
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):  # the listener was closed: done
            while True:
                client, _ = self.listener.accept()
                threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        time.sleep(self.hold)
        with client, contextlib.suppress(OSError), socket.create_connection(self.target) as server:
            replies = (server, client, self.reply_hold)
            back = threading.Thread(target=self._pump, args=replies, daemon=True)
            back.start()
            self._pump(client, server)
            back.join()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket, hold: float = 0.0) -> None:
        with contextlib.suppress(OSError):  # either side hung up
            while data := source.recv(65536):
                time.sleep(hold)
                sink.sendall(data)
        with contextlib.suppress(OSError):
            sink.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        self.listener.close()


def read(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - loopback
        return str(response.read().decode("utf-8"))


def wait_until_served(url: str, server: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"the dashboard exited {server.returncode} before serving")
        try:
            read(url)
        except OSError:
            time.sleep(0.5)
        else:
            return
    raise SystemExit(f"the dashboard served nothing in {START_S} s")


def visit(url: str) -> Iterable[tuple[float, str]]:
    """Each page a browser opened at `url` shows, loading again only as the page asks,
    until one asks for no refresh or `WATCH_S` pass."""
    began = time.monotonic()
    while time.monotonic() - began < WATCH_S:
        page = read(url)
        yield time.monotonic() - began, page
        wait = refresh_seconds(page)
        if wait is None:
            return
        time.sleep(wait)


def stop(server: subprocess.Popen[bytes]) -> None:
    """End `uv` and the Python under it, which outlives a kill of `uv` alone on Windows."""
    if sys.platform == "win32":
        kill = ["taskkill", "/T", "/F", "/PID", str(server.pid)]
        subprocess.run(kill, capture_output=True, check=False)
    server.kill()
    server.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, required=True, help="ibkr_trader's .env")
    parser.add_argument("--connect-seconds", type=float, required=True)
    parser.add_argument("--reply-seconds", type=float, required=True)
    args = parser.parse_args(argv)
    url = database_url(args.env)
    parts = urlsplit(url)
    target = (parts.hostname or "127.0.0.1", parts.port or 5432)
    relay = Relay(target, args.connect_seconds, args.reply_seconds)
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    with tempfile.TemporaryDirectory() as root:
        env = Path(root) / PROJECT / ".env"
        env.parent.mkdir()
        env.write_text(f"DATABASE_URL={through(url, relay.port)}\n", encoding="utf-8")
        command = ["uv", "run", "--extra", "dashboard", "--extra", "archive", "python"]
        command += ["scripts/lake-dashboard.py", "--port", str(port), "--root", root]
        quiet = subprocess.DEVNULL
        server = subprocess.Popen(command, cwd=CHECKOUT, stdout=quiet, stderr=quiet)
        try:
            page = f"http://127.0.0.1:{port}/db/{PROJECT}"
            wait_until_served(page, server)
            numbers = measure(visit(page))
        finally:
            stop(server)
            relay.close()
    for name, value in numbers.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
