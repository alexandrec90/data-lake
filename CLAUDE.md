# data-lake

Shared ingestion + cold-storage layer, extracted from `ibkr_trader` so more than one
project can reuse the same connectors, schema, and storage architecture without
duplicating them. Installed by consumers as an editable path dependency from a sibling
checkout.

## Baseline policy

`.claude/rules/engineering.md` (testing, script conventions, failure artifacts, the
harness seam, the instruction-feedback loop) and `.claude/rules/authoring.md` apply here
and are **vendored from devkit** — they are byte-identical in every project and gated by
`scripts/sync-devkit.py --check`. Do not restate them here; a restatement is a fork that
looks authoritative and is not gated.

Everything below is what is true about this package specifically.

## The one rule that shapes everything else

**The dependency runs consumer → lake, and never the reverse.** Nothing under
`src/data_lake/` may import `ibkr_trader` or any other consumer.

This is not a style preference — it is what makes the package shareable at all. An
import back into a consumer would mean the *second* project to adopt this package pulls
in the first one's code. `tests/test_lake_seam.py::test_package_never_imports_a_consumer`
walks every module's AST and enforces it, so a violation fails fast and by filename
rather than at some consumer's import time.

Two consequences worth stating, because they are where the rule actually bites:

- **A job or helper that needs a consumer's layer stays in the consumer.** Not "gets
  moved and then imported back" — stays. If the thing you are extracting reaches into
  the consumer's signals, models, or maintenance code, that part is not shareable and
  splitting it is the work.
- **Anything this package needs from a consumer arrives through the seam**, never
  through an import. See below.

## The composition root

This package owns **no config system, no SQLAlchemy engine, and no migrations**. A
consumer supplies all three, once, at its entry point:

```python
data_lake.configure(settings=get_settings(), session_factory=get_session)
```

`src/data_lake/runtime.py` is that seam and its docstring is the full explanation.
`src/data_lake/settings.py` declares — as `Protocol`s — exactly what the package reads
from a consumer's settings object. Structural typing, so a consumer's existing pydantic
`BaseSettings` satisfies it with nothing to inherit and no import back into its config
module.

### Adding a capability means extending the Protocol first

This is the step that is easy to miss, and it is usually most of the work.

`LakeSettings` describes what the package reads *today* — provider credentials and
archive location. It does **not** carry scheduling cadences, universe-file paths, or
anything else a consumer happens to have. So porting any consumer code that reads
`settings.<something_not_in_the_Protocol>` means:

1. Add the members to the relevant `Protocol` in `settings.py` (or add a new one and
   fold it into `LakeSettings`).
2. Declare them as **read-only properties**, never plain attributes — a Protocol's
   attributes are invariant, so `backend: str` would reject a consumer whose field is
   typed `Literal[...]`. Properties are covariant, and an ordinary mutable attribute
   satisfies them.
3. Give `data_lake.testing.lake_settings()` a default for each, or every existing test
   that builds a settings stub starts failing on the missing field.

A capability whose config cannot be expressed as a Protocol over what consumers already
have is a sign it belongs in the consumer.

## What must never be declared here

Orders, executions, predictions, backtest runs, risk state — anything account-shaped.
Whatever this package declares, *every* consumer gets, so a table added here ships one
consumer's audit trail to the next. `tests/test_lake_seam.py` enforces this down to
catching a shareable table that grows an `account_id`, and separately holds the archive
to publishing only datasets backed by a lake table.

The consumer declares its private tables against the same `data_lake.db.base.Base`, so a
single `Base.metadata` still covers everything its Alembic needs to see.

### …and what may: any domain at all

**This is not a finance package.** The market/corporate/news/social tables dominate
`db/models.py` only because `ibkr_trader` was the first consumer. `listings` (rental ads,
written by `apt-finder`) is here on exactly the same footing, and a sports-fixture table
would be too. Nothing in the seam tests looks at subject matter.

The question to ask of a new table is **"would a foreign consumer be harmed or confused
by receiving this?"** — not "is it the same topic as what's already there". Account
records fail that test. Scraped public content does not.

Two practical consequences worth knowing before you add one:

- Every consumer's `Base.metadata` grows, so their `alembic --autogenerate` will propose
  creating your table. This is not a reason to keep a shareable table out — it is what
  `db/adoption.py` is for: `include_only({"listings"})` gives a consumer's Alembic a
  filter admitting only the tables it has adopted, applied to both sides of the
  comparison so an unadopted table is neither created nor dropped.
- Personal data in a shared table is still personal data. Hash it before it lands (see
  Privacy, below); the bucket and every consumer's database inherit whatever you store.

## The archive's storage tier is a SeaweedFS pool across the desktops

`store_from_settings` treats `local` and `s3` as equals, so which one is in use is not
derivable from this package — it is a per-consumer setting, read off that consumer's
settings, never assumed from here. The intended one is `s3` pointed at **a SeaweedFS
pool on the user's own PCs**, reached over Tailscale, rather than a cloud bucket: one
PC's 1 TB drive was not going to hold the historical backfills, and pooling the desktops
costs nothing. `scripts/storage-node.py` provisions a node — its docstring is the
layout — and `credentials` on the primary prints the `.env` lines. The local tree,
`data-lake/data/archive` (gitignored here; `sports_betting` has always defaulted to it),
is still a valid backend.

| Node | Tailscale IP | Runs |
| --- | --- | --- |
| DESKTOP-B9FC8VP | 100.76.121.58 | primary: master, filer, S3 gateway (`:8333`), volume — the one copy |
| DESKTOP-ML5F3PJ | 100.100.229.119 | backup: `filer.backup` of the archive bucket; off at night |

B9FC8VP is the primary since 2026-12-14 because it is the PC that stays on: it signs in
by itself at boot, and the pool's supervisor is a logon task, so a PC nobody signs in to
runs no node (B9FC8VP ran none from a reboot on 2026-12-12 until auto-logon was set).
It is also the only desktop that stays on, so since 2026-12-22 the pool keeps **one copy
(`000`) on it**, and ML5F3PJ, the desk PC switched off at night, is a **backup node**
rather than a volume node: it copies the archive bucket into a plain folder and catches
up from its checkpoint whenever it is on (`storage-node.py`'s docstring has the layout).
The laptop ALEX-PC, a volume node until then, left the pool to travel.

Consumers read the archive over S3 — `ibkr_trader`'s scheduler container reads
social-scraper's export from the bucket — so a broken download is a real failure mode:
`S3ObjectStore.get_bytes` re-fetches an object whose body dies mid-read.

Both buckets are pinned to B9FC8VP in `pins.json` on the primary: `data-lake` (the
archive) and `raw-dumps` (downloaded source dumps, re-fetchable, which the backup node
does not copy). So while B9FC8VP is off, the pool neither reads nor writes. A pin only
takes effect once the bucket has no writable volume on any other node: the master hands
out an existing volume before it grows one on the pinned node, so pinning a bucket that
already has volumes elsewhere fails writes as `no writable volumes` until the empty ones
are deleted. `BUCKETS` in the script still asks two copies of the archive; the primary's
`replication = "000"` in `node.json` is what caps it to one.

What that costs, worth re-reading before assuming the pool is a backup:

- **What arrived since the backup node last ran is held once.** Writes never wait for
  ML5F3PJ, so a night of collector output sits only on B9FC8VP's drive until the desk PC
  is next on. Losing that drive loses that window; everything older is in ML5F3PJ's
  `%LOCALAPPDATA%/seaweedfs/backup`, named by its keys. Deletions are not copied, so the
  backup also keeps what the bucket dropped.
- **The filer index lives on the primary only.** Every node's supervisor, the backup
  node's included, saves a copy daily to its own `%LOCALAPPDATA%/seaweedfs/meta`, pulled
  over the tailnet. A backup node needs it less: its folder already names every key.
- **No PC is the pool for good.** `storage-node.py promote` on a volume node makes it the
  primary over the volumes and index copy it holds (a backup node holds no volumes, so
  it refuses: build a new primary and copy the backup folder in), and `point-consumers` repoints each
  sibling checkout's `.env` — consumers name the endpoint by IP, and a MagicDNS name
  belongs to one machine, so there is no alias to move instead. A one-node pool keeps one
  copy (`000`) until a second PC joins. The runbook, planned retirement and sudden loss,
  is in the script's docstring.
- **Verify-then-delete deletes for real.** `archive/bars.py` drops the rows once it has
  read the object back, so the archive is the only copy of everything past the window.

Datasets are namespaced by the `DatasetSpec.prefix` values in `archive/catalog.py`, so
consumers writing one bucket share a `_catalog/` without colliding — that sharing is the
point. The archive is read as well as written:
`src/data_lake/ingestion/social/social_scraper.py` is how `social_posts` gets filled at
all, from a dataset whose layout social-scraper owns (its README, "Data contract"), so a
consumer whose archive settings miss that bucket gets no social data. social-scraper
itself always writes `data-lake/data/archive` locally and mirrors to the bucket.

Moving between backends is a settings change plus a file copy — same `ObjectStore`
protocol, same keys, same self-describing `_catalog/`. Every archive entry point takes the
store as an argument, so a consumer can also split datasets across backends in one process.

### Provider payloads are kept whole — do not trim them to save space

The news connectors used to store a handful of `raw` fields "because free disk
is tight on this box". That box is gone, and the trade was lossy in a way disk cannot buy
back: Finnhub serves ~1 year of news, NewsAPI ~100 requests/day, so a field dropped at
ingest is usually gone for good. `raw` now holds the full payload. If Postgres size ever
matters, `archive_raw_payloads` moves scored payloads to zstd Parquet and
`restore_raw_payloads` brings them back — never NULL them without archiving.

## Privacy

Social payloads and rental listings are scraped content held under Québec Law 25.
**People are stored hashed only** (`ingestion.base.stable_hash`) — never usernames, never
a listing seller's name, profile URL or phone number — and the archive bucket must be
private.

Keeping payloads whole is what makes this bite. A news payload goes through
`ingestion.base.pseudonymize`, which swaps each named person field for `<field>_hash`; a
new news connector declares its `PERSON_FIELDS` even when the provider sends none today
(`tests/test_raw_payload_privacy.py` holds it to that). Social posts are not kept whole:
their connector stores a fixed allowlist of fields, because a post names its author in too
many places to deny them one by one.

R2 buckets are private by default, but an enabled `r2.dev` managed
domain or a custom domain makes objects public, and S3 credentials cannot report that:
only the Cloudflare REST API or the dashboard can.

## Optional extras, guarded imports

`archive` (pyarrow + boto3) and `research` (duckdb) are optional dependencies, and the
modules behind them import cleanly without the extra installed — raising a clear install
hint only when a call actually needs Parquet or the DuckDB lens. Keep that pattern for
anything new that pulls a heavy dependency: importing the package must never require it.

```bash
uv sync                                    # library + dev tooling
uv sync --extra archive --extra research   # + Parquet/S3 + the DuckDB lens
```

## Commands

```bash
python scripts/run-tests.py            # the suite, failures -> logs/test-failures.log
python scripts/run-tests.py --changed  # pytest's last-failed subset
python scripts/lint-all.py             # ruff + format + mypy -> logs/lint-errors.log
python scripts/lint-all.py --changed   # ruff over the diff; mypy stays full-scope
python scripts/e2e.py                  # the local tier, against the real pool
python scripts/e2e.py --ci             # the CI tier: a one-node pool it starts ($WEED)
```

`scripts/lake-dashboard.py` is a read-only browser over every consumer's Postgres (each
sibling checkout's `DATABASE_URL`) and the archive catalogs. devkit's dashboard gateway
serves it at <http://127.0.0.1:8791/> (`devkit.dashboards` in devkit's `projects.toml`);
it needs the `dashboard` extra (the Postgres driver) because the package itself never
connects. Its docstring is the explanation.

These are the **contract entrypoints** the shared workspace tasks dispatch to through
devkit's `devkit_project.py`; keep them at these paths accepting these arguments.
Underneath they are `uv run`, because the caller is usually a VS Code task or a hook
launched with the desktop's PATH rather than this project's `.venv`.

The underlying tools directly, when you want them:

```bash
uv run pytest
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src
```

## The test tiers

- **`tests/test_e2e_seaweedfs.py`** — an exception to the next item, marked `ci_e2e`, so
  `addopts` deselects it and only `scripts/e2e.py --ci` runs it, in the PR Gate's `E2E`
  job on the default branch (the contract is `.claude/rules/local-e2e.md`). It starts a
  one-node SeaweedFS of its own on loopback from the `weed` release `storage-node.py`
  pins, which the job downloads, so a `VERSION` bump is tested before a PC runs it. The
  missing-key, master-status and archive round-trip tests live here.
- **`tests/test_e2e_pool.py`** — the other exception, marked `local`, so only
  `scripts/e2e.py` runs it, nightly on this PC. It reads the user's real archive on the
  pool, so it needs a pool PC's keys, and it writes nothing. A copy that
  may be on a PC that is off is not a red, because a fixer cannot switch one on.
- **`tests/`** — this package's own. **No network, no real bucket, no database**:
  provider clients are faked, storage is a temp directory, and the session is in-memory
  SQLite injected per call. `tests/_lake_env.py` holds the one settings object the suite
  configures the package with — set a field with
  `monkeypatch.setattr(SETTINGS, "finnhub_key", "test-key")` rather than an environment
  variable, so a credential exported in your shell can never leak into a run.
  `tests/conftest.py` deliberately configures **settings but no session factory**, so
  anything that forgets to inject one fails loudly instead of reaching for a database.
- **`scripts/hooks/tests/`** — the vendored harness tier, shipped from devkit and
  excluded from `testpaths`. Run it with `python -m pytest scripts/hooks/tests/ -q`, or
  through the workspace's "Test: Harness Hook Tests" task. Never edit these here; a
  change belongs upstream in devkit and arrives via `--pull`.

Coverage is a ratchet (`fail_under` in `pyproject.toml`) — raise it as coverage grows,
never lower it to make a change pass.

## The vendored harness

`scripts/hooks/`, `.claude/rules/`, and the shared skills come from devkit and are
byte-compared against it. `DEVKIT_VERSION` records the release this copy corresponds to.

```bash
python scripts/sync-devkit.py --check   # drift (needs $DEVKIT_DIR)
python scripts/sync-devkit.py --pull    # adopt upstream
```

Every mode no-ops clean when `$DEVKIT_DIR` is unset — correct before adoption, a trap
after. If `--check` prints "nothing to do (skipping)" in CI, the gate is inert; fix the
wiring rather than ignoring it.
