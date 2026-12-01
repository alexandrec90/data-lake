"""Tests for `scripts/lake-dashboard.py`, the read-only preview devkit's gateway serves.

No Postgres and no pool: the databases are SQLite files and the archive a `LocalDirStore`
in a temp directory, handed to `route` through its two factories. What is pinned is what a
plausible edit would break quietly -- a password on the page, a URL that reaches something
that is not a listed table or catalogued dataset, a down database taking the page with it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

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
            "ARCHIVE_S3_SECRET_ACCESS_KEY": "s3cret",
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
def archive(tmp_path):
    pytest.importorskip("pyarrow")
    from data_lake.archive.catalog import record_partition, spec_for
    from data_lake.archive.parquet_io import frame_to_parquet_bytes
    from data_lake.archive.store import LocalDirStore

    root = tmp_path / "archive"
    store = LocalDirStore(root)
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
    settings = dash.EnvArchive(archive_backend="local", archive_local_dir=str(root))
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
    sources = dash.Sources(
        databases=[dash.Database("ibkr_trader", "postgresql://trader:hunter2@h:5433/db")],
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
