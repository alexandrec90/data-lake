"""Unit tests for the deterministic mechanics behind /ship."""

import json
import subprocess
import sys
import types

import pytest

from conftest import load_module

ship = load_module("scripts/ship.py")
# Before the autouse stubs below replace them in every test.
real_reconcile_baseline = ship.reconcile_baseline
real_mirror_codex_skills = ship.mirror_codex_skills


@pytest.fixture(autouse=True)
def _no_baseline_scan(monkeypatch):
    """`_fix` reconciles the real baseline, which scans and may REWRITE this checkout's
    `.devkit-untested.txt`; every test here gets a reconcile that found nothing. It also
    re-mirrors this checkout's `.agents/skills/`, so every test gets a current mirror."""
    monkeypatch.setattr(ship, "reconcile_baseline", lambda: ((0, 0), ".devkit-untested.txt"))
    monkeypatch.setattr(ship, "mirror_codex_skills", lambda: "")


class _Result:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_namespaced_task_branches_are_shippable_regardless_of_agent():
    for branch in ("agent/fix-thing", "claude/fix-thing", "codex/fix-thing", "feature/x"):
        assert ship.is_shippable(branch, "main") == (True, "")
    for branch in ("", "main", "carameli-b"):
        ok, _ = ship.is_shippable(branch, "main")
        assert not ok


def test_the_branch_claude_s_own_worktree_flag_cuts_is_shippable():
    """`claude --worktree fix-thing` cuts `worktree-fix-thing`, and a name containing a
    slash has it replaced (`claude/x` -> `worktree-claude+x`), so the built-in flag can
    never produce the `<namespace>/<topic>` spelling. That is hard-coded in the CLI with
    no setting behind it, so refusing the branch would make `/ship` work from a devkit box
    and not from Claude Code's own worktree -- a rule about provenance, not about whether
    the branch is disposable."""
    for branch in ("worktree-fix-thing", "worktree-claude+fix-thing"):
        assert ship.is_shippable(branch, "main") == (True, "")


def test_the_bare_worktree_prefix_is_not_a_topic():
    """`worktree-` alone names no task. Accepting it would turn the prefix test into a
    substring check that any branch merely starting with it passes."""
    ok, _ = ship.is_shippable("worktree-", "main")
    assert not ok


def test_default_branch_uses_shared_detection(monkeypatch):
    monkeypatch.setattr(ship.tb, "detect_default_branch", lambda git, fallback: "trunk")
    assert ship.default_branch() == "trunk"


def test_tree_clean_ignores_whitespace():
    assert ship.tree_clean(" \n")
    assert not ship.tree_clean(" M app.py\n")


def test_push_retries_transient_failure(monkeypatch):
    results = [_Result(1, stderr="connection timed out"), _Result(0)]
    monkeypatch.setattr(ship, "_git", lambda *args: results.pop(0))
    slept: list[int] = []
    assert ship._push("claude/x", sleep=slept.append)
    assert slept == [2]


def test_push_does_not_retry_rejection(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ship,
        "_git",
        lambda *args: calls.append(args) or _Result(1, stderr="non-fast-forward"),
    )
    assert not ship._push("claude/x", sleep=lambda _: None)
    assert len(calls) == 1


def test_a_failed_pre_push_gate_is_not_reported_as_a_network_failure(monkeypatch, capsys):
    """The ledger report: a test the pre-push gate failed read as "push failed after
    retries", and the session went to diagnose the network. Nothing was retried."""
    gate = "FAILED tests/test_x.py::test_y\nerror: failed to push some refs to 'origin'\n"
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(1, stderr=gate))
    assert not ship._push("claude/x", sleep=lambda _: None)
    err = capsys.readouterr().err
    assert "FAILED tests/test_x.py::test_y" in err
    assert "pre-push gate failed" in err
    assert "retries" not in err and "network error)" in err


def test_push_failure_names_each_cause():
    assert "network error after 4 retries" in ship.push_failure("fatal: connection timed out")
    assert "rejected by the remote" in ship.push_failure(" ! [rejected] x -> x (fetch first)")
    assert "pre-push gate" in ship.push_failure("error: failed to push some refs to 'o'")
    assert "not a network error" in ship.push_failure("fatal: something else")


def test_the_hook_output_on_stdout_is_printed_too(monkeypatch, capsys):
    monkeypatch.setattr(
        ship,
        "_git",
        lambda *args: _Result(
            1, stdout="push-gate: tests failed", stderr="failed to push some refs"
        ),
    )
    ship._push("claude/x", sleep=lambda _: None)
    assert "push-gate: tests failed" in capsys.readouterr().err


def _wire_main(monkeypatch, *, branch="claude/x", clean=True, lint=True, push=True):
    monkeypatch.setattr(ship, "current_branch", lambda: branch)
    monkeypatch.setattr(ship, "default_branch", lambda: "main")
    monkeypatch.setattr(ship, "_porcelain", lambda: "" if clean else " M x.py\n")
    monkeypatch.setattr(ship, "_run_lint", lambda *args: lint)
    monkeypatch.setattr(ship, "_push", lambda value: push)


def test_preflight_reports_branch_and_base(monkeypatch, capsys):
    _wire_main(monkeypatch)
    assert ship.main(["--preflight"]) == ship.EXIT_OK
    assert "branch=claude/x base=main" in capsys.readouterr().out


# --- what a fresh worktree is missing ------------------------------------------
# A linked worktree checks out tracked files only. The first thing to notice used to be
# the commit-time pre-commit gate, whose `language: system` hooks resolve against a PATH
# with no venv on it -- so `/ship` learned it at its commit rather than its preflight.


def _fresh_worktree(tmp_path):
    """A checkout with a lockfile, a switched-on frontend, and neither toolchain."""
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    (tmp_path / ".devkit.toml").write_text(
        '[frontend]\nenabled = true\ndir = "web"\n', encoding="utf-8"
    )
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package-lock.json").write_text("{}\n", encoding="utf-8")
    return tmp_path


def test_a_fresh_worktree_is_told_what_to_install_and_that_the_gates_need_it(tmp_path):
    lines = ship.toolchain_report(_fresh_worktree(tmp_path))
    assert lines[0].startswith("No .venv here")
    assert "(fix: uv sync --all-extras --all-groups)" in lines[0]
    assert lines[1].startswith("No web/node_modules")
    assert "(fix: npm ci --prefix web)" in lines[1]
    assert "pre-commit gate" in lines[-1] and "lint gate" in lines[-1]


def test_a_provisioned_checkout_is_told_nothing(tmp_path):
    root = _fresh_worktree(tmp_path)
    (root / ".venv").mkdir()
    (root / "web" / "node_modules").mkdir()
    assert ship.toolchain_report(root) == []


def test_preflight_prints_the_report_and_still_passes(monkeypatch, capsys):
    """Reported on stderr beside the branch line, and never a refusal: a checkout whose
    tools live outside `.venv` can still ship, and the gates fail on their own."""
    _wire_main(monkeypatch)
    monkeypatch.setattr(ship, "toolchain_report", lambda: ["No .venv here (fix: uv sync)"])
    assert ship.main(["--preflight"]) == ship.EXIT_OK
    captured = capsys.readouterr()
    assert "branch=claude/x base=main" in captured.out
    assert "ship: No .venv here (fix: uv sync)" in captured.err


def test_preflight_is_quiet_about_a_provisioned_checkout(monkeypatch, capsys):
    _wire_main(monkeypatch)
    monkeypatch.setattr(ship, "toolchain_report", list)
    assert ship.main(["--preflight"]) == ship.EXIT_OK
    assert capsys.readouterr().err == ""


def test_push_requires_clean_tree(monkeypatch):
    _wire_main(monkeypatch, clean=False)
    assert ship.main([]) == ship.EXIT_DIRTY_TREE


def test_unknown_arguments_are_rejected(monkeypatch):
    _wire_main(monkeypatch)
    assert ship.main(["--preflight", "--nonsense"]) == ship.EXIT_USAGE


# --- what the lint gate is actually pointed at --------------------------------


def _git_script(responses: dict[tuple[str, ...], _Result]):
    """A fake `_git` answering by argv prefix, defaulting to success with no output."""

    def fake(*args: str) -> _Result:
        for prefix, result in responses.items():
            if args[: len(prefix)] == prefix:
                return result
        return _Result(0)

    return fake


def test_the_lint_scope_is_the_branch_not_the_working_tree():
    """The regression this whole change exists for: ship demands a clean tree, so the
    working-tree diff it used to lint was empty on every single ship."""
    git = _git_script(
        {
            ("merge-base",): _Result(0, stdout="abc123\n"),
            ("diff",): _Result(0, stdout="app/main.py\ndocs/plan.md\n"),
        }
    )
    assert ship.branch_diff_files("main", git=git) == ["app/main.py", "docs/plan.md"]


def test_the_branch_diff_is_measured_from_the_remote_base_when_it_exists():
    seen: list[tuple[str, ...]] = []

    def git(*args: str) -> _Result:
        seen.append(args)
        if args[0] == "merge-base":
            return _Result(0, stdout="abc123\n")
        return _Result(0, stdout="")

    ship.branch_diff_files("main", git=git)
    assert ("merge-base", "origin/main", "HEAD") in seen


def test_a_base_ref_missing_locally_falls_back_to_the_bare_branch_name():
    seen: list[tuple[str, ...]] = []

    def git(*args: str) -> _Result:
        seen.append(args)
        if args[0] == "rev-parse":
            return _Result(1)
        if args[0] == "merge-base":
            return _Result(0, stdout="abc123\n")
        return _Result(0, stdout="")

    ship.branch_diff_files("main", git=git)
    assert ("merge-base", "main", "HEAD") in seen


def test_an_unfindable_merge_base_yields_no_paths_rather_than_a_wrong_scope():
    git = _git_script({("merge-base",): _Result(128, stderr="no merge base")})
    assert ship.branch_diff_files("main", git=git) == []


def test_deleted_paths_are_excluded_from_the_lint_scope():
    """A linter handed a path that no longer exists fails the run on a usage error."""
    seen: list[tuple[str, ...]] = []

    def git(*args: str) -> _Result:
        seen.append(args)
        if args[0] == "merge-base":
            return _Result(0, stdout="abc123\n")
        return _Result(0, stdout="")

    ship.branch_diff_files("main", git=git)
    assert any("--diff-filter=d" in args for args in seen)


def test_the_runner_is_asked_for_paths_only_when_it_understands_them():
    modern = ship._lint_argv(["a.py"], "usage: lint-all.py [--changed] [--paths FILE ...]")
    assert modern[-3:] == ["--paths", "a.py"] or modern[-2:] == ["--paths", "a.py"]

    legacy = ship._lint_argv(["a.py"], "usage: lint-all.py [--changed]")
    assert legacy[-1] == "--changed"


def test_the_lint_runner_is_run_under_the_interpreter_it_is_handed():
    argv = ship._lint_argv(["a.py"], "--paths FILE", "/tree/.venv/bin/python")
    assert argv[0] == "/tree/.venv/bin/python"
    assert ship._lint_argv([], "", "/tree/.venv/bin/python")[0] == "/tree/.venv/bin/python"


def test_the_lint_gate_uses_the_tree_venv_when_this_interpreter_has_no_ruff(tmp_path, monkeypatch):
    """db3e57f7: roguelike's own lint-all.py, run without ruff, skipped it and said clean."""
    venv = ship.toolchain.venv_python(tmp_path)
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")
    monkeypatch.setattr(ship.toolchain, "has_module", lambda module: False)
    assert ship.lint_python(tmp_path, env={}) == str(venv)


@pytest.mark.parametrize("refused", ["", "the install did not finish"])
def test_the_lint_gate_rebuilds_a_venv_its_pin_moved_past(tmp_path, monkeypatch, capsys, refused):
    """Before the runner starts under it: Windows cannot replace a `.venv` in use."""
    venv = ship.toolchain.venv_python(tmp_path)
    venv.parent.mkdir(parents=True)
    venv.write_text("", encoding="utf-8")
    rebuilt = []
    monkeypatch.setattr(ship.toolchain, "has_module", lambda module: False)
    monkeypatch.setattr(ship.toolchain, "moved_pin", lambda root, module, env: "3.14")
    monkeypatch.setattr(
        ship.toolchain, "rebuild_on_pin", lambda root, env, run: rebuilt.append(root) or refused
    )
    assert ship.lint_python(tmp_path, env={}) == str(venv)
    assert rebuilt == [tmp_path]
    assert capsys.readouterr().err.endswith(f"{refused}\n" if refused else "")


def test_the_lint_gate_keeps_an_interpreter_that_has_ruff(tmp_path, monkeypatch):
    monkeypatch.setattr(ship.toolchain, "has_module", lambda module: True)
    assert ship.lint_python(tmp_path, env={"CI": "1"}) == sys.executable


def test_the_lint_gate_inside_a_rerun_stays_where_it_is(tmp_path, monkeypatch):
    """A re-run's own gate must not hop again, or a venv without ruff would loop."""
    monkeypatch.setattr(ship.toolchain, "has_module", lambda module: False)
    rerun = {ship.toolchain.RERUN_ENV: "1"}
    assert ship.lint_python(tmp_path, env=rerun) == sys.executable


def test_the_lint_gate_without_a_venv_on_ci_stays_where_it_is(tmp_path, monkeypatch):
    """CI never provisions, so with no `.venv` the gate runs as it always did."""
    monkeypatch.setattr(ship.toolchain, "has_module", lambda module: False)
    assert ship.lint_python(tmp_path, env={"CI": "1"}) == sys.executable


def test_an_empty_branch_diff_keeps_the_old_behaviour():
    assert (
        ship._lint_argv([], "usage: lint-all.py [--changed] [--paths FILE ...]")[-1] == "--changed"
    )


def test_runner_support_is_read_from_its_own_help():
    assert ship.runner_supports_paths("  --paths FILE [FILE ...]")
    assert not ship.runner_supports_paths("  --changed  lint only the working-tree diff")


# --- the commit stage, run before the commit ----------------------------------
# Where the edit-time `lint-fix.py` hook is off (`DEVKIT_HOOKS_OFF`, Codex), the
# commit-stage fixers are the first thing to format a file, and a fixer that rewrites
# fails the commit by design -- so every commit took two passes. `--fix` runs the same
# stage over the changed paths first, and reruns once to tell a rewrite from a finding.


def test_changed_paths_are_what_the_commit_stage_will_see():
    porcelain = " M app.py\nA  new.py\n?? untracked.py\nR  old.py -> renamed.py\n D gone.py\nD  staged-gone.py\n"
    assert ship.changed_paths(porcelain) == ["app.py", "new.py", "untracked.py", "renamed.py"]


def test_a_path_git_quoted_is_handed_over_unquoted():
    assert ship.changed_paths('?? "with space.py"\n') == ["with space.py"]
    assert ship.changed_paths("") == []


def test_pre_commit_is_looked_for_where_the_dispatcher_looks(tmp_path):
    """Own `.venv` first, then the checkout's -- a plain worktree has none of its own --
    then PATH, then this interpreter. The order is the dispatcher's, so the fixers this
    step applies are the fixers the commit will meet."""
    tree, checkout = tmp_path / "wt", tmp_path / "co"
    nothing = {"which": lambda name: None, "find_spec": lambda name: None}
    assert ship.pre_commit_command(tree, checkout, **nothing) is None

    on_path = {"which": lambda name: "/usr/bin/pre-commit", "find_spec": lambda name: None}
    assert ship.pre_commit_command(tree, checkout, **on_path) == ["/usr/bin/pre-commit"]

    importable = {"which": lambda name: None, "find_spec": lambda name: object()}
    assert ship.pre_commit_command(tree, checkout, **importable)[-2:] == ["-m", "pre_commit"]

    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / ".venv" / "bin" / "pre-commit").write_text("", encoding="utf-8")
    assert ship.pre_commit_command(tree, checkout, **nothing) == [
        str(checkout / ".venv" / "bin" / "pre-commit")
    ]

    (tree / ".venv" / "Scripts").mkdir(parents=True)
    (tree / ".venv" / "Scripts" / "pre-commit.exe").write_text("", encoding="utf-8")
    assert ship.pre_commit_command(tree, checkout, **nothing) == [
        str(tree / ".venv" / "Scripts" / "pre-commit.exe")
    ]


def test_a_venv_with_its_interpreter_runs_pre_commit_as_a_module(tmp_path):
    """uv writes the interpreter's absolute path into each console script, so a launcher
    written from a tree since deleted dies with `uv trampoline failed to canonicalize
    script path` -- the fix pass's ship step was refused on exactly that in devkit, whose
    `claude --worktree` trees share the checkout's `.venv`. The venv's own interpreter
    reads `pyvenv.cfg` and survives it, and it is still the dispatcher's choice."""
    nothing = {"which": lambda name: None, "find_spec": lambda name: None}
    for launcher, python in (
        ("Scripts/pre-commit.exe", "Scripts/python.exe"),
        ("bin/pre-commit", "bin/python"),
    ):
        tree = tmp_path / python.replace("/", "-")
        for name in (launcher, python):
            (tree / ".venv" / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / ".venv" / name).write_text("", encoding="utf-8")
        assert ship.pre_commit_command(tree, None, **nothing) == [
            str(tree / ".venv" / python),
            "-m",
            "pre_commit",
        ]


def test_a_launcher_with_no_interpreter_beside_it_is_run_as_it_is(tmp_path):
    """No module form to fall back to: a launcher alone is what the venv offers."""
    launcher = tmp_path / "Scripts" / "pre-commit.exe"
    assert ship.venv_module_command(launcher) == [str(launcher)]


def _fixers(*codes: int):
    """A fake runner answering the given exit codes in order, and the argv it saw."""
    results = [_Result(code) for code in codes]
    seen: list[list[str]] = []

    def runner(argv, **kwargs):
        seen.append(argv)
        return results.pop(0)

    return runner, seen


def test_a_quiet_first_pass_is_one_run_over_exactly_the_changed_paths():
    runner, seen = _fixers(0)
    code, verdict = ship.run_fixers(["a.py", "b.md"], ["pre-commit"], runner=runner)
    assert code == ship.EXIT_OK
    assert seen == [["pre-commit", "run", "--files", "a.py", "b.md"]]
    assert "quiet" in verdict


def test_a_rewrite_on_the_first_pass_is_a_success_on_the_second():
    """The point of the rerun: pre-commit exits 1 for a rewrite and for a finding
    alike, and a rewrite leaves nothing to rewrite."""
    runner, seen = _fixers(1, 0)
    code, verdict = ship.run_fixers(["a.py"], ["pre-commit"], runner=runner)
    assert code == ship.EXIT_OK
    assert len(seen) == 2
    assert "stage the rewrites" in verdict


def test_a_finding_that_survives_the_rerun_fails_the_step():
    runner, seen = _fixers(1, 1)
    code, verdict = ship.run_fixers(["a.py"], ["pre-commit"], runner=runner)
    assert code == ship.EXIT_FIXERS_FAILED
    assert len(seen) == 2
    assert "code change" in verdict


def test_no_changed_paths_means_nothing_is_run():
    def never(argv, **kwargs):
        raise AssertionError("ran pre-commit over nothing")

    code, _ = ship.run_fixers([], ["pre-commit"], runner=never)
    assert code == ship.EXIT_OK


def test_a_pre_commit_that_cannot_start_is_a_failure_with_the_reason():
    def gone(argv, **kwargs):
        raise OSError("not executable")

    code, verdict = ship.run_fixers(["a.py"], ["pre-commit"], runner=gone)
    assert code == ship.EXIT_FIXERS_FAILED
    assert "not executable" in verdict


def test_fix_is_a_mode_of_main_taking_optional_paths(monkeypatch):
    _wire_main(monkeypatch)
    seen: list[list[str]] = []
    monkeypatch.setattr(ship, "_fix", lambda paths: seen.append(paths) or ship.EXIT_OK)
    assert ship.main(["--fix"]) == ship.EXIT_OK
    assert ship.main(["--fix", "a.py", "b.py"]) == ship.EXIT_OK
    assert seen == [[], ["a.py", "b.py"]]


@pytest.mark.parametrize("branch", ["flag-wired-agent-hooks", "main"])
def test_fix_runs_on_any_branch_because_it_opens_no_pr(monkeypatch, branch):
    """The branch rule is about where a new PR opens, and `--fix` opens nothing. devkit
    #390's head is `flag-wired-agent-hooks`: the pass accepts it because the PR is
    already open, then its resolver's merge was refused at `--fix` on the name alone."""
    _wire_main(monkeypatch, branch=branch)
    seen: list[list[str]] = []
    monkeypatch.setattr(ship, "_fix", lambda paths: seen.append(paths) or ship.EXIT_OK)
    assert ship.main(["--fix"]) == ship.EXIT_OK
    assert seen == [[]]
    assert ship.main([]) == ship.EXIT_NOT_SHIPPABLE


def test_fix_refuses_with_a_remedy_when_no_pre_commit_exists(monkeypatch, capsys):
    monkeypatch.setattr(ship, "_porcelain", lambda: " M x.py\n")
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(0, stdout=""))
    monkeypatch.setattr(ship, "pre_commit_command", lambda root, checkout: None)
    assert ship._fix([]) == ship.EXIT_FIXERS_FAILED
    assert "provision first" in capsys.readouterr().err


def test_a_failed_fix_names_the_command_it_ran(monkeypatch, capsys):
    """4099febd: a launcher dying on uv's one-line `failed to canonicalize script path`
    left the pass's pre-commit.log naming neither the launcher nor its venv."""
    launcher = ["C:/checkout/.venv/Scripts/python.exe", "-m", "pre_commit"]
    monkeypatch.setattr(ship, "_porcelain", lambda: " M x.py\n")
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(0, stdout=""))
    monkeypatch.setattr(ship, "pre_commit_command", lambda root, checkout: launcher)
    monkeypatch.setattr(ship, "run_fixers", lambda paths, command: (7, "still fails"))
    assert ship._fix([]) == 7
    err = capsys.readouterr().err.splitlines()
    assert err[-2] == f"ship: ran {' '.join(launcher)} run --files (1 path(s))"
    # The verdict stays last: `ship_intent.refusal_line` falls back to the last line.
    assert err[-1] == "ship: still fails"


def test_a_quiet_fix_does_not_name_the_command(monkeypatch, capsys):
    monkeypatch.setattr(ship, "_porcelain", lambda: " M x.py\n")
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(0, stdout=""))
    monkeypatch.setattr(ship, "pre_commit_command", lambda root, checkout: ["pre-commit"])
    monkeypatch.setattr(ship, "run_fixers", lambda paths, command: (0, "quiet"))
    assert ship._fix([]) == ship.EXIT_OK
    assert "ship: ran" not in capsys.readouterr().out


def test_fix_drops_the_baseline_lines_the_change_covered(monkeypatch, capsys):
    """ibkr_trader #74: a test that covered `make_connector` left its baseline line in,
    and the vendored gate went red on a PR whose session had claimed a green suite.
    The commit stage drops it like a formatter rewrite, and runs the fixers over it."""
    monkeypatch.setattr(ship, "reconcile_baseline", lambda: ((1, 0), ".devkit-untested.txt"))
    monkeypatch.setattr(ship, "_porcelain", lambda: " M tests/test_x.py\n")
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(0, stdout=""))
    monkeypatch.setattr(ship, "pre_commit_command", lambda root, checkout: ["pre-commit"])
    seen: list[list[str]] = []
    monkeypatch.setattr(
        ship, "run_fixers", lambda paths, command: seen.append(paths) or (0, "quiet")
    )
    assert ship._fix([]) == ship.EXIT_OK
    assert seen == [["tests/test_x.py", ".devkit-untested.txt"]]
    assert "dropped 1 line(s) this change covered" in capsys.readouterr().out


@pytest.mark.parametrize("result", [None, (0, 0)])
def test_nothing_to_drop_leaves_the_paths_alone(result):
    """No baseline (`None`, an unadopted project) and a clean one are both no-ops."""
    paths, line = ship.drop_covered_baseline(["a.py"], lambda: (result, ".devkit-untested.txt"))
    assert (paths, line) == (["a.py"], "")


def test_a_baseline_already_among_the_paths_is_not_listed_twice():
    paths, _line = ship.drop_covered_baseline(
        [".devkit-untested.txt"], lambda: ((2, 0), ".devkit-untested.txt")
    )
    assert paths == [".devkit-untested.txt"]


def test_a_scan_that_cannot_read_the_tree_does_not_stop_the_fixers():
    """The fixers are the commit stage's job; the ratchet is a courtesy on top of it."""

    def broken():
        raise SyntaxError("bad.py")

    paths, line = ship.drop_covered_baseline(["a.py"], broken)
    assert paths == ["a.py"] and "could not reconcile" in line


def test_reconcile_baseline_records_nothing_new(monkeypatch):
    """`before=None` is `reconcile`'s drop-only mode: a gap this change made is the
    gate's to report, never the commit stage's to launder into the debt list."""
    calls = []
    fake = types.SimpleNamespace(
        REPO_ROOT="root",
        CFG="cfg",
        BASELINE_NAME=".devkit-untested.txt",
        reconcile=lambda root, cfg, before: calls.append((root, cfg, before)) or (3, 0),
    )
    monkeypatch.setitem(sys.modules, "untested_symbols", fake)
    assert real_reconcile_baseline() == ((3, 0), ".devkit-untested.txt")
    assert calls == [("root", "cfg", None)]


def _codex_tree(tmp_path, mirrored: str | None):
    """A tree with this checkout's `sync-codex-context.py`, one skill, and its mirror
    holding `mirrored` (no mirror at all when None)."""
    script = tmp_path / ship.CODEX_CONTEXT_SCRIPT
    script.parent.mkdir(parents=True)
    script.write_bytes((ship.REPO_ROOT / ship.CODEX_CONTEXT_SCRIPT).read_bytes())
    skill = tmp_path / ".claude" / "skills" / "art-check"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("new", encoding="utf-8")
    if mirrored is not None:
        copy = tmp_path / ".agents" / "skills" / "art-check"
        copy.mkdir(parents=True)
        (copy / "SKILL.md").write_text(mirrored, encoding="utf-8")
        (copy / "retired.md").write_text("x", encoding="utf-8")
    return tmp_path


def test_fix_re_mirrors_a_skill_the_change_edited(tmp_path):
    """roguelike #81 edited `.claude/skills/art-check/SKILL.md`, and the vendored
    `test_sync_codex_context.py` went red on the stale `.agents/skills/` copy: only
    devkit's own pre-commit config re-mirrors, and a consumer's generated one does not."""
    root = _codex_tree(tmp_path, mirrored="old")
    line = real_mirror_codex_skills(root)
    mirror = root / ".agents" / "skills" / "art-check"
    assert (mirror / "SKILL.md").read_text(encoding="utf-8") == "new"
    assert not (mirror / "retired.md").exists()
    assert line == "re-mirrored 2 file(s) into .agents/skills/ for Codex"
    assert real_mirror_codex_skills(root) == ""


def test_a_project_without_the_mirror_is_not_given_one(tmp_path):
    """No `.agents/skills/` is a project that has not opted into Codex."""
    root = _codex_tree(tmp_path, mirrored=None)
    assert real_mirror_codex_skills(root) == ""
    assert not (root / ".agents").exists()


def test_a_missing_or_broken_sync_script_leaves_the_mirror_to_the_gate(tmp_path):
    root = _codex_tree(tmp_path, mirrored="old")
    (root / ship.CODEX_CONTEXT_SCRIPT).write_text("raise ImportError('x')\n", encoding="utf-8")
    assert "could not load" in real_mirror_codex_skills(root)
    (root / ship.CODEX_CONTEXT_SCRIPT).unlink()
    assert real_mirror_codex_skills(root) == ""
    assert (root / ".agents" / "skills" / "art-check" / "SKILL.md").read_text() == "old"


def test_fix_re_mirrors_after_the_fixers_and_says_so(monkeypatch, capsys):
    """After, so a fixer that rewrote a skill's source is what the mirror copies."""
    order: list[str] = []
    monkeypatch.setattr(ship, "_porcelain", lambda: " M .claude/skills/s/SKILL.md\n")
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(0, stdout=""))
    monkeypatch.setattr(ship, "pre_commit_command", lambda root, checkout: ["pre-commit"])
    monkeypatch.setattr(
        ship, "run_fixers", lambda paths, command: order.append("fixers") or (0, "quiet")
    )
    monkeypatch.setattr(ship, "mirror_codex_skills", lambda: order.append("mirror") or "did")
    assert ship._fix([]) == ship.EXIT_OK
    assert order == ["fixers", "mirror"]
    assert "ship: did" in capsys.readouterr().out


def test_tidy_runs_the_fixers_over_every_file_and_mirrors(monkeypatch, capsys):
    """Nothing formatted the change before it landed, so nothing here may narrow to one."""
    ran: list[list[str]] = []
    monkeypatch.setattr(ship, "pre_commit_command", lambda root: ["pre-commit"])
    monkeypatch.setattr(ship, "mirror_codex_skills", lambda: "re-mirrored 1 file(s)")
    assert ship.tidy(lambda argv, **_: ran.append(argv)) == ship.EXIT_OK
    assert [argv for argv in ran if argv[0] == "pre-commit"] == [
        ["pre-commit", "run", "--all-files"]
    ] * 2
    assert "re-mirrored" in capsys.readouterr().out


class _Ruff:
    """A runner whose `ruff check` answers each call's findings in turn; the rest kept."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_):
        self.calls.append(list(argv))
        if "ruff" in argv:
            return subprocess.CompletedProcess(argv, 0, self.answers.pop(0), "")
        return _Result(0)


def _findings(*names: str) -> str:
    return json.dumps([{"filename": name, "code": "S603"} for name in names])


def test_tidy_puts_back_a_file_its_formatting_made_fail_ruff(monkeypatch, capsys):
    """fbc2f871: `ruff format` stranded each `# noqa: S603` on a closing line, and the
    tidy pushed six findings to tvshell's `main` on code nobody wrote."""
    monkeypatch.setattr(ship, "pre_commit_command", lambda root: ["pre-commit"])
    monkeypatch.setattr(ship, "mirror_codex_skills", lambda: "")
    run = _Ruff(_findings("a.py"), _findings("a.py", "b.py", "b.py"))
    assert ship.tidy(run) == ship.EXIT_OK
    assert ["git", "checkout", "--", "b.py"] in run.calls
    assert "left b.py as merged: tidying it gave ruff 2 new finding(s)" in capsys.readouterr().err


def test_tidy_puts_back_nothing_when_ruff_found_no_more():
    run = _Ruff()
    assert ship.restore_worsened({"a.py": 2}, {"a.py": 1}, run) == []
    assert ship.restore_worsened(None, {"a.py": 3}, run) == []
    assert ship.restore_worsened({}, None, run) == []
    assert run.calls == []


def test_restore_worsened_says_when_git_cannot_put_a_file_back():
    def broken(argv, **_):
        raise OSError("no git")

    lines = ship.restore_worsened({}, {"a.py": 1}, broken)
    assert lines == ["could not put back 1 file(s) the fixers made fail ruff: no git"]


@pytest.mark.parametrize(
    ("answer", "counts"),
    [
        (
            subprocess.CompletedProcess([], 0, _findings("a.py", "a.py", "b.py"), ""),
            {"a.py": 2, "b.py": 1},
        ),
        (subprocess.CompletedProcess([], 0, "[]", ""), {}),
        (subprocess.CompletedProcess([], 2, "", "ruff: no such option"), None),
        (subprocess.CompletedProcess([], 0, "not json", ""), None),
        (subprocess.CompletedProcess([], 0, '{"a": 1}', ""), None),
    ],
)
def test_ruff_counts_reads_findings_per_file_or_says_it_cannot(answer, counts):
    assert ship.ruff_counts(lambda argv, **_: answer) == counts


def test_ruff_counts_without_ruff_is_none():
    def missing(argv, **_):
        raise OSError("no python")

    assert ship.ruff_counts(missing) is None


def test_tidy_mirrors_even_when_a_check_failed(monkeypatch):
    """A failed check is the gate's to report. `--fix` holds the mirror back for a commit
    that will not happen; here the rest of the tree still wants tidying."""
    mirrored: list[bool] = []
    monkeypatch.setattr(ship, "pre_commit_command", lambda root: ["pre-commit"])
    monkeypatch.setattr(ship, "mirror_codex_skills", lambda: mirrored.append(True) or "")

    def failing(argv, **_):
        return _Result(1)

    assert ship.tidy(failing) == ship.EXIT_OK
    assert mirrored == [True]


def test_tidy_without_pre_commit_says_so_and_fails(monkeypatch):
    monkeypatch.setattr(ship, "pre_commit_command", lambda root: None)
    assert ship.tidy() == ship.EXIT_FIXERS_FAILED


def test_tidy_is_reachable_and_takes_no_paths(monkeypatch):
    monkeypatch.setattr(ship, "tidy", lambda: 7)
    assert ship.main(["--tidy"]) == 7
    assert ship.main(["--tidy", "a.py"]) == ship.EXIT_USAGE


def test_a_failed_fix_does_not_re_mirror(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(ship, "_porcelain", lambda: " M x.py\n")
    monkeypatch.setattr(ship, "_git", lambda *args: _Result(0, stdout=""))
    monkeypatch.setattr(ship, "pre_commit_command", lambda root, checkout: ["pre-commit"])
    monkeypatch.setattr(ship, "run_fixers", lambda paths, command: (7, "still fails"))
    monkeypatch.setattr(ship, "mirror_codex_skills", lambda: called.append("m") or "")
    assert ship._fix([]) == 7
    assert called == []
