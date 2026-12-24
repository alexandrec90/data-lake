"""What a freshly woken lake dashboard shows when connecting to Postgres is slow.

The measurement behind `checks/dashboard-slow-connect.toml`. It starts this checkout's
`scripts/lake-dashboard.py` the way devkit's gateway does, over a root holding one project
whose `DATABASE_URL` is ibkr_trader's with the port of a loopback `Relay`. The relay holds
each new connection for `--connect-seconds`, then passes bytes through untouched, so the
database, its tables and the page are the real ones.

Prints `whole = 1` when the page ended with every table and no error (else 0),
`tables_lost = N` and `first_table_seconds = N` (`NEVER_S` when none was listed). Standard
library only.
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


def is_whole(page: str) -> bool:
    """Whether the page lists tables, shows no error and is waiting for nothing."""
    return bool(tables_listed(page)) and 'class="err"' not in page and "surveying" not in page


def measure(seen: Iterable[tuple[float, str]]) -> dict[str, float]:
    """The numbers the check bounds, from each page and the seconds it was read at."""
    first, lost, before, whole = NEVER_S, 0, 0, False
    for at, page in seen:
        listed = tables_listed(page)
        if listed and first == NEVER_S:
            first = at
        lost += max(0, before - listed)
        before, whole = listed, is_whole(page)
    return {"whole": int(whole), "tables_lost": lost, "first_table_seconds": round(first, 1)}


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
    """A loopback TCP relay that holds each new connection for `hold` seconds."""

    def __init__(self, target: tuple[str, int], hold: float) -> None:
        self.target, self.hold = target, hold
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
            back = threading.Thread(target=self._pump, args=(server, client), daemon=True)
            back.start()
            self._pump(client, server)
            back.join()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):  # either side hung up
            while data := source.recv(65536):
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


def watch(url: str) -> Iterable[tuple[float, str]]:
    """The page twice a second until it is whole, or `WATCH_S` pass."""
    began = time.monotonic()
    while time.monotonic() - began < WATCH_S:
        page = read(url)
        yield time.monotonic() - began, page
        if is_whole(page):
            return
        time.sleep(0.5)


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
    args = parser.parse_args(argv)
    url = database_url(args.env)
    parts = urlsplit(url)
    relay = Relay((parts.hostname or "127.0.0.1", parts.port or 5432), args.connect_seconds)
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
            numbers = measure(watch(page))
        finally:
            stop(server)
            relay.close()
    for name, value in numbers.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
