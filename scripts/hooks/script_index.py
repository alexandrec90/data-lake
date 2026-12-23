#!/usr/bin/env python3
"""Every script a project keeps can be run from its dashboard, or says why it cannot.

A script only a terminal can reach is a script its owner forgets exists, and an agent
then spends a session rediscovering it. So a project lists its scripts in `.devkit.toml`,
and devkit's dashboard gateway serves a page on the project's dashboard port,
`/.devkit-gateway/scripts`, that runs any of them with a button, its inputs drawn as
fields. That list is also the index an agent reads instead of searching `scripts/`
(`python scripts/hooks/script_index.py list`).

    [scripts]
    enabled = true

    [[scripts.run]]
    name = "backfill"
    description = "Re-ingest a date range from the vendor API"
    command = ["{python}", "scripts/backfill.py"]
    args = [
      { name = "days", kind = "text", flag = "--days", default = "7" },
      { name = "venue", kind = "choice", choices = ["nyse", "lse"], required = true },
      { name = "dry-run", kind = "flag", flag = "--dry-run" },
    ]

    [scripts.exempt]
    "scripts/bootstrap.ps1" = "provisions the interpreter, so it runs before any dashboard"

**The check** (`problems`): with `[scripts] enabled`, each entry point under `dirs` --
a `.py` with a top-level `if __name__ == "__main__":`, or a shell script -- is named by
some `run` entry's command, matched by an `exempt` glob, or vendored from devkit (devkit
lists its own). An exemption with no reason, one that matches nothing, and an entry the
page could not draw or run are problems too. The vendored `test_script_index.py`
asserts there are none, so a new ad hoc script turns the project's own suite red until
it is listed or its exemption is written down. devkit's adoption of a release turns the
switch on in every project whose dashboard devkit's gateway serves.

**The argv** (`build_argv`): what one run executes, from an entry and the values a
person entered. Only declared inputs are accepted, a choice must be one of its
`choices`, and a positional text value may not start with `-`, so a field cannot become
an option the script never offered. `{python}` is the gateway's console interpreter, as
in `devkit.dashboards`; a script that needs the project's environment says
`["uv", "run", "python", ...]`.

    python scripts/hooks/script_index.py        # what this project owes
    python scripts/hooks/script_index.py list   # every runnable script, for an agent

Stdlib only, like every file beside it. Tested in `scripts/hooks/tests/test_script_index.py`.
"""

from __future__ import annotations

import ast
import fnmatch
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_config

REPO_ROOT = Path(__file__).resolve().parents[2]

PYTHON_SLOT = "{python}"
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KINDS = ("text", "choice", "flag")
SHELL_SUFFIXES = frozenset({".sh", ".ps1", ".bat", ".cmd"})
SKIP_DIRS = frozenset({"node_modules", ".venv", ".git", "__pycache__", "tests"})
# The most a text field may carry, and the characters it may not: a value is one argv
# word, never a second line of anything.
MAX_VALUE = 500
FORBIDDEN = frozenset("\0\r\n")
TRUE_WORDS = frozenset({"1", "true", "on", "yes"})

# Scripts devkit's own jobs run in every project, each by its contract
# (`.claude/rules/local-e2e.md`, `.claude/rules/engineering.md`). A project may still
# list one; it need not.
RUN_BY_DEVKIT = {
    "scripts/e2e.py": "devkit's local end-to-end job runs it",
    "scripts/deploy.py": "devkit's local job runs it after every merge",
    "scripts/health.py": "devkit's local job runs it after every deploy",
    "scripts/run-tests.py": "devkit's medium tier runs it",
    "scripts/lint-all.py": "CI and the fix pass run it",
}


# --- what is there --------------------------------------------------------------------


def has_main_guard(source: str) -> bool:
    """Whether a module runs something as a script: a top-level `__name__` test."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in tree.body:
        if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
            continue
        sides = [node.test.left, *node.test.comparators]
        if any(isinstance(side, ast.Name) and side.id == "__name__" for side in sides):
            return True
    return False


def _is_entry_point(path: Path) -> bool:
    if path.suffix in SHELL_SUFFIXES:
        return True
    if path.suffix != ".py" or path.name == "conftest.py" or path.name.startswith("test_"):
        return False
    try:
        return has_main_guard(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return False


def _manifest_literal(tree: ast.Module, name: str) -> object:
    """The module-level literal bound to `name`, plain or annotated; `None` if absent
    or not a literal."""
    for node in tree.body:
        one: list[ast.expr] = [node.target] if isinstance(node, ast.AnnAssign) else []
        targets = node.targets if isinstance(node, ast.Assign) else one
        value = getattr(node, "value", None)
        if value is None or not any(isinstance(t, ast.Name) and t.id == name for t in targets):
            continue
        try:
            return ast.literal_eval(value)
        except ValueError:
            return None
    return None


def vendored(root: Path) -> frozenset[str]:
    """Every path devkit vendors into the project at `root`, by its `devkit_manifest.py`.

    Read off the source as literals, the way `structure_check` reads them, never
    executed: a project's copy is not code this listing should run. Empty where the
    file is missing, does not parse or binds no literal: nothing is excused then."""
    path = root / "scripts" / "devkit_manifest.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return frozenset()
    manifest = _manifest_literal(tree, "MANIFEST")
    gated = _manifest_literal(tree, "GATED_MANIFEST")
    paths = set(manifest) if isinstance(manifest, (list, tuple)) else set()
    if isinstance(gated, dict):
        for group in gated.values():
            if isinstance(group, (list, tuple)):
                paths.update(group)
    return frozenset(str(p) for p in paths)


def entry_points(root: Path, cfg: harness_config.Config) -> list[str]:
    """The project's own scripts under `[scripts] dirs`, repo-relative, sorted."""
    own_devkit = vendored(root)
    found: set[str] = set()
    for folder in cfg.scripts.dirs:
        base = root / folder
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            relative = path.relative_to(root).as_posix()
            if SKIP_DIRS.intersection(path.relative_to(base).parts) or relative in own_devkit:
                continue
            if path.is_file() and _is_entry_point(path):
                found.add(relative)
    return sorted(found)


# --- what the manifest says -----------------------------------------------------------


def _clean(part: str) -> str:
    text = part.replace("\\", "/")
    return text[2:] if text.startswith("./") else text


def covered(cfg: harness_config.Config) -> set[str]:
    """Every path some entry's command names."""
    return {_clean(part) for entry in cfg.scripts.run for part in entry.command}


def exemption(path: str, cfg: harness_config.Config) -> str:
    """The reason `path` need not be listed, "" when there is none."""
    for pattern, reason in cfg.scripts.exempt.items():
        if fnmatch.fnmatchcase(path, pattern):
            return reason
    return RUN_BY_DEVKIT.get(path, "")


def _arg_problems(entry: harness_config.ScriptEntry) -> list[str]:
    said: list[str] = []
    seen: set[str] = set()
    for arg in entry.args:
        where = f"[[scripts.run]] {entry.name!r} input {arg.name!r}"
        if not NAME.match(arg.name) or arg.name in seen:
            said.append(f"{where}: a name must be unique, lowercase, digits, - and _")
        seen.add(arg.name)
        if arg.kind not in KINDS:
            said.append(f"{where}: kind must be one of {', '.join(KINDS)}")
        if arg.kind == "choice" and not arg.choices:
            said.append(f"{where}: a choice needs its `choices`")
        if arg.kind == "choice" and arg.default and arg.default not in arg.choices:
            said.append(f"{where}: its default is not one of its choices")
        if arg.kind == "flag" and not arg.flag:
            said.append(f"{where}: a flag needs the `flag` it adds")
        if arg.flag and not arg.flag.startswith("-"):
            said.append(f"{where}: `flag` must start with -")
    return said


def _missing_paths(root: Path, entry: harness_config.ScriptEntry, dirs: Iterable[str]) -> list[str]:
    prefixes = tuple(d.rstrip("/") + "/" for d in dirs)
    named = [_clean(p) for p in entry.command if _clean(p).startswith(prefixes)]
    return [
        f"[[scripts.run]] {entry.name!r}: its command names {path}, which does not exist"
        for path in named
        if not (root / path).exists()
    ]


def entry_problems(root: Path, cfg: harness_config.Config) -> list[str]:
    """What is wrong with the listed entries, whatever the switch says: the gateway
    serves whatever is listed."""
    said: list[str] = []
    seen: set[str] = set()
    for entry in cfg.scripts.run:
        if not NAME.match(entry.name) or entry.name in seen:
            said.append(
                f"[[scripts.run]] {entry.name!r}: a name must be unique, lowercase, digits, - and _"
            )
        seen.add(entry.name)
        if not entry.description.strip():
            said.append(f"[[scripts.run]] {entry.name!r}: give it a one-line `description`")
        if not entry.command:
            said.append(f"[[scripts.run]] {entry.name!r}: `command` must be a list of strings")
        said += _missing_paths(root, entry, cfg.scripts.dirs)
        said += _arg_problems(entry)
    return said


def coverage_problems(root: Path, cfg: harness_config.Config) -> list[str]:
    """Each script nobody can run from the dashboard, and each exemption that says
    nothing. Empty while the switch is off."""
    if not cfg.scripts.enabled:
        return []
    scripts = entry_points(root, cfg)
    listed = covered(cfg)
    said = [
        f"{path}: not runnable from the dashboard: add a [[scripts.run]] entry whose "
        "command names it to .devkit.toml, or its reason under [scripts.exempt]"
        for path in scripts
        if path not in listed and not exemption(path, cfg)
    ]
    for pattern, reason in cfg.scripts.exempt.items():
        if not reason.strip():
            said.append(f"[scripts.exempt] {pattern!r}: an exemption names its reason")
        if not any(fnmatch.fnmatchcase(path, pattern) for path in scripts):
            said.append(f"[scripts.exempt] {pattern!r}: matches no script; delete it")
    return said


def problems(root: Path, cfg: harness_config.Config) -> list[str]:
    """Everything the vendored test fails on, one line each."""
    return entry_problems(root, cfg) + coverage_problems(root, cfg)


# --- one run --------------------------------------------------------------------------


def _value(arg: harness_config.ScriptArg, values: Mapping[str, object]) -> str:
    raw = values.get(arg.name)
    if raw is None:
        return arg.default
    if isinstance(raw, bool):
        return "true" if raw else ""
    return str(raw).strip()


def _words(arg: harness_config.ScriptArg, value: str) -> tuple[list[str], str]:
    """The argv words one input adds, or why its value is refused."""
    if arg.kind == "flag":
        return ([arg.flag] if value.lower() in TRUE_WORDS else []), ""
    if not value:
        return [], (f"{arg.name} is required" if arg.required else "")
    if arg.kind == "choice" and value not in arg.choices:
        return [], f"{arg.name} must be one of {', '.join(arg.choices)}"
    if len(value) > MAX_VALUE or FORBIDDEN.intersection(value):
        return [], f"{arg.name} must be one line of at most {MAX_VALUE} characters"
    if not arg.flag and value.startswith("-"):
        return [], f"{arg.name} may not start with -"
    return ([arg.flag, value] if arg.flag else [value]), ""


def build_argv(
    entry: harness_config.ScriptEntry, values: Mapping[str, object], python: str
) -> tuple[list[str], str]:
    """`(argv, "")` for one run of `entry` with `values`, or `([], why not)`."""
    declared = {arg.name for arg in entry.args}
    unknown = sorted(set(values) - declared)
    if unknown:
        return [], f"{entry.name} takes no input named {', '.join(unknown)}"
    argv = [part.replace(PYTHON_SLOT, python) for part in entry.command]
    for arg in entry.args:
        words, why = _words(arg, _value(arg, values))
        if why:
            return [], why
        argv += words
    return argv, ""


def find(cfg: harness_config.Config, name: str) -> harness_config.ScriptEntry | None:
    return next((entry for entry in cfg.scripts.run if entry.name == name), None)


# --- by hand ----------------------------------------------------------------------------


def _usage(entry: harness_config.ScriptEntry) -> str:
    inputs = []
    for arg in entry.args:
        shown = arg.flag or f"<{arg.name}>"
        if arg.kind == "choice":
            shown += " {" + "|".join(arg.choices) + "}"
        elif arg.kind == "text" and arg.flag:
            shown += f" <{arg.name}>"
        inputs.append(shown if arg.required else f"[{shown}]")
    return " ".join([*entry.command, *inputs])


def index_lines(cfg: harness_config.Config) -> list[str]:
    """Every runnable script, two lines each: what it does, and how it is run."""
    if not cfg.scripts.run:
        return ["scripts: none listed under [[scripts.run]] in .devkit.toml"]
    lines: list[str] = []
    for entry in cfg.scripts.run:
        lines += [f"{entry.name}: {entry.description}", f"    {_usage(entry)}"]
    return lines


def main(argv: list[str] | None = None, root: Path = REPO_ROOT) -> int:
    """`list` prints the index; with no argument, what this project owes, 0 or 1."""
    words = sys.argv[1:] if argv is None else argv
    cfg = harness_config.load(root)
    if words[:1] == ["list"]:
        print("\n".join(index_lines(cfg)))
        return 0
    found = problems(root, cfg)
    print("\n".join(found) if found else "scripts: ok")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
