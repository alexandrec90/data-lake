"""One pytest over a project's `tests/` and this tree: each binds its own `conftest`.

07bbffff: both roots hold a rootless `conftest.py`, pytest's default import mode loads
each as the module `conftest`, and the last one loaded is what every bare
`from conftest import ...` found -- in both orders, one tree's import failed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def _project(root: Path) -> Path:
    """A project with an app `tests/` and a copy of this tree's conftest, each with a
    test importing a name only its own conftest defines."""
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    app = root / "tests"
    app.mkdir()
    (app / "conftest.py").write_text("APP_ONLY = 1\n", encoding="utf-8")
    (app / "test_app.py").write_text(
        "from conftest import APP_ONLY\n\n\ndef test_app():\n    assert APP_ONLY == 1\n",
        encoding="utf-8",
    )
    hooks = root / "scripts" / "hooks" / "tests"
    hooks.mkdir(parents=True)
    shutil.copy(HERE / "conftest.py", hooks / "conftest.py")
    (hooks / "test_hook.py").write_text(
        "from conftest import REPO_ROOT, load_module\n\n\n"
        "def test_hook():\n    assert callable(load_module) and REPO_ROOT.is_dir()\n",
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize(
    "order",
    [
        ["tests/test_app.py", "scripts/hooks/tests/test_hook.py"],
        ["scripts/hooks/tests/test_hook.py", "tests/test_app.py"],
    ],
)
def test_both_trees_collect_in_one_pytest_in_either_order(tmp_path, order):
    root = _project(tmp_path / "project")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    # A base temp of its own: the conftest's fixtures ask for one, and the per-user
    # default is shared with every other run on the machine.
    basetemp = f"--basetemp={tmp_path / 'inner'}"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", basetemp, *order],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "2 passed" in done.stdout


def test_a_fixture_run_from_a_git_hook_leaves_the_hooks_repository_alone(tmp_path):
    """93327ada: git exports `GIT_DIR` to a hook, and a fixture's `git config user.email`
    under it wrote the test's identity into the real checkout."""
    root = _project(tmp_path / "project")
    real = tmp_path / "real"
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_"))}
    subprocess.run(["git", "init", "-q", str(real)], check=True, env=clean)
    target = root / "scripts" / "hooks" / "tests" / "test_fixture.py"
    target.write_text(
        "import subprocess\n\n\ndef test_fixture(tmp_path):\n"
        "    for args in (['init', '-q'], ['config', 'user.email', 't@example.invalid']):\n"
        "        subprocess.run(['git', *args], cwd=tmp_path, check=True)\n",
        encoding="utf-8",
    )
    options = ["-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'inner'}"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", *options, str(target)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={**clean, "GIT_DIR": str(real / ".git")},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "example.invalid" not in (real / ".git" / "config").read_text(encoding="utf-8")
