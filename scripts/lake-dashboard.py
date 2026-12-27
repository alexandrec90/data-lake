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
database itself listed it, and the server answers on 127.0.0.1 only.

**A request never surveys.** Table counts, sizes and "last updated" cost a round trip per
table and an index probe per table, so a background `Surveyor` computes them every
`SURVEY_SECONDS` and a page reads its last result; a source it has not reached yet draws as
"surveying" and the page refreshes itself (`.claude/rules/dashboards.md`). A database's
first round shows each table once it is read: the whole round over ibkr_trader took ten
minutes after a boot at 100% CPU on 2026-12-24, and 17 s once warm. What it shows:

- **rows**: Postgres's estimate (`n_live_tup`, else `reltuples` from the last ANALYZE), so
  nothing scans a large table; an exact count elsewhere.
- **size**: `pg_total_relation_size` (table, indexes, TOAST) and `pg_database_size`; an
  archive dataset's is the sum of its partition objects.
- **updated**: Postgres keeps no write time per table, so it is the newest value of the
  table's likeliest arrival column (`UPDATED_COLUMNS`, an indexed one first on a big
  table), read under `UPDATED_MS`; the column is named on hover. An archive's is its
  manifest's `updated_at`.
- **TimescaleDB** keeps a hypertable's rows in chunk tables under `_timescaledb_*`
  schemas, so the parent reads as empty and each compressed chunk as empty too. Those
  schemas are hidden and the parent is given `hypertable_size`, and rows summed over its
  chunks, a compressed one's from its batches' own counts (`compressed_rows`), or the
  last such count when a round's read of them is cancelled. Its
  "updated", when the column is the time it is partitioned on, is read from its newest
  chunk holding a row rather than across every compressed one.

devkit's dashboard gateway (`devkit.dashboards` in its `projects.toml`) runs this on a port
it picks and stops it when idle:

    uv run --extra dashboard --extra archive python scripts/lake-dashboard.py --port PORT

`--root` names the folder holding the sibling checkouts (default: this checkout's parent).
Tested in `tests/test_lake_dashboard.py`.
"""

from __future__ import annotations

import argparse
import html
import importlib
import json
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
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
# How long a survey waits for its one connection, with no request waiting on it. At 100%
# CPU on 2026-12-24 connecting took 5.9 to 20.8 s, against 0.03 s on a quiet PC.
SURVEY_CONNECT_SECONDS = 60
STATEMENT_MS = 15_000

# The worker: a full round every SURVEY_SECONDS, SURVEY_WORKERS sources at once, so one
# database that never answers holds only its own row of the index.
SURVEY_SECONDS = 300
SURVEY_WORKERS = 4
# What the workers and the page requests import on first use, imported once by
# `warm_imports` before any of those threads imports. `data_lake.archive.store` pulls in
# `sqlalchemy.orm` through `data_lake`, and botocore is the archive's S3 client.
WARM_MODULES = ("sqlalchemy", "sqlalchemy.orm", "data_lake.archive.store", "botocore.exceptions")
# What only a dataset's preview imports, warmed once the first round is done: no page shows
# a number before `WARM_MODULES` are in, and these were three quarters of that wait.
FRAME_MODULES = ("pandas", "pyarrow.parquet")
# A page still waiting on its first survey reloads itself this often.
REFRESH_SECONDS = 3
# One table's "last updated" may take this long; past it the table shows "?".
UPDATED_MS = 5_000
# A compressed hypertable's exact row count (`compressed_rows`) may take this long. It
# reads every compressed batch, not one index probe: 529 MB for ibkr_trader's price_bars,
# 4.3 s from disk and 0.8 s cached on 2026-12-19, and a wake's first round reads it cold.
ROWS_MS = 30_000
# A load on the database can outlast that: ibkr_trader's hourly sentiment scoring took the
# sum from 1 s to 19 and 25 s on 2026-12-20, and past 30 s four times that day. A second
# try reads the batches the first one brought into memory.
ROWS_TRIES = 2
# Where the deployed dashboard keeps how each round read a hypertable's rows
# (`note_round`), and how many lines of earlier runs a start keeps: a round writes a few,
# every SURVEY_SECONDS while it is awake, so this is over a week of them.
ROUNDS_LOG = REPO_ROOT / "logs" / "lake-dashboard-rounds.log"
ROUNDS_KEPT = 5_000
# What `compressed_rows` times each try by; a test swaps it for a fixed sequence.
_clock = time.monotonic
# Above this many rows a table's "last updated" column is chosen indexed-first, since
# reading the max of an unindexed column scans the table.
SCAN_ROWS = 1_000_000
# The columns that say when a row arrived, the likeliest first.
UPDATED_COLUMNS = (
    "fetched_at",
    "last_seen_at",
    "updated_at",
    "ingested_at",
    "inserted_at",
    "created_at",
    "first_seen_at",
    "published_at",
    "ts",
    "timestamp",
)

# Schemas a database keeps for itself, never shown: Postgres's own, and TimescaleDB's,
# whose chunk tables hold a hypertable's rows and would read as hundreds of empty tables.
SYSTEM_SCHEMAS = frozenset({"information_schema", "pg_catalog", "pg_toast"})
HIDDEN_SCHEMA_PREFIXES = ("pg_", "_timescaledb", "timescaledb_")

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


def warm_imports(modules: Iterable[str] = WARM_MODULES) -> None:
    """Import `modules` on the calling thread, before any other thread imports one: the
    surveyor's thread calls it before its first round, and until it is done `answer` draws
    only a page that waits.

    Python locks each module while it imports it, so threads importing one package for the
    first time at once can deadlock on its locks, and Python breaks that by handing one
    thread the half-run module. The dashboard woken at 08:50 on 2026-12-19 lost that race:
    its first page request and four survey workers each imported SQLAlchemy at once, and
    every database and archive showed `ImportError: cannot import name 'AdaptedConnection'
    from partially initialized module 'sqlalchemy.engine'` until the next round. A module
    that is not installed is skipped: the survey that needs it reports it.
    """
    for name in modules:
        try:
            importlib.import_module(name)
        except ImportError:
            continue


# Held while an engine or a store is made: those import a database driver or boto3 on
# first use, which `warm_imports` cannot name, since they depend on each source's URL.
_OPENING = threading.Lock()

# Held while `warm_frames` imports, so a preview asked for during the worker's import waits
# for it rather than racing it.
_FRAMES = threading.Lock()


def warm_frames() -> None:
    """Import `FRAME_MODULES`, one thread at a time; at once when they already are."""
    with _FRAMES:
        warm_imports(FRAME_MODULES)


# --- reading a database ----------------------------------------------------------------


@dataclass(frozen=True)
class TableInfo:
    schema: str
    name: str
    rows: int | None
    bytes: int | None = None
    updated: datetime | None = None
    updated_column: str | None = None

    @property
    def label(self) -> str:
        return self.name if self.schema in ("public", "main") else f"{self.schema}.{self.name}"


def shown_schema(schema: str) -> bool:
    return schema not in SYSTEM_SCHEMAS and not schema.startswith(HIDDEN_SCHEMA_PREFIXES)


def open_engine(
    url: str, connect_seconds: int = CONNECT_SECONDS, hold_connection: bool = False
) -> Any:
    """An engine whose Postgres sessions are read-only and time-bounded, made under
    `_OPENING` because `create_engine` imports the URL's dialect and driver. It connects
    anew for each use, unless `hold_connection`: then its user disposes of it."""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool, QueuePool

    connect_args: dict[str, Any] = {}
    if make_url(url).get_backend_name() == "postgresql":
        connect_args = {
            "connect_timeout": connect_seconds,
            "options": (f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_MS}"),
        }
    pool: dict[str, Any] = {"poolclass": NullPool}
    if hold_connection:
        pool = {"poolclass": QueuePool, "pool_size": 1}
    with _OPENING:
        return create_engine(url, connect_args=connect_args, **pool)


def open_survey_engine(url: str) -> Any:
    """`open_engine` for a survey, which makes several queries per table: one connection
    for them all. Connecting for each, with 5 s to do it, lost whole rounds to one slow
    connect on a busy PC (2026-12-24)."""
    return open_engine(url, SURVEY_CONNECT_SECONDS, hold_connection=True)


def estimate_rows(
    live: int | None, reltuples: float | None, heap_bytes: int | None, counted: bool = True
) -> int | None:
    """A Postgres table's row count without scanning it.

    `n_live_tup` is the running count, but it is lost on a crash or an unclean shutdown
    and restarts from 0; `reltuples` survives, as of the last ANALYZE, and is -1 for a
    table never analyzed. A table with no heap pages is empty. None when nothing says.

    `counted` is whether the statistics record an ANALYZE or VACUUM, each of which sets
    `n_live_tup` to the whole table's count. Without one it holds only the rows written
    since the loss, a floor: ibkr_trader's `social_posts` read as 11,511 rows of 26.6
    million on 2026-12-27.
    """
    if live and (counted or reltuples is None or live >= reltuples):
        return int(live)
    if reltuples is not None and reltuples > 0:
        return int(reltuples)
    if heap_bytes == 0 or reltuples == 0:
        return 0
    return None


Sized = dict[tuple[str, str], tuple[int | None, int | None]]


def _postgres_sizes(connection: Any) -> Sized:
    """`(rows, bytes)` of every ordinary table, from the catalog alone."""
    from sqlalchemy import text

    rows = connection.execute(
        text(
            "SELECT n.nspname, c.relname, s.n_live_tup, c.reltuples, "
            "pg_total_relation_size(c.oid), pg_relation_size(c.oid), "
            "COALESCE(s.last_analyze, s.last_autoanalyze, s.last_vacuum, s.last_autovacuum) "
            "IS NOT NULL "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
            "WHERE c.relkind = 'r'"
        )
    )
    return {
        (schema, name): (estimate_rows(live, reltuples, heap, counted), int(total))
        for schema, name, live, reltuples, total, heap, counted in rows
    }


@dataclass(frozen=True)
class Hypertable:
    """A TimescaleDB hypertable as its chunks add up.

    `chunks` are each chunk's `(schema, name)`, newest time range first, and
    `time_column` is what they are partitioned on.
    """

    rows: int | None
    bytes: int | None
    time_column: str | None = None
    chunks: tuple[tuple[str, str], ...] = ()


# A chunk's compressed table comes from `compression_settings.compress_relid`. Until
# ibkr_trader went from TimescaleDB 2.17.2 to 2.32.3 (2026-12-26) it came from the
# `compressed_chunk_id` of `_timescaledb_catalog.chunk`, a column 2.32 has dropped, along
# with the chunk's name.
_CHUNKS = (
    "SELECT ch.hypertable_schema, ch.hypertable_name, ch.primary_dimension, "
    "ch.chunk_schema, ch.chunk_name, s.n_live_tup, k.reltuples, pg_relation_size(k.oid), "
    "cn.nspname, ck.relname "
    "FROM timescaledb_information.chunks ch "
    "JOIN pg_namespace ns ON ns.nspname = ch.chunk_schema "
    "JOIN pg_class k ON k.relnamespace = ns.oid AND k.relname = ch.chunk_name "
    "LEFT JOIN pg_stat_user_tables s ON s.relid = k.oid "
    "LEFT JOIN _timescaledb_catalog.compression_settings cs ON cs.relid = k.oid "
    "LEFT JOIN pg_class ck ON ck.oid = cs.compress_relid "
    "LEFT JOIN pg_namespace cn ON cn.oid = ck.relnamespace "
    "ORDER BY ch.hypertable_schema, ch.hypertable_name, "
    "ch.range_end DESC NULLS LAST, ch.range_end_integer DESC NULLS LAST"
)


def refusal(exc: BaseException) -> str:
    """A database error as one line for the log: its class and the driver's first line."""
    reason = str(getattr(exc, "orig", None) or exc).strip().splitlines()
    return f"{type(exc).__name__}: {reason[0] if reason else ''}"


def _hypertables(engine: Any) -> dict[tuple[str, str], Hypertable]:
    """Every TimescaleDB hypertable, its rows and bytes over all its chunks, compression
    included; empty where the extension is not installed or will not say.

    The rows are each chunk's own estimate plus `compressed_rows` of its compressed
    tables. `approximate_row_count` is the fallback only: it reads the counts recorded
    when each chunk was compressed, which recompression leaves stale, and on 2026-12-19
    it gave ibkr_trader's `price_bars` 699,178 rows of 6,537,115.

    The chunks come from TimescaleDB's internal catalog, which an upgrade may change, so
    a refusal of that read costs only the exact count, and stderr names every refusal:
    2.32's was swallowed, and `price_bars` read as an empty table.
    """
    from sqlalchemy import text

    chunks: Sequence[Any] | None = None

    try:
        with engine.connect() as connection:
            installed = connection.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
            ).first()
            if installed is None:
                return {}
            sizes = connection.execute(
                text(
                    "SELECT hypertable_schema, hypertable_name, "
                    "hypertable_size(r), approximate_row_count(r) FROM ("
                    "SELECT hypertable_schema, hypertable_name, (quote_ident(hypertable_schema)"
                    " || '.' || quote_ident(hypertable_name))::regclass AS r "
                    "FROM timescaledb_information.hypertables) h"
                )
            ).all()
            try:
                chunks = connection.execute(text(_CHUNKS)).all()
            except _database_errors() as exc:
                print(f"lake-dashboard: chunks not read: {refusal(exc)}", file=sys.stderr)
    except _database_errors() as exc:  # the parents' own sizes are all there is
        print(f"lake-dashboard: hypertables not read: {refusal(exc)}", file=sys.stderr)
        return {}
    found: dict[tuple[str, str], Hypertable] = {}
    for schema, name, size, approximate in sizes:
        own = [row for row in chunks or () if (row[0], row[1]) == (schema, name)]
        if chunks is None:
            rows = estimated_rows(f"{schema}.{name}", approximate)
        else:
            rows = hypertable_rows(engine, own, approximate)
        found[(schema, name)] = Hypertable(
            rows,
            None if size is None else int(size),
            own[0][2] if own else None,
            tuple((row[3], row[4]) for row in own),
        )
    return found


# Where `note_round` keeps its lines, and None until `main` says so: a test, or a script
# that only imports this module, writes no log.
_rounds_log: Path | None = None
_rounds_lock = threading.Lock()


def begin_rounds(path: Path, line: str) -> None:
    """Keep every `note_round` line in `path` from now on, `line` first. What earlier runs
    wrote there stays, down to its last `ROUNDS_KEPT` lines."""
    global _rounds_log  # noqa: PLW0603 - one process serves one dashboard, and logs once
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            kept = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            if len(kept) > ROUNDS_KEPT:
                path.write_text("".join(kept[-ROUNDS_KEPT:]), encoding="utf-8")
    except OSError as exc:
        print(f"lake-dashboard: {path} not kept: {exc}", file=sys.stderr)
        return
    _rounds_log = path
    _keep_round(line)


def note_round(line: str) -> None:
    """Say on stderr how one round read a hypertable's rows, and keep it across restarts.

    devkit's gateway starts its log of stderr over at every wake, and wakes this dashboard
    several times a day, so stderr alone lost the rounds that met a load on the database
    before `checks/dashboard-rows-under-load.toml` could count them (2026-12-27)."""
    print(line, file=sys.stderr)
    _keep_round(line)


def _keep_round(line: str) -> None:
    if _rounds_log is None:
        return
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        with _rounds_lock, _rounds_log.open("a", encoding="utf-8") as kept:
            kept.write(f"{stamp} {' '.join(line.split())}\n")
    except OSError as exc:  # a full disk must not cost the page its numbers
        print(f"lake-dashboard: {_rounds_log} not written: {exc}", file=sys.stderr)


# The last exact `compressed_rows` of each hypertable, by database URL (its password
# masked) and name, with when it was read. A round whose count is cancelled shows this
# rather than TimescaleDB's estimate: compressed batches change only when a chunk is
# (re)compressed, so it is still close, and the estimate was 89% low on 2026-12-20.
_LAST_PACKED: dict[tuple[str, str, str], tuple[int, datetime]] = {}


def hypertable_rows(engine: Any, chunks: Sequence[Sequence[Any]], approximate: Any) -> int | None:
    """One hypertable's rows: each chunk's own estimate plus its compressed table's
    batches. When the batches cannot be counted this round, the last count of them this
    run read stands in; TimescaleDB's `approximate` only when there is none, or a chunk's
    own estimate is unknown, and stderr says so.

    `chunks` are rows of `_CHUNKS`: the hypertable's schema and name at 0 and 1,
    `n_live_tup`, `reltuples` and heap bytes at 5 to 7, the compressed table's schema and
    name at 8 and 9.
    """
    heaps = [estimate_rows(row[5], row[6], row[7]) for row in chunks]
    label = ".".join(str(part) for part in chunks[0][:2]) if chunks else "a hypertable"
    packed = packed_rows(engine, chunks, label)
    if packed is None or None in heaps:
        return estimated_rows(label, approximate)
    return packed + sum(h for h in heaps if h is not None)


def estimated_rows(label: str, approximate: Any) -> int | None:
    """TimescaleDB's own estimate of a hypertable's rows, and stderr says it is shown."""
    if approximate is None:
        return None
    note_round(f"lake-dashboard: {label}: showing TimescaleDB's estimate")
    return int(approximate)


def packed_rows(engine: Any, chunks: Sequence[Sequence[Any]], label: str) -> int | None:
    """The rows in one hypertable's compressed tables: counted now, and kept in
    `_LAST_PACKED`; when this round's count is cancelled, the last one this run read,
    and stderr says when it was read; None when there is neither."""
    tables = [(row[8], row[9]) for row in chunks if row[9] is not None]
    packed = compressed_rows(engine, tables, label)
    if not chunks:
        return packed
    key = (str(getattr(engine, "url", "")), *(str(part) for part in chunks[0][:2]))
    if packed is not None:
        _LAST_PACKED[key] = (packed, datetime.now(UTC))
        return packed
    if key not in _LAST_PACKED:
        return None
    packed, read_at = _LAST_PACKED[key]
    note_round(
        f"lake-dashboard: {label}: showing the compressed rows counted at "
        f"{read_at:%Y-%m-%d %H:%M:%S} UTC"
    )
    return packed


def updated_chunks(hypertable: Hypertable | None, column_name: str) -> tuple[tuple[str, str], ...]:
    """The chunks `latest` reads `column_name` from, newest first: a hypertable's, when the
    column is the time it is partitioned on. Any other column's newest value can sit in
    any chunk, so the table is read whole."""
    if hypertable is None or column_name != hypertable.time_column:
        return ()
    return hypertable.chunks


def compressed_rows(
    engine: Any, tables: Sequence[tuple[str, str]], label: str = "a hypertable"
) -> int | None:
    """How many rows TimescaleDB's compressed `tables` hold, exactly, or None when each of
    `ROWS_TRIES` takes past `ROWS_MS` or the database refuses, saying which on stderr.

    Each try writes to stderr how long it took, counted or not. That time is how
    `checks/dashboard-rows-under-load.toml` tells a round under a load on the database
    from a quiet one: the sum took 1 s quiet and 19 to 25 s under ibkr_trader's hourly
    sentiment scoring, and a check that cannot see which rounds met the load passes on a
    run that never met it.

    A compressed row is a batch of up to a thousand that records how many it packs in
    `_ts_meta_count`, so the sum decompresses nothing: 1.2 s over `price_bars`'s 791,
    where `count(*)` takes 4. It still reads every batch, so it is bounded by `ROWS_MS`,
    not by an index probe's `UPDATED_MS`: under that, the first round after a wake was
    cancelled reading from disk, and the page showed TimescaleDB's stale estimate.
    """
    from sqlalchemy import column, func, select, table, text, union_all

    if not tables:
        return 0
    batches = [
        select(
            func.sum(table(name, column("_ts_meta_count"), schema=schema).c._ts_meta_count).label(
                "n"
            )
        )
        for schema, name in tables
    ]
    packed = union_all(*batches).subquery()
    what = f"lake-dashboard: {label}: compressed rows of {len(tables)} compressed table(s)"
    for attempt in range(1, ROWS_TRIES + 1):
        started = _clock()
        try:
            with engine.connect() as connection:
                connection.execute(text(f"SET LOCAL statement_timeout = {int(ROWS_MS)}"))
                total = connection.execute(select(func.sum(packed.c.n))).scalar()
        except _database_errors() as exc:  # too slow or refused: try again
            note_round(
                f"{what} not counted after {_clock() - started:.1f} s, try {attempt} of "
                f"{ROWS_TRIES}: {refusal(exc)}"
            )
            continue
        took = _clock() - started
        note_round(f"{what} counted in {took:.1f} s, try {attempt} of {ROWS_TRIES}")
        return int(total or 0)
    return None


def updated_column(inspector: Any, schema: str, name: str, rows: int | None) -> Any:
    """`(name, type)` of the column whose newest value best says when the table last took
    a row, or None when it has no timestamp column.

    A name in `UPDATED_COLUMNS` beats one that is not, in that order. On a table past
    `SCAN_ROWS`, or of unknown size, a column some index leads beats them all, since its
    max is one index probe and any other's is a full scan.
    """
    from sqlalchemy import DateTime

    columns = {
        c["name"]: c["type"]
        for c in inspector.get_columns(name, schema=schema)
        if isinstance(c["type"], DateTime)
    }
    if not columns:
        return None
    leading = {
        ix["column_names"][0]
        for ix in inspector.get_indexes(name, schema=schema)
        if ix.get("column_names") and ix["column_names"][0]
    }
    primary = inspector.get_pk_constraint(name, schema=schema).get("constrained_columns") or []
    leading.update(primary[:1])

    def rank(column: str) -> int:
        return UPDATED_COLUMNS.index(column) if column in UPDATED_COLUMNS else len(UPDATED_COLUMNS)

    big = rows is None or rows > SCAN_ROWS

    def key(column: str) -> tuple[Any, ...]:
        unindexed = column not in leading
        return (unindexed, rank(column), column) if big else (rank(column), unindexed, column)

    best = min(columns, key=key)
    return best, columns[best]


def latest(
    engine: Any,
    schema: str,
    name: str,
    column_name: str,
    column_type: Any,
    chunks: Sequence[tuple[str, str]] = (),
) -> datetime | None:
    """The newest value of one column, in UTC; None when it is empty, or takes longer than
    `UPDATED_MS` to read, or the database refuses.

    `chunks` are a hypertable's, newest time range first, when the column is the one they
    are partitioned on: its newest value is then in the newest chunk holding any row, and
    reading that one never touches the compressed rest. The max over the whole of
    ibkr_trader's `price_bars` took 0.7 to 5.6 s and so showed as "?".
    """
    from sqlalchemy import column, func, select, table, text

    sources = list(chunks) or [(schema, name)]
    value = None
    try:
        with engine.connect() as connection:
            if engine.dialect.name == "postgresql":
                connection.execute(text(f"SET LOCAL statement_timeout = {int(UPDATED_MS)}"))
            for source_schema, source_name in sources:
                target = table(source_name, column(column_name, column_type), schema=source_schema)
                value = connection.execute(select(func.max(target.c[column_name]))).scalar()
                if value is not None:
                    break
    except _database_errors():  # a timeout is an unknown date, not a broken page
        return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def list_tables(
    engine: Any, progress: Callable[[Sequence[TableInfo], int], None] | None = None
) -> list[TableInfo]:
    """Every user table, with its rows, size and last update.

    Rows are Postgres's estimate, an exact count elsewhere; size is Postgres's alone.
    `progress` is told, after each table, those read so far and how many are left.
    """
    from sqlalchemy import func, inspect, select, table

    inspector = inspect(engine)
    names = [
        (schema, name)
        for schema in inspector.get_schema_names()
        if shown_schema(schema)
        for name in inspector.get_table_names(schema=schema)
    ]
    postgres = engine.dialect.name == "postgresql"
    with engine.connect() as connection:
        if postgres:
            sized = _postgres_sizes(connection)
        else:
            sized = {
                (s, n): (
                    connection.execute(
                        select(func.count()).select_from(table(n, schema=s))
                    ).scalar(),
                    None,
                )
                for s, n in names
            }
    hypertables = _hypertables(engine) if postgres else {}
    sized.update({key: (h.rows, h.bytes) for key, h in hypertables.items()})
    tables = []
    for s, n in names:
        rows, size = sized.get((s, n), (None, None))
        chosen = updated_column(inspector, s, n, rows)
        updated = None
        if chosen:
            chunks = updated_chunks(hypertables.get((s, n)), chosen[0])
            updated = latest(engine, s, n, *chosen, chunks=chunks)
        tables.append(TableInfo(s, n, rows, size, updated, chosen[0] if chosen else None))
        if progress is not None:
            progress(tables, len(names) - len(tables))
    return tables


def database_bytes(engine: Any) -> int | None:
    """The whole database's size on disk, where the database can say."""
    from sqlalchemy import text

    with engine.connect() as connection:
        if engine.dialect.name == "postgresql":
            return int(
                connection.execute(text("SELECT pg_database_size(current_database())")).scalar()
            )
        if engine.dialect.name == "sqlite":
            pages = connection.execute(text("PRAGMA page_count")).scalar()
            page_size = connection.execute(text("PRAGMA page_size")).scalar()
            return int(pages) * int(page_size)
    return None


def preview_table(
    engine: Any, schema: str, name: str, limit: int
) -> tuple[list[str], list[Sequence[Any]]]:
    """The first `limit` rows of a table the database itself listed; KeyError otherwise, so
    a crafted URL can never name something that is not a table."""
    from sqlalchemy import inspect, select, table, text

    inspector = inspect(engine)
    if not shown_schema(schema) or schema not in inspector.get_schema_names():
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
    bytes: int | None = None


def list_datasets(store: Any) -> list[DatasetInfo]:
    """Every catalogued dataset; its size is that of the partition objects it lists, read
    from one listing of the store."""
    from data_lake.archive.catalog import load_catalog

    catalog = load_catalog(store)
    sizes = {stored.key: stored.size for stored in store.list_objects()} if catalog else {}
    return [
        DatasetInfo(
            name,
            manifest.total_rows,
            len(manifest.partitions),
            manifest.min_ts,
            manifest.max_ts,
            manifest.updated_at,
            sum(sizes.get(key, 0) for key in manifest.partitions),
        )
        for name, manifest in sorted(catalog.items())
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
    warm_frames()
    frame = parquet_bytes_to_frame(store.get_bytes(key)).head(limit)
    rows = [tuple(record) for record in frame.itertuples(index=False, name=None)]
    return manifest, key, [str(c) for c in frame.columns], rows


def open_store(settings: EnvArchive) -> Any:
    """The archive's store, made under `_OPENING`: an S3 store imports boto3 and makes its
    client on first use."""
    from data_lake.archive.store import store_from_settings

    with _OPENING:
        return store_from_settings(settings)


# --- the worker ------------------------------------------------------------------------


def _newest(stamps: Iterable[datetime | None]) -> datetime | None:
    return max((s if s.tzinfo else s.replace(tzinfo=UTC) for s in stamps if s), default=None)


@dataclass(frozen=True)
class DatabaseSurvey:
    """`remaining` is how many tables a first round has still to read; 0 once whole.

    With an `error`, `tables` are those read before it, by this round or an earlier one."""

    taken_at: datetime
    tables: tuple[TableInfo, ...] = ()
    bytes: int | None = None
    error: BaseException | None = None
    remaining: int = 0

    @property
    def updated(self) -> datetime | None:
        return _newest(t.updated for t in self.tables)


@dataclass(frozen=True)
class ArchiveSurvey:
    taken_at: datetime
    datasets: tuple[DatasetInfo, ...] = ()
    error: BaseException | None = None

    @property
    def bytes(self) -> int | None:
        sizes = [d.bytes for d in self.datasets if d.bytes is not None]
        return sum(sizes) if sizes or not self.datasets else None

    @property
    def updated(self) -> datetime | None:
        return _newest(d.updated_at for d in self.datasets)


def survey_database(
    url: str,
    engine_for: Callable[[str], Any],
    progress: Callable[[DatabaseSurvey], None] | None = None,
) -> DatabaseSurvey:
    """One database's tables, size and last update; a database that is down is a survey
    holding its error. Anything else raised is a bug here, and raises. `progress` is
    handed the survey so far after each table but the last."""
    now = datetime.now(UTC)

    def so_far(tables: Sequence[TableInfo], remaining: int) -> None:
        if progress is not None and remaining:
            progress(DatabaseSurvey(now, by_name(tables), remaining=remaining))

    try:
        engine = engine_for(url)
        try:
            tables = list_tables(engine, so_far)
            size = database_bytes(engine)
        finally:
            engine.dispose()
    except _database_errors() as exc:
        return DatabaseSurvey(now, error=exc)
    return DatabaseSurvey(now, by_name(tables), size)


def by_name(tables: Iterable[TableInfo]) -> tuple[TableInfo, ...]:
    """The tables in the order a page lists them."""
    return tuple(sorted(tables, key=lambda t: (t.schema, t.name)))


def survey_archive(settings: EnvArchive, store_for: Callable[[EnvArchive], Any]) -> ArchiveSurvey:
    """One archive's datasets and sizes; an unreachable pool is a survey holding its error."""
    now = datetime.now(UTC)
    try:
        datasets = list_datasets(store_for(settings))
    except _archive_errors() as exc:
        return ArchiveSurvey(now, error=exc)
    return ArchiveSurvey(now, tuple(datasets))


class Surveyor:
    """The dashboard's worker: surveys every source in the background and keeps the last
    result of each, which is all a page reads.

    A survey that raises a bug is kept as that error, with its traceback on stderr, so a
    page shows it instead of "surveying" forever.
    """

    def __init__(
        self,
        root: Path | None = None,
        engine_for: Callable[[str], Any] = open_survey_engine,
        store_for: Callable[[EnvArchive], Any] = open_store,
        interval: float = SURVEY_SECONDS,
        lake_root: Path = REPO_ROOT,
    ) -> None:
        self.root, self.lake_root = root, lake_root
        self.engine_for, self.store_for, self.interval = engine_for, store_for, interval
        self._results: dict[tuple[str, str], DatabaseSurvey | ArchiveSurvey] = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._surveyed = threading.Event()
        self._thread: threading.Thread | None = None
        # True from `start` until the worker's `warm_imports` is done.
        self.warming = False

    def _get(self, key: tuple[str, str]) -> Any:
        with self._lock:
            found = self._results.get(key)
        if found is None and self._surveyed.is_set():
            self._wake.set()  # a source that appeared since the last round: survey it now
        return found

    def database(self, db: Database) -> DatabaseSurvey | None:
        found: DatabaseSurvey | None = self._get(("db", db.url))
        return found

    def archive(self, archive: Archive) -> ArchiveSurvey | None:
        found: ArchiveSurvey | None = self._get(("archive", archive.settings.location))
        return found

    def _store(self, key: tuple[str, str], result: DatabaseSurvey | ArchiveSurvey) -> None:
        """Keep a round's result. A failed one adds its error to the tables already read
        rather than taking them off the page."""
        with self._lock:
            last = self._results.get(key)
            if isinstance(last, DatabaseSurvey) and last.tables and result.error is not None:
                result = replace(last, error=result.error)
            self._results[key] = result

    def _store_part(self, key: tuple[str, str], part: DatabaseSurvey) -> None:
        """Keep an unfinished survey, unless a finished one or a longer part is there: a
        later round never takes tables off a page."""
        with self._lock:
            last = self._results.get(key)
            if isinstance(last, DatabaseSurvey) and (last.error is None or last.tables):
                if not last.remaining or len(last.tables) > len(part.tables):
                    return
            self._results[key] = part

    def _keep(self, key: tuple[str, str], survey: Callable[[], Any], failed: Any) -> None:
        """Keep `survey()`'s result under `key`. A bug is kept as a `failed` survey holding
        it, so its page shows it, then re-raised: it ends only this pool task, whose future
        holds it, so the round and the worker go on."""
        try:
            result = survey()
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            self._store(key, failed(datetime.now(UTC), error=exc))
            raise
        self._store(key, result)

    def survey(self, sources: Sources) -> None:
        """One round over `sources`, each in a worker of its own; returns when all are done."""
        with ThreadPoolExecutor(SURVEY_WORKERS, thread_name_prefix="lake-survey") as pool:
            for db in sources.databases:
                pool.submit(
                    self._keep,
                    ("db", db.url),
                    lambda db=db: survey_database(
                        db.url, self.engine_for, lambda part: self._store_part(("db", db.url), part)
                    ),
                    DatabaseSurvey,
                )
            for archive in sources.archives:
                pool.submit(
                    self._keep,
                    ("archive", archive.settings.location),
                    lambda a=archive: survey_archive(a.settings, self.store_for),
                    ArchiveSurvey,
                )
        self._surveyed.set()

    def wait(self, timeout: float) -> bool:
        """Whether a first round finished within `timeout` seconds."""
        return self._surveyed.wait(timeout)

    def _run(self) -> None:
        """The worker thread: import what every later thread needs, then the rounds. A
        broken install is logged at once and the rounds still run: each survey meets the
        error again and its page shows it, where no round would say "surveying" forever."""
        began = _clock()
        try:
            warm_imports()
            said = f"imports warmed in {_clock() - began:.1f} s"
            print(f"lake-dashboard: {said}", file=sys.stderr, flush=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            raise
        finally:
            self.warming = False
            self._loop()

    def _loop(self) -> None:
        framed = False
        while not self._stop.is_set():
            self._wake.clear()
            if self.root is not None:
                self.survey(discover(self.root, self.lake_root))
                if not framed:
                    framed = True
                    # On a thread of its own: a broken install is logged there and ends no
                    # round, since only a preview needs these, and it meets the error again.
                    threading.Thread(target=warm_frames, name="lake-frames", daemon=True).start()
            self._wake.wait(self.interval)

    def start(self) -> Surveyor:
        """Start the worker and return at once, so `main` serves while it imports.

        The imports take 1.3 s on an idle PC and longer on a loaded one. Run here, they left
        the requests of the wake at 22:30 on 2026-12-22 unanswered in the socket's backlog,
        and that wake outlasted the 30 s its caller waited. `warming` is set before the
        thread starts, and `answer` imports nothing while it is, so no request races the
        worker's imports (`warm_imports`)."""
        self.warming = True
        self._thread = threading.Thread(target=self._run, name="lake-surveyor", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=10)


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


def page(
    title: str, body: str, crumbs: Sequence[tuple[str, str]] = (), *, refresh: bool = False
) -> str:
    """A whole page; `refresh` reloads it every `REFRESH_SECONDS`, for one still waiting on
    the worker. The browser tab names the site after the page's own title, so a table's tab
    can be told from another dashboard's."""
    lead = "" if title == "Data lake" else f"{e(title)} \N{MIDDLE DOT} "
    trail = " / ".join(
        ['<a href="/">lake</a>'] + [f'<a href="{e(href)}">{e(text)}</a>' for text, href in crumbs]
    )
    reload = f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">' if refresh else ""
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width, initial-scale=1">'
        f"{reload}<title>{lead}Data lake</title><style>{STYLE}</style></head>"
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


def size(value: int | None) -> str:
    """Bytes in the largest unit that keeps the number at or above one: `1.5 GB`."""
    if value is None or value < 0:
        return "?"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    amount, unit = float(value), 0
    while amount >= 1024 and unit < len(units) - 1:
        amount /= 1024
        unit += 1
    return f"{value} B" if unit == 0 else f"{amount:.1f} {units[unit]}"


def when(value: datetime | None) -> str:
    return value.isoformat(timespec="seconds") if value else ""


PENDING = '<span class="muted">surveying\N{HORIZONTAL ELLIPSIS}</span>'


def updated_cell(value: datetime | None, column: str | None = None) -> str:
    """A "last updated" cell, naming on hover the column it was read from."""
    hover = f' title="newest {e(column)}"' if column else ""
    return f"<td{hover}>{e(when(value)) if value else '?'}</td>"


def summary_cells(survey: DatabaseSurvey | ArchiveSurvey | None) -> str:
    """An index row's table or dataset count, size and last update, or what stands in."""
    if survey is None:
        return f'<td class="num">{PENDING}</td><td></td><td></td>'
    if survey.error is not None:
        said = cell(f"{type(survey.error).__name__}: {survey.error}")
        return f'<td colspan="3" class="err">{said}</td>'
    things = len(survey.tables if isinstance(survey, DatabaseSurvey) else survey.datasets)
    return (
        f'<td class="num">{things:,}</td><td class="num">{size(survey.bytes)}</td>'
        f"{updated_cell(survey.updated)}"
    )


def error_block(exc: BaseException) -> str:
    hint = ""
    if isinstance(exc, ModuleNotFoundError):
        hint = "\nInstall the extras: uv sync --extra dashboard --extra archive"
    return f'<p class="err">{e(type(exc).__name__)}: {e(exc)}{e(hint)}</p>'


SUMMARY_HEADS = "<th>size</th><th>updated</th>"


def surveyed_at(survey: DatabaseSurvey | ArchiveSurvey) -> str:
    return f" \N{MIDDLE DOT} surveyed {e(when(survey.taken_at))}"


def render_index(sources: Sources, surveys: Surveyor | None = None) -> str:
    """The sources, each with its last survey; a `surveys` of None has surveyed nothing."""
    surveys = surveys or Surveyor()
    waiting = False
    if sources.databases:
        rows = []
        for d in sources.databases:
            survey = surveys.database(d)
            if survey is not None and survey.remaining and survey.error is None:
                survey = None  # the count and newest date of some tables are not the database's
            waiting |= survey is None
            rows.append(
                f'<tr><td><a href="{e(link("db", d.name))}">{e(d.name)}</a></td>'
                f'<td class="muted">{e(safe_url(d.url))}</td>{summary_cells(survey)}</tr>'
            )
        dbs = (
            "<table><tr><th>checkout</th><th>database</th><th>tables</th>"
            f"{SUMMARY_HEADS}</tr>{''.join(rows)}</table>"
        )
    else:
        dbs = '<p class="muted">No sibling checkout has a DATABASE_URL in its .env.</p>'
    if sources.archives:
        rows = []
        for a in sources.archives:
            survey = surveys.archive(a)
            waiting |= survey is None
            rows.append(
                f'<tr><td><a href="{e(link("archive", a.name))}">{e(a.name)}</a></td>'
                f'<td class="muted">{e(a.settings.location)}</td>{summary_cells(survey)}</tr>'
            )
        archives = (
            "<table><tr><th>named by</th><th>location</th><th>datasets</th>"
            f"{SUMMARY_HEADS}</tr>{''.join(rows)}</table>"
        )
    else:
        archives = '<p class="muted">No archive is configured in any sibling .env.</p>'
    note = (
        '<p class="muted">Sizes are on disk, indexes included; Postgres row counts are '
        "estimates; updated is the newest row's arrival time. Each source is surveyed every "
        f"{SURVEY_SECONDS // 60} minutes.</p>"
    )
    return page(
        "Data lake",
        f"<h2>Databases</h2>{dbs}<h2>Archives</h2>{archives}{note}",
        refresh=waiting,
    )


def render_database(db: Database, surveys: Surveyor | None = None) -> str:
    crumbs = [(db.name, link("db", db.name))]
    where = f'<p class="muted">{e(safe_url(db.url))}</p>'
    survey = (surveys or Surveyor()).database(db)
    if survey is None:
        return page(db.name, where + f"<p>{PENDING}</p>", crumbs, refresh=True)
    failed = error_block(survey.error) if survey.error is not None else ""
    if failed and not survey.tables:  # a database that is down is a page, not a crash
        return page(db.name, where + failed, crumbs)
    rows = "".join(
        f'<tr><td><a href="{e(link("db", db.name, t.schema, t.name))}">{e(t.label)}</a></td>'
        f'<td class="num">{count(t.rows)}</td><td class="num">{size(t.bytes)}</td>'
        f"{updated_cell(t.updated, t.updated_column)}</tr>"
        for t in survey.tables
    )
    summary = (
        f"{len(survey.tables)} tables, {PENDING} {survey.remaining} more"
        if survey.remaining
        else f"{len(survey.tables)} tables \N{MIDDLE DOT} {size(survey.bytes)}{surveyed_at(survey)}"
    )
    body = (
        f'<p class="muted">{e(safe_url(db.url))} \N{MIDDLE DOT} {summary}'
        " \N{MIDDLE DOT} Postgres row counts are estimates; hover a date for its column</p>"
        f"{failed}<table><tr><th>table</th><th>rows</th>{SUMMARY_HEADS}</tr>{rows}</table>"
    )
    return page(db.name, body, crumbs, refresh=survey.remaining > 0)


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


def render_archive(archive: Archive, surveys: Surveyor | None = None) -> str:
    crumbs = [(archive.name, link("archive", archive.name))]
    title = f"archive \N{MIDDLE DOT} {archive.name}"
    where = f'<p class="muted">{e(archive.settings.location)}</p>'
    survey = (surveys or Surveyor()).archive(archive)
    if survey is None:
        return page(title, where + f"<p>{PENDING}</p>", crumbs, refresh=True)
    if survey.error is not None:  # an unreachable pool is a page, not a crash
        return page(title, where + error_block(survey.error), crumbs)
    rows = "".join(
        f'<tr><td><a href="{e(link("archive", archive.name, d.name))}">{e(d.name)}</a></td>'
        f'<td class="num">{count(d.rows)}</td><td class="num">{d.partitions}</td>'
        f'<td class="num">{size(d.bytes)}</td>'
        f"<td>{e(when(d.min_ts))}</td><td>{e(when(d.max_ts))}</td>"
        f"<td>{e(when(d.updated_at))}</td></tr>"
        for d in survey.datasets
    )
    body = (
        f'<p class="muted">{e(archive.settings.location)} \N{MIDDLE DOT} '
        f"{len(survey.datasets)} datasets \N{MIDDLE DOT} {size(survey.bytes)}"
        f"{surveyed_at(survey)}</p><table><tr><th>dataset</th><th>rows</th>"
        "<th>partitions</th><th>size</th><th>from</th><th>to</th><th>updated</th></tr>"
        f"{rows}</table>"
    )
    return page(title, body, crumbs)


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
    surveys: Surveyor | None = None,
) -> tuple[int, str]:
    """`(status, html)` for a request target. The index, a database and an archive are read
    from `surveys`; a table or dataset preview reads one bounded page through a factory."""
    split = urlsplit(target)
    parts = [unquote(p) for p in split.path.split("/") if p]
    limit = parse_limit(parse_qs(split.query))
    try:
        if not parts:
            return 200, render_index(sources, surveys)
        kind, name, rest = parts[0], parts[1] if len(parts) > 1 else "", parts[2:]
        if kind == "db" and (db := sources.database(name)) is not None:
            if not rest:
                return 200, render_database(db, surveys)
            if len(rest) == 2:
                return 200, render_table(db, rest[0], rest[1], limit, engine_for)
        if kind == "archive" and (archive := sources.archive(name)) is not None:
            if not rest:
                return 200, render_archive(archive, surveys)
            if len(rest) == 1:
                return 200, render_dataset(archive, rest[0], limit, store_for)
    except KeyError:
        return NOT_FOUND
    return NOT_FOUND


# --- the server ------------------------------------------------------------------------


def answer(target: str, root: Path, surveys: Surveyor | None = None) -> tuple[int, str]:
    """`route` over the checkouts under `root`, discovered per request: a `.env` edited
    while the dashboard is awake is seen on the next page load, with no restart, and
    surveyed on the next round.

    While the worker is still importing, every target is a page that waits and reloads:
    drawing any other needs a module the worker may be halfway through."""
    if surveys is not None and surveys.warming:
        return 200, page("Data lake", f"<p>{PENDING}</p>", refresh=True)
    return route(target, discover(root), surveys=surveys)


def make_handler(root: Path, surveys: Surveyor | None = None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # the name http.server dispatches to
            status, body = answer(self.path, root, surveys)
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
    parser.add_argument(
        "--rounds-log",
        type=Path,
        default=ROUNDS_LOG,
        help="where to keep how each round read a hypertable's rows (default: this checkout's logs/)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    surveys = Surveyor(args.root)
    server = ThreadingHTTPServer((HOST, args.port), make_handler(args.root, surveys))
    serving = f"lake dashboard on http://{HOST}:{args.port}/ reading {args.root}"
    print(serving, flush=True)
    begin_rounds(args.rounds_log, serving)
    surveys.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        surveys.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
