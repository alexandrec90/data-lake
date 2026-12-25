"""Every place that pins the Python runtime names the same one.

No updater moves these, so they drift apart by hand: the workflows ran 3.11 while
``.python-version`` built each checkout's ``.venv`` on 3.12, and CI tested an interpreter
nobody developed on. ``requires-python``, ruff's target and mypy's ``python_version`` are
floors, not pins, and are left out on purpose.
"""

import pathlib
import re
import tomllib

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW_PIN = re.compile(r"""^\s*python-version:\s*["']?(\d[\d.]*)["']?\s*$""", re.MULTILINE)


def workflow_pins() -> dict[str, set[str]]:
    """Each workflow that spells a version out, with every version it spells."""
    found = {
        path.name: set(WORKFLOW_PIN.findall(path.read_text(encoding="utf-8")))
        for path in (ROOT / ".github" / "workflows").glob("*.yml")
    }
    return {name: pins for name, pins in found.items() if pins}


def test_every_runtime_pin_agrees_with_python_version() -> None:
    pin = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    manifest = tomllib.loads((ROOT / ".devkit.toml").read_text(encoding="utf-8"))
    assert manifest["python"]["version"] == pin
    workflows = workflow_pins()
    assert {name: pins for name, pins in workflows.items() if pins != {pin}} == {}


def test_the_workflow_pins_are_read_at_all() -> None:
    """A pattern that matched nothing would pass the agreement test vacuously."""
    assert {"pr-gate.yml", "nightly.yml"} <= workflow_pins().keys()
