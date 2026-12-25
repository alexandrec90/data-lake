"""Unit tests for `toolchain.py` -- what a fresh checkout lacks, and the named fix.

**This file is vendored into every consuming project**, so it builds throwaway
checkouts of each dependency model rather than asserting anything about the repo it
runs in. The ladder here is the one `session-start.sh` prints at session start and
`ship.py --preflight` prints at the top of `/ship`; both callers are covered in their
own test modules, and what is pinned here is the detection those two now share.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import REPO_ROOT, load_module

tc = load_module("scripts/hooks/toolchain.py")
hc = load_module("scripts/hooks/harness_config.py")
sp = load_module("scripts/hooks/sibling_pins.py")

PYPROJECT = '[project]\nname = "probe"\nversion = "0.1.0"\n'


def _checkout(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "proj"
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    root.mkdir(exist_ok=True)
    return root


# --- the Python ladder ---------------------------------------------------------


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {"uv.lock": "", "pyproject.toml": PYPROJECT},
            "uv sync --all-extras --all-groups",
            id="uv-lock",
        ),
        pytest.param(
            {"requirements.txt": "ruff==0.15.0\n", "requirements-dev.txt": "uv==0.4.0\n"},
            "python -m venv .venv && uv pip install -r requirements.txt -r requirements-dev.txt",
            id="requirements-locks",
        ),
        pytest.param(
            {"requirements-dev.txt": "uv==0.4.0\n"},
            "python -m venv .venv && uv pip install -r requirements-dev.txt",
            id="dev-lock-only",
        ),
        pytest.param(
            {"pyproject.toml": PYPROJECT},
            "python -m venv .venv && uv pip install -e '.[dev]'",
            id="unlocked-pyproject",
        ),
    ],
)
def test_the_named_command_matches_the_dependency_model(tmp_path, files, expected):
    """Same ladder as the installers, in the same order -- a command that does not fit
    the project is worse than none, because it is followed."""
    assert tc.python_fix(_checkout(tmp_path, files)) == expected


def test_the_lockfile_wins_over_the_pyproject_beside_it(tmp_path):
    """A project with both must not be installed twice; the lock is the pinned one."""
    root = _checkout(
        tmp_path,
        {"uv.lock": "", "requirements-dev.txt": "x\n", "pyproject.toml": PYPROJECT},
    )
    assert tc.python_fix(root).startswith("uv sync")


def test_the_manifest_install_command_wins_over_detection(tmp_path):
    root = _checkout(tmp_path, {"uv.lock": "", "pyproject.toml": PYPROJECT})
    assert tc.python_fix(root, install_command="make bootstrap") == "make bootstrap"


def test_a_project_with_no_dependency_file_names_no_command(tmp_path):
    assert tc.python_fix(_checkout(tmp_path, {"README.md": "# probe\n"})) == ""


def test_the_pinned_interpreter_reaches_the_venv_and_the_sync(tmp_path):
    """`requires-python` in a lock is a floor, so a project pinned to 3.12 resolves happily
    on 3.14 unless the pin is passed through -- and `python -m venv` can only ever copy
    the interpreter running it, which is why the pinned spelling is `uv venv`."""
    locked = _checkout(tmp_path / "a", {"uv.lock": "", "pyproject.toml": PYPROJECT})
    assert tc.python_fix(locked, python_version="3.12").endswith("--python 3.12")
    unlocked = _checkout(tmp_path / "b", {"pyproject.toml": PYPROJECT})
    assert tc.python_fix(unlocked, python_version="3.12").startswith(
        "uv venv --python 3.12 .venv && "
    )
    assert tc.venv_command() == "python -m venv .venv"


# --- the frontend half ---------------------------------------------------------


def test_a_committed_lock_is_installed_with_ci_not_install(tmp_path):
    """`npm install` rewrites the lockfile, which is a tracked change in a worktree that
    has edited nothing -- and the dirty tree `ship.py` then refuses to push."""
    root = _checkout(tmp_path, {"web/package.json": "{}\n", "web/package-lock.json": "{}\n"})
    assert tc.frontend_fix(root, "web") == "npm ci --prefix web"


def test_an_unlocked_frontend_is_installed_with_install(tmp_path):
    root = _checkout(tmp_path, {"web/package.json": "{}\n"})
    assert tc.frontend_fix(root, "web") == "npm install --prefix web"


# --- the report ----------------------------------------------------------------


def test_a_gap_renders_as_the_state_and_the_fix():
    """The `(fix: ...)` shape every session-start line already uses."""
    assert tc.Gap("No .venv here", "uv sync").line == "No .venv here (fix: uv sync)"


def test_a_fresh_worktree_is_told_both_halves(tmp_path):
    root = _checkout(
        tmp_path,
        {
            "uv.lock": "",
            "pyproject.toml": PYPROJECT,
            ".devkit.toml": '[frontend]\nenabled = true\ndir = "web"\n',
            "web/package.json": "{}\n",
            "web/package-lock.json": "{}\n",
        },
    )
    gaps = tc.missing_toolchain(root)
    assert [g.what for g in gaps] == [
        "No .venv here -- ruff/mypy/pytest are unavailable",
        "No web/node_modules -- the frontend linters are unavailable",
    ]
    assert [g.fix for g in gaps] == ["uv sync --all-extras --all-groups", "npm ci --prefix web"]
    assert gaps[0].line == (
        "No .venv here -- ruff/mypy/pytest are unavailable (fix: uv sync --all-extras --all-groups)"
    )


def test_a_provisioned_checkout_is_told_nothing(tmp_path):
    """The no-op half: every session and every ship on a working checkout pays this."""
    root = _checkout(
        tmp_path,
        {
            "uv.lock": "",
            "pyproject.toml": PYPROJECT,
            ".venv/pyvenv.cfg": "",
            ".devkit.toml": '[frontend]\nenabled = true\ndir = "web"\n',
            "web/package.json": "{}\n",
            "web/node_modules/.keep": "",
        },
    )
    assert tc.missing_toolchain(root) == ()


def test_a_frontend_tier_is_judged_only_when_switched_on_and_present(tmp_path):
    off = _checkout(tmp_path / "off", {"pyproject.toml": PYPROJECT, "web/package.json": "{}\n"})
    assert all("node_modules" not in g.what for g in tc.missing_toolchain(off))
    absent = _checkout(
        tmp_path / "absent",
        {"pyproject.toml": PYPROJECT, ".devkit.toml": '[frontend]\nenabled = true\ndir = "web"\n'},
    )
    assert all("node_modules" not in g.what for g in tc.missing_toolchain(absent))


def test_the_manifest_is_read_once_when_the_caller_already_holds_it(tmp_path):
    root = _checkout(tmp_path, {"uv.lock": "", "pyproject.toml": PYPROJECT})
    cfg = hc.from_dict({"python": {"install_command": "make bootstrap", "version": "3.12"}})
    (gap,) = tc.missing_toolchain(root, cfg)
    assert gap.fix == "make bootstrap"


def test_a_project_with_no_dependency_file_is_told_nothing(tmp_path):
    assert tc.missing_toolchain(_checkout(tmp_path, {"README.md": "# probe\n"})) == ()


PATH_SOURCE = (
    PYPROJECT + '\n[tool.uv.sources]\ndata-lake = { path = "../data-lake", editable = true }\n'
    'other = { git = "https://example.invalid/other" }\n'
)


def test_a_path_dependency_missing_from_a_worktree_is_named_with_where_the_checkout_has_it(
    tmp_path,
):
    """ibkr_trader's `../data-lake` resolves beside the checkout and nowhere else: from a
    `.claude/worktrees/` tree every `uv run` died on `Distribution not found`, which says
    nothing about why. The gap names the path, the checkout's copy, and comes first,
    because `uv sync` cannot succeed until it is there."""
    main = _checkout(tmp_path / "ibkr", {"uv.lock": "", "pyproject.toml": PATH_SOURCE})
    (main.parent / "data-lake").mkdir()
    tree = _checkout(main / ".claude/worktrees/x", {"uv.lock": "", "pyproject.toml": PATH_SOURCE})
    (tree / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'x'}\n", "utf-8")
    first, venv = tc.missing_toolchain(tree)
    assert "../data-lake" in first.what and "Distribution not found" in first.what
    assert str((main.parent / "data-lake").resolve()) in first.fix
    assert venv.what.startswith("No .venv")
    assert tc.missing_path_sources(main) == ()


# The bytes of a uv trampoline that matter: its script's `#!` line and the path it starts.
def _launcher(interpreter: Path) -> bytes:
    return b"MZ\x00\x00PK\x03\x04__main__.py#!" + str(interpreter).encode() + b"\n# -*- coding"


def _scripted(tmp_path: Path, launchers: dict[str, Path | bytes]) -> tuple[Path, Path]:
    """A checkout with `launchers` in `.venv/Scripts`, and its live interpreter."""
    root = _checkout(tmp_path, {"uv.lock": "", ".venv/pyvenv.cfg": ""})
    scripts = root / ".venv" / "Scripts"
    scripts.mkdir()
    python = scripts / "python.exe"
    python.write_bytes(b"MZ")
    for name, body in launchers.items():
        (scripts / f"{name}.exe").write_bytes(
            body if isinstance(body, bytes) else _launcher(body or python)
        )
    return root, python


def test_a_launcher_naming_a_deleted_tree_is_dead_and_one_naming_a_live_venv_is_not(tmp_path):
    """513c55e5: a `uv run` in a tree linking `.venv` wrote the tree's path into the
    checkout's launchers, and each died with `uv trampoline failed to canonicalize script
    path` once that tree was deleted, while `python -m` went on working, so no gate saw it."""
    gone = tmp_path / "worktrees" / "wobbly" / ".venv" / "Scripts" / "python.exe"
    root, python = _scripted(tmp_path, {"mypy": gone, "ruff": b"MZ a native binary, no path"})
    (root / ".venv/Scripts/pytest.exe").write_bytes(_launcher(python))
    assert [path.stem for path in tc.dead_launchers(root)] == ["mypy"]


def test_a_drive_letter_path_reads_as_a_path_on_any_platform(tmp_path):
    """The tests above use `tmp_path`, POSIX on the CI: this keeps the spelling a real
    trampoline carries under test there too."""
    root, _ = _scripted(tmp_path, {"mypy": b"MZ\x00#!C:\\gone\\tree\\.venv\\Scripts\\python.exe\n"})
    assert [path.stem for path in tc.dead_launchers(root)] == ["mypy"]


def test_a_slash_inside_a_word_does_not_open_a_path(tmp_path):
    """Otherwise `and/or` in a binary would swallow the live path after it, and read as a
    file that is not there."""
    root, python = _scripted(tmp_path, {})
    body = b"MZ\x00and/or #!" + str(python).encode() + b"\n"
    (root / ".venv/Scripts/mypy.exe").write_bytes(body)
    assert tc.dead_launchers(root) == ()


def test_no_venv_or_a_venv_of_shell_scripts_has_no_dead_launcher(tmp_path):
    """POSIX's console scripts live under `bin/`, each a `#!` the kernel names itself."""
    assert tc.dead_launchers(_checkout(tmp_path, {"bin/mypy": "#!/gone/python\n"})) == ()


def test_a_binary_too_large_to_be_a_launcher_is_not_read(tmp_path, monkeypatch):
    gone = tmp_path / "gone" / "python.exe"
    root, _ = _scripted(tmp_path, {"ruff": gone})
    monkeypatch.setattr(tc, "LAUNCHER_MAX_BYTES", 8)
    assert tc.dead_launchers(root) == ()


def test_a_dead_launcher_is_a_gap_naming_the_reinstall_that_rewrites_it(tmp_path):
    """`uv sync` alone leaves an installed package's launcher as it found it."""
    root, _ = _scripted(tmp_path, {"mypy": tmp_path / "gone" / "python.exe"})
    (gap,) = tc.missing_toolchain(root)
    assert "1 console script" in gap.what and "`mypy`" in gap.what and "python -m" in gap.what
    assert gap.fix == "uv sync --all-extras --all-groups --reinstall"


def test_a_linked_venv_is_repaired_from_the_checkout_it_belongs_to(tmp_path):
    """Run through the link, the reinstall would write this tree's path all over again."""
    home = _checkout(tmp_path / "checkout", {"uv.lock": ""})
    tree = _checkout(tmp_path / "tree", {"uv.lock": ""})
    assert tc.launcher_fix(tree, home) == (
        f"uv sync --all-extras --all-groups --reinstall --project {home.as_posix()}"
    )


def test_a_venv_uv_did_not_lock_is_rebuilt_rather_than_reinstalled(tmp_path):
    root = _checkout(tmp_path, {".venv/Scripts/x.txt": ""})
    (root / ".venv/Scripts/mypy.exe").write_bytes(_launcher(tmp_path / "gone" / "python.exe"))
    assert tc.launcher_gap(root).fix == "delete .venv and provision it again"


def test_a_healthy_venv_has_no_launcher_gap(tmp_path):
    root, python = _scripted(tmp_path, {"mypy": b""})
    (root / ".venv/Scripts/mypy.exe").write_bytes(_launcher(python))
    assert tc.launcher_gap(root) is None


def test_a_path_dependency_nothing_has_is_still_named(tmp_path):
    root = _checkout(tmp_path / "solo", {"pyproject.toml": PATH_SOURCE, ".venv/pyvenv.cfg": ""})
    (gap,) = tc.missing_toolchain(root)
    assert "../data-lake" in gap.what and str((root.parent / "data-lake").resolve()) in gap.fix


def test_an_unreadable_pyproject_names_no_path_dependency(tmp_path):
    root = _checkout(tmp_path, {"pyproject.toml": "[tool.uv.sources\n", ".venv/pyvenv.cfg": ""})
    assert tc.path_sources(root) == () and tc.missing_path_sources(root) == ()
    sources = _checkout(tmp_path / "ok", {"pyproject.toml": PATH_SOURCE})
    assert tc.path_sources(sources) == ("../data-lake",)


# --- the CLI `session-start.sh` reads ------------------------------------------


def _cli(*argv: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts/hooks/toolchain.py"), *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def test_the_cli_prints_one_gap_per_line_from_the_cwd(tmp_path):
    root = _checkout(tmp_path, {"uv.lock": "", "pyproject.toml": PYPROJECT})
    run = _cli(cwd=root)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == [
        "No .venv here -- ruff/mypy/pytest are unavailable (fix: uv sync --all-extras --all-groups)"
    ]


def test_the_cli_takes_a_root_and_prints_nothing_for_a_provisioned_one(tmp_path):
    root = _checkout(tmp_path, {"pyproject.toml": PYPROJECT, ".venv/pyvenv.cfg": ""})
    run = _cli("--root", str(root), cwd=tmp_path)
    assert run.returncode == 0, run.stderr
    assert run.stdout == ""


def test_the_cli_never_exits_non_zero(tmp_path):
    """The shell caller has no handler for a failure, and a hook must not die over a
    report. `main` is driven in-process too, so the guard is asserted rather than
    inferred from a subprocess that happened to succeed."""
    run = _cli("--root", str(tmp_path / "nowhere"), cwd=tmp_path)
    assert run.returncode == 0
    assert tc.main(["--root", str(tmp_path / "nowhere")]) == 0


def test_a_root_that_cannot_be_read_is_reported_to_stderr_not_raised(tmp_path, monkeypatch, capsys):
    def explode(*_args, **_kwargs):
        raise OSError("boom")

    monkeypatch.setattr(tc, "missing_toolchain", explode)
    assert tc.main(["--root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "OSError" in captured.err


# --- provisioning a runner's tree: `rerun_in_venv` -------------------------------------


class FakeRun:
    """Records each command. An install step (its output captured) creates the venv
    interpreter unless told otherwise; the re-run itself, whose streams are the caller's,
    exits 7 so its code is traceable."""

    def __init__(self, root: Path, returncode: int = 0, output: str = "", make_venv: bool = True):
        self.root = root
        self.returncode = returncode
        self.output = output
        self.make_venv = make_venv
        self.calls: list[tuple[object, dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if not kwargs.get("capture_output"):
            return subprocess.CompletedProcess(cmd, 7, "", "")
        if self.returncode == 0 and self.make_venv:
            python = tc.venv_python(self.root)
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, self.returncode, self.output, "")


ABSENT = "definitely_not_an_installed_module"
LOCKED = {"uv.lock": "", "pyproject.toml": PYPROJECT}


def test_the_venv_interpreter_is_spelled_for_the_platform(tmp_path, monkeypatch):
    monkeypatch.setattr(tc.os, "name", "nt")
    assert tc.venv_python(tmp_path) == tmp_path / ".venv" / "Scripts" / "python.exe"
    monkeypatch.setattr(tc.os, "name", "posix")
    assert tc.venv_python(tmp_path) == tmp_path / ".venv" / "bin" / "python"


def test_has_module_answers_without_importing():
    assert tc.has_module("json")
    assert not tc.has_module(ABSENT)
    # A dotted name whose parent is absent raises inside find_spec; that is a "no".
    assert not tc.has_module(f"{ABSENT}.child")


def test_provisioning_runs_the_named_command_in_the_tree(tmp_path, capsys):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert tc.provision_python(root, run=run)
    [(cmd, kwargs)] = run.calls
    assert cmd == ["uv", "sync", "--all-extras", "--all-groups"]
    assert kwargs["cwd"] == root
    assert not kwargs.get("shell"), "argv, so no platform shell re-reads the quoting"
    assert "provisioning it: uv sync" in capsys.readouterr().err


def test_a_two_step_ladder_runs_in_order_and_stops_at_a_failure(tmp_path):
    root = _checkout(tmp_path, {"pyproject.toml": PYPROJECT})
    run = FakeRun(root)
    assert tc.provision_python(root, run=run)
    assert [cmd for cmd, _ in run.calls] == [
        [sys.executable, "-m", "venv", ".venv"],
        ["uv", "pip", "install", "-e", ".[dev]"],
    ]
    failing = FakeRun(root, returncode=1)
    assert not tc.provision_python(root, run=failing)
    assert len(failing.calls) == 1


def test_the_manifest_install_command_is_what_provisioning_runs(tmp_path):
    """carameli installs pip-tools locks through its own bootstrap, not `uv sync`; its
    `python` is this interpreter, not whatever lacks the module on `PATH`."""
    manifest = '[python]\ninstall_command = "python boot.py"\n'
    root = _checkout(tmp_path, {"requirements-dev.txt": "", ".devkit.toml": manifest})
    run = FakeRun(root)
    assert tc.provision_python(root, run=run)
    assert run.calls[0][0] == [sys.executable, "boot.py"]


def test_an_install_command_that_needs_a_shell_is_named_not_run(tmp_path, capsys):
    manifest = '[python]\ninstall_command = "make venv && make deps"\n'
    root = _checkout(tmp_path, {"pyproject.toml": PYPROJECT, ".devkit.toml": manifest})
    run = FakeRun(root)
    assert not tc.provision_python(root, run=run)
    assert run.calls == []
    assert "make venv && make deps needs a shell" in capsys.readouterr().err


def test_venv_argv_takes_the_pin_through_uv_and_the_default_through_python():
    assert tc.venv_argv("3.12") == ("uv", "venv", "--python", "3.12", ".venv")
    assert tc.venv_argv() == ("python", "-m", "venv", ".venv")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param("python boot.py", ((sys.executable, "boot.py"),), id="python-is-this-one"),
        pytest.param("uv sync --frozen", (("uv", "sync", "--frozen"),), id="plain-verbatim"),
        pytest.param("make a && make b", (), id="needs-a-shell"),
        pytest.param("pip install -r 'x y.txt'", (), id="quoted"),
        pytest.param("   ", (), id="blank"),
    ],
)
def test_install_argvs_runs_a_plain_install_command_and_refuses_shell_syntax(
    tmp_path, command, expected
):
    root = _checkout(tmp_path, LOCKED)
    assert tc.install_argvs(root, install_command=command) == expected


def test_install_argvs_without_a_command_is_the_ladder_on_this_interpreter(tmp_path):
    root = _checkout(tmp_path, {"pyproject.toml": PYPROJECT})
    assert tc.install_argvs(root) == (
        (sys.executable, "-m", "venv", ".venv"),
        ("uv", "pip", "install", "-e", ".[dev]"),
    )
    (tmp_path / "empty").mkdir()
    assert tc.install_argvs(_checkout(tmp_path / "empty", {})) == ()


@pytest.mark.parametrize(
    ("files", "count"),
    [
        pytest.param(LOCKED, 1, id="uv-lock"),
        pytest.param({"requirements-dev.txt": "", "requirements.txt": ""}, 2, id="locks"),
        pytest.param({"pyproject.toml": PYPROJECT}, 2, id="unlocked"),
    ],
)
def test_install_steps_are_the_displayed_fix(tmp_path, files, count):
    """One ladder: the line the reports print is the steps provisioning runs."""
    root = _checkout(tmp_path, files)
    steps = tc.python_steps(root, "3.12")
    assert len(steps) == count
    assert " && ".join(shlex.join(s) for s in steps) == tc.python_fix(root, python_version="3.12")


def test_a_failed_install_prints_the_command_and_its_tail(tmp_path, capsys):
    root = _checkout(tmp_path, LOCKED)
    noise = "\n".join(f"line {n}" for n in range(100))
    assert not tc.provision_python(root, run=FakeRun(root, returncode=2, output=noise))
    err = capsys.readouterr().err
    assert "exited 2" in err
    assert "line 99" in err
    assert "line 50" not in err, "only the tail, not the whole download log"


def test_an_install_that_leaves_no_interpreter_is_not_a_success(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    assert not tc.provision_python(root, run=FakeRun(root, make_venv=False))


def test_an_installer_that_cannot_start_is_reported_not_raised(tmp_path, capsys):
    root = _checkout(tmp_path, LOCKED)

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("uv")

    assert not tc.provision_python(root, run=missing)
    assert "FileNotFoundError" in capsys.readouterr().err


def test_nothing_to_install_from_runs_nothing(tmp_path):
    root = _checkout(tmp_path, {})
    run = FakeRun(root)
    assert not tc.provision_python(root, run=run)
    assert run.calls == []


def test_a_missing_path_dependency_is_named_instead_of_attempting_the_sync(tmp_path, capsys):
    pyproject = PYPROJECT + '[tool.uv.sources]\nlake = { path = "../lake", editable = true }\n'
    root = _checkout(tmp_path, {"uv.lock": "", "pyproject.toml": pyproject})
    run = FakeRun(root)
    assert not tc.provision_python(root, run=run)
    assert run.calls == []
    assert "../lake is not here" in capsys.readouterr().err


def test_an_interpreter_that_has_the_module_carries_on_untouched(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert tc.rerun_target(root, "json", env={}, run=run) is None
    assert run.calls == []


def test_an_existing_tree_venv_is_used_without_installing(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    python = tc.venv_python(root)
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    run = FakeRun(root)
    assert tc.rerun_target(root, ABSENT, env={}, run=run) == python
    assert run.calls == []


def test_a_tree_with_no_venv_is_provisioned_then_used(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert tc.rerun_target(root, ABSENT, env={}, run=run) == tc.venv_python(root)
    assert len(run.calls) == 1


@pytest.mark.parametrize(
    "env", [{"CI": "true"}, {tc.RERUN_ENV: "1"}], ids=["ci-builds-its-own", "already-a-rerun"]
)
def test_ci_and_a_rerun_never_provision(tmp_path, env):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert tc.rerun_target(root, ABSENT, env=env, run=run) is None
    assert run.calls == []


def test_a_failed_provision_leaves_the_runner_to_carry_on(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    assert tc.rerun_target(root, ABSENT, env={}, run=FakeRun(root, returncode=1)) is None


def test_the_rerun_is_the_same_script_and_arguments_marked_as_a_rerun(tmp_path, capsys):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    script = root / "scripts" / "run-tests.py"
    code = tc.rerun_in_venv(root, ABSENT, script, ["--all", "-k", "x"], env={"KEEP": "1"}, run=run)
    assert code == 7, "the re-run's own exit code is the caller's"
    cmd, kwargs = run.calls[-1]
    assert cmd == [str(tc.venv_python(root)), str(script), "--all", "-k", "x"]
    assert kwargs["cwd"] == root
    assert kwargs["env"] == {"KEEP": "1", tc.RERUN_ENV: "1"}
    assert f"no {ABSENT}; re-running under" in capsys.readouterr().err


def test_no_rerun_returns_none_and_runs_nothing(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert tc.rerun_in_venv(root, "json", root / "x.py", [], env={}, run=run) is None
    assert run.calls == []


# --- a tree that cannot be given the tool: stop, and leave it for the fix pass ---------


def _scripts(root: Path, *names: str) -> None:
    """An existing tree `.venv` holding these console scripts beside its interpreter."""
    python = tc.venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    for name in names:
        (python.parent / name).write_text("", encoding="utf-8")


@pytest.mark.parametrize("env", [{}, {tc.RERUN_ENV: "1"}], ids=["first-run", "the-rerun"])
def test_a_tree_that_cannot_get_the_tool_stops_with_a_friction_line(tmp_path, capsys, env):
    """#806: the runner carried on to `No module named pytest`, which a session read as its
    own to fix, and it provisioned by hand. Now it stops, says the tree is the harness's
    problem, and leaves one stable line for the fix pass to file."""
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root, returncode=1)
    script = root / "scripts" / "run-tests.py"
    code = tc.rerun_in_venv(root, ABSENT, script, [], env=env, run=run)
    assert code == tc.UNPROVISIONED
    err = capsys.readouterr().err
    assert "Do not install anything by hand" in err
    friction = (root / tc.FRICTION_FILE).read_text(encoding="utf-8")
    assert friction == (
        f"- run-tests.py: toolchain.py could not provision this tree's .venv with {ABSENT}; "
        "its stderr says why\n"
    )
    tc.rerun_in_venv(root, ABSENT, script, [], env=env, run=run)
    lines = (root / tc.FRICTION_FILE).read_text(encoding="utf-8").splitlines()
    assert lines[0] == lines[1], "the same words every time, so the ledger groups them"


def test_ci_never_stops_for_a_missing_tool(tmp_path):
    """CI builds its own environment; a missing tool there is the workflow's red."""
    root = _checkout(tmp_path, LOCKED)
    code = tc.rerun_in_venv(root, ABSENT, root / "x.py", [], env={"CI": "1"}, run=FakeRun(root))
    assert code is None
    assert not (root / tc.FRICTION_FILE).exists()


def test_report_unprovisioned_never_raises_on_an_unwritable_tree(tmp_path, capsys):
    blocker = tmp_path / "logs"
    blocker.write_text("a file where the directory goes", encoding="utf-8")
    assert tc.report_unprovisioned(tmp_path, "pytest", tmp_path / "x.py") == tc.UNPROVISIONED
    assert "could not give this tree a pytest" in capsys.readouterr().err


def test_incomplete_venv_is_an_interpreter_with_no_script_for_the_tool(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    assert not tc.incomplete_venv(root, "pytest"), "no venv: provisioning, not completion"
    _scripts(root)
    assert tc.incomplete_venv(root, "pytest")
    assert not tc.incomplete_venv(root, ABSENT), "no script to look for, nothing to judge"
    _scripts(root, "pytest.exe" if os.name == "nt" else "pytest")
    assert not tc.incomplete_venv(root, "pytest")
    assert tc.incomplete_venv(root, "ruff")


def test_a_venv_built_by_a_bare_uv_run_gets_its_dev_tools_installed(tmp_path, monkeypatch, capsys):
    """`uv run pytest` makes a `.venv` with no dev extras. The runner re-ran itself under
    it and died on the import, so the session ran `uv sync` by hand. Completed instead,
    never recreated: `uv venv` over the venv fails on Windows while it runs."""
    root = _checkout(tmp_path, {"pyproject.toml": PYPROJECT})
    _scripts(root)
    monkeypatch.setattr(tc, "has_module", lambda module: False)  # the suite's own has pytest
    run = FakeRun(root)
    assert tc.rerun_target(root, "pytest", env={}, run=run) == tc.venv_python(root)
    assert [cmd for cmd, _ in run.calls] == [["uv", "pip", "install", "-e", ".[dev]"]]
    assert ".venv has no pytest; installing into it" in capsys.readouterr().err


# --- a machine interpreter that happens to have the tool -------------------------------


PYTEST_SCRIPT = "pytest.exe" if os.name == "nt" else "pytest"


def _linked(root: Path) -> None:
    """Make `root` look like a linked worktree: `.git` is a pointer file."""
    (root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")


def _this_python_has_the_tool(monkeypatch, container: bool = False) -> None:
    monkeypatch.setattr(tc, "has_module", lambda module: True)
    monkeypatch.setattr(tc, "in_container", lambda: container)


def test_a_machine_python_that_has_pytest_still_hands_over_to_the_trees_venv(
    tmp_path, monkeypatch, capsys
):
    """b135add2, df9228d0, f85eda0a, 387eb040: the machine's Python had pytest and ruff, so
    the runners stayed on it beside a complete `.venv`, and the project's own packages
    were what went missing."""
    root = _checkout(tmp_path, LOCKED)
    _scripts(root, PYTEST_SCRIPT)
    _this_python_has_the_tool(monkeypatch)
    run = FakeRun(root)
    assert tc.rerun_in_venv(root, "pytest", root / "x.py", ["-q"], env={}, run=run) == 7
    [(cmd, _)] = run.calls
    assert cmd == [str(tc.venv_python(root)), str(root / "x.py"), "-q"]
    err = capsys.readouterr().err
    assert "this interpreter is not the tree's .venv; re-running under" in err
    assert "has no pytest" not in err


@pytest.mark.parametrize("env", [{"CI": "true"}, {tc.RERUN_ENV: "1"}], ids=["ci", "a-rerun"])
def test_ci_and_a_rerun_stay_on_an_interpreter_that_has_the_tool(tmp_path, monkeypatch, env):
    root = _checkout(tmp_path, LOCKED)
    _linked(root)
    _scripts(root, PYTEST_SCRIPT)
    _this_python_has_the_tool(monkeypatch)
    run = FakeRun(root)
    assert tc.rerun_target(root, "pytest", env=env, run=run) is None
    assert run.calls == []


def test_the_trees_own_venv_is_not_handed_over_to_itself(tmp_path, monkeypatch):
    root = _checkout(tmp_path, LOCKED)
    _scripts(root, PYTEST_SCRIPT)
    _this_python_has_the_tool(monkeypatch)
    monkeypatch.setattr(tc, "runs_tree_venv", lambda r: r == root)
    assert tc.rerun_target(root, "pytest", env={}, run=FakeRun(root)) is None


def test_a_bare_session_tree_is_provisioned_though_the_machine_has_the_tool(tmp_path, monkeypatch):
    """The same cause one step earlier: with no `.venv` yet, the machine's pytest would run
    the tests against the machine's packages."""
    root = _checkout(tmp_path, LOCKED)
    _linked(root)
    _this_python_has_the_tool(monkeypatch)

    class Installs(FakeRun):
        def __call__(self, cmd, **kwargs):
            done = super().__call__(cmd, **kwargs)
            _scripts(root, PYTEST_SCRIPT)
            return done

    run = Installs(root)
    assert tc.rerun_target(root, "pytest", env={}, run=run) == tc.venv_python(root)
    assert [cmd for cmd, _ in run.calls] == [["uv", "sync", "--all-extras", "--all-groups"]]


@pytest.mark.parametrize(
    ("linked", "container"), [(False, False), (True, True)], ids=["plain-checkout", "container"]
)
def test_only_a_session_tree_is_provisioned_past_a_working_interpreter(
    tmp_path, monkeypatch, linked, container
):
    """A checkout whose owner installed nothing in it, and a container whose image holds the
    packages, keep the interpreter that already works."""
    root = _checkout(tmp_path, LOCKED)
    if linked:
        _linked(root)
    _this_python_has_the_tool(monkeypatch, container)
    run = FakeRun(root)
    assert tc.rerun_target(root, "pytest", env={}, run=run) is None
    assert run.calls == []


def test_a_venv_that_cannot_be_given_the_tool_leaves_the_working_interpreter(tmp_path, monkeypatch):
    """Handing over to a venv without pytest would turn a run that works into exit 3."""
    root = _checkout(tmp_path, LOCKED)
    _linked(root)
    _scripts(root)
    _this_python_has_the_tool(monkeypatch)
    assert tc.rerun_target(root, "pytest", env={}, run=FakeRun(root, returncode=1)) is None


def test_completed_venv_builds_nothing_in_ci(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert not tc.completed_venv(root, "pytest", run, ci=True)
    assert run.calls == []
    assert tc.completed_venv(root, "pytest", run, ci=False)
    assert run.calls
    assert tc.completed_venv(root, "pytest", run, ci=True)


def test_has_console_script_reads_either_spelling(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    assert not tc.has_console_script(root, "pytest")
    _scripts(root, "pytest", "ruff.exe")
    assert tc.has_console_script(root, "pytest") and tc.has_console_script(root, "ruff")
    assert not tc.has_console_script(root, "mypy")


def test_wants_tree_venv_judges_only_a_tool_with_a_console_script(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "in_container", lambda: False)
    root = _checkout(tmp_path, LOCKED)
    _linked(root)
    assert tc.wants_tree_venv(root, "pytest")
    assert not tc.wants_tree_venv(root, "json")


def test_in_container_reads_the_marker_docker_leaves(tmp_path):
    marker = tmp_path / ".dockerenv"
    assert not tc.in_container(marker)
    marker.write_text("", encoding="utf-8")
    assert tc.in_container(marker)


def test_a_borrowed_venv_is_never_completed(tmp_path):
    checkout = _checkout(tmp_path / "checkout", LOCKED)
    _scripts(checkout)
    tree = _checkout(tmp_path / "tree", LOCKED)
    if sys.platform == "win32":  # spelled so mypy narrows `_winapi` off Windows
        import _winapi

        _winapi.CreateJunction(str(checkout / ".venv"), str(tree / ".venv"))
    else:
        (tree / ".venv").symlink_to(checkout / ".venv", target_is_directory=True)
    assert not tc.incomplete_venv(tree, "pytest")


def test_provision_frontend_runs_npm_found_on_path(tmp_path, monkeypatch, capsys):
    root = _checkout(tmp_path, {"web/package-lock.json": "{}"})
    monkeypatch.setattr(tc.shutil, "which", lambda name: f"/bin/{name}.cmd")
    run = FakeRun(root)
    assert tc.provision_frontend(root, "web", run=run)
    assert [cmd for cmd, _ in run.calls] == [["/bin/npm.cmd", "ci", "--prefix", "web"]]
    assert "installing: npm ci --prefix web" in capsys.readouterr().err


def test_provision_frontend_without_npm_or_with_a_failed_install_says_no(
    tmp_path, monkeypatch, capsys
):
    root = _checkout(tmp_path, {"package.json": "{}"})
    monkeypatch.setattr(tc.shutil, "which", lambda name: None)
    assert not tc.provision_frontend(root, ".", run=FakeRun(root))
    assert "no npm on PATH" in capsys.readouterr().err
    monkeypatch.setattr(tc.shutil, "which", lambda name: name)
    assert not tc.provision_frontend(root, ".", run=FakeRun(root, returncode=1))
    assert "exited 1" in capsys.readouterr().err


# --- a tree `.venv` older than its lock: `resync_if_stale` -----------------------------


def _venv(root: Path, age: float) -> None:
    """An existing `.venv`, its `pyvenv.cfg` dated `age` seconds before the lock files."""
    python = tc.venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("", encoding="utf-8")
    cfg = root / ".venv" / "pyvenv.cfg"
    cfg.write_text("home = x\n", encoding="utf-8")
    newest = max(f.stat().st_mtime for f in root.iterdir() if f.is_file())
    os.utime(cfg, (newest - age, newest - age))


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(LOCKED, ["uv.lock"], id="uv-lock-not-pyproject"),
        pytest.param(
            {"requirements-dev.txt": "", "requirements.txt": ""},
            ["requirements.txt", "requirements-dev.txt"],
            id="locks",
        ),
        pytest.param({"pyproject.toml": PYPROJECT}, ["pyproject.toml"], id="unlocked"),
        pytest.param({"requirements.txt": ""}, [], id="nothing-the-ladder-reads"),
    ],
)
def test_dependency_files_are_the_ones_the_ladder_installs_from(tmp_path, files, expected):
    root = _checkout(tmp_path, files)
    assert [f.name for f in tc.dependency_files(root)] == expected


def test_a_venv_is_stale_once_its_lock_is_newer_than_its_last_install(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    assert tc.stale_dependency(root) is None, "no venv: nothing to date"
    _venv(root, age=60)
    assert tc.stale_dependency(root) == root / "uv.lock"
    (root / ".venv" / tc.SYNC_STAMP).touch()
    os.utime(root / "uv.lock", (0, 0))
    assert tc.stale_dependency(root) is None, "the stamp dates a sync after the lock"


def test_a_venv_with_neither_mark_is_not_judged(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    (root / ".venv").mkdir()
    assert tc.stale_dependency(root) is None


def test_a_borrowed_venv_is_the_checkouts_to_sync_not_this_trees(tmp_path):
    checkout = _checkout(tmp_path / "checkout", LOCKED)
    _venv(checkout, age=60)
    tree = _checkout(tmp_path / "tree", LOCKED)
    if sys.platform == "win32":  # spelled so mypy narrows `_winapi` off Windows
        # A junction, which Windows creates unprivileged, where a symlink needs developer mode.
        import _winapi

        _winapi.CreateJunction(str(checkout / ".venv"), str(tree / ".venv"))
    else:
        (tree / ".venv").symlink_to(checkout / ".venv", target_is_directory=True)
    assert tc.stale_dependency(checkout) == checkout / "uv.lock"
    assert tc.stale_dependency(tree) is None


def test_resync_if_stale_syncs_only_a_stale_venv_and_says_whether_it_did(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    run = FakeRun(root)
    assert not tc.resync_if_stale(root, run=run), "no venv: provisioning is not a re-sync"
    _venv(root, age=60)
    assert tc.resync_if_stale(root, run=run)
    assert not tc.resync_if_stale(root, run=run), "stamped: nothing left to sync"
    assert len(run.calls) == 1


@pytest.mark.parametrize(
    ("step", "creates"),
    [
        pytest.param((sys.executable, "-m", "venv", ".venv"), True, id="python-m-venv"),
        pytest.param(tc.venv_argv("3.12"), True, id="uv-venv"),
        pytest.param(("uv", "sync", "--all-extras"), False, id="sync"),
        pytest.param(("uv", "pip", "install", "-e", ".[dev]"), False, id="install"),
    ],
)
def test_creates_venv_names_the_step_a_resync_skips(step, creates):
    assert tc.creates_venv(step) is creates


def test_runs_tree_venv_compares_the_interpreter_prefix(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    (root / ".venv").mkdir()
    assert tc.runs_tree_venv(root, prefix=str(root / ".venv"))
    assert not tc.runs_tree_venv(root, prefix=str(tmp_path))


def test_a_fresh_provision_stamps_the_venv(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    assert tc.provision_python(root, run=FakeRun(root))
    assert (root / ".venv" / tc.SYNC_STAMP).is_file()


def test_the_tree_venv_running_behind_its_lock_is_resynced_then_carries_on(
    tmp_path, monkeypatch, capsys
):
    """The filed friction: `.venv/Scripts/python.exe scripts/run-tests.py` after a merge
    that added pytz to `uv.lock` -- pytest present, so the venv was used as-is and the
    run died on `No module named 'pytz'`."""
    root = _checkout(tmp_path, LOCKED)
    _venv(root, age=60)
    monkeypatch.setattr(tc, "runs_tree_venv", lambda r: r == root)
    run = FakeRun(root)
    assert tc.rerun_target(root, "json", env={}, run=run) is None
    assert [cmd for cmd, _ in run.calls] == [["uv", "sync", "--all-extras", "--all-groups"]]
    assert ".venv predates uv.lock; re-syncing it" in capsys.readouterr().err
    assert (root / ".venv" / tc.SYNC_STAMP).is_file()
    assert tc.stale_dependency(root) is None
    again = FakeRun(root)
    assert tc.rerun_target(root, "json", env={}, run=again) is None
    assert again.calls == [], "synced once, not on every run"


def test_another_interpreter_that_has_the_module_leaves_a_stale_venv_alone(tmp_path):
    root = _checkout(tmp_path, LOCKED)
    _venv(root, age=60)
    run = FakeRun(root)
    assert tc.rerun_target(root, "json", env={}, run=run) is None
    assert run.calls == [], "the tree venv is not what runs, so it is not this run's to sync"


def test_a_stale_venv_is_resynced_before_the_rerun_and_never_recreated(tmp_path):
    root = _checkout(tmp_path, {"pyproject.toml": PYPROJECT})
    _venv(root, age=60)
    run = FakeRun(root)
    assert tc.rerun_target(root, ABSENT, env={}, run=run) == tc.venv_python(root)
    assert [cmd for cmd, _ in run.calls] == [["uv", "pip", "install", "-e", ".[dev]"]]


@pytest.mark.parametrize(
    "env", [{"CI": "true"}, {tc.RERUN_ENV: "1"}], ids=["ci-builds-its-own", "already-a-rerun"]
)
def test_ci_and_a_rerun_never_resync(tmp_path, monkeypatch, env):
    root = _checkout(tmp_path, LOCKED)
    _venv(root, age=60)
    monkeypatch.setattr(tc, "runs_tree_venv", lambda r: True)
    run = FakeRun(root)
    assert tc.rerun_target(root, "json", env=env, run=run) is None
    assert run.calls == []


def test_a_failed_resync_is_reported_and_the_run_carries_on_unstamped(tmp_path, capsys):
    root = _checkout(tmp_path, LOCKED)
    _venv(root, age=60)
    run = FakeRun(root, returncode=1)
    assert tc.rerun_target(root, ABSENT, env={}, run=run) == tc.venv_python(root)
    assert "exited 1" in capsys.readouterr().err
    assert not (root / ".venv" / tc.SYNC_STAMP).exists()
    assert tc.stale_dependency(root) == root / "uv.lock", "still stale, so the next run retries"


# --- a tree `.venv` on another Python than the pin: `moved_pin` ------------------------


def _off_pin(tmp_path: Path, pin: str = "3.14") -> Path:
    """A synced tree whose `.venv` is on 3.12 and whose manifest pins `pin`."""
    root = _checkout(tmp_path, LOCKED | {".devkit.toml": f'[python]\nversion = "{pin}"\n'})
    _venv(root, age=-60)
    (root / ".venv" / "pyvenv.cfg").write_text("version_info = 3.12\n", encoding="utf-8")
    return root


class Builds(FakeRun):
    """An install that builds the `.venv` on `version`, as `uv sync --python` does."""

    def __init__(self, root: Path, version: str = "3.14", returncode: int = 0):
        super().__init__(root, returncode)
        self.version = version

    def __call__(self, cmd, **kwargs):
        done = super().__call__(cmd, **kwargs)
        if kwargs.get("capture_output") and not self.returncode:
            cfg = self.root / ".venv" / "pyvenv.cfg"
            cfg.write_text(f"version_info = {self.version}\n", encoding="utf-8")
        return done


@pytest.fixture
def on_the_machine(monkeypatch):
    """Judged as on a PC, where the suite itself may run in a container."""
    monkeypatch.setattr(tc, "in_container", lambda: False)


def test_a_moved_python_pin_rebuilds_the_venv_before_the_run(tmp_path, on_the_machine, capsys):
    """95794d50: 3.12 to 3.14 in `.devkit.toml`, and `run-tests.py --all` printed "passed,
    the whole suite" from the 3.12 `.venv`."""
    root = _off_pin(tmp_path)
    run = Builds(root)
    assert tc.rerun_in_venv(root, ABSENT, root / "x.py", ["--all"], env={}, run=run) == 7
    assert [cmd for cmd, _ in run.calls] == [
        ["uv", "sync", "--all-extras", "--all-groups", "--python", "3.14"],
        [str(tc.venv_python(root)), str(root / "x.py"), "--all"],
    ]
    assert "just rebuilt on Python 3.14; re-running under" in capsys.readouterr().err
    assert tc.moved_pin(root, ABSENT, {}) == "", "rebuilt once, not on every run"


@pytest.mark.parametrize("built", ["", "3.13"], ids=["install-failed", "wrong-python"])
def test_a_venv_that_cannot_reach_its_pin_stops_the_run(tmp_path, on_the_machine, capsys, built):
    root = _off_pin(tmp_path)
    run = Builds(root, built, returncode=0 if built else 1)
    code = tc.rerun_in_venv(root, ABSENT, root / "run-tests.py", [], env={}, run=run)
    assert code == tc.UNPROVISIONED
    assert len(run.calls) == 1, "nothing ran on the wrong Python"
    assert "pins Python 3.14" in capsys.readouterr().err
    friction = (root / tc.FRICTION_FILE).read_text(encoding="utf-8")
    assert friction.startswith("- run-tests.py: toolchain.py could not rebuild")
    assert tc.venv_python(root).is_file(), "a failed install puts the old .venv back"


def test_a_run_from_inside_the_venv_it_must_replace_says_which_python_to_use(
    tmp_path, on_the_machine, monkeypatch, capsys
):
    root = _off_pin(tmp_path)
    monkeypatch.setattr(tc, "runs_tree_venv", lambda r: r == root)
    monkeypatch.setattr(tc.venv_pin, "in_use", lambda venv: True)
    run = Builds(root)
    code = tc.rerun_in_venv(root, "json", root / "run-tests.py", [], env={}, run=run)
    assert code == tc.UNPROVISIONED
    assert run.calls == []
    assert "run run-tests.py with the machine's `python`" in capsys.readouterr().err
    assert not (root / tc.FRICTION_FILE).exists(), "the next command fixes it"


def test_moved_pin_judges_only_a_venv_this_run_uses_and_may_replace(
    tmp_path, on_the_machine, monkeypatch
):
    root = _off_pin(tmp_path)
    assert tc.moved_pin(root, ABSENT, {}) == "3.14"
    assert tc.moved_pin(root, "json", {}) == "", "stays on this interpreter"
    assert tc.moved_pin(root, ABSENT, {"CI": "true"}) == ""
    assert tc.moved_pin(root, ABSENT, {tc.RERUN_ENV: "1"}) == ""
    with monkeypatch.context() as patch:
        patch.setattr(tc, "borrowed_venv", lambda r: True)
        assert tc.moved_pin(root, ABSENT, {}) == ""
    monkeypatch.setattr(tc, "in_container", lambda: True)
    assert tc.moved_pin(root, ABSENT, {}) == ""


def test_a_linked_venv_is_borrowed(tmp_path, monkeypatch):
    root = _off_pin(tmp_path)
    assert not tc.borrowed_venv(root)
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == root / ".venv")
    assert tc.borrowed_venv(root)


def test_rebuild_on_pin_answers_why_it_could_not(tmp_path):
    root = _off_pin(tmp_path)
    assert "did not finish" in tc.rebuild_on_pin(root, {}, Builds(root, returncode=1))
    assert tc.rebuild_on_pin(root, {}, Builds(root)) == ""


def test_only_a_rebuild_the_caller_cannot_fix_is_filed(tmp_path):
    script = tmp_path / "run-tests.py"
    held = tc.venv_pin.IN_USE
    assert tc.report_off_pin(tmp_path, "3.14", script, held) == tc.UNPROVISIONED
    assert not (tmp_path / tc.FRICTION_FILE).exists()
    assert tc.report_off_pin(tmp_path, "3.14", script, "uv failed") == tc.UNPROVISIONED
    assert (tmp_path / tc.FRICTION_FILE).is_file()


def test_a_venv_on_its_pin_has_not_moved(tmp_path, on_the_machine):
    assert tc.moved_pin(_off_pin(tmp_path, pin="3.12"), ABSENT, {}) == ""


# --- a shared sibling held at CI's pin: `align_path_sources` ----------------------------

SOURCED = PYPROJECT + '[tool.uv.sources]\nlake = { path = "../lake", editable = true }\n'


def _gate(ref: str, repository: str = "owner/lake") -> str:
    return (
        "jobs:\n  gate:\n    steps:\n      - uses: actions/checkout@v4\n"
        f"        with:\n          repository: {repository}\n          ref: {ref}\n"
    )


def _git(cwd: Path, *args: str) -> str:
    # No hooks: this machine's global `core.hooksPath` may provision a tree `worktree add` cuts.
    hookless = cwd.parent / "no-hooks"
    hookless.mkdir(exist_ok=True)
    done = subprocess.run(
        ["git", "-c", f"core.hooksPath={hookless}", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _shared_lake(tmp_path: Path, pin_back: int = 1) -> tuple[Path, Path, list[str]]:
    """A tier: tree `proj` and the shared `lake` worktree beside it, detached at the newest
    of three commits, with the tree's gate pinning `lake` `pin_back` commits before it."""
    repo = tmp_path / "lake-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    shas = []
    for n in range(3):
        (repo / "pyproject.toml").write_text(f'[project]\nname = "lake{n}"\n', encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"c{n}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    sibling = tmp_path / "tier" / "lake"
    _git(repo, "worktree", "add", "-q", "--detach", str(sibling), shas[-1])
    gate = {".github/workflows/pr-gate.yml": _gate(shas[-1 - pin_back])}
    root = _checkout(tmp_path / "tier", {"pyproject.toml": SOURCED, **gate})
    return root, sibling, shas


def test_pinned_ref_reads_the_pr_gate_first_and_never_an_expression(tmp_path):
    root = _checkout(
        tmp_path,
        {
            ".github/workflows/nightly.yml": _gate("main"),
            ".github/workflows/pr-gate.yml": _gate("abc123"),
            ".github/workflows/other.yml": _gate("${{ inputs.ref }}", "owner/other"),
        },
    )
    assert tc.pinned_ref(root, "lake") == "abc123"
    assert tc.pinned_ref(root, "LAKE") == "abc123", "matched as GitHub matches a repo name"
    assert tc.pinned_ref(root, "other") == "", "an expression is no pin"
    assert tc.pinned_ref(root, "absent") == ""


def test_a_shared_sibling_another_tree_moved_is_put_back_at_this_trees_pin(tmp_path, capsys):
    """0db0d931 / 941b7470: ibkr's shared `../data-lake` was left at a sibling tree's pin,
    so `uv run` relocked `uv.lock` against it and mypy failed what CI passed."""
    root, sibling, shas = _shared_lake(tmp_path)
    assert tc.align_path_sources(root, env={}) == (sibling,)
    assert _git(sibling, "rev-parse", "HEAD") == shas[1]
    assert "the commit this tree's CI pins" in capsys.readouterr().err
    assert tc.align_path_sources(root, env={}) == (), "at the pin: nothing to move"
    assert capsys.readouterr().err == ""


def test_a_branch_checked_out_in_the_sibling_is_a_tasks_own_and_stays(tmp_path, capsys):
    root, sibling, shas = _shared_lake(tmp_path)
    _git(sibling, "switch", "-q", "-c", "task")
    assert tc.align_path_sources(root, env={}) == ()
    assert _git(sibling, "rev-parse", "HEAD") == shas[2]
    err = capsys.readouterr().err
    assert "is on a branch" in err
    assert "do not `uv lock` here" in err, "the session is warned before it relocks"


def test_a_sibling_with_local_changes_is_never_moved(tmp_path, capsys):
    root, sibling, _shas = _shared_lake(tmp_path)
    (sibling / "pyproject.toml").write_text("edited\n", encoding="utf-8")
    assert tc.align_path_sources(root, env={}) == ()
    assert (sibling / "pyproject.toml").read_text(encoding="utf-8") == "edited\n"
    assert "has local changes" in capsys.readouterr().err


def test_a_pin_the_sibling_cannot_resolve_is_named_not_raised(tmp_path, capsys):
    root, sibling, shas = _shared_lake(tmp_path)
    (root / ".github" / "workflows" / "pr-gate.yml").write_text(_gate("f" * 40), "utf-8")
    assert tc.align_path_sources(root, env={}) == ()
    assert _git(sibling, "rev-parse", "HEAD") == shas[2]
    assert f"CI pins lake to {'f' * 40}, which" in capsys.readouterr().err


def test_a_sibling_that_is_a_checkout_of_its_own_is_a_persons_and_stays(tmp_path, capsys):
    tier = tmp_path / "tier"
    lake = tier / "lake"
    lake.mkdir(parents=True)
    _git(lake, "init", "-q")
    (lake / "f").write_text("x", encoding="utf-8")
    _git(lake, "add", "-A")
    _git(lake, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
    gate = {".github/workflows/pr-gate.yml": _gate("f" * 40)}
    root = _checkout(tier, {"pyproject.toml": SOURCED, **gate})
    assert tc.align_path_sources(root, env={}) == ()
    assert capsys.readouterr().err == ""


def test_align_sibling_says_whether_it_moved_and_nothing_when_there_was_nothing_to(tmp_path):
    root, sibling, shas = _shared_lake(tmp_path)
    moved, line = tc.align_sibling(root, sibling)
    assert moved and shas[1][:7] in line
    assert tc.align_sibling(root, sibling) == (False, "")
    assert tc.align_sibling(root, tmp_path / "absent") == (False, ""), "no tree: nothing to do"


def test_a_run_leases_the_sibling_at_its_pin(tmp_path):
    root, sibling, shas = _shared_lake(tmp_path)
    tc.align_path_sources(root, env={})
    lease = sp.lease_dir(sibling) / f"{os.getpid()}{sp.LEASE_SUFFIX}"
    assert lease.read_text(encoding="utf-8").splitlines() == [shas[1], str(root)]


def test_a_sibling_another_run_holds_at_another_pin_is_not_moved_under_it(tmp_path, capsys):
    """d32ffcc2: a provision in one tree moved data-lake d32d4d5 -> c0aa963 while a run
    in another tree on d32d4d5's pin was checking its lock against it."""
    root, sibling, shas = _shared_lake(tmp_path)
    # The parent of this test process: a pid that is alive and is not this run's.
    holder = sp.hold(sp.lease_dir(sibling), shas[2], tmp_path / "tree-123", os.getppid())
    moved, line = tc.align_sibling(root, sibling, wait=0)
    assert not moved and _git(sibling, "rev-parse", "HEAD") == shas[2]
    assert "tree-123" in line and "do not `uv lock` here" in line
    sp.release(holder)
    moved, line = tc.align_sibling(root, sibling, wait=0)
    assert moved and _git(sibling, "rev-parse", "HEAD") == shas[1]


def test_ci_checks_its_own_pin_out_and_is_never_aligned(tmp_path):
    root, sibling, shas = _shared_lake(tmp_path)
    assert tc.align_path_sources(root, env={"CI": "true"}) == ()
    assert _git(sibling, "rev-parse", "HEAD") == shas[2]


def test_a_runner_aligns_the_sibling_before_anything_syncs(tmp_path):
    root, sibling, shas = _shared_lake(tmp_path)
    run = FakeRun(root)
    assert tc.rerun_target(root, "json", env={}, run=run) is None
    assert _git(sibling, "rev-parse", "HEAD") == shas[1]
    assert run.calls == [], "no tree venv runs here, so nothing is this run's to sync"


def test_a_moved_sibling_resyncs_the_tree_venv_that_runs(tmp_path, monkeypatch, capsys):
    """The venv was installed from the sibling's metadata at the wrong commit, so a move
    is as much a change to what it holds as a newer lock is."""
    root = _checkout(tmp_path, LOCKED)
    _venv(root, age=-60)
    assert tc.stale_dependency(root) is None
    moved = tmp_path / "lake"
    monkeypatch.setattr(tc, "align_path_sources", lambda r, e: (moved,))
    monkeypatch.setattr(tc, "runs_tree_venv", lambda r: r == root)
    run = FakeRun(root)
    assert tc.rerun_target(root, "json", env={}, run=run) is None
    assert [cmd for cmd, _ in run.calls] == [["uv", "sync", "--all-extras", "--all-groups"]]
    assert ".venv predates pyproject.toml; re-syncing it" in capsys.readouterr().err
