#!/usr/bin/env python3
"""A dashboard keeps its own end-to-end and performance tests, and answers fast.

**A dashboard reads; it does not compute.** Whatever a page shows was worked out
beforehand by a worker -- a scheduled job, a collector, a background thread of the server
-- and the request path hands over what that worker last wrote. A request that computes
is a page that loads forever the day its data grows, and nothing in a unit suite notices.
`.claude/rules/dashboards.md` is the rule; this module is its checkable parts.

**The structural half** (`missing`): a project whose `.devkit.toml` says
`[dashboard] enabled = true` holds at least one test of each `KINDS` in its own suite --
the pytest marker (`@pytest.mark.dashboard_e2e`, `@pytest.mark.dashboard_perf`, or the
same in `pytestmark`) under `[paths] tests`, or the tag (`@dashboard-e2e`,
`@dashboard-perf`) in a `*.spec.*` / `*.test.*` file under `[frontend] dir`. The vendored
`test_dashboard_tests.py` asserts it in every project. devkit's adoption of a release
turns the switch on in every project whose dashboard devkit's gateway serves.

**The tab title** (`untitled`): the same project's source holds a page whose title names
the project, so its browser tab can be told from the other dashboards'. The name is
`[project] env_prefix`, compared without case or punctuation. It reads source, so it sees
that such a page exists, not what every page is titled.

**The timing half**, for those perf tests to share: `budget_seconds` is
`[dashboard] budget_ms`, the most one request to an awake dashboard may take, and
`too_slow` requests a URL a few times and says what went over. Load it from the test by
file, not by `sys.path` and `import dashboard_tests`: a project's mypy excludes
`scripts/hooks/`, so that import fails lint with `import-not-found`. This loads as an
untyped module mypy accepts, and needs no `sys.modules` entry, since nothing here looks
its own module up by name (no `@dataclass`; `Timing` is a `NamedTuple` for that reason):

    spec = importlib.util.spec_from_file_location(
        "dashboard_tests", REPO_ROOT / "scripts" / "hooks" / "dashboard_tests.py"
    )
    assert spec is not None and spec.loader is not None
    dt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dt)

    python scripts/hooks/dashboard_tests.py                         # what this project owes
    python scripts/hooks/dashboard_tests.py http://127.0.0.1:PORT/  # time a URL

Stdlib only, like every file beside it. Tested in
`scripts/hooks/tests/test_dashboard_tests.py`.
"""

from __future__ import annotations

import ast
import http.client
import re
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_config

REPO_ROOT = Path(__file__).resolve().parents[2]

E2E = "dashboard_e2e"
PERF = "dashboard_perf"
KINDS = (E2E, PERF)
# The tag a JS/TS spec carries for each kind: Playwright's `{ tag: "@dashboard-perf" }`,
# or the same word in a test title, which is how Vitest and older Playwright filter.
TAGS = {kind: "@" + kind.replace("_", "-") for kind in KINDS}
TAG = re.compile(r"@dashboard-(e2e|perf)\b")
SPEC = re.compile(r"\.(spec|test)\.[cm]?[jt]sx?$")
# Directories no project's own tests live in.
SKIP_DIRS = frozenset({"node_modules", ".venv", ".git", "dist", "build", "__pycache__"})

# A page's title as its source spells it, template tags and f-string fields included, and
# the files a page is written in.
TITLE = re.compile(r"<title[^>]*>(.{0,300}?)</title>", re.IGNORECASE | re.DOTALL)
PAGE = re.compile(r"\.(html?|j2|jinja2?|py|[cm]?[jt]sx?|vue|svelte|astro)$")
# Vendored from devkit, so no title in it is this project's.
HARNESS = "scripts/hooks/"
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# How many requests `too_slow` times: one is a cold cache, and a budget judged on the
# warm ones alone hides the request a person actually waits for.
TIMES = 5
TIMEOUT_FACTOR = 10


# --- the structural half --------------------------------------------------------------


def markers_in_python(source: str) -> set[str]:
    """The `KINDS` this test module marks anything with: any `<x>.mark.<kind>` in it.
    A mention in a string or a comment is not a mark. Unparseable source marks nothing."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    found: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in KINDS
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "mark"
        ):
            found.add(node.attr)
    return found


def tags_in_script(text: str) -> set[str]:
    """The `KINDS` a JS/TS spec tags, outside its line comments."""
    found: set[str] = set()
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("//", "*", "/*")):
            continue
        found.update(f"dashboard_{word}" for word in TAG.findall(line))
    return found


def _files(base: Path, wanted: re.Pattern[str] | None) -> Iterable[Path]:
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*")):
        if not path.is_file() or SKIP_DIRS.intersection(path.relative_to(base).parts):
            continue
        if wanted is None and path.suffix == ".py":
            yield path
        elif wanted is not None and wanted.search(path.name):
            yield path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def found(root: Path, cfg: harness_config.Config) -> dict[str, list[str]]:
    """Each kind's tests, as repo-relative paths of the files that hold one."""
    where: dict[str, list[str]] = {kind: [] for kind in KINDS}
    sources: list[tuple[Path, Callable[[str], set[str]]]] = [
        (p, markers_in_python) for p in _files(root / cfg.tests_dir, None)
    ]
    if cfg.frontend.enabled:
        sources += [(p, tags_in_script) for p in _files(root / cfg.frontend.dir, SPEC)]
    for path, read in sources:
        for kind in read(_read(path)):
            where[kind].append(path.relative_to(root).as_posix())
    return where


def missing(root: Path, cfg: harness_config.Config) -> list[str]:
    """One line per kind of dashboard test this project owes and has none of. Empty when
    it serves no dashboard (`[dashboard] enabled` unset) or has both."""
    if not cfg.dashboard.enabled:
        return []
    where = found(root, cfg)
    return [
        f"no {kind} test: [dashboard] enabled = true in .devkit.toml, so mark one "
        + _places(kind, cfg)
        for kind in KINDS
        if not where[kind]
    ]


def _places(kind: str, cfg: harness_config.Config) -> str:
    """Where a test of `kind` may live. Built per kind rather than as a `str.format`
    pattern: a doubled brace in a vendored file reads as an unrendered template tag in
    every generated project."""
    places = f"`@pytest.mark.{kind}` under {cfg.tests_dir}"
    if cfg.frontend.enabled:
        places += f", or a spec tagged `{TAGS[kind]}` under {cfg.frontend.dir}"
    return places


# --- the tab title ----------------------------------------------------------------------


def names(title: str, project: str) -> bool:
    """Whether `title` holds the project's name, whatever its case and punctuation."""

    def plain(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    return plain(project) in plain(title)


def _own_files(root: Path) -> list[str] | None:
    """The repo's own files, relative to `root`: tracked, or new and not ignored, so a data
    folder is never walked. None when git could not say."""
    try:
        done = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            check=False,
            creationflags=NO_WINDOW,
        )
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return [name for name in done.stdout.decode("utf-8", errors="replace").split("\0") if name]


def untitled(root: Path, cfg: harness_config.Config) -> list[str]:
    """One line when this project serves a dashboard and no page in its source has a title
    naming the project, else empty. A test's own page is not one it serves."""
    if not cfg.dashboard.enabled:
        return []
    files = _own_files(root)
    if files is None:
        return [f"no page title was read: git could not list the files of {root}"]
    tests = cfg.tests_dir.rstrip("/") + "/"
    for name in files:
        if name.startswith((tests, HARNESS)) or SPEC.search(name) or not PAGE.search(name):
            continue
        if any(names(title, cfg.env_prefix) for title in TITLE.findall(_read(root / name))):
            return []
    return [
        f"no page title names this project: give the dashboard's `<title>` the name "
        f'"{cfg.env_prefix}" ([project] env_prefix in .devkit.toml; case and punctuation are '
        "free), or its browser tab cannot be told from another dashboard's"
    ]


# --- the timing half ------------------------------------------------------------------


def budget_seconds(root: Path) -> float:
    """`[dashboard] budget_ms` of the project at `root`, in seconds."""
    return harness_config.load(root).dashboard.budget_ms / 1000


class Timing(NamedTuple):
    """One GET: its status (0 when none came back), how long it took, and why it failed."""

    url: str
    status: int
    seconds: float
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and 200 <= self.status < 400


def timed_get(url: str, timeout: float) -> Timing:
    """GET `url` and read the whole body; the time is to the last byte."""
    parts = urllib.parse.urlsplit(url)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    connection_type = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_type(parts.hostname or "127.0.0.1", parts.port, timeout=timeout)
    started = time.perf_counter()
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        response.read()
        return Timing(url, response.status, time.perf_counter() - started)
    except (OSError, http.client.HTTPException) as exc:
        return Timing(url, 0, time.perf_counter() - started, f"{type(exc).__name__}: {exc}")
    finally:
        connection.close()


def too_slow(url: str, budget: float, times: int = TIMES) -> str:
    """ "" when `times` GETs of `url` each answered within `budget` seconds, else the
    worst of them, said as a sentence a test can fail with."""
    timings = [timed_get(url, budget * TIMEOUT_FACTOR) for _ in range(times)]
    failed = next((t for t in timings if not t.ok), None)
    if failed is not None:
        said = failed.error or f"HTTP {failed.status}"
        return f"{url} did not answer: {said}"
    worst = max(timings, key=lambda t: t.seconds)
    if worst.seconds <= budget:
        return ""
    return (
        f"{url} took {worst.seconds * 1000:.0f} ms, over the {budget * 1000:.0f} ms budget: "
        "a dashboard serves what a worker already computed, never computes on a request"
    )


# --- by hand ----------------------------------------------------------------------------


def main(argv: list[str] | None = None, root: Path = REPO_ROOT) -> int:
    """With no argument, what this project owes; with URLs, each timed against the
    budget. 0 when nothing is owed and nothing was slow, else 1. The gate is the vendored
    test; this is the same answer for a person or a fixer at a prompt."""
    urls = sys.argv[1:] if argv is None else argv
    if urls:
        budget = budget_seconds(root)
        problems = [said for url in urls if (said := too_slow(url, budget))]
    else:
        cfg = harness_config.load(root)
        problems = missing(root, cfg) + untitled(root, cfg)
    for line in problems:
        print(line)
    if not problems:
        print("dashboard tests: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
