"""`script_index.py`: every script a project keeps is runnable from its dashboard.

**Vendored into every project**, so `test_this_repo_lists_every_script` is the gate
itself: it reads this repo's own `.devkit.toml` and `scripts/`, and is green wherever
`[scripts] enabled` is off and nothing listed is malformed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import REPO_ROOT, load_module

cfg = load_module("scripts/hooks/harness_config.py")
si = load_module("scripts/hooks/script_index.py")

MAIN = 'def main():\n    pass\n\n\nif __name__ == "__main__":\n    main()\n'


def test_this_repo_lists_every_script():
    """The gate: with `[scripts] enabled`, nothing here is runnable only from a terminal."""
    problems = si.problems(REPO_ROOT, cfg.load(REPO_ROOT))
    assert not problems, "\n".join(problems)


def _write(root: Path, relative: str, text: str = MAIN) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _config(**scripts):
    return cfg.from_dict({"scripts": {"enabled": True, **scripts}})


def _entry(name="tool", command=("{python}", "scripts/tool.py"), **rest):
    return {"name": name, "description": "does a thing", "command": list(command), **rest}


# --- the manifest ---------------------------------------------------------------------


def test_the_section_is_read_and_its_defaults_are_off():
    assert cfg.Config().scripts == cfg.ScriptsConfig()
    assert cfg.ScriptsConfig().enabled is False and cfg.ScriptsConfig().dirs == ("scripts/",)
    read = _config(
        run=[_entry(args=[{"name": "n", "kind": "flag", "flag": "--n", "required": "yes"}])],
        exempt={"scripts/x.py": "why"},
    ).scripts
    assert read.enabled is True and read.exempt == {"scripts/x.py": "why"}
    (entry,) = read.run
    assert entry.command == ("{python}", "scripts/tool.py")
    assert entry.args == (cfg.ScriptArg(name="n", kind="flag", flag="--n", required=False),)


@pytest.mark.parametrize("bad", ["yes", 1, "true"])
def test_only_a_real_true_turns_the_gate_on(bad):
    assert cfg.from_dict({"scripts": {"enabled": bad}}).scripts.enabled is False


def test_malformed_entries_are_dropped_not_raised():
    read = cfg.from_dict({"scripts": {"run": [1, "x", {"name": "ok"}], "exempt": 3}}).scripts
    assert [e.name for e in read.run] == ["ok"] and read.exempt == {}
    assert cfg.from_dict({"scripts": True}).scripts == cfg.ScriptsConfig()


# --- what counts as a script ----------------------------------------------------------


def test_a_main_guard_at_top_level_makes_an_entry_point():
    assert si.has_main_guard(MAIN)
    assert si.has_main_guard("if '__main__' == __name__:\n    pass\n")
    assert not si.has_main_guard("def f():\n    if __name__ == '__main__':\n        pass\n")
    assert not si.has_main_guard("x = '__name__ == \"__main__\"'\n")
    assert not si.has_main_guard("def (:\n")


def test_entry_points_skip_modules_tests_and_vendored_files(tmp_path):
    _write(tmp_path, "scripts/tool.py")
    _write(tmp_path, "scripts/sub/deep.py")
    _write(tmp_path, "scripts/bootstrap.ps1", "Write-Host hi\n")
    _write(tmp_path, "scripts/library.py", "def f():\n    pass\n")
    _write(tmp_path, "scripts/test_tool.py")
    _write(tmp_path, "scripts/tests/helper.py")
    _write(tmp_path, "scripts/.venv/lib/x.py")
    _write(tmp_path, "scripts/sync-devkit.py")
    _write(tmp_path, "scripts/devkit_manifest.py", 'MANIFEST = ("scripts/sync-devkit.py",)\n')
    assert si.entry_points(tmp_path, _config()) == [
        "scripts/bootstrap.ps1",
        "scripts/sub/deep.py",
        "scripts/tool.py",
    ]


def test_the_vendored_set_includes_every_gated_tier(tmp_path):
    _write(
        tmp_path,
        "scripts/devkit_manifest.py",
        'MANIFEST = ("a",)\nGATED_MANIFEST = {"desktop": ("scripts/desktop.py",)}\n',
    )
    assert si.vendored(tmp_path) == {"a", "scripts/desktop.py"}


def test_a_manifest_that_is_missing_or_broken_excuses_nothing(tmp_path):
    assert si.vendored(tmp_path) == frozenset()
    _write(tmp_path, "scripts/devkit_manifest.py", "raise RuntimeError('no')\n")
    assert si.vendored(tmp_path) == frozenset()
    _write(tmp_path, "scripts/devkit_manifest.py", "MANIFEST = (\n")
    assert si.vendored(tmp_path) == frozenset()
    _write(tmp_path, "scripts/devkit_manifest.py", "MANIFEST = tuple(compute())\n")
    assert si.vendored(tmp_path) == frozenset()


def test_the_manifest_is_read_not_run(tmp_path):
    """A project's copy is never executed: its body's side effects do not happen."""
    marker = tmp_path / "ran"
    _write(
        tmp_path,
        "scripts/devkit_manifest.py",
        f"open({str(marker)!r}, 'w').close()\nMANIFEST: tuple[str, ...] = ('a',)\n",
    )
    assert si.vendored(tmp_path) == {"a"}
    assert not marker.exists()


def test_a_malformed_gated_tier_is_ignored_not_raised(tmp_path):
    _write(
        tmp_path,
        "scripts/devkit_manifest.py",
        'MANIFEST = ("a",)\nGATED_MANIFEST = {"desktop": 3, "notify": ("n",)}\n',
    )
    assert si.vendored(tmp_path) == {"a", "n"}


def test_other_dirs_can_be_named(tmp_path):
    _write(tmp_path, "tools/a.py")
    _write(tmp_path, "scripts/b.py")
    assert si.entry_points(tmp_path, _config(dirs=["tools/"])) == ["tools/a.py"]


# --- what the gate says ---------------------------------------------------------------


def test_switched_off_only_the_entries_themselves_are_checked(tmp_path):
    _write(tmp_path, "scripts/tool.py")
    assert si.problems(tmp_path, cfg.Config()) == []
    off = cfg.from_dict({"scripts": {"run": [_entry(description="")]}})
    assert si.problems(tmp_path, off) == [
        "[[scripts.run]] 'tool': give it a one-line `description`"
    ]


def test_an_unlisted_script_is_named(tmp_path):
    _write(tmp_path, "scripts/tool.py")
    (said,) = si.problems(tmp_path, _config())
    assert said.startswith("scripts/tool.py: not runnable from the dashboard")


def test_a_listed_script_is_covered_however_its_path_is_spelled(tmp_path):
    _write(tmp_path, "scripts/tool.py")
    for spelling in ("scripts/tool.py", "./scripts/tool.py", "scripts\\tool.py"):
        assert si.problems(tmp_path, _config(run=[_entry(command=["uv", "run", spelling])])) == []


def test_an_exemption_needs_a_reason_and_a_match(tmp_path):
    _write(tmp_path, "scripts/install-a.py")
    _write(tmp_path, "scripts/install-b.py")
    assert si.problems(tmp_path, _config(exempt={"scripts/install-*.py": "scheduled"})) == []
    said = si.problems(
        tmp_path, _config(exempt={"scripts/install-*.py": " ", "scripts/gone.py": "x"})
    )
    assert said == [
        "[scripts.exempt] 'scripts/install-*.py': an exemption names its reason",
        "[scripts.exempt] 'scripts/gone.py': matches no script; delete it",
    ]


def test_the_scripts_devkits_jobs_run_need_no_entry(tmp_path):
    for path in si.RUN_BY_DEVKIT:
        _write(tmp_path, path)
    assert si.problems(tmp_path, _config()) == []


@pytest.mark.parametrize(
    ("entry", "says"),
    [
        (_entry(name="Bad Name"), "a name must be unique"),
        (_entry(command=[]), "`command` must be a list"),
        (
            _entry(command=["{python}", "scripts/gone.py"]),
            "names scripts/gone.py, which does not exist",
        ),
        (_entry(args=[{"name": "x", "kind": "date"}]), "kind must be one of"),
        (_entry(args=[{"name": "x", "kind": "choice"}]), "a choice needs its `choices`"),
        (
            _entry(args=[{"name": "x", "kind": "choice", "choices": ["a"], "default": "b"}]),
            "its default is not one of its choices",
        ),
        (_entry(args=[{"name": "x", "kind": "flag"}]), "a flag needs the `flag` it adds"),
        (_entry(args=[{"name": "x", "flag": "days"}]), "`flag` must start with -"),
        (_entry(args=[{"name": "x"}, {"name": "x"}]), "a name must be unique"),
    ],
)
def test_an_entry_the_page_could_not_draw_or_run_is_named(tmp_path, entry, says):
    _write(tmp_path, "scripts/tool.py")
    said = si.problems(tmp_path, _config(run=[entry]))
    assert any(says in line for line in said), said


def test_the_halves_of_the_gate_answer_apart(tmp_path):
    """`entry_problems` holds whatever is listed, switch or no switch (the gateway serves
    it); `coverage_problems` only what the switch asks for."""
    _write(tmp_path, "scripts/tool.py")
    listed = _config(run=[_entry()], exempt={"scripts/other*.py": "x"})
    assert si.covered(listed) == {"{python}", "scripts/tool.py"}
    assert si.exemption("scripts/other-a.py", listed) == "x"
    assert si.exemption("scripts/e2e.py", listed) == si.RUN_BY_DEVKIT["scripts/e2e.py"]
    assert si.exemption("scripts/tool.py", listed) == ""
    assert si.entry_problems(tmp_path, listed) == []
    assert si.coverage_problems(tmp_path, listed) == [
        "[scripts.exempt] 'scripts/other*.py': matches no script; delete it"
    ]
    off = cfg.from_dict({"scripts": {"exempt": {"scripts/other*.py": ""}}})
    assert si.coverage_problems(tmp_path, off) == []


def test_two_entries_may_not_share_a_name(tmp_path):
    _write(tmp_path, "scripts/tool.py")
    said = si.problems(tmp_path, _config(run=[_entry(), _entry()]))
    assert said == ["[[scripts.run]] 'tool': a name must be unique, lowercase, digits, - and _"]


# --- one run --------------------------------------------------------------------------

ENTRY = cfg.ScriptEntry(
    name="backfill",
    description="x",
    command=("{python}", "scripts/backfill.py"),
    args=(
        cfg.ScriptArg(name="days", kind="text", flag="--days", default="7"),
        cfg.ScriptArg(name="venue", kind="choice", choices=("nyse", "lse"), required=True),
        cfg.ScriptArg(name="dry-run", kind="flag", flag="--dry-run"),
        cfg.ScriptArg(name="note", kind="text"),
    ),
)


def test_a_run_is_its_command_then_each_input():
    argv, why = si.build_argv(ENTRY, {"venue": "lse", "dry-run": True, "note": "hi"}, "py")
    assert why == ""
    assert argv == ["py", "scripts/backfill.py", "--days", "7", "lse", "--dry-run", "hi"]


def test_an_unticked_flag_and_an_empty_optional_add_nothing():
    argv, _why = si.build_argv(ENTRY, {"venue": "nyse", "dry-run": "", "days": ""}, "py")
    assert argv == ["py", "scripts/backfill.py", "nyse"]


@pytest.mark.parametrize(
    ("values", "says"),
    [
        ({}, "venue is required"),
        ({"venue": "tse"}, "venue must be one of nyse, lse"),
        ({"venue": "lse", "note": "--delete-all"}, "note may not start with -"),
        ({"venue": "lse", "note": "a\nb"}, "note must be one line"),
        ({"venue": "lse", "note": "x" * (si.MAX_VALUE + 1)}, "note must be one line"),
        ({"venue": "lse", "shell": "rm"}, "backfill takes no input named shell"),
    ],
)
def test_a_value_the_entry_did_not_offer_is_refused(values, says):
    argv, why = si.build_argv(ENTRY, values, "py")
    assert argv == [] and why.startswith(says), why


def test_a_flagged_text_value_may_start_with_a_dash():
    argv, why = si.build_argv(ENTRY, {"venue": "lse", "days": "-1"}, "py")
    assert why == "" and argv[2:4] == ["--days", "-1"]


def test_find_names_an_entry():
    config = cfg.from_dict({"scripts": {"run": [_entry()]}})
    assert si.find(config, "tool").name == "tool" and si.find(config, "nope") is None


# --- by hand ----------------------------------------------------------------------------


def test_the_index_says_what_each_does_and_how_it_runs():
    config = cfg.Config(scripts=cfg.ScriptsConfig(run=(ENTRY,)))
    assert si.index_lines(config) == [
        "backfill: x",
        "    {python} scripts/backfill.py [--days <days>] <venue> {nyse|lse} [--dry-run] [<note>]",
    ]
    assert si.index_lines(cfg.Config())[0].startswith("scripts: none listed")


def test_by_hand_it_lists_or_says_what_is_owed(tmp_path, capsys):
    assert si.main([], root=tmp_path) == 0
    assert capsys.readouterr().out == "scripts: ok\n"
    _write(tmp_path, "scripts/tool.py")
    (tmp_path / ".devkit.toml").write_text("[scripts]\nenabled = true\n", encoding="utf-8")
    assert si.main([], root=tmp_path) == 1
    assert "scripts/tool.py: not runnable" in capsys.readouterr().out
    assert si.main(["list"], root=tmp_path) == 0
    assert capsys.readouterr().out.startswith("scripts: none listed")
