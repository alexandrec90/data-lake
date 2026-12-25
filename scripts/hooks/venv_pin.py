#!/usr/bin/env python3
"""Rebuild a tree's `.venv` once `[python] version` has moved past it.

A pin that moves changes nothing already installed: the `.venv` a tree was given stays on
the old Python. So the local e2e tier was red on the interpreter alone, with nothing in
the project for its fixer to change (cecc8ec0), and `run-tests.py` was the reverse, green
on the very Python the change had left (95794d50). `e2e-pass.py` in devkit and
`toolchain.rerun_in_venv` in every project both rebuild through here.

**The old `.venv` is moved aside whole, never synced over.** `uv sync --python` deletes
the old environment in place, and on Windows it stops at the first file a running program
holds, which leaves neither the old one nor the new. A rename happens or it does not, and
what was moved goes back when the new one cannot be built.

**One that a program is running from is left alone** (`IN_USE`): that program would import
the new Python's packages into the old interpreter.

Stdlib only, like `toolchain.py`: it runs under whatever interpreter started the runner.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_config

VENV_DIR = ".venv"
# In `logs/`, which every project ignores, and on the checkout's own drive.
ASIDE = Path("logs") / "replaced-venv"
# The state of this PC, which no change to the project can move.
IN_USE = "a program is running from the checkout's .venv, which its Python pin has moved past"

_VERSION = re.compile(r"^version(?:_info)?\s*=\s*(\d+(?:\.\d+)*)", re.M)


def venv_version(checkout: Path) -> str:
    """The version `checkout`'s `.venv` was built on, as its builder wrote it, or ""."""
    try:
        text = (checkout / VENV_DIR / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    found = _VERSION.search(text)
    return found[1] if found else ""


def same_python(running: str, pin: str) -> bool:
    """Whether the two agree as far as both say: uv records `3.12` for a `3.12.7` pin."""
    return all(a == b for a, b in zip(running.split("."), pin.split("."), strict=False))


def moved(checkout: Path) -> tuple[str, str]:
    """`(running, pin)` when the `.venv` is on another Python than the pin, else two "".
    An unpinned project, or a `.venv` that does not say its version, has not moved."""
    pin = harness_config.load(checkout).python.version
    running = venv_version(checkout)
    if not pin or not running or same_python(running, pin):
        return "", ""
    return running, pin


def in_use(venv: Path) -> bool:
    """Whether an interpreter of `venv` is running: Windows refuses to open a running
    program for writing. Nothing is written, and elsewhere nothing matches the glob."""
    for python in venv.glob("Scripts/python*.exe"):
        try:
            with python.open("r+b"):
                pass
        except OSError:
            return True
    return False


def _delete(path: Path) -> None:
    """`path` gone, or as much of it as Windows lets go; the next rebuild tries again.
    The prefix turns MAX_PATH off, which a venv's nesting reaches."""
    prefix = "\\\\?\\" if os.name == "nt" else ""
    shutil.rmtree(prefix + os.path.abspath(path), ignore_errors=True)


def _free_aside(checkout: Path) -> Path:
    """Where to move the old `.venv`: `ASIDE`, or it numbered while an earlier one holds a
    file Windows would not let go. Deletes what it can of the earlier ones first."""
    first = checkout / ASIDE
    first.parent.mkdir(exist_ok=True)
    for old in first.parent.glob(f"{first.name}*"):
        _delete(old)
    names = itertools.chain([first], (first.with_name(f"{first.name}-{n}") for n in range(2, 99)))
    return next((path for path in names if not path.exists()), first)


def rebuild(checkout: Path, provision: Callable[[], str]) -> str:
    """ "" once `checkout`'s `.venv` is on its pin, or already was; else why not, with the
    old `.venv` back in place. `provision` builds one where there is none, and answers ""
    or why it could not."""
    running, pin = moved(checkout)
    if not pin:
        return ""
    venv = checkout / VENV_DIR
    if in_use(venv):
        return f"{IN_USE} ({running} to {pin})"
    aside = _free_aside(checkout)
    try:
        os.rename(venv, aside)
    except PermissionError:
        # Windows' answer when a file inside is open, a loaded `.pyd` for one.
        return f"{IN_USE} ({running} to {pin})"
    except OSError as error:
        return f"could not move the .venv aside: {error}"
    # stderr: a runner's stdout is its caller's to parse.
    line = f"  {checkout.name}: rebuilding .venv on Python {pin}, from {running}"
    print(line, file=sys.stderr, flush=True)
    why = provision()
    if not why and not venv.exists():
        why = "provisioning built no .venv"
    if why:
        _delete(venv)
        try:
            os.rename(aside, venv)
        except OSError as error:
            why = f"{why}; and the old .venv is still at {aside}: {error}"
        return why
    _delete(aside)
    built = venv_version(checkout)
    if built and not same_python(built, pin):
        return f"provisioning rebuilt the .venv on Python {built}, not the pinned {pin}"
    return ""
