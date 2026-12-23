"""`scripts/lake-dashboard.py` served over real HTTP: the end-to-end and performance tests
`.claude/rules/dashboards.md` asks of a dashboard devkit's gateway serves.

The default tier: the databases are SQLite files in a temp directory named by a sibling
checkout's `.env`, the server is the script's own `ThreadingHTTPServer` on a loopback port
of its choosing, and nothing reaches the pool or a Postgres.
"""

from __future__ import annotations

import http.client
import importlib.util
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import create_engine, text

from test_project_scripts import load_script

dash = load_script("lake-dashboard.py")
REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_dashboard_tests() -> ModuleType:
    """The vendored timing helper, by path: `scripts/hooks` is not a package."""
    path = REPO_ROOT / "scripts" / "hooks" / "dashboard_tests.py"
    spec = importlib.util.spec_from_file_location("_lake_dashboard_tests", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclass resolves annotations through it
    spec.loader.exec_module(module)
    return module


timing = _load_dashboard_tests()


def _sqlite_checkout(root: Path, project: str) -> None:
    """A sibling checkout whose `.env` names a SQLite database holding `listings`."""
    checkout = root / project
    checkout.mkdir(parents=True)
    url = f"sqlite:///{(checkout / 'lake.db').as_posix()}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE listings (id INTEGER PRIMARY KEY, title TEXT)"))
        connection.execute(text("INSERT INTO listings (title) VALUES ('loft'), ('studio')"))
    engine.dispose()
    (checkout / ".env").write_text(f"DATABASE_URL={url}\n", encoding="utf-8")


@contextmanager
def _serving(root: Path, surveyor) -> Iterator[str]:
    """The dashboard over `root`'s checkouts with `surveyor` as its worker, as a base URL."""
    server = dash.ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(root, surveyor))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    surveyor.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        surveyor.stop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture
def served(tmp_path) -> Iterator[str]:
    """The dashboard once its worker has surveyed `tmp_path`'s one checkout."""
    _sqlite_checkout(tmp_path, "app")
    surveyor = dash.Surveyor(tmp_path, lake_root=tmp_path / "absent")
    with _serving(tmp_path, surveyor) as url:
        assert surveyor.wait(timeout=30), "the worker never finished its first round"
        yield url


@pytest.fixture
def held(tmp_path) -> Iterator[tuple[str, threading.Event]]:
    """The dashboard while its worker is stuck on the first database it surveys: a
    stand-in engine factory that blocks until the yielded event is set."""
    _sqlite_checkout(tmp_path, "app")
    release, reached = threading.Event(), threading.Event()

    def blocking_engine(url):
        reached.set()
        release.wait(timeout=30)
        return dash.open_engine(url)

    surveyor = dash.Surveyor(tmp_path, engine_for=blocking_engine, lake_root=tmp_path / "absent")
    with _serving(tmp_path, surveyor) as url:
        assert reached.wait(timeout=10), "the worker never reached the database"
        try:
            yield url, release
        finally:
            release.set()


def _get(url: str) -> tuple[int, str]:
    host_port = url.split("//", 1)[1].split("/", 1)
    host, port = host_port[0].split(":")
    target = "/" + (host_port[1] if len(host_port) > 1 else "")
    connection = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        connection.request("GET", target)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8")
    finally:
        connection.close()


PAGES = ("/", "/db/app", "/db/app/main/listings")


@pytest.mark.dashboard_e2e
def test_each_page_is_served_with_the_data_it_shows(served):
    status, index = _get(served + "/")
    assert status == 200 and 'href="/db/app"' in index
    assert "<th>tables</th><th>size</th><th>updated</th>" in index and "surveying" not in index
    status, database = _get(served + "/db/app")
    assert status == 200 and "listings" in database and "1 tables" in database
    status, table = _get(served + "/db/app/main/listings?limit=1")
    assert status == 200 and "loft" in table and "studio" not in table
    assert _get(served + "/db/nowhere")[0] == 404


@pytest.mark.dashboard_e2e
def test_a_checkout_added_while_serving_appears_then_is_surveyed(served, tmp_path):
    assert 'href="/db/late"' not in _get(served + "/")[1]
    _sqlite_checkout(tmp_path, "late")
    assert 'href="/db/late"' in _get(served + "/")[1]  # listed at once, surveyed next
    deadline = time.monotonic() + 30
    while "surveying" in (page := _get(served + "/db/late")[1]):
        assert time.monotonic() < deadline, "the worker never surveyed the new checkout"
        time.sleep(0.1)
    assert "1 tables" in page


@pytest.mark.dashboard_e2e
def test_a_page_opened_before_the_survey_is_ready_waits_and_refreshes(held):
    url, release = held
    status, index = _get(url + "/")
    assert status == 200 and 'href="/db/app"' in index
    assert "surveying" in index and 'http-equiv="refresh"' in index
    status, database = _get(url + "/db/app")
    assert status == 200 and "surveying" in database and 'http-equiv="refresh"' in database
    release.set()
    deadline = time.monotonic() + 30
    while "surveying" in (database := _get(url + "/db/app")[1]):
        assert time.monotonic() < deadline, "the page never showed the finished survey"
        time.sleep(0.1)
    assert "1 tables" in database and 'http-equiv="refresh"' not in database


@pytest.mark.dashboard_perf
def test_a_woken_dashboard_answers_while_its_imports_still_run(tmp_path, monkeypatch):
    """The wake at 22:30 on 2026-12-22, through `main`: the port was bound, the imports ran
    before `serve_forever` on a PC at 100% CPU, and the acceptance check's request sat in
    the backlog until its 30 s ran out (`TimeoutError: timed out`)."""
    _sqlite_checkout(tmp_path, "app")
    importing, imported = threading.Event(), threading.Event()
    servers = []

    def slow_imports():
        importing.set()
        imported.wait(timeout=30)

    class Server(dash.ThreadingHTTPServer):
        def __init__(self, *args):
            super().__init__(*args)
            servers.append(self)

    def no_import(*_args):
        raise AssertionError("a page imported SQLAlchemy while the worker was importing it")

    monkeypatch.setattr(dash, "warm_imports", slow_imports)
    monkeypatch.setattr(dash, "ThreadingHTTPServer", Server)
    monkeypatch.setattr(dash, "REPO_ROOT", tmp_path / "absent")
    argv = ["--port", "0", "--root", str(tmp_path)]
    running = threading.Thread(target=dash.main, args=(argv,), daemon=True)
    running.start()
    try:
        assert importing.wait(timeout=10), "the imports never started"
        url = f"http://127.0.0.1:{servers[0].server_address[1]}"
        budget = timing.budget_seconds(REPO_ROOT)
        with monkeypatch.context() as patch:
            patch.setattr(dash, "safe_url", no_import)
            patch.setattr(dash, "open_engine", no_import)
            slow = [said for p in PAGES if (said := timing.too_slow(url + p, budget))]
            assert not slow, "\n".join(slow)
            for target in PAGES:
                status, body = _get(url + target)
                assert status == 200 and "surveying" in body and 'http-equiv="refresh"' in body
        imported.set()
        deadline = time.monotonic() + 30
        while "surveying" in (database := _get(url + "/db/app")[1]):
            assert time.monotonic() < deadline, "the page never showed the finished survey"
            time.sleep(0.1)
        assert "listings" in database
    finally:
        imported.set()
        servers[0].shutdown()
        running.join(timeout=15)
    assert not running.is_alive()


@pytest.mark.dashboard_perf
def test_every_page_answers_within_budget(served):
    budget = timing.budget_seconds(REPO_ROOT)
    slow = [said for page in PAGES if (said := timing.too_slow(served + page, budget))]
    assert not slow, "\n".join(slow)


@pytest.mark.dashboard_perf
def test_every_page_answers_within_budget_while_the_survey_is_running(held):
    url, _release = held
    budget = timing.budget_seconds(REPO_ROOT)
    slow = [said for page in PAGES if (said := timing.too_slow(url + page, budget))]
    assert not slow, "\n".join(slow)


@pytest.mark.dashboard_perf
def test_pages_answer_within_budget_while_another_request_is_held(served, monkeypatch):
    """A database that never answers holds its own request, not every other page."""
    release = threading.Event()
    held = threading.Event()
    real_route = dash.route

    def route(target, sources, *args, **kwargs):
        if target.startswith("/db/app/main/"):
            held.set()
            release.wait(timeout=30)
        return real_route(target, sources, *args, **kwargs)

    monkeypatch.setattr(dash, "route", route)
    stuck = threading.Thread(target=_get, args=(served + "/db/app/main/listings",))
    stuck.start()
    try:
        assert held.wait(timeout=10), "the held request never reached the route"
        budget = timing.budget_seconds(REPO_ROOT)
        slow = [said for page in PAGES[:2] if (said := timing.too_slow(served + page, budget))]
        assert not slow, "\n".join(slow)
    finally:
        release.set()
        stuck.join(timeout=10)
