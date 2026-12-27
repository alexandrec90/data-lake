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


def surveyed(sources, **factories):
    """A `Surveyor` that has finished one round over `sources`."""
    surveyor = dash.Surveyor(**factories)
    surveyor.survey(sources)
    return surveyor


def test_a_database_page_lists_its_tables_with_counts(tmp_path):
    url = sqlite_db(tmp_path / "app.db")
    sources = dash.Sources(databases=[dash.Database("apt-finder", url)])
    status, body = dash.route("/db/apt-finder", sources, surveys=surveyed(sources))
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
    surveys = surveyed(sources, engine_for=refuse)
    status, body = dash.route("/db/ibkr_trader", sources, surveys=surveys)
    assert status == 200
    assert "connection refused" in body and "pw@" not in body
    _status, index = dash.route("/", sources, surveys=surveys)
    assert 'class="err"' in index and "connection refused" in index and "pw@" not in index


def test_a_missing_driver_names_the_extra():
    def missing(_url):
        raise ModuleNotFoundError("No module named 'psycopg'")

    sources = dash.Sources(databases=[dash.Database("x", "postgresql+psycopg://u@h/db")])
    _status, body = dash.route("/db/x", sources, surveys=surveyed(sources, engine_for=missing))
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
    status, body = dash.route("/archive/data-lake", archive, surveys=surveyed(archive))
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
    surveys = surveyed(sources, store_for=refuse)
    status, body = dash.route("/archive/ibkr_trader", sources, surveys=surveys)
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


STAMP = datetime(2026, 7, 1, 9, 30, 15, tzinfo=UTC)


def test_updated_cell_names_its_column_on_hover_and_marks_an_unknown():
    assert dash.updated_cell(STAMP) == "<td>2026-07-01T09:30:15+00:00</td>"
    assert dash.updated_cell(STAMP, "fetched_<at>") == (
        '<td title="newest fetched_&lt;at&gt;">2026-07-01T09:30:15+00:00</td>'
    )
    assert dash.updated_cell(None, "fetched_at") == '<td title="newest fetched_at">?</td>'


def test_summary_cells_counts_sizes_and_dates_a_database_survey():
    tables = (
        dash.TableInfo("public", "a", 5, updated=datetime(2026, 6, 1, tzinfo=UTC)),
        dash.TableInfo("public", "b", 7, updated=STAMP),
    )
    cells = dash.summary_cells(dash.DatabaseSurvey(STAMP, tables, 2048))
    assert cells == (
        '<td class="num">2</td><td class="num">2.0 KB</td><td>2026-07-01T09:30:15+00:00</td>'
    )


def test_summary_cells_sums_an_archive_surveys_datasets():
    datasets = (
        dash.DatasetInfo("bars", 1, 1, None, None, STAMP, 1024),
        dash.DatasetInfo("news", 1, 1, None, None, None, 1024),
    )
    cells = dash.summary_cells(dash.ArchiveSurvey(STAMP, datasets))
    assert cells.startswith('<td class="num">2</td><td class="num">2.0 KB</td>')


def test_summary_cells_before_a_survey_says_surveying():
    assert dash.summary_cells(None) == f'<td class="num">{dash.PENDING}</td><td></td><td></td>'


def test_summary_cells_of_a_failed_survey_spans_the_row_with_its_error():
    cells = dash.summary_cells(dash.DatabaseSurvey(STAMP, error=RuntimeError("down <now>")))
    assert cells.startswith('<td colspan="3" class="err">RuntimeError: down')
    assert "<now>" not in cells


def test_surveyed_at_says_when_the_survey_was_taken():
    survey = dash.ArchiveSurvey(STAMP)
    assert dash.surveyed_at(survey) == " \N{MIDDLE DOT} surveyed 2026-07-01T09:30:15+00:00"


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
    assert "<title>a &lt;b&gt; · Data lake</title>" in html_ and "<h1>a &lt;b&gt;</h1>" in html_
    assert (
        '<nav><a href="/">lake</a> / <a href="/db/x&amp;y">x&amp;y</a>'
        ' / <a href="/db/x/t">t</a></nav>' in html_
    )
    assert html_.endswith("<p>body</p></body></html>")


def test_the_front_pages_tab_names_the_lake_once():
    assert "<title>Data lake</title>" in dash.page("Data lake", "")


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
    db = dash.Database("apt-finder", sqlite_db(tmp_path / "app.db"))
    body = dash.render_database(db, surveyed(dash.Sources(databases=[db])))
    assert "<title>apt-finder · Data lake</title>" in body
    assert "1 tables" in body
    assert '<a href="/db/apt-finder/main/listings">listings</a>' in body
    assert "<th>size</th><th>updated</th>" in body and "surveyed " in body
    assert 'http-equiv="refresh"' not in body


def test_render_database_shows_a_database_it_cannot_open(tmp_path):
    db = dash.Database("gone", f"sqlite:///{(tmp_path / 'absent' / 'x.db').as_posix()}")
    body = dash.render_database(db, surveyed(dash.Sources(databases=[db])))
    assert "OperationalError" in body and 'class="err"' in body


def test_render_database_not_yet_surveyed_waits_and_refreshes():
    body = dash.render_database(dash.Database("x", "sqlite://"))
    assert "surveying" in body and 'http-equiv="refresh"' in body


def two_tables(path: Path) -> str:
    """`sqlite_db` with a second table, listed before `listings`."""
    url = sqlite_db(path)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE bars (id INTEGER PRIMARY KEY)"))
    engine.dispose()
    return url


def test_by_name_orders_tables_by_schema_then_name():
    tables = [dash.TableInfo(s, n, 1) for s, n in (("b", "a"), ("a", "z"), ("a", "c"))]
    assert [(t.schema, t.name) for t in dash.by_name(tables)] == [
        ("a", "c"),
        ("a", "z"),
        ("b", "a"),
    ]


def pages_during(surveyor, db, monkeypatch) -> list[tuple[str, str]]:
    """The database's page and the index as they stood when each table's read began."""
    seen: list[tuple[str, str]] = []
    real = dash.updated_column
    sources = dash.Sources(databases=[db])

    def watched(*args):
        seen.append((dash.render_database(db, surveyor), dash.render_index(sources, surveyor)))
        return real(*args)

    monkeypatch.setattr(dash, "updated_column", watched)
    surveyor.survey(sources)
    return seen


def test_a_first_survey_shows_each_table_as_soon_as_it_is_read(tmp_path, monkeypatch):
    """2026-12-24: after a boot at 100% CPU the first round over ibkr_trader took 10 min.
    price_bars was counted in the first of them, and its page said "surveying" for all 10."""
    db = dash.Database("app", two_tables(tmp_path / "app.db"))
    surveyor = dash.Surveyor()
    [(first, _), (second, index)] = pages_during(surveyor, db, monkeypatch)
    assert ">bars</a>" not in first and "surveying" in first
    assert ">bars</a>" in second and ">listings</a>" not in second
    assert "1 more" in second and 'http-equiv="refresh"' in second
    assert "surveying" in index and 'http-equiv="refresh"' in index, "no part-count as a total"
    done = dash.render_database(db, surveyor)
    assert ">listings</a>" in done and "surveying" not in done
    assert 'http-equiv="refresh"' not in done


def test_a_later_round_never_replaces_a_whole_survey_with_a_part(tmp_path, monkeypatch):
    db = dash.Database("app", two_tables(tmp_path / "app.db"))
    surveyor = surveyed(dash.Sources(databases=[db]))
    for page, index in pages_during(surveyor, db, monkeypatch):
        assert ">bars</a>" in page and ">listings</a>" in page
        assert "surveying" not in page and "surveying" not in index


def fail_after_first_table(monkeypatch):
    """Every survey from here on loses its connection reading its second table."""
    real, reads = dash.updated_column, []

    def failing(inspector, schema, name, rows):
        reads.append(name)
        if name != "bars":
            raise ConnectionRefusedError("connection timeout expired")
        return real(inspector, schema, name, rows)

    monkeypatch.setattr(dash, "updated_column", failing)
    return reads


def test_a_first_survey_that_fails_midway_keeps_the_tables_it_read(tmp_path, monkeypatch):
    """2026-12-24, at 100% CPU: social-scraper's page listed a table, then a connection
    timeout replaced it with the error alone, and the page stopped refreshing."""
    db = dash.Database("app", two_tables(tmp_path / "app.db"))
    sources = dash.Sources(databases=[db])
    with monkeypatch.context() as broken:
        reads = fail_after_first_table(broken)
        surveyor = surveyed(sources)
        body = dash.render_database(db, surveyor)
        assert reads == ["bars", "listings"]
        assert ">bars</a>" in body and "connection timeout expired" in body
        assert "1 more" in body and 'http-equiv="refresh"' in body
        assert "connection timeout expired" in dash.render_index(sources, surveyor)
    surveyor.survey(sources)
    done = dash.render_database(db, surveyor)
    assert ">listings</a>" in done
    assert "connection timeout expired" not in done and "surveying" not in done


def test_a_later_round_that_fails_keeps_the_whole_survey_beside_its_error(tmp_path, monkeypatch):
    db = dash.Database("app", two_tables(tmp_path / "app.db"))
    sources = dash.Sources(databases=[db])
    surveyor = surveyed(sources)
    fail_after_first_table(monkeypatch)
    for _ in range(2):  # the round after a failed one starts from its error
        surveyor.survey(sources)
        body = dash.render_database(db, surveyor)
        assert ">bars</a>" in body and ">listings</a>" in body
        assert "connection timeout expired" in body and "more" not in body


def test_a_part_never_replaces_a_longer_one():
    db = dash.Database("x", "sqlite://")
    key = ("db", db.url)
    surveyor = dash.Surveyor()
    now = datetime.now(UTC)
    one, two = dash.TableInfo("main", "a", 1), dash.TableInfo("main", "b", 1)
    surveyor._store_part(key, dash.DatabaseSurvey(now, (one, two), remaining=1))
    surveyor._store(key, dash.DatabaseSurvey(now, error=OSError("down")))
    surveyor._store_part(key, dash.DatabaseSurvey(now, (one,), remaining=2))
    assert surveyor.database(db).tables == (one, two)


def test_a_survey_makes_every_query_on_one_connection(tmp_path):
    """One connect per query, at 6 to 21 s each on a busy PC, lost the round on 2026-12-24."""
    from sqlalchemy import event

    opened, closed = [], []

    def engine_for(url):
        engine = dash.open_survey_engine(url)
        event.listen(engine, "connect", lambda *_: opened.append(1))
        event.listen(engine, "close", lambda *_: closed.append(1))
        return engine

    survey = dash.survey_database(two_tables(tmp_path / "app.db"), engine_for)
    assert len(survey.tables) == 2
    assert (len(opened), len(closed)) == (1, 1)


def test_a_survey_waits_longer_to_connect_than_a_page_request(monkeypatch):
    import sqlalchemy

    waits = []
    monkeypatch.setattr(
        sqlalchemy,
        "create_engine",
        lambda _url, **kwargs: waits.append(kwargs["connect_args"]["connect_timeout"]),
    )
    dash.open_engine("postgresql+psycopg://u:p@h/db")
    dash.Surveyor().engine_for("postgresql+psycopg://u:p@h/db")
    assert waits[0] == 5
    assert waits[1] > 21, "the slowest connect measured at 100% CPU was 20.8 s"


def test_survey_database_lets_a_bug_raise_rather_than_show_it():
    def broken(_url):
        raise TypeError("a bug in this script, not a database that is down")

    with pytest.raises(TypeError):
        dash.survey_database("sqlite://", broken)


def test_the_surveyor_shows_a_bug_on_its_page_rather_than_dying(capsys):
    def broken(_url):
        raise TypeError("a bug in this script")

    db = dash.Database("x", "sqlite://")
    body = dash.render_database(db, surveyed(dash.Sources(databases=[db]), engine_for=broken))
    assert "TypeError: a bug in this script" in body
    assert "Traceback" in capsys.readouterr().err


def test_a_bug_in_one_survey_leaves_the_rest_of_the_round_surveyed(tmp_path):
    def engine_for(url):
        if url == "sqlite:///broken":
            raise TypeError("a bug in this script")
        return dash.open_engine(url)

    bad = dash.Database("bad", "sqlite:///broken")
    good = dash.Database("good", sqlite_db(tmp_path / "app.db"))
    surveyor = surveyed(dash.Sources(databases=[bad, good]), engine_for=engine_for)
    assert isinstance(surveyor.database(bad).error, TypeError)
    survey = surveyor.database(good)
    assert survey.error is None
    assert [t.name for t in survey.tables] == ["listings"]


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
    parts = [o.size for o in store.list_objects() if o.key.startswith("prices/")]
    assert len(parts) == 2 and info.bytes == sum(parts)  # the manifest itself not counted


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


def render_one_archive(source, store_for):
    return dash.render_archive(
        source, surveyed(dash.Sources(archives=[source]), store_for=store_for)
    )


def test_render_archive_lists_each_dataset_with_its_span(archive):
    [source] = archive.archives
    body = render_one_archive(source, dash.open_store)
    assert "1 datasets" in body
    assert '<a href="/archive/data-lake/price_bars">price_bars</a>' in body
    assert "<td>2026-06-01T00:00:00+00:00</td><td>2026-07-01T00:00:00+00:00</td>" in body
    [info] = dash.list_datasets(dash.open_store(source.settings))
    assert "<th>size</th>" in body and f'<td class="num">{dash.size(info.bytes)}</td>' in body


def test_render_archive_shows_a_bad_setting():
    def bad(_settings):
        raise ValueError("S3 archive needs a bucket name (ARCHIVE_S3_BUCKET)")

    body = render_one_archive(dash.Archive("x", dash.EnvArchive()), bad)
    assert "ValueError: S3 archive needs a bucket name" in body


def test_render_archive_shows_an_unreachable_pool():
    exceptions = pytest.importorskip("botocore.exceptions")

    def unreachable(_settings):
        raise exceptions.EndpointConnectionError(endpoint_url="http://pool:8333")

    body = render_one_archive(dash.Archive("x", dash.EnvArchive()), unreachable)
    assert "EndpointConnectionError" in body and "http://pool:8333" in body


def test_render_archive_not_yet_surveyed_waits_and_refreshes():
    body = dash.render_archive(dash.Archive("x", dash.EnvArchive()))
    assert "surveying" in body and 'http-equiv="refresh"' in body


def test_survey_archive_lets_a_bug_raise_rather_than_show_it():
    def broken(_settings):
        raise TypeError("a bug in this script, not an unreachable pool")

    with pytest.raises(TypeError):
        dash.survey_archive(dash.EnvArchive(), broken)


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


def test_render_index_shows_each_sources_count_size_and_last_update(tmp_path, archive):
    db = dash.Database("apt-finder", stamped_db(tmp_path / "app.db"))
    sources = dash.Sources(databases=[db], archives=archive.archives)
    body = dash.render_index(sources, surveyed(sources))
    assert "<th>tables</th><th>size</th><th>updated</th>" in body
    assert "<th>datasets</th><th>size</th><th>updated</th>" in body
    assert '<td class="num">1</td>' in body  # one table, one dataset
    assert "<td>2026-12-18T09:00:00+00:00</td>" in body  # the table's newest fetched_at
    assert "surveying" not in body and 'http-equiv="refresh"' not in body


def test_render_index_before_the_first_survey_says_so_and_refreshes():
    sources = dash.Sources(databases=[dash.Database("a", "sqlite://")])
    body = dash.render_index(sources)
    assert "surveying" in body and 'http-equiv="refresh"' in body


# --- sizes, estimates and "last updated" -----------------------------------------------


def stamped_db(path: Path) -> str:
    """A SQLite database whose one table has an unindexed `fetched_at` and an indexed
    `created_at`, the first newer."""
    url = f"sqlite:///{path.as_posix()}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE posts (id INTEGER PRIMARY KEY, created_at DATETIME, "
                "fetched_at DATETIME, title TEXT)"
            )
        )
        connection.execute(text("CREATE INDEX ix_created ON posts (created_at)"))
        connection.execute(
            text(
                "INSERT INTO posts (created_at, fetched_at, title) VALUES "
                "('2026-12-01 08:00:00.000000', '2026-12-18 09:00:00.000000', 'a'), "
                "('2026-12-02 08:00:00.000000', '2026-12-03 09:00:00.000000', 'b')"
            )
        )
    engine.dispose()
    return url


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (None, "?"),
        (-1, "?"),
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KB"),
        (1536 * 1024**2, "1.5 GB"),
        (3 * 1024**6, "3072.0 PB"),
    ],
)
def test_size_picks_the_largest_unit_at_or_above_one(value, want):
    assert dash.size(value) == want


@pytest.mark.parametrize(
    ("live", "reltuples", "heap", "want"),
    [
        (42, 10.0, 8192, 42),  # the running count, when it has one
        (0, 1234.0, 8192, 1234),  # stats lost on a crash: the last ANALYZE's
        (None, 99.0, 8192, 99),
        (0, -1.0, 0, 0),  # never analyzed, but no pages: empty
        (0, 0.0, 8192, 0),  # analyzed and found empty
        (0, -1.0, 8192, None),  # never analyzed, has pages, stats lost: unknown
        (None, None, None, None),
    ],
)
def test_estimate_rows_survives_lost_statistics(live, reltuples, heap, want):
    assert dash.estimate_rows(live, reltuples, heap) == want


@pytest.mark.parametrize(
    ("live", "reltuples", "want"),
    [
        (11_511, 26_592_012.0, 26_592_012),  # ibkr_trader's social_posts, 2026-12-27
        (900, 500.0, 900),  # grew past its last ANALYZE since the statistics were lost
        (42, -1.0, 42),  # never analyzed at all: the count is all there is
        (0, 1234.0, 1234),
    ],
)
def test_a_count_restarted_after_lost_statistics_is_only_a_floor(live, reltuples, want):
    """With no ANALYZE or VACUUM on record, `n_live_tup` counts only the rows written
    since the statistics were lost."""
    assert dash.estimate_rows(live, reltuples, 8192, counted=False) == want


@pytest.mark.parametrize(
    ("schema", "shown"),
    [
        ("public", True),
        ("market", True),
        ("pg_catalog", False),
        ("pg_temp_3", False),
        ("information_schema", False),
        ("_timescaledb_internal", False),
        ("_timescaledb_catalog", False),
        ("timescaledb_information", False),
    ],
)
def test_shown_schema_hides_the_databases_own_and_timescales_chunks(schema, shown):
    assert dash.shown_schema(schema) is shown


def test_preview_table_refuses_a_hidden_schema(tmp_path):
    engine = dash.open_engine(sqlite_db(tmp_path / "app.db"))
    with pytest.raises(KeyError):
        dash.preview_table(engine, "_timescaledb_internal", "_hyper_1_1_chunk", 5)


def test_updated_column_prefers_the_arrival_column_on_a_small_table(tmp_path):
    from sqlalchemy import inspect

    inspector = inspect(dash.open_engine(stamped_db(tmp_path / "app.db")))
    assert dash.updated_column(inspector, "main", "posts", 2)[0] == "fetched_at"


@pytest.mark.parametrize("rows", [dash.SCAN_ROWS + 1, None])
def test_updated_column_prefers_an_indexed_one_on_a_big_or_unknown_table(tmp_path, rows):
    from sqlalchemy import inspect

    inspector = inspect(dash.open_engine(stamped_db(tmp_path / "app.db")))
    assert dash.updated_column(inspector, "main", "posts", rows)[0] == "created_at"


def test_updated_column_of_a_table_with_no_timestamp_is_none(tmp_path):
    from sqlalchemy import inspect

    inspector = inspect(dash.open_engine(sqlite_db(tmp_path / "app.db")))
    assert dash.updated_column(inspector, "main", "listings", 2) is None


def test_latest_is_the_newest_value_in_utc(tmp_path):
    from sqlalchemy import DateTime

    engine = dash.open_engine(stamped_db(tmp_path / "app.db"))
    newest = dash.latest(engine, "main", "posts", "fetched_at", DateTime())
    assert newest == datetime(2026, 12, 18, 9, tzinfo=UTC)


def test_latest_of_an_empty_table_or_a_refusing_database_is_none(tmp_path):
    from sqlalchemy import DateTime

    engine = dash.open_engine(stamped_db(tmp_path / "app.db"))
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM posts"))
    assert dash.latest(engine, "main", "posts", "fetched_at", DateTime()) is None
    assert dash.latest(engine, "main", "absent", "fetched_at", DateTime()) is None


def test_latest_over_chunks_is_the_newest_chunk_holding_a_row(tmp_path):
    """A hypertable's newest value is in its newest chunk that has rows; the older ones,
    compressed on a real one, are never read."""
    from sqlalchemy import DateTime

    engine = dash.open_engine(sqlite_db(tmp_path / "app.db"))
    with engine.begin() as connection:
        for name in ("newest", "newer", "older"):
            connection.execute(text(f"CREATE TABLE {name} (ts TIMESTAMP)"))
        connection.execute(text("INSERT INTO newer VALUES ('2026-12-19 00:00:00')"))
        connection.execute(text("INSERT INTO older VALUES ('2027-01-01 00:00:00')"))
    chunks = [("main", "newest"), ("main", "newer"), ("main", "older")]
    found = dash.latest(engine, "main", "parent", "ts", DateTime(), chunks=chunks)
    assert found == datetime(2026, 12, 19, tzinfo=UTC)  # older's later value is never read
    assert dash.latest(engine, "main", "parent", "ts", DateTime(), chunks=chunks[:1]) is None


def test_list_tables_reports_each_tables_last_update_and_its_column(tmp_path):
    engine = dash.open_engine(stamped_db(tmp_path / "app.db"))
    [posts] = dash.list_tables(engine)
    assert (posts.rows, posts.bytes) == (2, None)  # SQLite cannot size one table
    assert posts.updated == datetime(2026, 12, 18, 9, tzinfo=UTC)
    assert posts.updated_column == "fetched_at"


def test_database_bytes_of_sqlite_is_its_pages(tmp_path):
    engine = dash.open_engine(sqlite_db(tmp_path / "app.db"))
    assert dash.database_bytes(engine) == (tmp_path / "app.db").stat().st_size


class FakeResult(list):
    def first(self):
        return self[0] if self else None

    def all(self):
        return list(self)

    def scalar(self):
        return self[0][0] if self else None


class FakeConnection:
    """Answers each statement with the next of `answers`, recording what it was sent."""

    def __init__(self, answers):
        self.answers, self.sent = list(answers), []

    def execute(self, statement):
        self.sent.append(str(statement))
        return FakeResult(self.answers.pop(0))

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FakeEngine:
    def __init__(self, connection):
        self.connection = connection

    def connect(self):
        return self.connection


def test_postgres_sizes_estimate_rows_and_total_each_table():
    connection = FakeConnection(
        [
            [
                ("public", "orders", 0, -1.0, 16384, 0, False),
                ("public", "posts", 0, 500.0, 90000, 8192, False),
                ("public", "trimmed", 40, 500.0, 90000, 8192, True),
            ]
        ]
    )
    assert dash._postgres_sizes(connection) == {
        ("public", "orders"): (0, 16384),
        ("public", "posts"): (500, 90000),
        ("public", "trimmed"): (40, 90000),
    }
    assert "pg_total_relation_size" in connection.sent[0]


def test_a_big_table_whose_statistics_were_lost_is_not_scanned_for_its_date(tmp_path):
    """2026-12-27: a restart lost ibkr_trader's statistics, `social_posts` read as 11,511
    rows, and every survey scanned its 10 GB for `max(fetched_at)` until the 5 s bound
    cancelled it, starving the database's other clients. Its `created_at` is indexed."""
    from sqlalchemy import inspect

    connection = FakeConnection(
        [[("public", "social_posts", 11_511, 26_592_012.0, 13 * 1024**3, 10 * 1024**3, False)]]
    )
    rows, _ = dash._postgres_sizes(connection)[("public", "social_posts")]
    inspector = inspect(dash.open_engine(stamped_db(tmp_path / "app.db")))
    assert dash.updated_column(inspector, "main", "posts", rows)[0] == "created_at"


INTERNAL = "_timescaledb_internal"
# ibkr_trader's price_bars on 2026-12-19, cut to three chunks: the newest uncompressed,
# two compressed. Its compression stats said 673,768 rows, so approximate_row_count gave
# 699,178; its batches held 6,511,501, and count(*) was 6,537,115.
PRICE_BAR_CHUNKS = [
    ("public", "price_bars", "ts", INTERNAL, "_hyper_1_1582_chunk", 25_614, 25_410.0, 3_317_760)
    + (None, None),
    ("public", "price_bars", "ts", INTERNAL, "_hyper_1_1580_chunk", 0, 0.0, 0)
    + (INTERNAL, "compress_hyper_2_1583_chunk"),
    ("public", "price_bars", "ts", INTERNAL, "_hyper_1_562_chunk", 0, 0.0, 0)
    + (INTERNAL, "compress_hyper_2_1581_chunk"),
]
PRICE_BAR_SIZE = [("public", "price_bars", 643_710_976, 699_178)]


@pytest.fixture(autouse=True)
def _no_last_count():
    """Each test starts as a fresh run: no hypertable counted yet."""
    dash._LAST_PACKED.clear()
    yield
    dash._LAST_PACKED.clear()


def test_hypertables_count_compressed_rows_from_their_batches():
    """The QA fail of #176: 699,178 shown for 6,537,115 rows."""
    connection = FakeConnection([[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, [], [(6_511_501,)]])
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert (bars.rows, bars.bytes) == (6_537_115, 643_710_976)
    assert bars.time_column == "ts"
    assert bars.chunks == (
        (INTERNAL, "_hyper_1_1582_chunk"),
        (INTERNAL, "_hyper_1_1580_chunk"),
        (INTERNAL, "_hyper_1_562_chunk"),
    )
    assert "hypertable_size" in connection.sent[1] and "%" not in connection.sent[1]
    assert "range_end DESC" in connection.sent[2] and "%" not in connection.sent[2]
    assert "statement_timeout" in connection.sent[3]
    assert connection.sent[4].count("_ts_meta_count") >= 2
    assert "compress_hyper_2_1583_chunk" in connection.sent[4]
    assert "compress_hyper_2_1581_chunk" in connection.sent[4]


class Timescale232(FakeConnection):
    """TimescaleDB 2.32.3, whose `_timescaledb_catalog.chunk` has neither a chunk's name nor
    its compressed chunk: `compression_settings` links the two by relation."""

    CHUNK_COLUMNS = frozenset({"id", "relid", "hypertable_id", "status", "osm_chunk"})

    def execute(self, statement):
        import re

        from sqlalchemy.exc import ProgrammingError

        sql = str(statement)
        for alias in re.findall(r"_timescaledb_catalog\.chunk (\w+)", sql):
            for column in re.findall(rf"\b{alias}\.(\w+)", sql):
                if column not in self.CHUNK_COLUMNS:
                    self.sent.append(sql)
                    raise ProgrammingError(
                        sql, {}, Exception(f"column {alias}.{column} does not exist\nLINE 1: ...")
                    )
        return super().execute(statement)


def test_hypertables_are_counted_on_timescale_2_32():
    """ibkr_trader's upgrade from 2.17.2 on 2026-12-26: `column c.schema_name does not
    exist`, swallowed, and price_bars read as 0 rows and 32 KB."""
    connection = Timescale232([[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, [], [(6_511_501,)]])
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert (bars.rows, bars.bytes) == (6_537_115, 643_710_976)
    assert "compression_settings" in connection.sent[2]


def test_hypertables_whose_chunks_cannot_be_read_keep_timescales_own_numbers(capsys):
    """The next catalog change costs accuracy, not the whole table, and says so."""
    from sqlalchemy.exc import ProgrammingError

    class NoChunks(FakeConnection):
        def execute(self, statement):
            if "timescaledb_information.chunks" in str(statement):
                raise ProgrammingError("", {}, Exception("column x does not exist\nLINE 1"))
            return super().execute(statement)

    connection = NoChunks([[(1,)], PRICE_BAR_SIZE])
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert bars == dash.Hypertable(699_178, 643_710_976)
    err = capsys.readouterr().err
    assert "chunks not read: ProgrammingError: column x does not exist" in err
    assert "public.price_bars: showing TimescaleDB's estimate" in err


def test_refusal_is_the_drivers_first_line():
    from sqlalchemy.exc import ProgrammingError

    exc = ProgrammingError("SELECT 1", {}, Exception("no such column\nLINE 1: SELECT"))
    assert dash.refusal(exc) == "ProgrammingError: no such column"
    assert dash.refusal(ValueError()) == "ValueError: "


def test_estimated_rows_say_they_are_shown(capsys):
    assert dash.estimated_rows("public.t", None) is None
    assert capsys.readouterr().err == ""
    assert dash.estimated_rows("public.t", 7.0) == 7
    assert "public.t: showing TimescaleDB's estimate" in capsys.readouterr().err


class LoadedBatches(FakeConnection):
    """Postgres under a load that outlasts the sum's budget for the next `cancels` reads
    of the batches: ibkr_trader's hourly sentiment scoring took it from 1 s to 19 and 25 s
    on 2026-12-20, and past 30 s four times that day."""

    def __init__(self, answers, cancels=0):
        super().__init__(answers)
        self.cancels = cancels

    def execute(self, statement):
        from sqlalchemy.exc import OperationalError

        sql = str(statement)
        if "_ts_meta_count" in sql and self.cancels > 0:
            self.cancels -= 1
            self.sent.append(sql)
            raise OperationalError(
                sql, {}, Exception("canceling statement due to statement timeout")
            )
        return super().execute(statement)


def a_round(connection, *counts):
    """One survey round's `price_bars` rows: `_hypertables`' three reads, then `counts`,
    the answers to each try of the sum (a `SET LOCAL`'s, then the sum's when it is not
    cancelled)."""
    connection.answers += [[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, *counts]
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    return bars.rows


def test_hypertables_keep_timescales_estimate_when_the_batches_cannot_be_read(capsys):
    """A run's first round whose every try is cancelled has no exact count to keep."""
    connection = LoadedBatches([[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, [], []], cancels=2)
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert bars.rows == 699_178
    assert "public.price_bars: showing TimescaleDB's estimate" in capsys.readouterr().err


def test_a_round_whose_count_is_cancelled_keeps_the_last_exact_count(capsys):
    """The QA fail of #183: rounds under load showed 699,178 of 6,537,259."""
    connection = LoadedBatches([])
    assert a_round(connection, [], [(6_511_501,)]) == 6_537_115
    connection.cancels = 2
    assert a_round(connection, [], []) == 6_537_115
    err = capsys.readouterr().err
    assert "public.price_bars: showing the compressed rows counted at" in err
    assert "TimescaleDB's estimate" not in err


def test_a_cancelled_count_is_tried_again():
    connection = LoadedBatches(
        [[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, [], [], [(6_511_501,)]], cancels=1
    )
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert bars.rows == 6_537_115
    assert sum("_ts_meta_count" in sql for sql in connection.sent) == 2


def test_the_last_count_is_kept_per_database():
    """A count read from one database never stands in for another's."""
    assert a_round(LoadedBatches([]), [], [(6_511_501,)]) == 6_537_115
    other = LoadedBatches([[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, [], []], cancels=2)
    engine = FakeEngine(other)
    engine.url = "postgresql://u:***@127.0.0.1:5442/d2"
    [bars] = dash._hypertables(engine).values()
    assert bars.rows == 699_178


class ColdBatches(FakeConnection):
    """Postgres reading `price_bars`' compressed batches from disk: the sum is cancelled
    when the session's `statement_timeout` is shorter than the read.

    The deployed dashboard's first round after a wake on 2026-12-19 was cancelled at 5 s
    ("canceling statement due to statement timeout", 13:00 and 13:37 UTC), since the sum
    reads 529 MB of compressed heap: 4.3 s with the page cache dropped, 0.8 s warm. So the
    page kept showing TimescaleDB's 699,178.
    """

    READ_MS = 6_000

    def __init__(self, answers):
        super().__init__(answers)
        self.timeout_ms = dash.STATEMENT_MS

    def execute(self, statement):
        from sqlalchemy.exc import OperationalError

        sql = str(statement)
        if sql.startswith("SET LOCAL statement_timeout"):
            self.timeout_ms = int(sql.rsplit("=", 1)[1])
        elif "_ts_meta_count" in sql and self.timeout_ms < self.READ_MS:
            self.sent.append(sql)
            raise OperationalError(
                sql, {}, Exception("canceling statement due to statement timeout")
            )
        return super().execute(statement)


def test_hypertables_count_compressed_rows_read_cold():
    """The check's red after #181: still 699,178 shown for 6,537,115 rows."""
    connection = ColdBatches([[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS, [], [(6_511_501,)]])
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert bars.rows == 6_537_115


def test_compressed_rows_say_why_they_fell_back(capsys):
    connection = ColdBatches([[]] * dash.ROWS_TRIES)
    connection.READ_MS = 10 * dash.ROWS_MS
    tables = [(INTERNAL, "compress_hyper_2_1583_chunk")]
    assert dash.compressed_rows(FakeEngine(connection), tables) is None
    err = capsys.readouterr().err
    assert "compressed rows" in err and "canceling statement due to statement timeout" in err
    assert "1 compressed table" in err
    assert f"try {dash.ROWS_TRIES} of {dash.ROWS_TRIES}" in err


def test_compressed_rows_say_how_long_each_try_took(capsys, monkeypatch):
    """dashboard-rows-under-load passed on a run whose log could not say whether any round
    ran under load: a count that succeeded wrote nothing, a cancelled one no time."""
    monkeypatch.setattr(dash, "_clock", iter([0.0, 30.0, 30.0, 48.8]).__next__)
    connection = LoadedBatches([[], [], [(6_511_501,)]], cancels=1)
    tables = [(INTERNAL, "compress_hyper_2_1583_chunk")]
    assert dash.compressed_rows(FakeEngine(connection), tables, "public.price_bars") == 6_511_501
    cancelled, counted = capsys.readouterr().err.splitlines()
    assert cancelled.startswith("lake-dashboard: public.price_bars: compressed rows of 1 ")
    assert f"not counted after 30.0 s, try 1 of {dash.ROWS_TRIES}" in cancelled
    assert f"counted in 18.8 s, try 2 of {dash.ROWS_TRIES}" in counted


def test_the_rows_check_counts_what_the_dashboard_writes_under_load(monkeypatch, tmp_path):
    """The check reads the log the dashboard keeps, so neither drifts."""
    rounds = _check_script("dashboard_estimate_rounds.py")
    monkeypatch.setattr(dash, "_rounds_log", None)
    kept = tmp_path / dash.ROUNDS_LOG.name
    dash.begin_rounds(kept, f"{rounds.STARTED}127.0.0.1:1/")
    monkeypatch.setattr(dash, "_clock", iter([0.0, 30.0, 30.0, 48.8, 50.0, 51.0]).__next__)
    connection = LoadedBatches([[], [], [(6_511_501,)], [], [(6_511_501,)]], cancels=1)
    tables = [(INTERNAL, "compress_hyper_2_1583_chunk")]
    dash.compressed_rows(FakeEngine(connection), tables, "public.price_bars")  # under load
    dash.compressed_rows(FakeEngine(connection), tables, "public.price_bars")  # quiet: 1 s
    dash.estimated_rows("public.price_bars", 699_178)
    lines = rounds.rounds(kept.read_text(encoding="utf-8"))
    assert rounds.loaded_counts(lines) == 1  # the cancelled try, not the 18.8 s one after it
    assert rounds.estimate_rounds(lines) == 1


def _check_script(name):
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "checks" / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hypertables_keep_timescales_estimate_when_a_chunks_rows_are_unknown():
    never_analyzed = (
        "public",
        "price_bars",
        "ts",
        INTERNAL,
        "_hyper_1_1583_chunk",
        0,
        -1.0,
        8192,
        None,
        None,
    )
    connection = FakeConnection(
        [[(1,)], PRICE_BAR_SIZE, [never_analyzed, *PRICE_BAR_CHUNKS], [], [(6_511_501,)]]
    )
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert bars.rows == 699_178


def test_an_uncompressed_hypertable_is_its_chunks_estimates():
    connection = FakeConnection([[(1,)], PRICE_BAR_SIZE, PRICE_BAR_CHUNKS[:1]])
    [bars] = dash._hypertables(FakeEngine(connection)).values()
    assert bars.rows == 25_614
    assert len(connection.sent) == 3  # no compressed table, so nothing to sum


def test_hypertable_rows_without_any_estimate_are_unknown():
    never_analyzed = [(*PRICE_BAR_CHUNKS[0][:5], 0, -1.0, 8192, None, None)]
    assert dash.hypertable_rows(FakeEngine(FakeConnection([])), never_analyzed, None) is None


def test_packed_rows_keeps_a_count_and_stands_it_in_for_a_cancelled_one(capsys):
    connection = LoadedBatches([[], [(6_511_501,)]])
    engine = FakeEngine(connection)
    assert dash.packed_rows(engine, PRICE_BAR_CHUNKS, "public.price_bars") == 6_511_501
    connection.answers += [[]] * dash.ROWS_TRIES
    connection.cancels = dash.ROWS_TRIES
    assert dash.packed_rows(engine, PRICE_BAR_CHUNKS, "public.price_bars") == 6_511_501
    assert "public.price_bars: showing the compressed rows counted at" in capsys.readouterr().err


def test_packed_rows_cancelled_with_no_earlier_count_are_unknown(capsys):
    engine = FakeEngine(LoadedBatches([[]] * dash.ROWS_TRIES, cancels=dash.ROWS_TRIES))
    assert dash.packed_rows(engine, PRICE_BAR_CHUNKS, "public.price_bars") is None
    assert "showing the compressed rows counted at" not in capsys.readouterr().err


def test_packed_rows_of_no_chunks_is_zero_and_remembers_nothing():
    assert dash.packed_rows(FakeEngine(FakeConnection([])), [], "a hypertable") == 0
    assert dash._LAST_PACKED == {}


def test_compressed_rows_of_no_tables_is_zero_without_a_query():
    connection = FakeConnection([])
    assert dash.compressed_rows(FakeEngine(connection), []) == 0
    assert connection.sent == []


def test_updated_chunks_are_a_hypertables_only_for_its_time_column():
    bars = dash.Hypertable(10, 10, "ts", ((INTERNAL, "_hyper_1_2_chunk"),))
    assert dash.updated_chunks(bars, "ts") == ((INTERNAL, "_hyper_1_2_chunk"),)
    assert dash.updated_chunks(bars, "fetched_at") == ()
    assert dash.updated_chunks(None, "ts") == ()


def test_hypertables_without_timescale_are_none():
    assert dash._hypertables(FakeEngine(FakeConnection([[]]))) == {}


def test_hypertables_a_database_refuses_are_none(capsys):
    from sqlalchemy.exc import OperationalError

    class Refusing(FakeConnection):
        def execute(self, statement):
            raise OperationalError(str(statement), {}, Exception("function does not exist"))

    assert dash._hypertables(FakeEngine(Refusing([]))) == {}
    err = capsys.readouterr().err
    assert "hypertables not read: OperationalError: function does not exist" in err


# --- the worker ------------------------------------------------------------------------


def test_a_database_survey_is_as_new_as_its_newest_table():
    tables = (
        dash.TableInfo("main", "a", 1, updated=datetime(2026, 12, 1)),  # naive: read as UTC
        dash.TableInfo("main", "b", 1, updated=datetime(2026, 12, 5, tzinfo=UTC)),
        dash.TableInfo("main", "c", 0),
    )
    survey = dash.DatabaseSurvey(datetime.now(UTC), tables)
    assert survey.updated == datetime(2026, 12, 5, tzinfo=UTC)
    assert dash.DatabaseSurvey(datetime.now(UTC)).updated is None


def test_an_archive_survey_sums_what_it_knows_of_its_datasets():
    def dataset(name, size, updated):
        return dash.DatasetInfo(name, 1, 1, None, None, updated, size)

    stamp = datetime(2026, 12, 5, tzinfo=UTC)
    survey = dash.ArchiveSurvey(
        datetime.now(UTC),
        (dataset("a", 10, None), dataset("b", 5, stamp), dataset("c", None, None)),
    )
    assert (survey.bytes, survey.updated) == (15, stamp)
    unknown = dash.ArchiveSurvey(datetime.now(UTC), (dataset("a", None, None),))
    assert unknown.bytes is None
    assert dash.ArchiveSurvey(datetime.now(UTC)).bytes == 0


def test_a_source_missing_after_a_round_wakes_the_worker_and_not_before(tmp_path):
    surveyor = dash.Surveyor()
    db = dash.Database("a", sqlite_db(tmp_path / "a.db"))
    assert surveyor.database(db) is None
    assert not surveyor._wake.is_set()  # the first round will reach it anyway
    surveyor.survey(dash.Sources())
    assert surveyor.database(db) is None
    assert surveyor._wake.is_set()


def test_the_surveyor_runs_rounds_in_the_background_until_stopped(tmp_path):
    write_env(tmp_path, "app", f"DATABASE_URL={sqlite_db(tmp_path / 'app.db')}\n")
    sources = dash.discover(tmp_path, lake_root=tmp_path / "absent")
    surveyor = dash.Surveyor(tmp_path, lake_root=tmp_path / "absent", interval=60).start()
    try:
        assert surveyor.wait(timeout=30)
        [db] = sources.databases
        survey = surveyor.database(db)
        assert survey is not None and [t.name for t in survey.tables] == ["listings"]
    finally:
        surveyor.stop()
    assert not surveyor._thread.is_alive()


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
    monkeypatch.setattr(dash, "_rounds_log", None)  # so what `main` sets is put back
    kept = tmp_path / "logs" / "rounds.log"
    argv = ["--port", "8791", "--root", str(tmp_path), "--rounds-log", str(kept)]
    assert dash.main(argv) == 0
    assert "lake dashboard on http://127.0.0.1:8791/" in kept.read_text(encoding="utf-8")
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
    monkeypatch.setattr(dash, "_rounds_log", None)
    argv = ["--port", "1", "--root", str(tmp_path), "--rounds-log", str(tmp_path / "rounds.log")]
    with pytest.raises(OSError, match="socket"):
        dash.main(argv)
    assert SERVERS[0].closed


def test_the_rounds_log_outlives_a_restart(monkeypatch, tmp_path, capsys):
    """dashboard-rows-under-load lost a sum counted in 38.1 s on 2026-12-27: stderr was its
    only record, and the gateway starts that log over at every wake."""
    monkeypatch.setattr(dash, "_rounds_log", None)
    kept = tmp_path / "logs" / "rounds.log"
    dash.note_round("before any run")
    dash.begin_rounds(kept, "first run")
    dash.note_round("lake-dashboard: public.price_bars:\n counted in 38.1 s")
    dash.begin_rounds(kept, "second run")
    stamped = [line.split(" ", 1) for line in kept.read_text(encoding="utf-8").splitlines()]
    assert [text for _, text in stamped] == [
        "first run",
        "lake-dashboard: public.price_bars: counted in 38.1 s",
        "second run",
    ]
    assert all(datetime.fromisoformat(stamp).tzinfo is not None for stamp, _ in stamped)
    assert "before any run" in capsys.readouterr().err


def test_a_start_keeps_only_the_newest_rounds(monkeypatch, tmp_path):
    monkeypatch.setattr(dash, "_rounds_log", None)
    monkeypatch.setattr(dash, "ROUNDS_KEPT", 2)
    kept = tmp_path / "rounds.log"
    kept.write_text("a\nb\nc\n", encoding="utf-8")
    dash.begin_rounds(kept, "run")
    assert [line.split(" ")[-1] for line in kept.read_text(encoding="utf-8").splitlines()] == [
        "b",
        "c",
        "run",
    ]


def test_a_rounds_log_that_cannot_be_written_costs_no_round(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(dash, "_rounds_log", None)
    blocked = tmp_path / "file"
    blocked.write_text("", encoding="utf-8")
    dash.begin_rounds(blocked / "rounds.log", "run")
    assert dash._rounds_log is None
    monkeypatch.setattr(dash, "_rounds_log", tmp_path)  # a directory: the append fails
    dash.note_round("a round")
    err = capsys.readouterr().err
    assert "not kept" in err and "not written" in err and "a round" in err


def test_main_needs_a_port():
    with pytest.raises(SystemExit) as exited:
        dash.main([])
    assert exited.value.code == 2


# A woken dashboard's first moments, in an interpreter that has imported nothing yet: once
# the surveyor starts, a page request and the survey workers reach SQLAlchemy at the same
# moment. Threads switch every microsecond, so any first import they share overlaps.
FIRST_ROUND = """
import importlib.util, sys, threading
sys.setswitchinterval(1e-6)
spec = importlib.util.spec_from_file_location("lake_dashboard", sys.argv[1])
dash = sys.modules["lake_dashboard"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dash)
assert "sqlalchemy" not in sys.modules, "the script imported SQLAlchemy at import"
url = f"sqlite:///{sys.argv[2]}/lake.sqlite"
archive = dash.EnvArchive(archive_backend="local", archive_local_dir=sys.argv[2])
surveyor = dash.Surveyor().start()
while surveyor.warming:  # pages asked for meanwhile, as a woken dashboard's are
    dash.answer("/", dash.Path(sys.argv[2]), surveyor)
failures = [f"not imported by start: {name}" for name in
            ("sqlalchemy", "sqlalchemy.orm", "data_lake.archive.store")
            if name not in sys.modules]
# What a page request and each survey worker import first, all at the same moment.
entries = {
    "page": lambda: dash.safe_url(url),
    "errors": dash._database_errors,
    "database": lambda: dash.open_engine(url),
    "archive": lambda: dash.open_store(archive),
}
gate = threading.Barrier(len(entries))
def run(name, entry):
    gate.wait()
    try:
        entry()
    except Exception as exc:
        failures.append(f"{name}: {exc!r}")
threads = [threading.Thread(target=run, args=item) for item in entries.items()]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
surveyor.stop()
print("\\n".join(failures))
"""


def test_a_first_round_imports_sqlalchemy_without_racing_itself(tmp_path):
    """The dashboard woken at 08:50 on 2026-12-19 showed every database and archive as
    `ImportError: cannot import name 'AdaptedConnection' from partially initialized module
    'sqlalchemy.engine'` for its whole first round, five minutes: the request rendering
    the page and the four survey workers each imported SQLAlchemy for the first time at
    once, and Python breaks such an import deadlock by handing one thread the half-run
    module. The acceptance check, which wakes the dashboard, gave up waiting at 300 s.

    The race needs an interpreter that has imported nothing, so it runs in a fresh one.
    Before `Surveyor.start` imported SQLAlchemy first, the same four entry points racing
    there failed this way in every one of a dozen runs.
    """
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-c", FIRST_ROUND, str(Path(dash.__file__)), tmp_path.as_posix()],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "", done.stdout


# Everything a woken dashboard does before its pages show numbers, in a fresh interpreter.
FIRST_SURVEY = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("lake_dashboard", sys.argv[1])
dash = sys.modules["lake_dashboard"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dash)
dash.warm_imports()
archive = dash.EnvArchive(archive_backend="local", archive_local_dir=sys.argv[2])
survey = dash.survey_archive(archive, dash.open_store)
assert survey.error is None and survey.datasets, survey
dash.survey_database(f"sqlite:///{sys.argv[2]}/lake.sqlite", dash.open_survey_engine)
print(" ".join(m for m in ("pandas", "numpy", "pyarrow") if m in sys.modules))
"""


def test_a_first_survey_imports_no_dataframe_library(store):
    """The wake at 03:02 on 2026-12-27 logged `imports warmed in 149.5 s`, on a PC whose
    disk was busy, and every page said "surveying" for all of it. Three quarters of what it
    imported was pandas with numpy and pyarrow, which only a dataset's preview uses."""
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-c", FIRST_SURVEY, str(Path(dash.__file__)), str(store.root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == ""


def test_the_worker_warms_dataframes_once_after_its_first_round(monkeypatch, tmp_path):
    calls: list[str] = []
    warmed = threading.Event()
    surveyor = dash.Surveyor(tmp_path, interval=0)

    def one_round(_sources):
        if calls:
            assert warmed.wait(10), "the first round started no warming"
        calls.append("round")
        if calls.count("round") == 3:
            surveyor._stop.set()

    def frames():
        calls.append("frames")
        warmed.set()

    monkeypatch.setattr(surveyor, "survey", one_round)
    monkeypatch.setattr(dash, "warm_frames", frames)
    surveyor._loop()
    assert calls == ["round", "frames", "round", "round"]


def test_a_broken_dataframe_install_does_not_end_the_rounds(monkeypatch, tmp_path):
    rounds: list[int] = []
    raised: list[BaseException | None] = []
    logged = threading.Event()
    surveyor = dash.Surveyor(tmp_path, interval=0)

    def one_round(_sources):
        if rounds:
            assert logged.wait(10), "the broken install was never reported"
            surveyor._stop.set()
        rounds.append(1)

    def broken():
        raise ValueError("numpy.dtype size changed")

    def hook(args):  # Python's own prints the traceback on stderr
        raised.append(args.exc_value)
        logged.set()

    monkeypatch.setattr(threading, "excepthook", hook)
    monkeypatch.setattr(surveyor, "survey", one_round)
    monkeypatch.setattr(dash, "warm_frames", broken)
    surveyor._loop()
    assert len(rounds) == 2
    assert [str(exc) for exc in raised] == ["numpy.dtype size changed"]


def test_warm_frames_imports_them_one_thread_at_a_time(monkeypatch):
    seen: list[tuple[tuple[str, ...], bool]] = []
    monkeypatch.setattr(
        dash, "warm_imports", lambda names: seen.append((names, dash._FRAMES.locked()))
    )
    dash.warm_frames()
    assert seen == [(dash.FRAME_MODULES, True)]
    assert not dash._FRAMES.locked()


def test_warm_imports_leaves_a_missing_module_to_the_survey_that_needs_it(monkeypatch):
    imported: list[str] = []

    def fake_import(name: str):
        imported.append(name)
        if name == "not_installed":
            raise ModuleNotFoundError(name)

    monkeypatch.setattr(dash.importlib, "import_module", fake_import)
    dash.warm_imports(("not_installed", "sqlalchemy"))
    assert imported == ["not_installed", "sqlalchemy"]


def test_the_worker_warms_imports_before_its_rounds_and_says_how_long(monkeypatch, capsys):
    calls: list[str] = []
    monkeypatch.setattr(dash, "warm_imports", lambda: calls.append("warm"))
    monkeypatch.setattr(dash, "_clock", iter([10.0, 52.5]).__next__)
    surveyor = dash.Surveyor(interval=60)
    monkeypatch.setattr(surveyor, "_loop", lambda: calls.append(f"loop {surveyor.warming}"))
    surveyor.start()
    surveyor.stop()
    assert calls == ["warm", "loop False"]
    assert "lake-dashboard: imports warmed in 42.5 s" in capsys.readouterr().err


def test_a_broken_import_is_logged_and_the_rounds_still_run(monkeypatch, capsys):
    """Otherwise every page would say "surveying" forever."""

    def broken():
        raise ValueError("bad install")

    calls: list[str] = []
    monkeypatch.setattr(dash, "warm_imports", broken)
    surveyor = dash.Surveyor(interval=60)
    surveyor.warming = True
    monkeypatch.setattr(surveyor, "_loop", lambda: calls.append(f"loop {surveyor.warming}"))
    with pytest.raises(ValueError, match="bad install"):  # ends the thread, after its rounds
        surveyor._run()
    assert calls == ["loop False"]
    assert "ValueError: bad install" in capsys.readouterr().err
