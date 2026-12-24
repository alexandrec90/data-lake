"""Tests for `checks/dashboard_slow_connect.py`, behind the dashboard-slow-connect check."""

from __future__ import annotations

import importlib.util
import socket
import threading
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from test_project_scripts import load_script

_PATH = Path(__file__).resolve().parent.parent / "checks" / "dashboard_slow_connect.py"
_spec = importlib.util.spec_from_file_location("dashboard_slow_connect", _PATH)
assert _spec and _spec.loader
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

ROW = '<tr><td><a href="/db/ibkr_trader/public/{0}">{0}</a></td><td class="num">1</td></tr>'
REFRESH = '<meta http-equiv="refresh" content="3">'
WAITING = REFRESH + '<p><span class="muted">surveying\N{HORIZONTAL ELLIPSIS}</span></p>'
ERROR = '<p class="err">OperationalError: connection timeout expired</p>'
A, B, C = ROW.format("a"), ROW.format("b"), ROW.format("c")


def more(left: int) -> str:
    return WAITING.replace("</p>", f" {left} more</p>")


def numbers(whole, growing, errors, lost, first):
    return {
        "whole": whole,
        "growing_lists": growing,
        "error_pages": errors,
        "tables_lost": lost,
        "first_table_seconds": first,
    }


def test_a_round_that_fills_in_and_finishes_is_whole():
    seen = [(1.0, WAITING), (22.04, A + more(2)), (25.0, A + more(2)), (28.0, A + B + more(1))]
    assert sc.measure([*seen, (31.0, A + B + C)]) == numbers(1, 2, 0, 0, 22.0)


def test_tables_an_error_replaces_are_lost():
    seen = [(4.1, A + B + more(1)), (34.3, ERROR)]
    assert sc.measure(seen) == numbers(0, 0, 1, 2, 4.1)


def test_a_page_that_never_lists_a_table_is_not_whole():
    assert sc.measure([(1.0, WAITING), (75.4, ERROR)]) == numbers(0, 0, 1, 0, sc.NEVER_S)


def test_an_error_shown_on_the_way_counts_though_the_page_recovers():
    assert sc.measure([(1.0, ERROR), (30.0, A)])["error_pages"] == 1


def test_tables_that_appear_all_at_once_are_no_growing_list():
    assert sc.measure([(1.0, WAITING), (30.0, A + B)]) == numbers(1, 0, 0, 0, 30.0)


@pytest.mark.parametrize("said", [WAITING, more(5)])
def test_a_list_with_no_count_or_a_wrong_one_does_not_count(said):
    assert sc.measure([(1.0, A + said), (4.0, A + B)])["growing_lists"] == 0


def _visit(monkeypatch, pages):
    served, waits = iter(pages), []
    monkeypatch.setattr(sc, "read", lambda url: next(served))
    monkeypatch.setattr(sc.time, "sleep", waits.append)
    return [page for _, page in sc.visit("http://x")], waits


def test_a_visit_loads_again_only_as_the_page_asks(monkeypatch):
    pages = [WAITING, A + more(1), A + B]
    assert _visit(monkeypatch, pages) == (pages, [3.0, 3.0])


def test_a_visit_ends_on_an_error_page_that_does_not_refresh(monkeypatch):
    seen, _ = _visit(monkeypatch, [WAITING, ERROR, A])
    assert seen == [WAITING, ERROR]


def test_the_dashboards_own_pages_are_read_as_what_they_say():
    ld = load_script("lake-dashboard.py")
    db = ld.Database("ibkr_trader", "postgresql://h/d")
    table = ld.TableInfo("public", "a", 1)
    surveys = ld.Surveyor()

    def shown(survey=None):
        if survey is not None:
            surveys._store(("db", db.url), survey)
        page = ld.render_database(db, surveys)
        asks = sc.refresh_seconds(page) is not None
        return sc.tables_listed(page), sc.tables_left(page), asks, sc.is_whole(page)

    now = datetime.now(UTC)
    assert shown() == (0, None, True, False)
    assert shown(ld.DatabaseSurvey(now, (table,), remaining=4)) == (1, 4, True, False)
    assert shown(ld.DatabaseSurvey(now, (table,))) == (1, None, False, True)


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
        relay = sc.Relay(server.getsockname(), hold=0.2, reply_hold=0.2)
        try:
            began = time.monotonic()
            with socket.create_connection(("127.0.0.1", relay.port), timeout=10) as client:
                client.sendall(b"hello")
                assert client.recv(100) == b"HELLO"
            assert time.monotonic() - began >= 0.38
        finally:
            relay.close()


def test_the_runner_outlasts_the_script_and_the_bounds_fit_its_watch():
    toml = tomllib.loads(_PATH.with_name("dashboard-slow-connect.toml").read_text("utf-8"))
    assert toml["timeout"] >= sc.START_S + sc.WATCH_S + 60
    assert toml["measure"]["first_table_seconds"]["max"] < sc.WATCH_S
