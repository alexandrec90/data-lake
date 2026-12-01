#!/usr/bin/env python3
"""A read-only preview of every database the lake feeds, and of the archive itself.

This package owns no database: each consumer brings its own Postgres and declares the lake's
tables in it. So "the lake's databases" are found where the consumers keep them, in the
`DATABASE_URL` of each sibling checkout's `.env` -- the same `.env` files
`storage-node.py point-consumers` already reads. Nothing here imports a consumer; reading its
`.env` is configuration, not a dependency, so the consumer -> lake rule holds.

The archive is found the same way: every distinct `ARCHIVE_BACKEND` location those `.env`
files name, plus this checkout's own `data/archive` tree when it exists. Each is read
through `store_from_settings` and `load_catalog`, the paths every consumer uses.

**Read-only, and bound to loopback.** A Postgres session opens with
`default_transaction_read_only` on and a statement timeout, a table is previewed only if the
database itself listed it, and the server answers on 127.0.0.1 only. Row counts on Postgres
are the planner's estimates (`pg_stat_user_tables`), so a page never scans a large table.

devkit's dashboard gateway (`devkit.dashboards` in its `projects.toml`) runs this on a port
it picks and stops it when idle:

    uv run --extra dashboard --extra archive python scripts/lake-dashboard.py --port PORT

`--root` names the folder holding the sibling checkouts (default: this checkout's parent).
Tested in `tests/test_lake_dashboard.py`.
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"

DEFAULT_LIMIT = 50
MAX_LIMIT = 500
CELL_CHARS = 160
CONNECT_SECONDS = 5
STATEMENT_MS = 15_000

# Schemas a database keeps for itself, never shown.
SYSTEM_SCHEMAS = frozenset({"information_schema", "pg_catalog", "pg_toast"})

ARCHIVE_KEYS = (
    "ARCHIVE_BACKEND",
    "ARCHIVE_LOCAL_DIR",
    "ARCHIVE_S3_BUCKET",
    "ARCHIVE_S3_ENDPOINT_URL",
    "ARCHIVE_S3_REGION",
    "ARCHIVE_S3_ACCESS_KEY_ID",
    "ARCHIVE_S3_SECRET_ACCESS_KEY",
    "ARCHIVE_S3_PREFIX",
)


# --- discovery -------------------------------------------------------------------------


def env_values(text: str) -> dict[str, str]:
    """The assignments in a `.env`, the last one winning. Comments are not assignments, and
    an unquoted value ends at ` #`."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not key.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values


@dataclass(frozen=True)
class EnvArchive:
    """An `ArchiveSettings` built from one `.env`'s `ARCHIVE_*` lines."""

    archive_backend: Literal["none", "local", "s3"] = "none"
    archive_local_dir: str = ""
    archive_s3_bucket: str = ""
    archive_s3_endpoint_url: str = ""
    archive_s3_region: str = ""
    archive_s3_access_key_id: str = ""
    archive_s3_secret_access_key: str = ""
    archive_s3_prefix: str = ""

    @property
    def location(self) -> str:
        """Where it is, with no credential in it: what two `.env`s must share to be one."""
        if self.archive_backend == "local":
            return f"local {self.archive_local_dir}"
        prefix = self.archive_s3_prefix.strip("/")
        where = f"s3://{self.archive_s3_bucket}{'/' + prefix if prefix else ''}"
        return f"{where} at {self.archive_s3_endpoint_url or 'AWS'}"


def archive_from_env(values: Mapping[str, str], base: Path) -> EnvArchive | None:
    """The archive a `.env` names, or None when it names none usable. A relative local
    directory is relative to the checkout the `.env` sits in."""
    backend = values.get("ARCHIVE_BACKEND", "").strip().lower()
    if backend == "local":
        local = values.get("ARCHIVE_LOCAL_DIR", "").strip()
        if not local:
            return None
        path = Path(local)
        resolved = (path if path.is_absolute() else base / path).resolve()
        return EnvArchive(archive_backend="local", archive_local_dir=str(resolved))
    if backend == "s3" and values.get("ARCHIVE_S3_BUCKET"):
        return EnvArchive(
            archive_backend="s3",
            archive_s3_bucket=values.get("ARCHIVE_S3_BUCKET", ""),
            archive_s3_endpoint_url=values.get("ARCHIVE_S3_ENDPOINT_URL", ""),
            archive_s3_region=values.get("ARCHIVE_S3_REGION", ""),
            archive_s3_access_key_id=values.get("ARCHIVE_S3_ACCESS_KEY_ID", ""),
            archive_s3_secret_access_key=values.get("ARCHIVE_S3_SECRET_ACCESS_KEY", ""),
            archive_s3_prefix=values.get("ARCHIVE_S3_PREFIX", ""),
        )
    return None


@dataclass(frozen=True)
class Database:
    name: str
    url: str


@dataclass(frozen=True)
class Archive:
    name: str
    settings: EnvArchive


@dataclass
class Sources:
    databases: list[Database] = field(default_factory=list)
    archives: list[Archive] = field(default_factory=list)

    def database(self, name: str) -> Database | None:
        return next((d for d in self.databases if d.name == name), None)

    def archive(self, name: str) -> Archive | None:
        return next((a for a in self.archives if a.name == name), None)


def discover(root: Path, lake_root: Path = REPO_ROOT) -> Sources:
    """Every database and archive the checkouts under `root` name, each once.

    A database is any `DATABASE_URL`; two checkouts naming the same one show it once, under
    the first. An archive is any distinct location, keyed without its credentials.
    """
    sources = Sources()
    seen_urls: set[str] = set()
    seen_archives: set[str] = set()
    envs = sorted(root.glob("*/.env")) if root.is_dir() else []
    for env in envs:
        try:
            values = env_values(env.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        project = env.parent.name
        url = values.get("DATABASE_URL", "").strip()
        if url and url not in seen_urls:
            seen_urls.add(url)
            sources.databases.append(Database(project, url))
        archive = archive_from_env(values, env.parent)
        if archive is not None and archive.location not in seen_archives:
            seen_archives.add(archive.location)
            sources.archives.append(Archive(project, archive))
    own = lake_root / "data" / "archive"
    if own.is_dir():
        local = EnvArchive(archive_backend="local", archive_local_dir=str(own.resolve()))
        if local.location not in seen_archives:
            sources.archives.append(Archive(lake_root.name, local))
    return sources


def safe_url(url: str) -> str:
    """The URL with its password masked; the whole URL masked if it does not parse."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        return make_url(url).render_as_string(hide_password=True)
    except (ArgumentError, ValueError):  # no scheme, a bad port or host: the raw URL may
        return "(unparseable DATABASE_URL)"  # hold a password, so none of it is shown


def _database_errors() -> tuple[type[BaseException], ...]:
    """What reaching a database can raise that the page shows rather than crashes on: the
    database down or refusing (`SQLAlchemyError` wraps the driver's errors, `OSError` the
    socket's), and the driver not installed (`ImportError`). Anything else is a bug here."""
    from sqlalchemy.exc import SQLAlchemyError

    return (SQLAlchemyError, OSError, ImportError)


def _archive_errors() -> tuple[type[BaseException], ...]:
    """What reading an archive can raise that the page shows rather than crashes on.

    `RuntimeError` is the store's own (no backend, the extra missing, a pool with no
    writable volume), `ValueError` a bad setting or `ManifestError`, `OSError` a local
    tree. botocore's two roots are the pool unreachable or refusing; imported lazily, as
    `data_lake.archive.store` does, because botocore comes with the `archive` extra.
    """
    errors: tuple[type[BaseException], ...] = (RuntimeError, ValueError, OSError, ImportError)
    try:
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:  # without the extra no real S3 client exists to raise them
        return errors
    return (*errors, BotoCoreError, ClientError)


# --- reading a database ----------------------------------------------------------------


@dataclass(frozen=True)
class TableInfo:
    schema: str
    name: str
    rows: int | None

    @property
    def label(self) -> str:
        return self.name if self.schema in ("public", "main") else f"{self.schema}.{self.name}"


def open_engine(url: str) -> Any:
    """A pool-less engine whose Postgres sessions are read-only and time-bounded."""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    connect_args: dict[str, Any] = {}
    if make_url(url).get_backend_name() == "postgresql":
        connect_args = {
            "connect_timeout": CONNECT_SECONDS,
            "options": (f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_MS}"),
        }
    return create_engine(url, poolclass=NullPool, connect_args=connect_args)


def _estimates(connection: Any) -> dict[tuple[str, str], int]:
    from sqlalchemy import text

    rows = connection.execute(
        text("SELECT schemaname, relname, n_live_tup FROM pg_stat_user_tables")
    )
    return {(schema, name): int(count) for schema, name, count in rows}


def list_tables(engine: Any) -> list[TableInfo]:
    """Every user table, with a row count: Postgres's estimate, an exact count elsewhere."""
    from sqlalchemy import func, inspect, select, table

    inspector = inspect(engine)
    names = [
        (schema, name)
        for schema in inspector.get_schema_names()
        if schema not in SYSTEM_SCHEMAS and not schema.startswith("pg_")
        for name in inspector.get_table_names(schema=schema)
    ]
    with engine.connect() as connection:
        if engine.dialect.name == "postgresql":
            counts = _estimates(connection)
            return [TableInfo(s, n, counts.get((s, n))) for s, n in names]
        return [
            TableInfo(
                s,
                n,
                connection.execute(select(func.count()).select_from(table(n, schema=s))).scalar(),
            )
            for s, n in names
        ]


def preview_table(
    engine: Any, schema: str, name: str, limit: int
) -> tuple[list[str], list[Sequence[Any]]]:
    """The first `limit` rows of a table the database itself listed; KeyError otherwise, so
    a crafted URL can never name something that is not a table."""
    from sqlalchemy import inspect, select, table, text

    inspector = inspect(engine)
    if schema not in inspector.get_schema_names():
        raise KeyError(schema)
    if name not in inspector.get_table_names(schema=schema):
        raise KeyError(f"{schema}.{name}")
    query = select(text("*")).select_from(table(name, schema=schema)).limit(limit)
    with engine.connect() as connection:
        result = connection.execute(query)
        return list(result.keys()), [tuple(row) for row in result]


# --- reading an archive ----------------------------------------------------------------


@dataclass(frozen=True)
class DatasetInfo:
    name: str
    rows: int
    partitions: int
    min_ts: datetime | None
    max_ts: datetime | None
    updated_at: datetime | None


def list_datasets(store: Any) -> list[DatasetInfo]:
    from data_lake.archive.catalog import load_catalog

    return [
        DatasetInfo(
            name,
            manifest.total_rows,
            len(manifest.partitions),
            manifest.min_ts,
            manifest.max_ts,
            manifest.updated_at,
        )
        for name, manifest in sorted(load_catalog(store).items())
    ]


def preview_dataset(
    store: Any, dataset: str, limit: int
) -> tuple[Any, str, list[str], list[Sequence[Any]]]:
    """`(manifest, partition, columns, rows)`: the first rows of the newest partition.
    KeyError for a dataset the catalog does not hold, so a crafted URL never becomes a
    store key."""
    from data_lake.archive.catalog import list_datasets as catalogued
    from data_lake.archive.catalog import load_manifest
    from data_lake.archive.parquet_io import parquet_bytes_to_frame

    if dataset not in catalogued(store):
        raise KeyError(dataset)
    manifest = load_manifest(store, dataset)
    if manifest is None:
        raise KeyError(dataset)
    if not manifest.partitions:
        return manifest, "", [], []
    key = max(manifest.partitions, key=lambda k: (manifest.partitions[k].max_ts, k))
    frame = parquet_bytes_to_frame(store.get_bytes(key)).head(limit)
    rows = [tuple(record) for record in frame.itertuples(index=False, name=None)]
    return manifest, key, [str(c) for c in frame.columns], rows


def open_store(settings: EnvArchive) -> Any:
    from data_lake.archive.store import store_from_settings

    return store_from_settings(settings)


# --- rendering -------------------------------------------------------------------------

STYLE = """
:root { color-scheme: light dark; --line: color-mix(in srgb, currentColor 18%, transparent); }
body { font: 14px/1.45 system-ui, sans-serif; margin: 0 auto; padding: 24px; max-width: 1400px; }
h1 { font-size: 20px; margin: 0 0 4px; } h2 { font-size: 16px; margin: 28px 0 8px; }
nav { margin-bottom: 16px; color: GrayText; } nav a { color: inherit; }
.muted { color: GrayText; } .err { color: #c0392b; white-space: pre-wrap; }
table { border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { border-bottom: 1px solid var(--line); padding: 4px 10px; text-align: left;
  vertical-align: top; }
th { position: sticky; top: 0; background: Canvas; }
td.num { text-align: right; } .scroll { overflow-x: auto; }
.cell { font: 12px/1.4 ui-monospace, monospace; white-space: pre-wrap; max-width: 40ch;
  overflow-wrap: anywhere; }
.null { color: GrayText; font-style: italic; }
"""


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def link(*parts: str) -> str:
    return "/" + "/".join(quote(p, safe="") for p in parts)


def cell(value: Any) -> str:
    """One value as table-cell HTML, cut to `CELL_CHARS`."""
    if value is None:
        return '<span class="null">null</span>'
    if isinstance(value, bytes | bytearray | memoryview):
        return f'<span class="null">&lt;{len(bytes(value))} bytes&gt;</span>'
    if isinstance(value, dict | list):
        text = json.dumps(value, default=str, ensure_ascii=False)
    else:
        text = str(value)
    if len(text) > CELL_CHARS:
        text = text[: CELL_CHARS - 1] + "\N{HORIZONTAL ELLIPSIS}"
    return e(text)


def page(title: str, body: str, crumbs: Sequence[tuple[str, str]] = ()) -> str:
    trail = " / ".join(
        ['<a href="/">lake</a>'] + [f'<a href="{e(href)}">{e(text)}</a>' for text, href in crumbs]
    )
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width, initial-scale=1">'
        f"<title>{e(title)}</title><style>{STYLE}</style></head>"
        f"<body><nav>{trail}</nav><h1>{e(title)}</h1>{body}</body></html>"
    )


def grid(columns: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    head = "".join(f"<th>{e(c)}</th>" for c in columns)
    body = "".join(
        "<tr>" + "".join(f'<td class="cell">{cell(v)}</td>' for v in row) + "</tr>" for row in rows
    )
    return f'<div class="scroll"><table><tr>{head}</tr>{body}</table></div>'


def count(value: int | None) -> str:
    return "?" if value is None or value < 0 else f"{value:,}"


def when(value: datetime | None) -> str:
    return value.isoformat(timespec="seconds") if value else ""


def error_block(exc: BaseException) -> str:
    hint = ""
    if isinstance(exc, ModuleNotFoundError):
        hint = "\nInstall the extras: uv sync --extra dashboard --extra archive"
    return f'<p class="err">{e(type(exc).__name__)}: {e(exc)}{e(hint)}</p>'


def render_index(sources: Sources) -> str:
    if sources.databases:
        rows = "".join(
            f'<tr><td><a href="{e(link("db", d.name))}">{e(d.name)}</a></td>'
            f'<td class="muted">{e(safe_url(d.url))}</td></tr>'
            for d in sources.databases
        )
        dbs = f"<table><tr><th>checkout</th><th>database</th></tr>{rows}</table>"
    else:
        dbs = '<p class="muted">No sibling checkout has a DATABASE_URL in its .env.</p>'
    if sources.archives:
        rows = "".join(
            f'<tr><td><a href="{e(link("archive", a.name))}">{e(a.name)}</a></td>'
            f'<td class="muted">{e(a.settings.location)}</td></tr>'
            for a in sources.archives
        )
        archives = f"<table><tr><th>named by</th><th>location</th></tr>{rows}</table>"
    else:
        archives = '<p class="muted">No archive is configured in any sibling .env.</p>'
    return page(
        "Data lake",
        f"<h2>Databases</h2>{dbs}<h2>Archives</h2>{archives}",
    )


def render_database(db: Database, engine_for: Callable[[str], Any]) -> str:
    crumbs = [(db.name, link("db", db.name))]
    try:
        tables = list_tables(engine_for(db.url))
    except _database_errors() as exc:  # a database that is down is a page, not a crash
        return page(
            db.name, f'<p class="muted">{e(safe_url(db.url))}</p>{error_block(exc)}', crumbs
        )
    rows = "".join(
        f'<tr><td><a href="{e(link("db", db.name, t.schema, t.name))}">{e(t.label)}</a></td>'
        f'<td class="num">{count(t.rows)}</td></tr>'
        for t in sorted(tables, key=lambda t: (t.schema, t.name))
    )
    body = (
        f'<p class="muted">{e(safe_url(db.url))} \N{MIDDLE DOT} {len(tables)} tables'
        " \N{MIDDLE DOT} Postgres row counts are estimates</p>"
        f"<table><tr><th>table</th><th>rows</th></tr>{rows}</table>"
    )
    return page(db.name, body, crumbs)


def render_table(
    db: Database, schema: str, name: str, limit: int, engine_for: Callable[[str], Any]
) -> str:
    crumbs = [(db.name, link("db", db.name)), (name, link("db", db.name, schema, name))]
    try:
        columns, rows = preview_table(engine_for(db.url), schema, name, limit)
    except _database_errors() as exc:  # shown on the page; a KeyError is route's 404
        return page(name, error_block(exc), crumbs)
    body = f'<p class="muted">first {len(rows)} rows of {e(schema)}.{e(name)}</p>' + grid(
        columns, rows
    )
    return page(f"{db.name} \N{MIDDLE DOT} {name}", body, crumbs)


def render_archive(archive: Archive, store_for: Callable[[EnvArchive], Any]) -> str:
    crumbs = [(archive.name, link("archive", archive.name))]
    try:
        datasets = list_datasets(store_for(archive.settings))
    except _archive_errors() as exc:  # an unreachable pool is a page, not a crash
        body = f'<p class="muted">{e(archive.settings.location)}</p>{error_block(exc)}'
        return page(f"archive \N{MIDDLE DOT} {archive.name}", body, crumbs)
    rows = "".join(
        f'<tr><td><a href="{e(link("archive", archive.name, d.name))}">{e(d.name)}</a></td>'
        f'<td class="num">{count(d.rows)}</td><td class="num">{d.partitions}</td>'
        f"<td>{e(when(d.min_ts))}</td><td>{e(when(d.max_ts))}</td>"
        f"<td>{e(when(d.updated_at))}</td></tr>"
        for d in datasets
    )
    body = (
        f'<p class="muted">{e(archive.settings.location)} \N{MIDDLE DOT} '
        f"{len(datasets)} datasets</p><table><tr><th>dataset</th><th>rows</th>"
        "<th>partitions</th><th>from</th><th>to</th><th>updated</th></tr>"
        f"{rows}</table>"
    )
    return page(f"archive \N{MIDDLE DOT} {archive.name}", body, crumbs)


def render_dataset(
    archive: Archive, dataset: str, limit: int, store_for: Callable[[EnvArchive], Any]
) -> str:
    crumbs = [
        (archive.name, link("archive", archive.name)),
        (dataset, link("archive", archive.name, dataset)),
    ]
    try:
        manifest, key, columns, rows = preview_dataset(store_for(archive.settings), dataset, limit)
    except _archive_errors() as exc:  # shown on the page; a KeyError is route's 404
        return page(dataset, error_block(exc), crumbs)
    schema = grid(["column", "type"], sorted(manifest.schema.items()))
    shown = (
        f'<p class="muted">first {len(rows)} rows of the newest partition, {e(key)}</p>'
        + grid(columns, rows)
        if key
        else '<p class="muted">no partitions yet</p>'
    )
    body = (
        f'<p class="muted">{count(manifest.total_rows)} rows in {len(manifest.partitions)} '
        f"partitions \N{MIDDLE DOT} time column {e(manifest.ts_column)} \N{MIDDLE DOT} "
        f"key {e(', '.join(manifest.key_columns))}</p>"
        f"<h2>Sample</h2>{shown}<h2>Schema</h2>{schema}"
    )
    return page(f"{archive.name} \N{MIDDLE DOT} {dataset}", body, crumbs)


def parse_limit(query: Mapping[str, list[str]]) -> int:
    try:
        value = int(query.get("limit", [str(DEFAULT_LIMIT)])[0])
    except ValueError:
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


NOT_FOUND = (404, page("Not found", '<p><a href="/">Back to the lake</a></p>'))


def route(
    target: str,
    sources: Sources,
    engine_for: Callable[[str], Any] = open_engine,
    store_for: Callable[[EnvArchive], Any] = open_store,
) -> tuple[int, str]:
    """`(status, html)` for a request target. Pure apart from what the two factories read."""
    split = urlsplit(target)
    parts = [unquote(p) for p in split.path.split("/") if p]
    limit = parse_limit(parse_qs(split.query))
    try:
        if not parts:
            return 200, render_index(sources)
        kind, name, rest = parts[0], parts[1] if len(parts) > 1 else "", parts[2:]
        if kind == "db" and (db := sources.database(name)) is not None:
            if not rest:
                return 200, render_database(db, engine_for)
            if len(rest) == 2:
                return 200, render_table(db, rest[0], rest[1], limit, engine_for)
        if kind == "archive" and (archive := sources.archive(name)) is not None:
            if not rest:
                return 200, render_archive(archive, store_for)
            if len(rest) == 1:
                return 200, render_dataset(archive, rest[0], limit, store_for)
    except KeyError:
        return NOT_FOUND
    return NOT_FOUND


# --- the server ------------------------------------------------------------------------


def make_handler(root: Path) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # the name http.server dispatches to
            # Discovered per request: a `.env` edited while the dashboard is awake is
            # seen on the next page load, with no restart.
            status, body = route(self.path, discover(root))
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # the base class's signature
            sys.stderr.write(f"{self.address_string()} {format % args}\n")

    return Handler


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT.parent,
        help="the folder holding the sibling checkouts (default: this checkout's parent)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    server = ThreadingHTTPServer((HOST, args.port), make_handler(args.root))
    print(f"lake dashboard on http://{HOST}:{args.port}/ reading {args.root}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
