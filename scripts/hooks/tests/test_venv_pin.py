"""`venv_pin.py`: a checkout's `.venv` follows a Python pin that moved. Vendored with it."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import load_module

venv_pin = load_module("scripts/hooks/venv_pin.py")


def _built(checkout: Path, version: str) -> None:
    scripts = checkout / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_text(version, encoding="utf-8")
    config = f"home = C:/python\nversion_info = {version}\n"
    (checkout / ".venv" / "pyvenv.cfg").write_text(config, encoding="utf-8")


@pytest.fixture
def pin(tmp_path):
    """Pins the checkout's `[python] version` at 3.14, or at what it is called with."""

    def set_to(version: str) -> None:
        manifest = f'[python]\nversion = "{version}"\n'
        (tmp_path / ".devkit.toml").write_text(manifest, encoding="utf-8")

    set_to("3.14")
    return set_to


def test_the_version_is_read_as_either_builder_writes_it(tmp_path):
    assert venv_pin.venv_version(tmp_path) == ""
    config = tmp_path / ".venv" / "pyvenv.cfg"
    config.parent.mkdir()
    config.write_text("home = x\nversion = 3.12.7\n", encoding="utf-8")
    assert venv_pin.venv_version(tmp_path) == "3.12.7"
    config.write_text("home = x\nversion_info = 3.14\n", encoding="utf-8")
    assert venv_pin.venv_version(tmp_path) == "3.14"
    config.write_text("home = x\n", encoding="utf-8")
    assert venv_pin.venv_version(tmp_path) == ""


@pytest.mark.parametrize(
    ("running", "pinned", "same"),
    [
        ("3.12", "3.12", True),
        ("3.12.7", "3.12", True),
        ("3.12", "3.12.7", True),
        ("3.12.6", "3.12.7", False),
        ("3.1", "3.14", False),
        ("3.12", "3.14", False),
    ],
)
def test_two_versions_agree_as_far_as_both_say(running, pinned, same):
    assert venv_pin.same_python(running, pinned) is same


def test_an_unpinned_project_or_an_absent_venv_has_not_moved(tmp_path, pin):
    assert venv_pin.moved(tmp_path) == ("", "")
    _built(tmp_path, "3.12")
    assert venv_pin.moved(tmp_path) == ("3.12", "3.14")
    pin("")
    assert venv_pin.moved(tmp_path) == ("", "")


def test_a_venv_on_its_pin_is_never_touched(tmp_path, pin):
    _built(tmp_path, "3.14")
    assert venv_pin.rebuild(tmp_path, lambda: pytest.fail("provisioned")) == ""


def test_a_venv_behind_its_pin_is_out_of_the_way_when_the_new_one_is_built(tmp_path, pin):
    _built(tmp_path, "3.12")

    def provision() -> str:
        assert not (tmp_path / ".venv").exists()
        _built(tmp_path, "3.14")
        return ""

    assert venv_pin.rebuild(tmp_path, provision) == ""
    assert venv_pin.venv_version(tmp_path) == "3.14"
    assert not (tmp_path / venv_pin.ASIDE).exists()


def test_a_failed_rebuild_puts_the_old_venv_back(tmp_path, pin):
    _built(tmp_path, "3.12")

    def provision() -> str:
        (tmp_path / ".venv").mkdir()  # what a sync that died partway leaves
        return "uv: no network"

    assert venv_pin.rebuild(tmp_path, provision) == "uv: no network"
    assert venv_pin.venv_version(tmp_path) == "3.12"
    assert (tmp_path / ".venv" / "Scripts" / "python.exe").is_file()


def test_a_provision_that_built_nothing_is_a_failure(tmp_path, pin):
    _built(tmp_path, "3.12")
    assert venv_pin.rebuild(tmp_path, lambda: "") == "provisioning built no .venv"
    assert venv_pin.venv_version(tmp_path) == "3.12"


def test_a_rebuild_on_the_wrong_python_says_so(tmp_path, pin):
    _built(tmp_path, "3.12")

    def provision() -> str:
        _built(tmp_path, "3.13")
        return ""

    assert "on Python 3.13, not the pinned 3.14" in venv_pin.rebuild(tmp_path, provision)


@pytest.mark.parametrize("held_by", ["interpreter", "open file"])
def test_a_venv_in_use_is_left_where_it_is(tmp_path, pin, monkeypatch, held_by):
    _built(tmp_path, "3.12")
    if held_by == "interpreter":
        monkeypatch.setattr(venv_pin, "in_use", lambda _venv: True)
    else:

        def refused(_source, _target):
            raise PermissionError(13, "Access is denied")

        monkeypatch.setattr(venv_pin.os, "rename", refused)
    why = venv_pin.rebuild(tmp_path, lambda: pytest.fail("provisioned"))
    assert why == f"{venv_pin.IN_USE} (3.12 to 3.14)"
    assert venv_pin.venv_version(tmp_path) == "3.12"


def test_a_venv_nothing_runs_from_is_not_in_use(tmp_path):
    _built(tmp_path, "3.12")
    assert not venv_pin.in_use(tmp_path / ".venv")


def test_an_interpreter_that_cannot_be_opened_for_writing_is_in_use(tmp_path):
    (tmp_path / ".venv" / "Scripts" / "python.exe").mkdir(parents=True)  # refuses every open
    assert venv_pin.in_use(tmp_path / ".venv")


def test_a_leftover_windows_will_not_delete_does_not_stop_the_next_rebuild(
    tmp_path, pin, monkeypatch
):
    _built(tmp_path, "3.12")
    (tmp_path / venv_pin.ASIDE).mkdir(parents=True)
    monkeypatch.setattr(venv_pin, "_delete", lambda _path: None)

    def provision() -> str:
        _built(tmp_path, "3.14")
        return ""

    assert venv_pin.rebuild(tmp_path, provision) == ""
    assert venv_pin.venv_version(tmp_path) == "3.14"
    assert (tmp_path / "logs" / "replaced-venv-2" / "pyvenv.cfg").is_file()
