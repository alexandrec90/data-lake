"""`dashboard_tests.py`: a project with a dashboard keeps its own e2e and perf tests.

**Vendored into every project**, so `test_this_repo_keeps_its_dashboard_tests` is the
structural gate itself: it reads this repo's own `.devkit.toml` and suite, and is green in
a project that serves no dashboard.
"""

from __future__ import annotations

import http.server
import importlib.util
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import REPO_ROOT, load_module

cfg = load_module("scripts/hooks/harness_config.py")
dt = load_module("scripts/hooks/dashboard_tests.py")

ON = cfg.from_dict({"dashboard": {"enabled": True}})
ON_WITH_FRONTEND = cfg.from_dict(
    {"dashboard": {"enabled": True}, "frontend": {"enabled": True, "dir": "web"}}
)


def test_this_repo_keeps_its_dashboard_tests():
    """The gate: `[dashboard] enabled` here means both kinds exist in this suite."""
    problems = dt.missing(REPO_ROOT, cfg.load(REPO_ROOT))
    assert not problems, "\n".join(problems)


def test_this_repos_dashboard_names_the_project_in_its_tab_title():
    """The gate: `[dashboard] enabled` here means a page titled with the project's name."""
    problems = dt.untitled(REPO_ROOT, cfg.load(REPO_ROOT))
    assert not problems, "\n".join(problems)


# --- reading the marks ------------------------------------------------------------------


def test_a_decorator_and_a_module_pytestmark_both_mark():
    source = (
        "import pytest\n"
        "pytestmark = [pytest.mark.dashboard_perf]\n"
        "@pytest.mark.dashboard_e2e\n"
        "def test_x(): pass\n"
    )
    assert dt.markers_in_python(source) == {dt.E2E, dt.PERF}


def test_a_mention_in_a_string_or_a_comment_is_not_a_mark():
    source = (
        '"""Uses pytest.mark.dashboard_e2e somewhere."""\n'
        "# @pytest.mark.dashboard_perf\n"
        "def test_x(): pass\n"
    )
    assert dt.markers_in_python(source) == set()


def test_another_marker_or_unparseable_source_marks_nothing():
    # Not a tier marker: a consumer's own test greps `scripts/hooks/tests/` for its
    # local tier's marker by text, and a string naming it here once read as one applied.
    assert dt.markers_in_python("import pytest\n@pytest.mark.slow\ndef test_x(): pass\n") == set()
    assert dt.markers_in_python("def (:\n") == set()


def test_a_spec_tag_counts_outside_its_comments():
    text = (
        'test("loads", { tag: "@dashboard-e2e" }, async () => {});\n'
        "// test('is fast @dashboard-perf')\n"
        " * @dashboard-perf in a doc comment\n"
    )
    assert dt.tags_in_script(text) == {dt.E2E}
    assert dt.tags_in_script("test('is fast @dashboard-perf', () => {})") == {dt.PERF}
    assert dt.tags_in_script("test('@dashboard-perfect')") == set()


# --- what a project owes ------------------------------------------------------------------


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_no_dashboard_owes_nothing(tmp_path):
    assert dt.missing(tmp_path, cfg.Config()) == []


def test_a_dashboard_with_no_tests_owes_both_kinds(tmp_path):
    problems = dt.missing(tmp_path, ON)
    assert [p.split(":")[0] for p in problems] == [
        "no dashboard_e2e test",
        "no dashboard_perf test",
    ]
    assert "@pytest.mark.dashboard_e2e" in problems[0] and "spec" not in problems[0]


def test_both_kinds_found_under_the_tests_dir_owe_nothing(tmp_path):
    _write(
        tmp_path,
        "tests/e2e/test_page.py",
        "import pytest\n@pytest.mark.dashboard_e2e\ndef test_a(): pass\n",
    )
    _write(
        tmp_path,
        "tests/test_speed.py",
        "import pytest\n@pytest.mark.dashboard_perf\ndef test_b(): pass\n",
    )
    assert dt.missing(tmp_path, ON) == []
    assert dt.found(tmp_path, ON) == {
        dt.E2E: ["tests/e2e/test_page.py"],
        dt.PERF: ["tests/test_speed.py"],
    }


def test_a_mark_outside_the_tests_dir_or_in_a_venv_does_not_count(tmp_path):
    marked = "import pytest\n@pytest.mark.dashboard_e2e\n@pytest.mark.dashboard_perf\ndef test_a(): pass\n"
    _write(tmp_path, "scripts/test_elsewhere.py", marked)
    _write(tmp_path, "tests/.venv/lib/test_vendored.py", marked)
    assert len(dt.missing(tmp_path, ON)) == 2


def test_a_frontend_spec_counts_only_where_the_frontend_is_on(tmp_path):
    _write(
        tmp_path,
        "web/e2e/dashboard.spec.ts",
        "test('x', { tag: ['@dashboard-e2e', '@dashboard-perf'] }, f);\n",
    )
    _write(tmp_path, "web/node_modules/pkg/a.spec.ts", "test('@dashboard-e2e')\n")
    assert dt.missing(tmp_path, ON_WITH_FRONTEND) == []
    assert dt.found(tmp_path, ON_WITH_FRONTEND)[dt.E2E] == ["web/e2e/dashboard.spec.ts"]
    assert len(dt.missing(tmp_path, ON)) == 2, "frontend off: its specs are not read"
    assert "@dashboard-perf" in dt.missing(tmp_path / "none", ON_WITH_FRONTEND)[1]


def test_a_spec_is_named_like_one(tmp_path):
    _write(tmp_path, "web/src/notes.ts", "// nothing\nconst tag = '@dashboard-e2e'\n")
    assert dt.found(tmp_path, ON_WITH_FRONTEND)[dt.E2E] == []


# --- the tab title ------------------------------------------------------------------------

D2 = cfg.from_dict({"dashboard": {"enabled": True}, "project": {"env_prefix": "D2_TRADER"}})


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    return tmp_path


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("web/base.html", "<title>{% block title %}D2 Trader{% endblock %}</title>"),
        ("web/page.py", 'f"<title>{e(title)} | d2-trader</title>"'),
        ("web/index.html", '<title data-x="1">\n  D2 Trader\n</title>'),
    ],
)
def test_a_title_naming_the_project_owes_nothing(repo, name, text):
    _write(repo, name, text)
    assert dt.untitled(repo, D2) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("web/index.html", "<title>Dashboard</title><h1>D2 Trader</h1>"),
        ("web/index.html", "<title></title>"),
        ("web/notes.md", "<title>D2 Trader</title>"),
        ("tests/test_page.py", '"<title>D2 Trader</title>"'),
        ("web/page.spec.ts", '"<title>D2 Trader</title>"'),
        ("scripts/hooks/x.py", '"<title>D2 Trader</title>"'),
        ("ignored/index.html", "<title>D2 Trader</title>"),
    ],
)
def test_a_title_elsewhere_or_without_the_name_is_owed(repo, name, text):
    _write(repo, ".gitignore", "ignored/\n")
    _write(repo, name, text)
    (problem,) = dt.untitled(repo, D2)
    assert problem.startswith("no page title names this project") and "D2_TRADER" in problem


def test_a_title_names_a_project_whatever_its_case_and_punctuation():
    assert dt.names("Holdings · D2 Trader", "D2_TRADER")
    assert not dt.names("Trader", "D2_TRADER") and not dt.names("", "D2_TRADER")


def test_no_dashboard_owes_no_title_and_an_unlisted_repo_says_so(tmp_path, monkeypatch):
    assert dt.untitled(tmp_path, cfg.Config()) == []
    monkeypatch.setattr(dt, "_own_files", lambda _root: None)
    assert dt.untitled(tmp_path, D2)[0].startswith("no page title was read: git could not list")


# --- timing -----------------------------------------------------------------------------


@pytest.fixture
def server() -> Iterator[tuple[str, dict[str, float]]]:
    """A local server whose `/slow` sleeps for `delay["slow"]` seconds; `/gone` is 404."""
    delay = {"slow": 0.0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # the name http.server dispatches on
            if self.path == "/gone":
                self.send_error(404)
                return
            if self.path == "/slow":
                time.sleep(delay["slow"])
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", delay
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_fast_answer_is_within_budget(server):
    base, _delay = server
    timing = dt.timed_get(base + "/?x=1", 5)
    assert isinstance(timing, dt.Timing) and timing.ok and timing.status == 200
    assert dt.too_slow(base + "/", budget=5) == ""


def test_an_answer_over_budget_is_named_with_its_time(server):
    base, delay = server
    delay["slow"] = 0.2
    said = dt.too_slow(base + "/slow", budget=0.05, times=2)
    assert said.startswith(f"{base}/slow took ") and "over the 50 ms budget" in said
    assert "never computes on a request" in said


def test_an_error_status_or_no_server_is_not_an_answer(server):
    base, _delay = server
    assert dt.too_slow(base + "/gone", budget=5, times=1) == f"{base}/gone did not answer: HTTP 404"
    nobody = dt.timed_get("http://127.0.0.1:1/", 1)
    assert not nobody.ok and nobody.status == 0 and nobody.error


def test_by_hand_it_says_what_is_owed_and_exits_red(tmp_path, capsys):
    assert dt.main([], root=tmp_path) == 0
    assert capsys.readouterr().out == "dashboard tests: ok\n"
    (tmp_path / ".devkit.toml").write_text("[dashboard]\nenabled = true\n", encoding="utf-8")
    assert dt.main([], root=tmp_path) == 1
    assert capsys.readouterr().out.count("no dashboard_") == 2


def test_by_hand_with_urls_it_times_each(server, tmp_path, capsys):
    base, delay = server
    assert dt.main([base + "/"], root=tmp_path) == 0
    (tmp_path / ".devkit.toml").write_text("[dashboard]\nbudget_ms = 20\n", encoding="utf-8")
    delay["slow"] = 0.1
    capsys.readouterr()
    assert dt.main([base + "/slow"], root=tmp_path) == 1
    assert capsys.readouterr().out.startswith(f"{base}/slow took ")


def test_the_budget_is_read_from_the_projects_manifest(tmp_path):
    assert dt.budget_seconds(tmp_path) == 1.0
    (tmp_path / ".devkit.toml").write_text("[dashboard]\nbudget_ms = 250\n", encoding="utf-8")
    assert dt.budget_seconds(tmp_path) == 0.25


def test_a_projects_test_can_load_it_by_file_as_the_docstring_says():
    """The docstring's loader, verbatim in shape: no `sys.modules` entry and no
    `sys.path` import, which a project's mypy cannot resolve (it excludes
    `scripts/hooks/`). A `@dataclass` here made `exec_module` raise `AttributeError`."""
    path = REPO_ROOT / "scripts" / "hooks" / "dashboard_tests.py"
    spec = importlib.util.spec_from_file_location("dashboard_tests_by_file", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "dashboard_tests_by_file" not in sys.modules
    timing = module.Timing("http://x/", 200, 0.01)
    assert timing.ok and not module.Timing("http://x/", 0, 0.01, "boom").ok
    assert "spec_from_file_location" in (dt.__doc__ or "")
