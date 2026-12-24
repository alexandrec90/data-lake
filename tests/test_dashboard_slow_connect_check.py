"""Tests for `checks/dashboard_slow_connect.py`, behind the dashboard-slow-connect check."""

from __future__ import annotations

import importlib.util
import socket
import threading
import time
import tomllib
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "checks" / "dashboard_slow_connect.py"
_spec = importlib.util.spec_from_file_location("dashboard_slow_connect", _PATH)
assert _spec and _spec.loader
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

ROW = '<tr><td><a href="/db/ibkr_trader/public/{0}">{0}</a></td><td class="num">1</td></tr>'
WAITING = "<p>surveying</p>"
ERROR = '<p class="err">OperationalError: connection timeout expired</p>'
A, B = ROW.format("a"), ROW.format("b")


def test_a_round_that_fills_in_and_finishes_is_whole():
    seen = [(1.0, WAITING), (22.04, A + WAITING), (25.0, A + B)]
    assert sc.measure(seen) == {"whole": 1, "tables_lost": 0, "first_table_seconds": 22.0}


def test_tables_an_error_replaces_are_lost():
    seen = [(4.1, A + B + WAITING), (34.3, ERROR)]
    assert sc.measure(seen) == {"whole": 0, "tables_lost": 2, "first_table_seconds": 4.1}


def test_a_page_that_never_lists_a_table_is_not_whole():
    assert sc.measure([(1.0, WAITING), (75.4, ERROR)]) == {
        "whole": 0,
        "tables_lost": 0,
        "first_table_seconds": sc.NEVER_S,
    }


@pytest.mark.parametrize("beside", [WAITING, ERROR])
def test_tables_beside_an_error_or_a_wait_are_not_whole(beside):
    assert not sc.is_whole(A + beside)


def test_through_keeps_the_login_and_database():
    login = "trader:p%40w"  # apart from the URLs, which detect-secrets reads as a credential
    url = f"postgresql+psycopg://{login}@127.0.0.1:5433/ibkr_trader"
    assert sc.through(url, 9) == f"postgresql+psycopg://{login}@127.0.0.1:9/ibkr_trader"


def test_database_url_is_read_from_the_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text('A=1\nDATABASE_URL="postgresql://u@h/d"\n', encoding="utf-8")
    assert sc.database_url(env) == "postgresql://u@h/d"
    env.write_text("A=1\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        sc.database_url(env)


def test_the_relay_holds_a_connection_then_passes_bytes_both_ways():
    def echo(server: socket.socket) -> None:
        peer, _ = server.accept()
        with peer:
            peer.sendall(peer.recv(100).upper())

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=echo, args=(server,), daemon=True).start()
        relay = sc.Relay(server.getsockname(), hold=0.2)
        try:
            began = time.monotonic()
            with socket.create_connection(("127.0.0.1", relay.port), timeout=10) as client:
                client.sendall(b"hello")
                assert client.recv(100) == b"HELLO"
            assert time.monotonic() - began >= 0.19
        finally:
            relay.close()


def test_the_runner_outlasts_the_script_and_the_bounds_fit_its_watch():
    toml = tomllib.loads(_PATH.with_name("dashboard-slow-connect.toml").read_text("utf-8"))
    assert toml["timeout"] >= sc.START_S + sc.WATCH_S + 60
    assert toml["measure"]["first_table_seconds"]["max"] < sc.WATCH_S
