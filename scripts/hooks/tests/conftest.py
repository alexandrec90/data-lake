"""Shared loader for hook scripts whose filenames contain hyphens.

Hook scripts are not importable as normal modules (hyphenated names, and one
lives outside this tree), so tests load them by path. Each script guards its
side effects behind `if __name__ == '__main__'`, so importing only binds the
pure functions.
"""

import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

# Git's repo scoping, dropped for the whole process. Git exports these to every hook and a
# `git -C <tmp>` honours them over its cwd, so a suite started from inside one hands each
# fixture repo the real one: `git config user.email t@example.invalid` in a fixture became
# the identity of a checkout, and authored its commits for three months (93327ada). At
# import and not in a fixture, so a test module's own import-time git is covered too.
for _leaked in (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CEILING_DIRECTORIES",
    "GIT_INDEX_VERSION",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
):
    os.environ.pop(_leaked, None)


@pytest.fixture(autouse=True)
def _ledger_off_the_machine(tmp_path_factory, monkeypatch):
    """Point `$DEVKIT_DIR` at a scratch directory for every test in this tree.

    `harness_events.record` resolves its destination from `$DEVKIT_DIR`, so any hook a
    test drives end to end appends to **this machine's real** harness-events ledger --
    the one `harness_triage.py` reads as a backlog of things an agent hit. Every test
    that knew it wrote there already monkeypatched the variable itself; the defect is
    that knowing was required. One that did not, `test_codex_translation.py`'s
    end-to-end refusal case, filed 18 `codex-translation-gap` items against a project
    called `test_a_lost_decision_is_refuse0` -- a pytest `tmp_path` basename -- and they
    sat on the open list as a recurring harness failure nobody could reproduce, because
    the only thing reproducing them was the suite.

    Autouse rather than a fixture to remember, for the reason the ledger exists at all:
    a diagnostic that a test can quietly poison is a diagnostic nobody can trust. Tests
    that set or delete the variable themselves still win -- `monkeypatch` applies in
    order and theirs runs second -- so nothing that asserts on the unset behaviour
    changes, and `record(root=...)`, which names its destination outright, never
    consulted the environment in the first place.
    """
    monkeypatch.setenv("DEVKIT_DIR", str(tmp_path_factory.mktemp("ledger")))


@pytest.fixture(autouse=True)
def _harness_switch_off_the_machine(monkeypatch):
    """Clear `$DEVKIT_HOOKS_OFF` for every test in this tree.

    The variable is the harness kill switch (`harness_config.hooks_off`), and it is set
    in a `settings.json` `env` block -- so it is present in the environment of every
    agent session on a machine where someone has switched the harness off, and absent in
    CI. A suite that inherits it is a suite whose hooks stand down: every test that
    drives `stop.py`, `lint-fix.py`, `enforce-capped-bash.py` or `session-start.sh` end
    to end would be asserting against a hook that returned before doing anything, and
    would pass by agreeing that nothing happened. Same shape as the ledger fixture above
    -- a test a machine's own configuration can quietly hollow out is worse than none.

    Tests that set it themselves still win: `monkeypatch` applies in order and theirs
    runs second.
    """
    monkeypatch.delenv("DEVKIT_HOOKS_OFF", raising=False)


# Put scripts/ on the path so modules under it (e.g. `diagnostics`) import the
# same way they do at runtime, where the script's own dir is sys.path[0].
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# This module as the tree's tests import it, `from conftest import load_module`. pytest's
# default import mode loads every rootless `conftest.py` as the one module `conftest`, so
# whichever loaded last is what each test module's bare import binds: one pytest handed
# a project's `tests/` and this tree failed "cannot import name 'REPO_ROOT' from
# 'conftest' (...tests\conftest.py)" (social-scraper, 07bbffff). The two hooks below
# pin each tree's modules to their own.
_THIS = sys.modules[__name__]


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    """Bind `conftest` to this module while a test module of this tree is imported.

    pytest imports a test module inside its collection report, and dispatches this hook
    only for paths under this directory, so the other tree's modules never see it.
    """
    if not isinstance(collector, pytest.Module):
        return (yield)
    previous = sys.modules.get("conftest")
    sys.modules["conftest"] = _THIS
    try:
        return (yield)
    finally:
        if previous is None:
            sys.modules.pop("conftest", None)
        else:
            sys.modules["conftest"] = previous


def pytest_sessionstart(session):
    """Hand `conftest` back to the conftest loaded before this one, when this one won.

    The wrapper above covers this tree; this covers the project's: loaded last, this
    module would be what `tests/`'s `from conftest import ...` found.
    """
    if sys.modules.get("conftest") is not _THIS:
        return
    others = [
        plugin
        for _name, plugin in session.config.pluginmanager.list_name_plugin()
        if plugin is not _THIS and Path(getattr(plugin, "__file__", "") or "").name == "conftest.py"
    ]
    if others:
        sys.modules["conftest"] = others[-1]


def load_module(relpath: str):
    """Load a hook script (path relative to repo root) as a module object."""
    path = REPO_ROOT / relpath
    mod_name = path.stem.replace("-", "_")
    # Cache like a real import: re-registering an already-loaded name would
    # replace the module object other modules bound at their import time and
    # break cross-module identity (e.g. prune.restart_engine is
    # docker_win.restart_engine).
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        # A missing/unreadable script, or one importlib cannot infer a loader for.
        # Raising here names the path; falling through hands module_from_spec a None
        # and the AttributeError points at importlib internals instead.
        raise ImportError(f"cannot load {relpath} from {path}")
    module = importlib.util.module_from_spec(spec)
    # Register before exec (importlib docs): stdlib introspection such as
    # dataclasses' string-annotation resolution looks the module up by name.
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[mod_name]
        raise
    return module
