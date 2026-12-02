"""Tests for `scripts/lake-dashboard.py`, the read-only preview devkit's gateway serves.

No Postgres and no pool: the databases are SQLite files and the archive a `LocalDirStore`
in a temp directory, handed to `route` through its two factories. What is pinned is what a
plausible edit would break quietly -- a password on the page, a URL that reaches something
that is not a listed table or catalogued dataset, a down database taking the page with it.
"""

from __future__ import annotations

import http.client
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

from test_project_scripts import load_script

dash = load_script("lake-dashboard.py")


def write_env(root: Path, project: str, body: str) -> Path:
    checkout = root / project
    checkout.mkdir(parents=True, exist_ok=True)
    (checkout / ".env").write_text(body, encoding="utf-8")
    return checkout


def sqlite_db(path: Path) -> str:
    url = f"sqlite:///{path.as_posix()}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE listings (id INTEGER PRIMARY KEY, title TEXT)"))
        connection.execute(
            text("INSERT INTO listings (title) VALUES ('loft <b>bright</b>'), ('studio')")
        )
    engine.dispose()
    return url


# --- .env parsing ----------------------------------------------------------------------


def test_env_values_reads_assignments_and_skips_comments():
    text_ = (
        "# a comment\n"
        "DATABASE_URL=postgresql+psycopg://u:p@127.0.0.1:5433/db  # trailing\n"
        "export ARCHIVE_BACKEND='s3'\n"
        'QUOTED="has # hash"\n'
        "not an assignment\n"
        "1BAD=x\n"
        "DATABASE_URL=second\n"
    )
    values = dash.env_values(text_)
    assert values["DATABASE_URL"] == "second"  # the last one wins
    assert values["ARCHIVE_BACKEND"] == "s3"
    assert values["QUOTED"] == "has # hash"
    assert "1BAD" not in values


def test_an_archive_needs_a_backend_and_its_location(tmp_path):
    assert dash.archive_from_env({}, tmp_path) is None
    assert dash.archive_from_env({"ARCHIVE_BACKEND": "local"}, tmp_path) is None
    assert dash.archive_from_env({"ARCHIVE_BACKEND": "s3"}, tmp_path) is None
    assert dash.archive_from_env({"ARCHIVE_BACKEND": "none"}, tmp_path) is None


def test_a_relative_local_archive_is_relative_to_its_checkout(tmp_path):
    archive = dash.archive_from_env(
        {"ARCHIVE_BACKEND": "local", "ARCHIVE_LOCAL_DIR": "../lake/data"}, tmp_path / "app"
    )
    assert archive.archive_local_dir == str((tmp_path / "lake" / "data").resolve())


def test_an_s3_location_names_no_credential():
    archive = dash.archive_from_env(
        {
            "ARCHIVE_BACKEND": "s3",
            "ARCHIVE_S3_BUCKET": "data-lake",
            "ARCHIVE_S3_ENDPOINT_URL": "http://100.76.121.58:8333",
            "ARCHIVE_S3_ACCESS_KEY_ID": "AKID",
            # a made-up key, there to prove the location never shows it
            "ARCHIVE_S3_SECRET_ACCESS_KEY": "s3cret",  # pragma: allowlist secret
            "ARCHIVE_S3_PREFIX": "/p/",
        },
        Path("."),
    )
    assert archive.location == "s3://data-lake/p at http://100.76.121.58:8333"
    assert "s3cret" not in archive.location and "AKID" not in archive.location


# --- discovery -------------------------------------------------------------------------


def test_discover_finds_each_database_and_archive_once(tmp_path):
    shared = "ARCHIVE_BACKEND=s3\nARCHIVE_S3_BUCKET=data-lake\nARCHIVE_S3_ENDPOINT_URL=http://pool:8333\n"
    write_env(tmp_path, "a_app", f"DATABASE_URL=postgresql://u:p@h/a\n{shared}")
    write_env(tmp_path, "b_app", f"DATABASE_URL=postgresql://u:p@h/a\n{shared}")  # same DB
    write_env(
        tmp_path, "c_app", "DATABASE_URL=postgresql://u:p@h/c\nARCHIVE_S3_SECRET_ACCESS_KEY=x\n"
    )
    (tmp_path / "no_env").mkdir()
    lake = tmp_path / "data-lake"
    (lake / "data" / "archive").mkdir(parents=True)

    sources = dash.discover(tmp_path, lake_root=lake)

    assert [(d.name, d.url) for d in sources.databases] == [
        ("a_app", "postgresql://u:p@h/a"),
        ("c_app", "postgresql://u:p@h/c"),
    ]
    assert [a.name for a in sources.archives] == ["a_app", "data-lake"]
    assert sources.archives[1].settings.archive_backend == "local"


def test_discover_of_a_missing_root_finds_nothing(tmp_path):
    sources = dash.discover(tmp_path / "absent", lake_root=tmp_path / "absent")
    assert sources.databases == [] and sources.archives == []


def test_safe_url_masks_the_password():
    shown = dash.safe_url("postgresql+psycopg://trader:hunter2@127.0.0.1:5433/ibkr_trader")
    assert "hunter2" not in shown and "127.0.0.1:5433/ibkr_trader" in shown
    assert dash.safe_url("not a url ://") == "(unparseable DATABASE_URL)"


# --- databases -------------------------------------------------------------------------


def test_postgres_sessions_are_opened_read_only(monkeypatch):
    seen = {}

    def fake_create_engine(url, **kwargs):
        seen.update(kwargs)
        return object()

    import sqlalchemy

    monkeypatch.setattr(sqlalchemy, "create_engine", fake_create_engine)
    dash.open_engine("postgresql+psycopg://u:p@h/db")
    options = seen["connect_args"]["options"]
    assert "default_transaction_read_only=on" in options
    assert "statement_timeout=" in options


def test_a_database_page_lists_its_tables_with_counts(tmp_path):
    url = sqlite_db(tmp_path / "app.db")
    sources = dash.Sources(databases=[dash.Database("apt-finder", url)])
    status, body = dash.route("/db/apt-finder", sources, engine_for=dash.open_engine)
    assert status == 200
    assert 'href="/db/apt-finder/main/listings"' in body
    assert '<td class="num">2</td>' in body


def test_a_table_page_previews_rows_escaped_and_limited(tmp_path):
    url = sqlite_db(tmp_path / "app.db")
    sources = dash.Sources(databases=[dash.Database("apt-finder", url)])
    status, body = dash.route("/db/apt-finder/main/listings?limit=1", sources)
    assert status == 200
    assert "loft &lt;b&gt;bright&lt;/b&gt;" in body and "<b>bright" not in body
    assert "studio" not in body  # limit=1


@pytest.mark.parametrize(
    "target",
    [
        "/db/apt-finder/main/sqlite_master",  # real, but not a listed table
        "/db/apt-finder/main/listings;drop",
        "/db/apt-finder/elsewhere/listings",
        "/db/unknown",
        "/db/apt-finder/main",
        "/nowhere",
    ],
)
def test_anything_not_listed_is_not_found(tmp_path, target):
    url = sqlite_db(tmp_path / "app.db")
    sources = dash.Sources(databases=[dash.Database("apt-finder", url)])
    status, _body = dash.route(target, sources)
    assert status == 404


def test_a_database_that_is_down_is_a_page_not_a_crash():
    def refuse(_url):
        raise ConnectionRefusedError("connection refused")

    sources = dash.Sources(databases=[dash.Database("ibkr_trader", "postgresql://u:pw@h/db")])
    status, body = dash.route("/db/ibkr_trader", sources, engine_for=refuse)
    assert status == 200
    assert "connection refused" in body and "pw@" not in body


def test_a_missing_driver_names_the_extra():
    def missing(_url):
        raise ModuleNotFoundError("No module named 'psycopg'")

    sources = dash.Sources(databases=[dash.Database("x", "postgresql+psycopg://u@h/db")])
    _status, body = dash.route("/db/x", sources, engine_for=missing)
    assert "uv sync --extra dashboard" in body


# --- the archive -----------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    """A `LocalDirStore` holding two monthly `price_bars` partitions, June and July."""
    pytest.importorskip("pyarrow")
    from data_lake.archive.catalog import record_partition, spec_for
    from data_lake.archive.parquet_io import frame_to_parquet_bytes
    from data_lake.archive.store import LocalDirStore

    store = LocalDirStore(tmp_path / "archive")
    spec = spec_for("price_bars")
    for month, close in (("06", 1.5), ("07", 2.5)):
        frame = pd.DataFrame(
            {
                "symbol": ["ABC"],
                "ts": [datetime(2026, int(month), 1, tzinfo=UTC)],
                "close": [close],
            }
        )
        key = f"prices/1d/2026/{month}.parquet"
        store.put_bytes(key, frame_to_parquet_bytes(frame))
        record_partition(store, spec, key, frame)
    return store


@pytest.fixture
def archive(store):
    settings = dash.EnvArchive(archive_backend="local", archive_local_dir=str(store.root))
    return dash.Sources(archives=[dash.Archive("data-lake", settings)])


def test_an_archive_page_lists_its_datasets(archive):
    status, body = dash.route("/archive/data-lake", archive)
    assert status == 200
    assert 'href="/archive/data-lake/price_bars"' in body
    assert '<td class="num">2</td>' in body  # rows and partitions


def test_a_dataset_page_samples_the_newest_partition(archive):
    status, body = dash.route("/archive/data-lake/price_bars", archive)
    assert status == 200
    assert "prices/1d/2026/07.parquet" in body
    assert "2.5" in body and "1.5" not in body


@pytest.mark.parametrize(
    "target", ["/archive/data-lake/..%2F..%2Fsecret", "/archive/data-lake/nope", "/archive/x"]
)
def test_an_uncatalogued_dataset_is_not_found(archive, target):
    assert dash.route(target, archive)[0] == 404


def test_an_unreachable_archive_is_a_page_not_a_crash():
    def refuse(_settings):
        raise RuntimeError("no writable volumes")

    settings = dash.EnvArchive(archive_backend="s3", archive_s3_bucket="data-lake")
    sources = dash.Sources(archives=[dash.Archive("ibkr_trader", settings)])
    status, body = dash.route("/archive/ibkr_trader", sources, store_for=refuse)
    assert status == 200 and "no writable volumes" in body


# --- pages -----------------------------------------------------------------------------


def test_the_index_links_every_source_without_a_password(tmp_path):
    # a made-up password, there to prove the page never shows it
    url = "postgresql://trader:hunter2@h:5433/db"  # pragma: allowlist secret
    sources = dash.Sources(
        databases=[dash.Database("ibkr_trader", url)],
        archives=[
            dash.Archive(
                "data-lake", dash.EnvArchive(archive_backend="local", archive_local_dir="/a")
            )
        ],
    )
    status, body = dash.route("/", sources)
    assert status == 200
    assert 'href="/db/ibkr_trader"' in body and 'href="/archive/data-lake"' in body
    assert "hunter2" not in body


def test_the_index_says_when_nothing_is_configured():
    _status, body = dash.route("/", dash.Sources())
    assert "No sibling checkout has a DATABASE_URL" in body
    assert "No archive is configured" in body


@pytest.mark.parametrize(
    ("query", "want"),
    [
        ({}, 50),
        ({"limit": ["5"]}, 5),
        ({"limit": ["0"]}, 1),
        ({"limit": ["9999"]}, 500),
        ({"limit": ["x"]}, 50),
    ],
)
def test_the_row_limit_is_clamped(query, want):
    assert dash.parse_limit(query) == want


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (None, '<span class="null">null</span>'),
        (b"\x00\x01", '<span class="null">&lt;2 bytes&gt;</span>'),
        ({"a": 1}, "{&quot;a&quot;: 1}"),
        ("x" * 500, "x" * 159 + "\N{HORIZONTAL ELLIPSIS}"),
    ],
)
def test_cells_are_escaped_and_cut(value, want):
    assert dash.cell(value) == want


def test_the_server_binds_loopback_only():
    assert dash.HOST == "127.0.0.1"
    assert dash.build_parser().parse_args(["--port", "9"]).root == dash.REPO_ROOT.parent


# --- the HTML helpers, one at a time ---------------------------------------------------


def test_e_escapes_markup_and_both_quotes():
    escaped = "&lt;a href=&quot;x&quot;&gt;&#x27;&amp;&#x27;&lt;/a&gt;"
    assert dash.e("<a href=\"x\">'&'</a>") == escaped
    assert dash.e(42) == "42"
    assert dash.e(None) == "None"
    assert dash.e("") == ""


def test_link_quotes_every_part_so_none_can_add_a_segment():
    assert dash.link("db", "apt-finder") == "/db/apt-finder"
    assert dash.link("archive", "a/b c", "..") == "/archive/a%2Fb%20c/.."
    assert dash.link() == "/"


@pytest.mark.parametrize(
    ("value", "want"), [(None, "?"), (-1, "?"), (0, "0"), (7, "7"), (1234567, "1,234,567")]
)
def test_count_groups_thousands_and_marks_an_unknown(value, want):
    assert dash.count(value) == want


def test_when_is_iso_to_the_second_and_blank_for_none():
    stamp = datetime(2026, 7, 1, 9, 30, 15, 999_999, tzinfo=UTC)
    assert dash.when(stamp) == "2026-07-01T09:30:15+00:00"
    assert dash.when(datetime(2026, 7, 1)) == "2026-07-01T00:00:00"
    assert dash.when(None) == ""


def test_error_block_names_the_type_and_escapes_the_message():
    block = dash.error_block(RuntimeError("bad <thing>"))
    assert block == '<p class="err">RuntimeError: bad &lt;thing&gt;</p>'
    assert "uv sync" not in block


def test_error_block_names_the_extras_for_a_missing_module():
    block = dash.error_block(ModuleNotFoundError("No module named 'psycopg'"))
    assert block.startswith('<p class="err">ModuleNotFoundError: No module named &#x27;psycopg')
    assert "Install the extras: uv sync --extra dashboard --extra archive" in block


def test_page_escapes_its_title_and_links_each_crumb():
    html_ = dash.page("a <b>", "<p>body</p>", [("x&y", "/db/x&y"), ("t", "/db/x/t")])
    assert html_.startswith("<!doctype html>")
    assert "<title>a &lt;b&gt;</title>" in html_ and "<h1>a &lt;b&gt;</h1>" in html_
    assert (
        '<nav><a href="/">lake</a> / <a href="/db/x&amp;y">x&amp;y</a>'
        ' / <a href="/db/x/t">t</a></nav>' in html_
    )
    assert html_.endswith("<p>body</p></body></html>")


def test_page_with_no_crumbs_links_only_the_lake():
    assert '<nav><a href="/">lake</a></nav>' in dash.page("t", "")


def test_grid_heads_the_columns_and_escapes_every_cell():
    out = dash.grid(["id", "<n>"], [(1, "<i>x</i>"), (None, b"ab")])
    assert "<tr><th>id</th><th>&lt;n&gt;</th></tr>" in out
    assert '<td class="cell">1</td><td class="cell">&lt;i&gt;x&lt;/i&gt;</td>' in out
    assert '<span class="null">null</span>' in out and "&lt;2 bytes&gt;" in out


def test_a_grid_with_no_rows_is_its_header_alone():
    assert dash.grid(["a"], []) == '<div class="scroll"><table><tr><th>a</th></tr></table></div>'


@pytest.mark.parametrize(
    ("schema", "want"), [("public", "t"), ("main", "t"), ("market", "market.t")]
)
def test_a_table_label_names_its_schema_only_outside_the_default(schema, want):
    assert dash.TableInfo(schema, "t", None).label == want


# --- reading a database, directly ------------------------------------------------------


def test_list_tables_counts_rows_exactly_off_postgres(tmp_path):
    engine = dash.open_engine(sqlite_db(tmp_path / "app.db"))
    assert dash.list_tables(engine) == [dash.TableInfo("main", "listings", 2)]


def test_list_tables_of_an_empty_database_is_empty(tmp_path):
    engine = dash.open_engine(f"sqlite:///{(tmp_path / 'empty.db').as_posix()}")
    assert dash.list_tables(engine) == []


def test_preview_table_returns_columns_and_limited_rows(tmp_path):
    engine = dash.open_engine(sqlite_db(tmp_path / "app.db"))
    columns, rows = dash.preview_table(engine, "main", "listings", 1)
    assert columns == ["id", "title"]
    assert rows == [(1, "loft <b>bright</b>")]


@pytest.mark.parametrize(("schema", "name"), [("nowhere", "listings"), ("main", "absent")])
def test_preview_table_refuses_what_the_database_did_not_list(tmp_path, schema, name):
    engine = dash.open_engine(sqlite_db(tmp_path / "app.db"))
    with pytest.raises(KeyError):
        dash.preview_table(engine, schema, name, 5)


def test_render_database_shows_its_tables_sorted(tmp_path):
    url = sqlite_db(tmp_path / "app.db")
    body = dash.render_database(dash.Database("apt-finder", url), dash.open_engine)
    assert "<title>apt-finder</title>" in body
    assert "1 tables" in body
    assert '<a href="/db/apt-finder/main/listings">listings</a>' in body


def test_render_database_shows_a_database_it_cannot_open(tmp_path):
    url = f"sqlite:///{(tmp_path / 'absent' / 'x.db').as_posix()}"
    body = dash.render_database(dash.Database("gone", url), dash.open_engine)
    assert "OperationalError" in body and 'class="err"' in body


def test_render_database_lets_a_bug_raise_rather_than_show_it():
    def broken(_url):
        raise TypeError("a bug in this script, not a database that is down")

    with pytest.raises(TypeError):
        dash.render_database(dash.Database("x", "sqlite://"), broken)


def test_render_table_shows_the_first_rows(tmp_path):
    db = dash.Database("apt-finder", sqlite_db(tmp_path / "app.db"))
    body = dash.render_table(db, "main", "listings", 50, dash.open_engine)
    assert "first 2 rows of main.listings" in body
    assert "<th>title</th>" in body and "studio" in body


def test_render_table_leaves_an_unlisted_table_to_route(tmp_path):
    db = dash.Database("apt-finder", sqlite_db(tmp_path / "app.db"))
    with pytest.raises(KeyError):
        dash.render_table(db, "main", "absent", 50, dash.open_engine)


def test_render_table_shows_a_database_that_refuses():
    def refuse(_url):
        raise ConnectionRefusedError("connection refused")

    body = dash.render_table(dash.Database("x", "sqlite://"), "main", "t", 5, refuse)
    assert "ConnectionRefusedError: connection refused" in body


# --- reading an archive, directly ------------------------------------------------------


def test_open_store_opens_a_local_tree(tmp_path):
    from data_lake.archive.store import LocalDirStore

    settings = dash.EnvArchive(archive_backend="local", archive_local_dir=str(tmp_path))
    opened = dash.open_store(settings)
    assert isinstance(opened, LocalDirStore) and opened.root == tmp_path


def test_open_store_refuses_an_archive_with_no_backend():
    with pytest.raises(RuntimeError, match="no archive backend"):
        dash.open_store(dash.EnvArchive())


def test_list_datasets_reads_each_manifest(store):
    [info] = dash.list_datasets(store)
    assert isinstance(info, dash.DatasetInfo)
    assert (info.name, info.rows, info.partitions) == ("price_bars", 2, 2)
    assert info.min_ts == datetime(2026, 6, 1, tzinfo=UTC)
    assert info.max_ts == datetime(2026, 7, 1, tzinfo=UTC)
    assert info.updated_at is not None


def test_list_datasets_of_an_empty_archive_is_empty(tmp_path):
    from data_lake.archive.store import LocalDirStore

    assert dash.list_datasets(LocalDirStore(tmp_path / "empty")) == []


def test_preview_dataset_reads_the_newest_partition(store):
    manifest, key, columns, rows = dash.preview_dataset(store, "price_bars", 10)
    assert key == "prices/1d/2026/07.parquet"
    assert manifest.total_rows == 2
    assert columns == ["symbol", "ts", "close"]
    assert [(r[0], r[2]) for r in rows] == [("ABC", 2.5)]


def test_preview_dataset_refuses_an_uncatalogued_name(store):
    with pytest.raises(KeyError):
        dash.preview_dataset(store, "../secret", 10)


def test_preview_dataset_of_a_manifest_with_no_partitions_is_empty(monkeypatch):
    from data_lake.archive import catalog

    empty = SimpleNamespace(partitions={})
    monkeypatch.setattr(catalog, "list_datasets", lambda _store: ["d"])
    monkeypatch.setattr(catalog, "load_manifest", lambda _store, _name: empty)
    assert dash.preview_dataset(object(), "d", 10) == (empty, "", [], [])


def test_preview_dataset_refuses_a_catalogued_name_with_no_manifest(monkeypatch):
    from data_lake.archive import catalog

    monkeypatch.setattr(catalog, "list_datasets", lambda _store: ["d"])
    monkeypatch.setattr(catalog, "load_manifest", lambda _store, _name: None)
    with pytest.raises(KeyError):
        dash.preview_dataset(object(), "d", 10)


def test_render_archive_lists_each_dataset_with_its_span(archive):
    [source] = archive.archives
    body = dash.render_archive(source, dash.open_store)
    assert "1 datasets" in body
    assert '<a href="/archive/data-lake/price_bars">price_bars</a>' in body
    assert "<td>2026-06-01T00:00:00+00:00</td><td>2026-07-01T00:00:00+00:00</td>" in body


def test_render_archive_shows_a_bad_setting():
    def bad(_settings):
        raise ValueError("S3 archive needs a bucket name (ARCHIVE_S3_BUCKET)")

    body = dash.render_archive(dash.Archive("x", dash.EnvArchive()), bad)
    assert "ValueError: S3 archive needs a bucket name" in body


def test_render_archive_shows_an_unreachable_pool():
    exceptions = pytest.importorskip("botocore.exceptions")

    def unreachable(_settings):
        raise exceptions.EndpointConnectionError(endpoint_url="http://pool:8333")

    body = dash.render_archive(dash.Archive("x", dash.EnvArchive()), unreachable)
    assert "EndpointConnectionError" in body and "http://pool:8333" in body


def test_render_archive_lets_a_bug_raise_rather_than_show_it():
    def broken(_settings):
        raise TypeError("a bug in this script, not an unreachable pool")

    with pytest.raises(TypeError):
        dash.render_archive(dash.Archive("x", dash.EnvArchive()), broken)


def test_render_dataset_shows_a_sample_and_the_schema(archive):
    [source] = archive.archives
    body = dash.render_dataset(source, "price_bars", 50, dash.open_store)
    assert "first 1 rows of the newest partition, prices/1d/2026/07.parquet" in body
    assert "<h2>Schema</h2>" in body and "<th>column</th><th>type</th>" in body
    assert "2 rows in 2 partitions" in body


def test_render_dataset_says_when_there_are_no_partitions_yet(monkeypatch):
    manifest = SimpleNamespace(
        total_rows=0, partitions={}, ts_column="ts", key_columns=["symbol"], schema={}
    )
    monkeypatch.setattr(dash, "preview_dataset", lambda _s, _d, _l: (manifest, "", [], []))
    body = dash.render_dataset(dash.Archive("x", dash.EnvArchive()), "d", 5, lambda _s: None)
    assert "no partitions yet" in body and "0 rows in 0 partitions" in body


def test_render_dataset_leaves_an_uncatalogued_name_to_route(archive):
    [source] = archive.archives
    with pytest.raises(KeyError):
        dash.render_dataset(source, "nope", 5, dash.open_store)


def test_render_dataset_shows_a_store_it_cannot_open():
    body = dash.render_dataset(dash.Archive("x", dash.EnvArchive()), "d", 5, dash.open_store)
    assert "RuntimeError: no archive backend configured" in body


def test_render_index_lists_databases_and_archives_directly():
    local = dash.EnvArchive(archive_backend="local", archive_local_dir="/b")
    sources = dash.Sources(
        databases=[dash.Database("a", "sqlite://")], archives=[dash.Archive("b", local)]
    )
    body = dash.render_index(sources)
    assert '<a href="/db/a">a</a>' in body and '<a href="/archive/b">b</a>' in body
    assert "local /b" in body


# --- the server ------------------------------------------------------------------------


def get(port: int, target: str) -> tuple[int, dict[str, str], str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", target)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode("utf-8")
    finally:
        connection.close()


def test_the_handler_serves_each_request_fresh_and_uncached(tmp_path, capsys):
    server = dash.ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        status, headers, body = get(port, "/")
        assert status == 200 and "No sibling checkout has a DATABASE_URL" in body
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert headers["Cache-Control"] == "no-store"
        assert int(headers["Content-Length"]) == len(body.encode("utf-8"))

        write_env(tmp_path, "late_app", "DATABASE_URL=sqlite://\n")  # no restart needed
        assert 'href="/db/late_app"' in get(port, "/")[2]

        assert get(port, "/nowhere")[0] == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    assert '"GET /nowhere HTTP/1.1" 404' in capsys.readouterr().err


SERVERS: list[FakeServer] = []


class FakeServer:
    """Stands in for `ThreadingHTTPServer`, so `main` binds no port."""

    def __init__(self, address, handler, *, fail: BaseException | None = None):
        self.address, self.handler, self.closed = address, handler, False
        self.fail = fail if fail is not None else KeyboardInterrupt()
        SERVERS.append(self)

    def serve_forever(self):
        raise self.fail

    def server_close(self):
        self.closed = True


def test_main_serves_loopback_until_interrupted_then_closes(monkeypatch, tmp_path, capsys):
    SERVERS.clear()
    monkeypatch.setattr(dash, "ThreadingHTTPServer", FakeServer)
    assert dash.main(["--port", "8791", "--root", str(tmp_path)]) == 0
    [server] = SERVERS
    assert server.address == ("127.0.0.1", 8791)
    assert issubclass(server.handler, BaseHTTPRequestHandler)
    assert server.closed
    assert f"http://127.0.0.1:8791/ reading {tmp_path}" in capsys.readouterr().out


def test_main_closes_the_socket_when_serving_fails(monkeypatch, tmp_path):
    SERVERS.clear()
    monkeypatch.setattr(
        dash, "ThreadingHTTPServer", lambda a, h: FakeServer(a, h, fail=OSError("socket"))
    )
    with pytest.raises(OSError, match="socket"):
        dash.main(["--port", "1", "--root", str(tmp_path)])
    assert SERVERS[0].closed


def test_main_needs_a_port():
    with pytest.raises(SystemExit) as exited:
        dash.main([])
    assert exited.value.code == 2
