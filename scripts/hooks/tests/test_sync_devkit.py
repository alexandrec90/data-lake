"""Unit tests for scripts/sync-devkit.py (harness vendoring + drift check)."""

import ast
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import REPO_ROOT, load_module

sh = load_module("scripts/sync-devkit.py")

# This project's own tiers, for the claims whose answer depends on them. Loaded against
# `REPO_ROOT` the same way `stop.py` and `structure_check.py` do it, so a test running in
# a consumer reads that consumer's `.devkit.toml` and not a default.
CFG = load_module("scripts/hooks/harness_config.py").load(REPO_ROOT)

# The settings tier the pull drives. Loaded here rather than off `sh`, because
# `sync-devkit.py` imports it on use and deliberately holds no reference: a project's
# first pull runs that script before this file exists. Its own contract is covered in
# `test_project_settings.py`; what is checked from here is the pull and the check
# reaching it with this module's retired list.
ps = load_module("scripts/project_settings.py")


def test_resolve_src_prefers_arg_then_env():
    assert sh.resolve_src("/a/b", {sh.SRC_ENV: "/c"}) == Path("/a/b").expanduser().resolve()
    assert sh.resolve_src(None, {sh.SRC_ENV: "/c"}) == Path("/c").expanduser().resolve()
    assert sh.resolve_src(None, {}) is None


def _seed(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


# --- the pin: the third thing an upgrade has to move ------------------------
# Files, DEVKIT_VERSION and the .pre-commit-config.yaml `rev:` describe one
# upstream revision. When only two of them move, the commit-time gate compares
# against the revision the pin names and reports every file added upstream since
# as drift -- a diagnosis that points at the files and never at the pin.

CONFIG = f"""\
repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v5.0.0
    hooks:
      - id: check-yaml
  # A tag, never a branch -- one bad upstream commit must not redden this repo.
  - repo: {sh.DEVKIT_REPO}
    rev: v0.5.2 # keep in step with DEVKIT_VERSION
    hooks:
      - id: devkit-drift
"""


def test_the_pin_moves_to_the_pulled_tag():
    updated, previous = sh.bump_pin(CONFIG, "v0.5.3")
    assert previous == "v0.5.2"
    assert "rev: v0.5.3" in updated


def test_bumping_the_pin_leaves_other_repos_alone():
    """Only devkit's pin moves. Retargeting a third-party hook to a devkit tag
    would break the hook and be invisible until the next commit."""
    updated, _ = sh.bump_pin(CONFIG, "v0.5.3")
    assert "rev: v5.0.0" in updated
    assert updated.count("v0.5.3") == 1


def test_the_rationale_comment_survives_the_bump():
    # The comment is why the pin is a tag at all; a rewrite that drops it deletes
    # the reasoning and invites someone to point it at a branch.
    updated, _ = sh.bump_pin(CONFIG, "v0.5.3")
    assert "rev: v0.5.3 # keep in step with DEVKIT_VERSION" in updated
    assert "must not redden this repo" in updated


def test_a_project_without_a_devkit_pin_is_not_an_error():
    text = "repos:\n  - repo: https://example.com/other\n    rev: v1\n"
    updated, previous = sh.bump_pin(text, "v0.5.3")
    assert previous is None
    assert updated == text


GATE = f"""\
jobs:
  harness:
    steps:
      - uses: actions/checkout@v7
      - name: Check out the shared harness repo
        uses: actions/checkout@v7
        with:
          repository: {sh.DEVKIT_SLUG}
          ref: v0.5.2 # bump with the --pull it corresponds to
          path: .devkit-src
      - name: Check out a vendor fixture
        uses: actions/checkout@v7
        with:
          repository: someone/else
          ref: v1.2.3
"""


def test_the_gate_ref_moves_to_the_pulled_tag():
    updated, previous = sh.bump_gate_ref(GATE, "v0.5.3")
    assert previous == "v0.5.2"
    assert "ref: v0.5.3 # bump with the --pull it corresponds to" in updated


def test_only_devkits_checkout_step_is_retargeted():
    """A workflow checks out several repos. Retargeting the wrong one points a
    third-party checkout at a devkit tag, and CI fails somewhere unrelated."""
    updated, _ = sh.bump_gate_ref(GATE, "v0.5.3")
    assert "ref: v1.2.3" in updated
    assert updated.count("v0.5.3") == 1


def test_a_workflow_without_a_devkit_checkout_is_not_an_error():
    updated, previous = sh.bump_gate_ref("jobs:\n  x:\n    steps: []\n", "v0.5.3")
    assert previous is None
    assert "v0.5.3" not in updated


def test_pull_moves_both_consumer_pins(tmp_path, monkeypatch):
    """RELEASING.md: the `rev:` and the gate's `ref:` are two separate pins and both
    have to land in the same change as the files. Moving one is a half-upgrade."""
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    _seed(repo, sh.PR_GATE_FILE, GATE)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert sh.read_pin((repo / sh.PRECOMMIT_FILE).read_text()) == "v0.5.3"
    assert "ref: v0.5.3" in (repo / sh.PR_GATE_FILE).read_text()


PR_GATE = """\
name: PR Gate

on:
  push:
    branches: [main]
  pull_request:
  # Re-runnable by hand.
  workflow_dispatch:

jobs:
  lint:
    name: Lint
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
        if: always()

  e2e:
    name: E2E
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
"""


LINT_GATED = f"  lint:\n    if: {sh.PR_GATE_RUNS_IF}\n    name: Lint\n"


def test_a_gate_runs_on_a_pr_only_when_the_pr_waits_for_one():
    """A direct project's PR merges as it opens; its gate ran anyway, and was cancelled at
    the merge, holding the account's runners from the default branch's verdict."""
    updated, notes = sh.gate_pr_runs(PR_GATE)
    assert f"  pull_request:\n    {sh.PR_GATE_EVENT_TYPES}\n  # Re-runnable" in updated
    assert LINT_GATED in updated
    assert "    name: E2E\n    if: github.event_name == 'push'\n" in updated
    assert "      - run: echo lint\n        if: always()\n" in updated, "a step's if is not a job's"
    assert notes == ["job `e2e` keeps its own `if:`, so it still runs on every PR"]


def test_the_condition_is_a_valid_unquoted_yaml_value():
    """#849 wrote `'hold: yes'` into it: YAML ends an unquoted value at `: `, so GitHub
    rejected every gate carrying it, and the default branch's run had no jobs."""
    for breaker in sh.PLAIN_SCALAR_BREAKERS:
        assert breaker not in sh.PR_GATE_RUNS_IF, breaker
    assert not sh.PR_GATE_RUNS_IF.endswith(":")


def test_the_rewrite_is_idempotent():
    once, _ = sh.gate_pr_runs(PR_GATE)
    twice, _ = sh.gate_pr_runs(once)
    assert twice == once


def test_a_pull_request_trigger_with_settings_of_its_own_is_left_alone():
    """Its events may not include `labeled`, and a job gated on a label whose event never
    arrives leaves a money PR with no gate at all."""
    text = PR_GATE.replace("  pull_request:\n", "  pull_request:\n    branches: [main]\n")
    updated, notes = sh.gate_pr_runs(text)
    assert updated == text
    assert notes == ["its `pull_request:` trigger has settings of its own: left as it is"]


@pytest.mark.parametrize(
    "text", ["on: [push, pull_request]\njobs:\n  a:\n    runs-on: x\n", "on:\n  push:\n"]
)
def test_a_gate_with_no_bare_pull_request_trigger_is_left_alone(text):
    updated, notes = sh.gate_pr_runs(text)
    assert updated == text
    assert notes == ["no bare `pull_request:` trigger under `on:`: left as it is"]


def test_a_last_line_with_no_newline_still_gets_its_if():
    updated, _ = sh.gate_pr_runs("on:\n  pull_request:\njobs:\n  a:")
    assert updated.endswith(f"jobs:\n  a:\n    if: {sh.PR_GATE_RUNS_IF}\n")


def test_pull_wires_the_gate_to_run_on_a_pr_only_when_it_waits(tmp_path, monkeypatch, capsys):
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    _seed(repo, sh.PR_GATE_FILE, PR_GATE)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert LINT_GATED in (repo / sh.PR_GATE_FILE).read_text(encoding="utf-8")
    assert "keeps its own `if:`" in capsys.readouterr().out


def test_a_project_with_no_pr_gate_still_pulls(tmp_path, monkeypatch):
    # Not every consumer has a PR gate; its absence is not a failure.
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert not (repo / sh.PR_GATE_FILE).exists()


def test_the_pin_is_read_back_without_its_comment():
    assert sh.read_pin(CONFIG) == "v0.5.2"


def _receipt(root: Path, tag: str = "") -> None:
    sh.write_receipt(root, (), tag=tag)


def test_a_stale_pin_is_detected_from_the_project_alone(tmp_path):
    """No network, no source checkout: both inputs are committed in the project."""
    _seed(tmp_path, sh.PRECOMMIT_FILE, CONFIG)
    _receipt(tmp_path, "v0.5.3")
    assert sh.stale_pin(tmp_path) == ("v0.5.2", "v0.5.3")


def test_a_matching_pin_and_vendored_tag_is_not_stale(tmp_path):
    _seed(tmp_path, sh.PRECOMMIT_FILE, CONFIG)
    _receipt(tmp_path, "v0.5.2")
    assert sh.stale_pin(tmp_path) is None


def test_the_sha_stamp_is_never_what_the_pin_is_compared_against(tmp_path):
    """DEVKIT_VERSION holds a SHA by contract, and a SHA never equals a tag, so
    comparing against it would report every project stale forever. Regression for
    the stamp a consumer had to correct by hand."""
    _seed(tmp_path, sh.PRECOMMIT_FILE, CONFIG)
    _seed(tmp_path, sh.VERSION_FILE, "9d95e44\n")
    _receipt(tmp_path, "v0.5.2")
    assert sh.stale_pin(tmp_path) is None


def test_an_unrecorded_tag_reads_as_cannot_tell_not_stale(tmp_path):
    """A pull from before the receipt carried a tag, or an --allow-untagged one.
    A check that cried wolf on every un-upgraded project would be ignored."""
    _seed(tmp_path, sh.PRECOMMIT_FILE, CONFIG)
    _receipt(tmp_path, "")
    assert sh.stale_pin(tmp_path) is None


def test_a_project_missing_either_input_is_not_stale(tmp_path):
    # Pre-adoption, or a project that does not use the published hooks.
    assert sh.stale_pin(tmp_path) is None
    _seed(tmp_path, sh.PRECOMMIT_FILE, CONFIG)
    assert sh.stale_pin(tmp_path) is None


def test_classify_partitions_ok_drift_missing(tmp_path):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    manifest = ("scripts/a.py", "scripts/b.py", "scripts/c.py")
    _seed(src, "scripts/a.py", "same")
    _seed(repo, "scripts/a.py", "same")  # ok
    _seed(src, "scripts/b.py", "upstream")
    _seed(repo, "scripts/b.py", "local-edit")  # drift
    _seed(repo, "scripts/c.py", "only-here")  # missing in src

    drifted, missing, ok = sh.classify(src, repo, manifest)
    assert ok == ["scripts/a.py"]
    assert drifted == ["scripts/b.py"]
    assert missing == ["scripts/c.py"]


# --- the two guards on --pull ------------------------------------------------


def _git(root: Path, *args: str):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def _repo(root: Path, tag: str = "", files: dict[str, str] | None = None) -> Path:
    """A one-commit git repo, optionally tagged. Real git: `describe --exact-match`
    and `status --porcelain` are the behaviours under test, and a fake would only
    assert that the fake works.

    `files` are committed, not left in the tree -- an uncommitted file would make
    the source dirty and trip the other guard, which is the bug this helper had on
    its first outing.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "f.txt").write_text("one")
    for rel, text in (files or {}).items():
        _seed(root, rel, text)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    if tag:
        _git(root, "tag", tag)
    return root


def test_a_tagged_clean_source_is_pullable(tmp_path):
    src = _repo(tmp_path / "src", tag="v9.9.9")
    assert sh.source_tag(src) == "v9.9.9"
    assert not sh.source_dirty(src)


def test_an_untagged_source_has_no_tag(tmp_path):
    assert sh.source_tag(_repo(tmp_path / "src")) is None


def test_uncommitted_changes_make_a_source_dirty(tmp_path):
    src = _repo(tmp_path / "src", tag="v9.9.9")
    (src / "f.txt").write_text("changed")
    assert sh.source_dirty(src)


def test_a_non_repo_is_neither_tagged_nor_dirty(tmp_path):
    # Not a git checkout at all: report nothing rather than crashing the gate.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert sh.source_tag(plain) is None
    assert not sh.source_dirty(plain)


def _flaky_git(monkeypatch, verb: str, failures: int) -> list[int]:
    """Real git, but the first `failures` calls of `verb` time out. The calls seen."""
    real, seen = subprocess.run, []

    def run(cmd, **kwargs):
        if verb in cmd:
            seen.append(1)
            if len(seen) <= failures:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 0)
        return real(cmd, **kwargs)

    monkeypatch.setattr(sh.subprocess, "run", run)
    monkeypatch.setattr(sh, "SOURCE_RETRY_DELAY", 0)
    return seen


def test_a_git_that_timed_out_once_does_not_make_a_source_untagged(tmp_path, monkeypatch):
    """73d0dec1: one of nine adoptions of v0.11.172 was refused as "HEAD is not tagged"
    from the very tree the other eight pulled from."""
    src = _repo(tmp_path / "src", tag="v9.9.9")
    seen = _flaky_git(monkeypatch, "tag", 1)
    assert sh.source_tag(src) == "v9.9.9"
    assert len(seen) == 2


@pytest.mark.parametrize("verb", ["tag", "status"])
def test_pull_refusal_says_git_failed_rather_than_guessing(tmp_path, monkeypatch, capsys, verb):
    """Neither guess is safe: no tag is a refusal about the wrong thing, and no changes
    is a dirty source waved through. No `--allow-` flag excuses an unread source."""
    src = _repo(tmp_path / "src", tag="v9.9.9")
    _flaky_git(monkeypatch, verb, sh.SOURCE_ATTEMPTS)
    assert sh.pull_refusal(src, allow_dirty=False, allow_untagged=False) == 2
    said = capsys.readouterr().err
    assert "could not read" in said and "timed out" in said
    assert "not tagged" not in said


def test_a_git_that_exits_non_zero_is_quoted(tmp_path, monkeypatch):
    refused = subprocess.CompletedProcess([], 128, "", "fatal: detected dubious ownership")
    monkeypatch.setattr(sh.subprocess, "run", lambda *_a, **_k: refused)
    monkeypatch.setattr(sh, "SOURCE_RETRY_DELAY", 0)
    with pytest.raises(sh.SourceUnreadable, match="dubious ownership"):
        sh.source_tag(tmp_path)


def test_pull_refuses_a_dirty_source_without_copying_anything(tmp_path, monkeypatch):
    """The refusal has to come before the copy: a half-upgraded project with a
    matching stamp is the state that cannot be diagnosed afterwards."""
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "upstream"})
    (src / "f.txt").write_text("now uncommitted")
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "old")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 2
    assert (repo / "scripts/hooks/x.py").read_text() == "old"
    assert not (repo / sh.VERSION_FILE).exists()


def test_pull_refuses_an_untagged_source(tmp_path, monkeypatch):
    src = _repo(tmp_path / "src", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 2
    assert not (repo / "scripts/hooks/x.py").exists()


def test_pull_stamps_the_tag_and_bumps_the_pin_together(tmp_path, monkeypatch):
    """The whole point: three things move as one, or the upgrade is half-done."""
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert (repo / "scripts/hooks/x.py").read_text() == "upstream"
    # The stamp is the SHA (its documented contract); the tag lands in the receipt.
    assert re.fullmatch(r"[0-9a-f]{7,40}", (repo / sh.VERSION_FILE).read_text().strip())
    assert sh.read_receipt_tag(repo) == "v0.5.3"
    assert "rev: v0.5.3" in (repo / sh.PRECOMMIT_FILE).read_text()
    assert sh.stale_pin(repo) is None


def test_an_allowed_dirty_pull_is_stamped_provisional(tmp_path, monkeypatch):
    """Marked so it can never be mistaken for a release -- and so `stale_pin`
    keeps reporting it until a real upgrade replaces it."""
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    (src / "f.txt").write_text("uncommitted")
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-dirty"]) == 0
    # No tag recorded: these files are at no release, so "cannot tell" is the
    # honest answer rather than naming one they did not come from.
    assert sh.read_receipt_tag(repo) == ""
    assert sh.stale_pin(repo) is None


def test_an_untagged_pull_leaves_the_pin_alone(tmp_path, monkeypatch):
    # There is no tag to move it to; pretending otherwise would pin a nonexistent rev.
    src = _repo(tmp_path / "src", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert sh.read_pin((repo / sh.PRECOMMIT_FILE).read_text()) == "v0.5.2"


def test_devkit_itself_has_nothing_to_compare_and_nothing_to_pull(tmp_path, capsys, monkeypatch):
    """A devkit worktree checked against the static checkout reported its own newer files
    as DRIFT and advised `--pull`, which would have reverted them: in devkit the vendored
    files are the source, and every other devkit checkout is only an older copy of it."""
    src = tmp_path / "static"
    (src / "scripts").mkdir(parents=True)
    repo = tmp_path / "tree"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "new-project.py").write_text("")
    (repo / "templates" / "core").mkdir(parents=True)
    monkeypatch.setenv(sh.SRC_ENV, str(src))
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    assert sh.main(["--check"]) == 0
    assert "devkit itself" in capsys.readouterr().out
    assert sh.main(["--pull"]) == 1
    assert sh.main(["--push"]) == 1
    assert not sh.devkit_itself(src), "a consumer ships neither the generator nor templates/"


def test_check_noop_when_src_unset_and_project_never_pulled(tmp_path, capsys, monkeypatch):
    """Pre-adoption: nothing is vendored, so there is nothing a skip could hide.

    REPO_ROOT is patched rather than left at the real one because this test ships into
    every consumer, and a consumer's repo root IS stamped -- reading it would make the
    two cases the same test in devkit and the opposite one downstream.
    """
    monkeypatch.delenv(sh.SRC_ENV, raising=False)
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)
    assert sh.main(["--check"]) == 0
    assert "skipping" in capsys.readouterr().out


def test_check_fails_when_src_unset_but_the_project_has_pulled(tmp_path, capsys, monkeypatch):
    """The trap: a stamped project has vendored files and this compared none of them.

    Exiting 0 here reports a gate that ran over nothing, which in a log is indistinguishable
    from a clean gate. The stamp is committed and `$DEVKIT_DIR` is a property of the
    machine, which is what lets this tell "not adopted yet" from "adopted, and this machine
    has no clone to check against" -- a second workstation, a fresh clone, or a CI job
    whose `env:` block was dropped.
    """
    monkeypatch.delenv(sh.SRC_ENV, raising=False)
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)
    (tmp_path / sh.VERSION_FILE).write_text("abc1234\n")

    assert sh.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "NOTHING WAS CHECKED" in out
    # Both remedies, because one of them works with no devkit clone on the machine.
    assert sh.SRC_ENV in out
    assert "devkit-drift" in out


def test_check_passes_when_in_sync(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _seed(repo, "scripts/x.py", "v1")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    assert sh.main(["--check", "--src", str(src)]) == 0


def test_check_fails_on_drift(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, "scripts/x.py", "local")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    assert sh.main(["--check", "--src", str(src)]) == 1


def test_pull_copies_shared_into_project(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    # --allow-untagged throughout the mechanics tests below: `src` is a plain
    # directory, not a checkout, so the release guards have nothing to read. What
    # is under test here is the copy/retire/receipt behaviour, not the guards.
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert (repo / "scripts/x.py").read_text() == "upstream"


def test_pull_gives_a_python_dependabot_entry_the_floor_keeping_strategy(
    tmp_path, monkeypatch, capsys
):
    """A project rendered before the template carried the strategy adopts the contract
    test that requires it on this pull, so this pull is what supplies it -- or the upgrade
    rehearsal from the previous release goes red on `test_ci_workflow_contract.py`."""
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, ".github/dependabot.yml", "updates:\n  - package-ecosystem: uv\n    directory: /\n")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    text = (repo / ".github/dependabot.yml").read_text(encoding="utf-8")
    assert "    versioning-strategy: lockfile-only\n" in text
    assert (
        "(floor-keeping versioning-strategy) .github/dependabot.yml: uv" in capsys.readouterr().out
    )
    assert sh.dependabot_pass(repo) == [], "a second pull has nothing to add"


def test_pull_removes_only_reviewed_retired_files(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, ".claude/skills/old/SKILL.md", "obsolete")
    _seed(repo, ".claude/skills/old/state.json", "project-owned")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "RETIRED_PATHS", (".claude/skills/old/SKILL.md",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert not (repo / ".claude/skills/old/SKILL.md").exists()
    assert (repo / ".claude/skills/old/state.json").read_text() == "project-owned"


def test_pull_receipt_removes_a_no_longer_managed_unchanged_file(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/old.py", "old")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/old.py",))
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0

    _seed(src, "scripts/new.py", "new")
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/new.py",))
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert not (repo / "scripts/old.py").exists()
    assert (repo / "scripts/new.py").read_text() == "new"


def test_pull_receipt_preserves_a_locally_edited_retired_file(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/old.py", "old")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/old.py",))
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    _seed(repo, "scripts/old.py", "local edit")

    monkeypatch.setattr(sh, "MANIFEST", ())
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert (repo / "scripts/old.py").read_text() == "local edit"


def _older_release(root: Path) -> Path:
    """A source whose own list stops short of the running one's."""
    _seed(root, "scripts/kept.py", "kept")
    _seed(root, "scripts/devkit_manifest.py", 'MANIFEST = ("scripts/kept.py",)\n')
    return root


def test_as_the_source_lists_it_drops_only_what_its_own_list_omits(tmp_path, monkeypatch):
    older = _older_release(tmp_path / "older")
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/kept.py", "scripts/new.py"))
    gated = "src/worktreePort.ts"  # a consumer's own path, in no MANIFEST on either side
    wanted = ("scripts/kept.py", "scripts/new.py", gated)
    assert sh.as_the_source_lists_it(older, wanted) == ("scripts/kept.py", gated)
    assert sh.as_the_source_lists_it(tmp_path / "no-list", wanted) == wanted


def test_a_pull_from_an_older_release_leaves_no_orphan(tmp_path, monkeypatch, capsys):
    """ba73e7c3: the newer list named a rule the older release has never heard of. It was
    reported `(absent)`, stayed in the tree, and no later `--check` could see it."""
    newer = tmp_path / "newer"
    _seed(newer, "scripts/kept.py", "kept")
    _seed(newer, "scripts/new.py", "new")
    repo = tmp_path / "proj"
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/kept.py", "scripts/new.py"))
    assert sh.main(["--pull", "--src", str(newer), "--allow-untagged"]) == 0

    older = _older_release(tmp_path / "older")
    assert sh.main(["--pull", "--src", str(older), "--allow-untagged"]) == 0
    assert not (repo / "scripts/new.py").exists()
    assert (repo / "scripts/kept.py").is_file()
    assert "(absent)" not in capsys.readouterr().out


def test_a_pull_from_an_older_release_keeps_a_local_edit_to_what_it_never_listed(
    tmp_path, monkeypatch
):
    newer = tmp_path / "newer"
    _seed(newer, "scripts/kept.py", "kept")
    _seed(newer, "scripts/new.py", "new")
    repo = tmp_path / "proj"
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/kept.py", "scripts/new.py"))
    assert sh.main(["--pull", "--src", str(newer), "--allow-untagged"]) == 0
    _seed(repo, "scripts/new.py", "local edit")

    older = _older_release(tmp_path / "older")
    assert sh.main(["--pull", "--src", str(older), "--allow-untagged"]) == 0
    assert (repo / "scripts/new.py").read_text() == "local edit"


def test_a_source_that_merely_lacks_a_file_deletes_nothing(tmp_path, monkeypatch, capsys):
    """A wrong `--src` looks like this. With no list of its own the source said nothing
    about what is retired, so the file stays and the report stays."""
    full = tmp_path / "full"
    _seed(full, "scripts/kept.py", "kept")
    _seed(full, "scripts/new.py", "new")
    repo = tmp_path / "proj"
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/kept.py", "scripts/new.py"))
    assert sh.main(["--pull", "--src", str(full), "--allow-untagged"]) == 0

    thin = tmp_path / "thin"
    _seed(thin, "scripts/kept.py", "kept")
    assert sh.main(["--pull", "--src", str(thin), "--allow-untagged"]) == 0
    assert (repo / "scripts/new.py").is_file()
    assert "(absent) scripts/new.py" in capsys.readouterr().out


# --- retirement has to leave the *directory* gone too -----------------------
# Every retired skill that shipped a `.py` had run at least once, so it left a
# `__pycache__/` behind. That husk is gitignored, so it is invisible to `git status`
# and to the drift gate, and it made the bare `rmdir()` fail silently -- carameli
# carried nine empty skill directories for months after the skills were retired.


def test_pull_removes_the_bytecode_cache_left_beside_a_retired_file(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, ".claude/skills/old/engine.py", "obsolete")
    _seed(repo, ".claude/skills/old/__pycache__/engine.cpython-314.pyc", "bytecode")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "RETIRED_PATHS", (".claude/skills/old/engine.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert not (repo / ".claude/skills/old").exists()


def test_pull_prunes_a_husk_whose_retired_file_is_already_gone(tmp_path, monkeypatch):
    """The case that actually persisted: the file was deleted by hand (a sweep
    commit), so `retired_present` never matched it and the husk outlived every pull."""
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, ".claude/skills/old/__pycache__/engine.cpython-314.pyc", "bytecode")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "RETIRED_PATHS", (".claude/skills/old/engine.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert not (repo / ".claude/skills/old").exists()


def test_pull_keeps_a_cache_sitting_beside_project_owned_state(tmp_path, monkeypatch):
    """A surviving sibling means the directory is still someone's. Retirement removes
    the file it reviewed and stops -- it does not get to decide the cache is garbage."""
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, ".claude/skills/old/engine.py", "obsolete")
    _seed(repo, ".claude/skills/old/state.json", "project-owned")
    _seed(repo, ".claude/skills/old/__pycache__/engine.cpython-314.pyc", "bytecode")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "RETIRED_PATHS", (".claude/skills/old/engine.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert (repo / ".claude/skills/old/state.json").read_text() == "project-owned"
    assert (repo / ".claude/skills/old/__pycache__/engine.cpython-314.pyc").exists()


def test_pull_keeps_a_cache_holding_more_than_bytecode(tmp_path, monkeypatch):
    """`__pycache__` is only ever regenerated bytecode. Something else in there was
    put there deliberately, and deleting a directory tree on a guess is unrecoverable."""
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "upstream")
    _seed(repo, ".claude/skills/old/engine.py", "obsolete")
    _seed(repo, ".claude/skills/old/__pycache__/notes.md", "not bytecode")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "RETIRED_PATHS", (".claude/skills/old/engine.py",))

    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert (repo / ".claude/skills/old/__pycache__/notes.md").read_text() == "not bytecode"


def test_pull_receipt_removal_also_prunes_the_bytecode_cache(tmp_path, monkeypatch):
    """The receipt path unlinks files too, and had the identical bare `rmdir()`."""
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/gone/old.py", "old")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/gone/old.py",))
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    _seed(repo, "scripts/gone/__pycache__/old.cpython-314.pyc", "bytecode")

    monkeypatch.setattr(sh, "MANIFEST", ())
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert not (repo / "scripts/gone").exists()


def test_pruning_leaves_a_directory_that_still_has_live_sources(tmp_path, monkeypatch):
    """Retired paths share parents with live ones -- `scripts/hooks/` holds most of the
    harness. The sweep must not treat a busy directory's cache as abandoned."""
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/live.py", "live")
    _seed(repo, "scripts/hooks/__pycache__/live.cpython-314.pyc", "bytecode")

    sh._prune_dir(repo / "scripts/hooks")

    assert (repo / "scripts/hooks/live.py").exists()
    assert (repo / "scripts/hooks/__pycache__/live.cpython-314.pyc").exists()


def test_pruning_a_directory_that_does_not_exist_is_not_an_error(tmp_path):
    sh._prune_dir(tmp_path / "never-existed")


def test_check_fails_while_a_retired_file_is_present(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "same")
    _seed(repo, "scripts/x.py", "same")
    _seed(repo, ".claude/skills/old/SKILL.md", "obsolete")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "RETIRED_PATHS", (".claude/skills/old/SKILL.md",))

    assert sh.main(["--check", "--src", str(src)]) == 1


def test_push_copies_project_into_shared(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(repo, "scripts/x.py", "authored-here")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    assert sh.main(["--push", "--src", str(src)]) == 0
    assert (src / "scripts/x.py").read_text() == "authored-here"


def test_list_prints_manifest(capsys):
    assert sh.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "scripts/hooks/harness_config.py" in out


def test_manifest_files_exist_in_repo():
    # The vendored manifest must reference real files in this repo.
    for rel in sh.MANIFEST:
        assert (sh.REPO_ROOT / rel).exists(), f"manifest lists missing file: {rel}"


def test_version_file_not_in_manifest():
    # DEVKIT_VERSION is a per-project artifact, never synced/drift-checked.
    assert sh.VERSION_FILE not in sh.MANIFEST
    assert sh.RECEIPT_FILE not in sh.MANIFEST


# ---- version stamping ------------------------------------------------------


def test_read_version_roundtrip(tmp_path):
    assert sh.read_version(tmp_path) is None
    (tmp_path / sh.VERSION_FILE).write_text("abc1234\n")
    assert sh.read_version(tmp_path) == "abc1234"


def test_git_head_parses_sha(monkeypatch):
    import subprocess as _sp

    monkeypatch.setattr(
        sh.subprocess, "run", lambda *a, **k: _sp.CompletedProcess([], 0, "deadbee\n", "")
    )
    assert sh.git_head(Path(".")) == "deadbee"


def test_git_head_stamps_the_full_sha_whatever_the_clone_abbreviates_to(tmp_path):
    """34ebf63d: `--short` wrote `b952a81` in one clone and `b952a81a` in another for
    one commit, and two adoptions conflicted on DEVKIT_VERSION alone."""
    import subprocess as _sp

    def git(*args: str) -> str:
        done = _sp.run(["git", "-C", str(tmp_path), *args], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    git("init", "-q")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    git("config", "core.abbrev", "9")
    full = git("rev-parse", "HEAD")
    assert sh.git_head(tmp_path) == full and len(full) == 40


def test_git_head_none_on_failure(monkeypatch):
    import subprocess as _sp

    monkeypatch.setattr(
        sh.subprocess, "run", lambda *a, **k: _sp.CompletedProcess([], 128, "", "not a git repo")
    )
    assert sh.git_head(Path(".")) is None


def test_pull_stamps_harness_version(tmp_path, monkeypatch):
    src = tmp_path / "shared"
    repo = tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    # Untagged, so the stamp falls back to the SHA -- and `stale_pin` will keep
    # reporting it until a tagged pull replaces it.
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert (repo / sh.VERSION_FILE).read_bytes() == b"abc1234\n"


# --- the marker-block tier ----------------------------------------------------
# Vendoring a region of a per-project file. MANIFEST cannot hold `CLAUDE.md` -- every
# project's own prose would read as drift -- so the gated unit is the span between a
# marker pair. What these pin is that an *ungatable* block is never mistaken for a
# clean one: the whole point is that policy nobody is comparing must be loud.

POLICY = "\n## Testing\n\nEvery change ships with tests.\n"


def _host(block_id: str, body: str, before: str = "# Project\n", after: str = "\n# Local\n") -> str:
    begin, end = sh.block_markers(block_id)
    return f"{before}{begin}{body}{end}{after}"


def test_find_block_locates_the_span_between_markers():
    text = _host("engineering", POLICY)
    span, problem = sh.find_block(text, "engineering")
    assert problem == ""
    assert span is not None
    assert text[span[0] : span[1]] == POLICY


def test_find_block_names_each_way_a_block_is_unusable():
    """Each of these is a gate that is not running; the reason reaches the operator
    verbatim, because "no block" and "inverted markers" need different fixes."""
    begin, end = sh.block_markers("eng")
    cases = {
        "# nothing here\n": "no 'eng' block",
        f"{begin}\nbody\n": "'eng' begin marker with no end",
        f"body\n{end}\n": "'eng' end marker with no begin",
        f"{end}\nbody\n{begin}\n": "'eng' markers are inverted",
        f"{begin}a{end}\n{begin}b{end}": "duplicate 'eng' markers",
    }
    for text, expected in cases.items():
        span, problem = sh.find_block(text, "eng")
        assert span is None
        assert problem == expected


def test_extract_block_returns_none_when_unusable():
    assert sh.extract_block(_host("eng", POLICY), "eng") == POLICY
    assert sh.extract_block("# no markers\n", "eng") is None


def test_replace_block_leaves_everything_outside_the_markers_alone():
    """The half of the guarantee the project cares about: devkit owns the region and
    nothing else. A splice that reflowed the host file would make every pull a diff
    nobody asked for."""
    text = _host("eng", "\nold\n", before="# Mine\n\nkeep me\n", after="\n## Also mine\n")
    spliced, problem = sh.replace_block(text, "eng", POLICY)
    assert problem == ""
    assert "keep me" in spliced
    assert "## Also mine" in spliced
    assert "old" not in spliced
    assert sh.extract_block(spliced, "eng") == POLICY


def test_replace_block_reports_instead_of_appending():
    """A host with no markers must not be silently given the policy at some guessed
    offset -- where the block lands in someone's CLAUDE.md is theirs to decide."""
    spliced, problem = sh.replace_block("# No markers\n", "eng", POLICY)
    assert spliced == ""
    assert problem == "no 'eng' block"


def test_replace_block_round_trips_exactly():
    """`--check` runs straight after `--pull` in CI. If a splice normalised so much as
    a trailing newline, the pull would report drift it had just created."""
    text = _host("eng", POLICY)
    spliced, _ = sh.replace_block(text, "eng", sh.extract_block(text, "eng") or "")
    assert spliced == text


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"], ids=["lf-host", "crlf-host"])
def test_block_splice_preserves_the_hosts_line_endings(tmp_path, eol):
    """`_read_text`/`_write_text` disable newline translation, so a host keeps exactly
    the endings it had. Both directions are parametrized because the default
    translating pair corrupts a *different* one on each platform, and a single case
    would be a test that never fails on the machine running it:

      - LF host on Windows: the read leaves LF, the write expands it to `os.linesep`
        -- the whole file becomes CRLF.
      - CRLF host on POSIX: the read collapses to LF, the write leaves it -- the whole
        file becomes LF.

    Either way it is a whole-file diff produced by a splice that changed one
    paragraph, on a file the project owns.
    """
    src, repo = tmp_path / "shared", tmp_path / "proj"
    body = eol + b"## Testing" + eol + eol + b"Every change ships with tests." + eol
    for root, prose in ((src, b"# devkit"), (repo, b"# proj" + eol + eol + b"Keep me.")):
        host = root / "CLAUDE.md"
        host.parent.mkdir(parents=True, exist_ok=True)
        stale = body if root is src else eol + b"stale" + eol
        begin, end = (m.encode() for m in sh.block_markers("eng"))
        host.write_bytes(prose + eol + begin + stale + end + eol + b"# Tail" + eol)

    written, failed = sh.sync_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert (written, failed) == (["CLAUDE.md#eng"], [])

    landed = (repo / "CLAUDE.md").read_bytes()
    assert landed.count(eol) == landed.count(b"\n"), f"mixed endings in {landed!r}"
    assert (b"\r" in landed) is (eol == b"\r\n")
    assert b"Keep me." in landed
    assert b"stale" not in landed


def _seed_block(root: Path, rel: str, block_id: str, body: str, before: str = "# H\n") -> None:
    _seed(root, rel, _host(block_id, body, before=before))


def test_classify_blocks_partitions_by_region_not_by_file(tmp_path):
    """The whole reason the tier exists: the hosts differ (each project's own prose)
    while the vendored region matches, and that must classify as in sync."""
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed_block(src, "CLAUDE.md", "eng", POLICY, before="# devkit\n")
    _seed_block(repo, "CLAUDE.md", "eng", POLICY, before="# carameli\n\nWholly different.\n")
    drifted, unusable, ok = sh.classify_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert (drifted, unusable) == ([], [])
    assert ok == ["CLAUDE.md#eng"]


def test_classify_blocks_reports_a_changed_region(tmp_path):
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed_block(repo, "CLAUDE.md", "eng", "\n## Testing\n\nSometimes.\n")
    drifted, unusable, ok = sh.classify_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert drifted == ["CLAUDE.md#eng"]
    assert (unusable, ok) == ([], [])


def test_classify_blocks_never_counts_an_ungatable_block_as_ok(tmp_path):
    """A missing marker pair means this project is carrying no gated policy at all.
    Silence here would be the failure mode the dispatch-coherence rule exists for."""
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed(repo, "CLAUDE.md", "# carameli\n\nNo markers at all.\n")
    drifted, unusable, ok = sh.classify_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert (drifted, ok) == ([], [])
    assert unusable == ["CLAUDE.md#eng (this project: no 'eng' block)"]


def test_classify_blocks_names_the_side_whose_host_is_absent(tmp_path):
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    repo.mkdir(parents=True, exist_ok=True)
    _, unusable, _ = sh.classify_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert unusable == ["CLAUDE.md#eng (CLAUDE.md absent in this project)"]


def test_sync_blocks_writes_the_region_and_keeps_local_prose(tmp_path):
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed_block(repo, "CLAUDE.md", "eng", "\nstale\n", before="# carameli\n\nMine.\n")
    written, failed = sh.sync_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert (written, failed) == (["CLAUDE.md#eng"], [])
    landed = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert sh.extract_block(landed, "eng") == POLICY
    assert "Mine." in landed
    assert "stale" not in landed


def test_sync_blocks_leaves_the_host_untouched_when_it_cannot_splice(tmp_path):
    """A refusal must not half-write. Same contract as `--pull`'s dirty-source guard."""
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed(repo, "CLAUDE.md", "# carameli\n\nNo markers.\n")
    written, failed = sh.sync_blocks(src, repo, (("CLAUDE.md", "eng"),))
    assert written == []
    assert failed == ["CLAUDE.md#eng (destination: no 'eng' block)"]
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == "# carameli\n\nNo markers.\n"


def test_pull_splices_configured_blocks(tmp_path, monkeypatch):
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed_block(repo, "CLAUDE.md", "eng", "\nstale\n", before="# proj\n")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "BLOCK_MANIFEST", (("CLAUDE.md", "eng"),))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert sh.extract_block((repo / "CLAUDE.md").read_text(encoding="utf-8"), "eng") == POLICY


def test_pull_fails_when_a_configured_block_cannot_land(tmp_path, monkeypatch):
    """Exit 1, not a warning: a pull that reports success while the policy stayed
    behind is the half-upgrade the version stamp cannot describe."""
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed(repo, "CLAUDE.md", "# proj\n\nNo markers.\n")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "BLOCK_MANIFEST", (("CLAUDE.md", "eng"),))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 1
    # The file half still landed, so the receipt describes what is actually on disk.
    assert (repo / "scripts/x.py").exists()


def test_check_fails_on_a_drifted_block(tmp_path, monkeypatch):
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _seed(repo, "scripts/x.py", "v1")
    _seed_block(src, "CLAUDE.md", "eng", POLICY)
    _seed_block(repo, "CLAUDE.md", "eng", "\nreworded locally\n")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "BLOCK_MANIFEST", (("CLAUDE.md", "eng"),))
    assert sh.main(["--check", "--src", str(src)]) == 1


def test_check_passes_when_only_the_hosts_differ(tmp_path, monkeypatch):
    src, repo = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _seed(repo, "scripts/x.py", "v1")
    _seed_block(src, "CLAUDE.md", "eng", POLICY, before="# devkit\n")
    _seed_block(repo, "CLAUDE.md", "eng", POLICY, before="# proj\n\nEntirely my own.\n")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "BLOCK_MANIFEST", (("CLAUDE.md", "eng"),))
    assert sh.main(["--check", "--src", str(src)]) == 0


def test_block_manifest_ships_empty_until_the_content_moves():
    """The tier is inert on arrival by design -- the helpers above are what is under
    test. Delete this the moment a block is configured; it is a scope marker, and
    leaving it would make the migration look like a regression."""
    assert sh.BLOCK_MANIFEST == ()


# --- unwiring a retired hook ------------------------------------------------
# A pull DELETES retired scripts, so a settings entry still naming one is not inert:
# the harness runs it, the interpreter fails, and every prompt in that project carries
# a hook error. These assert the pull cleans up after itself.


def _settings(*commands: str) -> dict:
    return {
        "model": "opus",
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": commands[0]}]}],
            "PreToolUse": [
                {
                    "matcher": "^(Edit|Write)$",
                    "hooks": [{"type": "command", "command": c} for c in commands[1:]],
                }
            ],
        },
    }


def test_the_settings_pass_unwires_every_hook_and_keeps_the_rest():
    """No agent hook is wired anywhere: a live one and a retired one go alike."""
    payload = _settings(
        'python3 "x/scripts/hooks/branch-per-task.py"',
        'python3 "x/scripts/hooks/lint-fix.py"',
    )
    stripped, events = ps.strip_hooks(payload)
    assert "hooks" not in stripped
    assert stripped["model"] == "opus"  # everything outside `hooks` is untouched
    assert events == sorted(payload["hooks"])


def test_prune_settings_rewrites_the_file(tmp_path):
    path = tmp_path / sh.SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(_settings('python3 "x/scripts/hooks/branch-per-task.py"')), encoding="utf-8"
    )
    notes = sh.settings_pass(tmp_path, ("scripts/hooks/branch-per-task.py",))
    assert notes[0] == f"(unwired agent hooks) {sh.SETTINGS_FILE}: PreToolUse, UserPromptSubmit"
    assert "hooks" not in json.loads(path.read_text(encoding="utf-8"))


def test_prune_settings_leaves_an_unparseable_file_exactly_as_it_was(tmp_path):
    """Rewriting a settings file this could not read is how a pull would take a
    project's whole harness config with it."""
    path = tmp_path / sh.SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("{ not json, branch-per-task.py", encoding="utf-8")
    assert sh.settings_pass(tmp_path, ("scripts/hooks/branch-per-task.py",)) == []
    assert path.read_text(encoding="utf-8") == "{ not json, branch-per-task.py"


def test_prune_settings_is_silent_when_there_is_no_settings_file(tmp_path):
    assert sh.settings_pass(tmp_path, ("scripts/hooks/branch-per-task.py",)) == []


def test_only_scripts_can_be_retired_hooks():
    """A retired skill, rule or test file can never be a hook command, so it must not
    even be a candidate -- that is what keeps a name like `README.md` out of the
    matching set in the first place."""
    candidates = sh.retired_hook_paths(
        (
            "scripts/hooks/branch-on-write.py",
            "scripts/hooks/tests/test_branch_on_write.py",
            ".claude/skills/state-tools/README.md",
            ".claude/skills/test-skill/write-artifacts.py",
        )
    )
    assert "scripts/hooks/branch-on-write.py" in candidates
    assert not any(c.endswith(".md") for c in candidates)
    assert not any(c.startswith(".claude/") for c in candidates)


def test_the_retired_branch_hooks_are_listed_so_a_pull_unwires_them():
    """Reversion check: drop these from RETIRED_PATHS and every consumer keeps a hook
    entry pointing at a file the same pull deleted."""
    for rel in (
        "scripts/hooks/branch-per-task.py",
        "scripts/hooks/branch-on-write.py",
        "scripts/hooks/tests/test_branch_on_write.py",
    ):
        assert rel in sh.RETIRED_PATHS
        assert rel not in sh.MANIFEST


# --- un-vendoring is not retirement ------------------------------------------
# The defect: a path that leaves the MANIFEST because it became a `templates/` file was
# deleted from every consumer whose copy still matched the last pull, and nothing put it
# back -- `templates/` is a one-shot copy that only `new-project.py` reads. Two projects'
# PR gates died on an unresolvable local action; a third's nightly was the only workflow
# using it, so nothing failed where anyone was looking and it stayed broken for a week.


def _templated(src: Path, rel: str, text: str = "runs:\n") -> None:
    """Put `rel` into a source's `templates/core/` tier, under the generator's spelling."""
    parts = rel.split("/")
    parts[0] = f"dot-{parts[0][1:]}" if parts[0].startswith(".") else parts[0]
    path = src / "templates" / "core" / Path(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _receipted(root: Path, rel: str, text: str) -> None:
    """A file the last pull wrote, recorded in the receipt with its real digest."""
    _seed(root, rel, text)
    receipt = json.loads((root / sh.RECEIPT_FILE).read_text(encoding="utf-8"))
    receipt["files"][rel] = sh._sha256(root / rel)
    (root / sh.RECEIPT_FILE).write_text(json.dumps(receipt), encoding="utf-8")


def _blank_receipt(root: Path) -> None:
    (root / sh.RECEIPT_FILE).write_text(json.dumps({"files": {}}), encoding="utf-8")


ACTION = ".github/actions/setup-python-env/action.yml"


def test_an_unvendored_file_survives_the_pull_that_unvendored_it(tmp_path):
    """The regression, in the exact shape that hit three repos. The file left the
    MANIFEST, the consumer had never edited it, and `--pull` deleted it."""
    root, src = tmp_path / "project", tmp_path / "devkit"
    root.mkdir()
    _blank_receipt(root)
    _receipted(root, ACTION, "runs:\n  using: composite\n")
    _templated(src, ACTION)

    removed, preserved, unvendored = sh.remove_receipt_retired(root, (), src)

    assert (root / ACTION).is_file(), "the pull deleted a file nothing will put back"
    assert unvendored == [ACTION]
    assert removed == [] and preserved == []


def test_a_genuinely_retired_file_is_still_deleted(tmp_path):
    """The other half. A receipt entry that is in neither the MANIFEST nor `templates/`
    really is obsolete, and never tidying those leaves consumers accumulating dead
    files -- which is what this removal pass exists for."""
    root, src = tmp_path / "project", tmp_path / "devkit"
    root.mkdir()
    _blank_receipt(root)
    _receipted(root, "scripts/hooks/gone.py", "print('old')\n")
    (src / "templates" / "core").mkdir(parents=True)

    removed, _, unvendored = sh.remove_receipt_retired(root, (), src)

    assert removed == ["scripts/hooks/gone.py"]
    assert not (root / "scripts/hooks/gone.py").exists()
    assert unvendored == []


def test_a_locally_edited_file_is_still_preserved(tmp_path):
    """Unchanged behaviour, and the accident that saved the one repo that survived:
    its copy no longer matched, so the sha check spared it."""
    root, src = tmp_path / "project", tmp_path / "devkit"
    root.mkdir()
    _blank_receipt(root)
    _receipted(root, "scripts/hooks/edited.py", "original\n")
    _seed(root, "scripts/hooks/edited.py", "mine now\n")

    removed, preserved, unvendored = sh.remove_receipt_retired(root, (), src)

    assert preserved == ["scripts/hooks/edited.py"]
    assert removed == [] and unvendored == []


def test_a_source_without_templates_falls_back_to_deleting(tmp_path):
    """`src=None` and a source with no `templates/` are the same answer: cannot tell.
    Preserving everything there would turn every real retirement into permanent cruft."""
    root = tmp_path / "project"
    root.mkdir()
    _blank_receipt(root)
    _receipted(root, "scripts/hooks/gone.py", "print('old')\n")

    removed, _, unvendored = sh.remove_receipt_retired(root, (), None)

    assert removed == ["scripts/hooks/gone.py"]
    assert unvendored == []


def test_template_outputs_speaks_the_generators_spelling(tmp_path):
    """`dot-` is a leading dot and `.tmpl` is stripped, or nothing here compares equal
    to a MANIFEST path and the guard silently never fires."""
    src = tmp_path / "devkit"
    _templated(src, ACTION)
    _templated(src, ".github/workflows/pr-gate.yml", "on:\n")
    (src / "templates" / "core" / "dot-github" / "workflows" / "pr-gate.yml").rename(
        src / "templates" / "core" / "dot-github" / "workflows" / "pr-gate.yml.tmpl"
    )
    _templated(src, "scripts/notify.py", "print(1)\n")

    outputs = sh.template_outputs(src)

    assert ACTION in outputs
    assert ".github/workflows/pr-gate.yml" in outputs, "the .tmpl suffix is not part of it"
    assert "scripts/notify.py" in outputs, "a path with no leading dot is untouched"


def test_template_outputs_is_empty_when_there_is_nothing_to_read(tmp_path):
    assert sh.template_outputs(None) == set()
    assert sh.template_outputs(tmp_path / "no-such-devkit") == set()


def test_the_setup_action_is_the_case_this_guards(tmp_path):
    """Reversion check, naming the file: un-vendor it again with this guard removed and
    every consumer that never customised it loses the action on its next pull."""
    assert ACTION not in sh.MANIFEST
    assert ACTION not in sh.RETIRED_PATHS, "it was un-vendored, not retired"


# --- the generated Codex artifact ------------------------------------------
# `--pull` copies the generator; the file Codex actually reads was written by the
# generator that came before it, and nothing on either side compared the two. So the
# Claude-only Bash cap kept blocking Codex sessions in every project that had already
# generated a `.codex/hooks.json` -- long after `sync-codex-hooks.py` stopped emitting
# it -- and each block's suggested remedy (`invoke-capped.py`) is a wrapper the session
# then carried on every command after it.

CODEX_SETTINGS = json.dumps(
    {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "^Bash$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                'python3 "${CLAUDE_PROJECT_DIR:-.}/scripts/hooks/'
                                'enforce-capped-bash.py"'
                            ),
                        }
                    ],
                }
            ]
        }
    },
    indent=2,
)
# What the pre-`REDUNDANT_HANDLERS` generator wrote, and what every consumer that has
# not regenerated is still handing Codex. The cap command has to be really in here: an
# artifact that merely differs would let the assertions below pass without the fix.
STALE_CODEX_HOOKS = (
    json.dumps(
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "^Bash$",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    'python3 "__CODEX_PROJECT_ROOT__/scripts/hooks/'
                                    'codex-hook-adapter.py" --event PreToolUse -- python3 '
                                    '"__CODEX_PROJECT_ROOT__/scripts/hooks/'
                                    'enforce-capped-bash.py"'
                                ),
                            }
                        ],
                    }
                ]
            }
        },
        indent=2,
    )
    + "\n"
)


def _codex_project(root: Path, hooks_json: str | None = STALE_CODEX_HOOKS) -> Path:
    """A project with the real generator vendored, so the subprocess call is the real one."""
    _seed(root, sh.SETTINGS_FILE, CODEX_SETTINGS)
    _seed(
        root,
        sh.CODEX_GENERATOR,
        (sh.REPO_ROOT / sh.CODEX_GENERATOR).read_text(encoding="utf-8"),
    )
    if hooks_json is not None:
        _seed(root, sh.CODEX_HOOKS_FILE, hooks_json)
    return root


def test_a_codex_artifact_from_an_older_generator_is_stale(tmp_path):
    assert sh.codex_hooks_stale(_codex_project(tmp_path)) is True


def test_a_project_that_never_opted_into_codex_is_not_stale(tmp_path):
    """Generating one here would wire Codex hooks into a project that asked for none."""
    root = _codex_project(tmp_path, hooks_json=None)
    assert sh.codex_hooks_stale(root) is False
    assert sh.regenerate_codex_hooks(root) is False
    assert not (root / sh.CODEX_HOOKS_FILE).exists()


def test_a_project_without_the_generator_is_not_stale(tmp_path):
    """A consumer several releases behind has the artifact and not yet the script. It
    must fail its gate on the vendored drift, not on a check that cannot run."""
    _seed(tmp_path, sh.SETTINGS_FILE, CODEX_SETTINGS)
    _seed(tmp_path, sh.CODEX_HOOKS_FILE, STALE_CODEX_HOOKS)
    assert sh.codex_hooks_stale(tmp_path) is False


def test_regenerate_drops_the_bash_cap_the_stale_artifact_still_carried(tmp_path):
    """The bug, end to end: after regeneration Codex no longer runs the Claude-only
    gate, so nothing blocks its shell commands into the invoke-capped spiral."""
    root = _codex_project(tmp_path)
    assert sh.regenerate_codex_hooks(root) is True
    rewritten = (root / sh.CODEX_HOOKS_FILE).read_text(encoding="utf-8")
    assert "enforce-capped-bash.py" not in rewritten
    assert sh.codex_hooks_stale(root) is False


def test_a_generator_that_speaks_is_still_heard(tmp_path, monkeypatch, capsys):
    """`regenerate_codex_hooks` spawns the generator with `CREATE_NO_WINDOW`, so a
    scheduled upgrade pass does not flash a console window per project. That flag hands
    the child a console of its own, and a child that captures nothing writes to *that* --
    so the spawn has to capture and re-emit, or the generator's account of the rewrite
    disappears from a `--pull` someone is reading.

    Today's generator happens to be silent on the write path, which is exactly why this
    is tested against a stub that is not: the property has to hold for the generator this
    becomes, and a test written against the silent one would assert nothing.
    """
    speaks = "import sys; print('wrote the file'); print('and warned', file=sys.stderr)"

    def generator(_root, *args):
        # Exit 1 for the staleness probe, so the regeneration is actually attempted.
        return [sys.executable, "-c", "raise SystemExit(1)" if "--check" in args else speaks]

    monkeypatch.setattr(sh, "_codex_generator", generator)
    assert sh.regenerate_codex_hooks(_codex_project(tmp_path)) is True
    captured = capsys.readouterr()
    assert "wrote the file" in captured.out
    assert "and warned" in captured.err


def test_regenerating_a_current_artifact_is_a_no_op(tmp_path):
    root = _codex_project(tmp_path)
    sh.regenerate_codex_hooks(root)
    assert sh.regenerate_codex_hooks(root) is False


def test_pull_regenerates_the_stale_codex_artifact(tmp_path, monkeypatch, capsys):
    """The wiring that matters: adopting the fixed generator must also rewrite the file
    Codex reads. Without this the pull lands, the gate goes green, and every Codex
    session keeps being blocked by the hook the pull was meant to remove."""
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = _codex_project(tmp_path / "proj")
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert "enforce-capped-bash.py" not in (repo / sh.CODEX_HOOKS_FILE).read_text(encoding="utf-8")
    assert sh.CODEX_HOOKS_FILE in capsys.readouterr().out


def test_check_fails_on_a_stale_codex_artifact_with_everything_else_in_sync(
    tmp_path, monkeypatch, capsys
):
    """A project can be byte-perfect on every vendored file and still be running hook
    wiring it no longer describes -- which is precisely the state every consumer was in."""
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = _codex_project(tmp_path / "proj")
    _seed(repo, "scripts/hooks/x.py", "upstream")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--check", "--src", str(src)]) != 0
    reported = capsys.readouterr().err
    assert "STALE" in reported
    # Not "the vendored harness drifted, run --pull": nothing upstream differs, and
    # advice that does not describe the failure is how a red gate becomes noise.
    assert "drifted from the shared repo" not in reported


def test_check_passes_once_the_codex_artifact_is_regenerated(tmp_path, monkeypatch):
    src = _repo(tmp_path / "src", tag="v0.5.3", files={"scripts/hooks/x.py": "upstream"})
    repo = _codex_project(tmp_path / "proj")
    _seed(repo, "scripts/hooks/x.py", "upstream")
    sh.regenerate_codex_hooks(repo)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.main(["--check", "--src", str(src)]) == 0


def _mirrored_project(root: Path) -> Path:
    """A project holding the vendored mirror script and an `.agents/skills/` mirror that
    matched its `.claude/skills/` before the pull."""
    _seed(
        root,
        sh.CODEX_CONTEXT_SCRIPT,
        (sh.REPO_ROOT / sh.CODEX_CONTEXT_SCRIPT).read_text(encoding="utf-8"),
    )
    for tier in (".claude/skills", sh.CODEX_SKILLS_DIR):
        _seed(root, f"{tier}/review/SKILL.md", "old review")
        _seed(root, f"{tier}/local/SKILL.md", "the project's own")
    return root


def test_pull_re_mirrors_the_skills_it_changed(tmp_path, monkeypatch, capsys):
    """social-scraper #26: v0.11.38 changed a vendored skill and added `go-nuts`, the pull copied
    both into `.claude/skills/`, and the vendored mirror test failed the adoption PR on
    the `.agents/skills/` copy nothing rewrote."""
    skills = {
        ".claude/skills/review/SKILL.md": "new review",
        ".claude/skills/go-nuts/SKILL.md": "go",
    }
    src = _repo(tmp_path / "src", tag="v0.5.3", files=skills)
    repo = _mirrored_project(tmp_path / "proj")
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", tuple(skills))

    assert sh.main(["--pull", "--src", str(src)]) == 0
    mirror = repo / sh.CODEX_SKILLS_DIR
    assert (mirror / "review/SKILL.md").read_text() == "new review"
    assert (mirror / "go-nuts/SKILL.md").read_text() == "go"
    assert (mirror / "local/SKILL.md").read_text() == "the project's own"
    out = capsys.readouterr().out
    assert f"{sh.CODEX_SKILLS_DIR}/go-nuts/SKILL.md" in out
    assert f"{sh.CODEX_SKILLS_DIR}/local/SKILL.md" not in out


def test_re_mirroring_a_current_mirror_changes_nothing(tmp_path):
    assert sh.remirror_codex_skills(_mirrored_project(tmp_path)) == []


def test_a_project_with_no_mirror_gets_none(tmp_path):
    """No `.agents/skills/` is a project that never opted into Codex."""
    root = _mirrored_project(tmp_path)
    shutil.rmtree(root / sh.CODEX_SKILLS_DIR)
    _seed(root, ".claude/skills/review/SKILL.md", "new review")
    assert sh.remirror_codex_skills(root) == []
    assert not (root / sh.CODEX_SKILLS_DIR).exists()


def test_a_mirror_without_its_script_is_left_alone(tmp_path):
    """A consumer several releases behind: its gate names the drift, not a crash here."""
    root = _mirrored_project(tmp_path)
    (root / sh.CODEX_CONTEXT_SCRIPT).unlink()
    _seed(root, ".claude/skills/review/SKILL.md", "new review")
    assert sh.remirror_codex_skills(root) == []
    assert (root / sh.CODEX_SKILLS_DIR / "review/SKILL.md").read_text() == "old review"


# --- the interpreter the generator is spawned with --------------------------
# `NO_WINDOW` above is necessary and not sufficient, and the gap is invisible until a
# scheduled job hits it: Windows **ignores** `CREATE_NO_WINDOW` for a GUI-subsystem
# child, so spawning `sys.executable` from a job -- where it is `pythonw.exe` -- leaves
# the child with no console at all, and Windows then allocates a fresh visible one for
# each of *its* children. This script is exactly that hop: a nightly upgrade pass spawns
# it per project, and it spawns `git` and the codex generator in turn. The flag on the
# spawn that started it bought nothing; `console_python` is what makes the flag on the
# spawns below apply to anything.


def test_the_generator_is_spawned_with_a_console_interpreter(tmp_path, monkeypatch):
    console = tmp_path / "python.exe"
    gui = tmp_path / "pythonw.exe"
    for path in (console, gui):
        path.write_text("", encoding="utf-8")
    monkeypatch.setattr(sh.sys, "executable", str(gui))
    assert sh.console_python() == str(console)
    assert sh._codex_generator(Path("/repo"))[0] == str(console)


def test_a_console_interpreter_is_left_alone(tmp_path, monkeypatch):
    """Every interactive caller, every POSIX machine, and this test run."""
    console = tmp_path / "python.exe"
    console.write_text("", encoding="utf-8")
    monkeypatch.setattr(sh.sys, "executable", str(console))
    assert sh.console_python() == str(console)


def test_a_missing_console_twin_falls_back_rather_than_raising(tmp_path, monkeypatch):
    """An embedded install can ship `pythonw.exe` alone. Raising here would fail a
    `--pull` over a window that may not even appear."""
    gui = tmp_path / "pythonw.exe"
    gui.write_text("", encoding="utf-8")
    monkeypatch.setattr(sh.sys, "executable", str(gui))
    assert sh.console_python() == str(gui)


# --- adopting the untested-symbol ratchet ------------------------------------
# The baseline is per-project debt and is never vendored, so a pull that delivered
# the gate without writing one would turn the consumer's next PR gate red on every
# public callable it has. Seeding here is the whole reason that is not what happens.

SCANNER = "scripts/hooks/untested_symbols.py"
CONFIG_MODULE = "scripts/hooks/harness_config.py"
CODE_TEXT = "scripts/hooks/code_text.py"  # the scanner imports it


def _ratchet_project(root: Path, source: str = "def alpha():\n    pass\n") -> Path:
    """A project with the real scanner vendored, since `--seed` runs it for real.

    Written as UTF-8 explicitly: these two are prose-heavy and the default encoding on
    a Windows console is not UTF-8, so `_seed` would hand the subprocess a file its own
    interpreter cannot parse — a failure that reads as the seeder being broken.
    """
    for rel in (SCANNER, CONFIG_MODULE, CODE_TEXT):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((sh.REPO_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
    # `sources` narrowed to the project's own tree: the vendored hooks above are code
    # devkit answers for, and a consumer's debt list is not the place to record it.
    _seed(root, ".devkit.toml", '[paths]\napp = "src/"\n\n[test_contract]\nsources = ["src"]\n')
    _seed(root, "src/acme.py", source)
    return root


def test_seeding_records_the_debt_the_project_already_has(tmp_path):
    root = _ratchet_project(tmp_path)
    assert sh.seed_untested_baseline(root) == 1
    assert "src/acme.py::alpha" in sh.read_untested_baseline(root)


def test_seeding_is_skipped_when_the_project_has_already_adopted(tmp_path):
    """Called on every pull, so this is the common case. Re-seeding would launder
    whatever went untested since adoption into the debt list."""
    root = _ratchet_project(tmp_path)
    _seed(root, sh.UNTESTED_BASELINE_FILE, "")
    assert sh.seed_untested_baseline(root) is None
    assert sh.read_untested_baseline(root) == []


def test_seeding_is_skipped_when_the_scanner_was_not_vendored(tmp_path):
    """A `--pull` from a devkit old enough not to ship it, or a partial manifest."""
    _seed(tmp_path, ".devkit.toml", "")
    assert sh.seed_untested_baseline(tmp_path) is None
    assert not (tmp_path / sh.UNTESTED_BASELINE_FILE).exists()


def test_a_scanner_that_fails_leaves_no_half_written_baseline(tmp_path):
    """Best-effort, like every other post-copy step: a pull must not die on it."""
    root = _ratchet_project(tmp_path)
    _seed(root, SCANNER, "raise SystemExit(3)\n")
    assert sh.seed_untested_baseline(root) is None


def test_the_baseline_reader_drops_comments_and_blank_lines(tmp_path):
    _seed(tmp_path, sh.UNTESTED_BASELINE_FILE, "# header\n\nsrc/acme.py::alpha\n")
    assert sh.read_untested_baseline(tmp_path) == ["src/acme.py::alpha"]


# #464 reddened the upgrade rehearsal twice over on files the project never touched: a
# new vendored test covered a baselined symbol, and the narrowed scanner stopped
# counting a sibling's same-named method as coverage. The pull reconciles instead.

VENDORED_TEST = "tests/test_acme.py"


def _adopted_ratchet_project(tmp_path: Path) -> Path:
    """Committed with `beta` covered by a vendored test and `alpha` baselined."""
    root = _ratchet_project(tmp_path, "def alpha():\n    pass\n\n\ndef beta():\n    pass\n")
    _seed(root, VENDORED_TEST, "acme.beta()\n")
    _seed(root, sh.UNTESTED_BASELINE_FILE, "src/acme.py::alpha\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "adopted")
    return root


def test_reconciling_records_only_what_the_pull_changed(tmp_path):
    root = _adopted_ratchet_project(tmp_path)
    # The pull: the vendored test now reaches `alpha` and no longer `beta`.
    _seed(root, VENDORED_TEST, "acme.alpha()\n")
    # The project's own uncommitted work, which the pull did not make.
    _seed(root, "src/wip.py", "def gamma():\n    pass\n")
    assert sh.reconcile_untested_baseline(root, (VENDORED_TEST,)) == (1, 1)
    assert sh.read_untested_baseline(root) == ["src/acme.py::beta"]


def test_reconciling_only_drops_when_head_cannot_say_what_the_tree_was(tmp_path, monkeypatch):
    """No git here, so every gap might be the project's own: record none of them."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    root = _ratchet_project(tmp_path, "def alpha():\n    pass\n\n\ndef beta():\n    pass\n")
    _seed(root, VENDORED_TEST, "acme.alpha()\n")
    _seed(root, sh.UNTESTED_BASELINE_FILE, "src/acme.py::alpha\n")
    assert sh.pre_pull_gaps(root) is None
    assert sh.reconcile_untested_baseline(root, (VENDORED_TEST,)) == (1, 0)
    assert sh.read_untested_baseline(root) == []


def test_reconciling_is_skipped_before_adoption_and_without_a_scanner(tmp_path):
    root = _ratchet_project(tmp_path / "unadopted")
    assert sh.reconcile_untested_baseline(root, ()) is None
    assert not (root / sh.UNTESTED_BASELINE_FILE).exists(), "adoption is the seed's"
    _seed(tmp_path / "bare", sh.UNTESTED_BASELINE_FILE, "src/acme.py::alpha\n")
    assert sh.reconcile_untested_baseline(tmp_path / "bare", ()) is None


def test_a_scanner_that_fails_reconciles_nothing(tmp_path):
    root = _adopted_ratchet_project(tmp_path)
    _seed(root, SCANNER, "raise SystemExit(3)\n")
    assert sh.reconcile_untested_baseline(root, ()) is None
    assert sh.read_untested_baseline(root) == ["src/acme.py::alpha"]


def test_pre_pull_gaps_are_what_heads_own_scanner_listed(tmp_path):
    root = _adopted_ratchet_project(tmp_path)
    _seed(root, VENDORED_TEST, "acme.alpha()\n")  # the working tree is not HEAD
    assert sh.pre_pull_gaps(root) == {"src/acme.py::alpha"}


def test_pre_pull_gaps_are_unknown_for_a_project_nested_in_another_repo(tmp_path):
    """HEAD's tree would be the outer repo's, keyed by paths no entry here uses."""
    outer = _adopted_ratchet_project(tmp_path)
    inner = _ratchet_project(outer / "vendor" / "proj")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-qm", "nest")
    assert sh.pre_pull_gaps(inner) is None


def test_uncommitted_paths_name_edits_and_untracked_files(tmp_path):
    root = _adopted_ratchet_project(tmp_path)
    assert sh.uncommitted_paths(root) == set()
    _seed(root, VENDORED_TEST, "acme.alpha()\n")
    _seed(root, "src/new dir/wip.py", "")
    assert sh.uncommitted_paths(root) == {VENDORED_TEST, "src/new dir/wip.py"}


def test_the_baseline_of_a_project_that_never_adopted_reads_empty(tmp_path):
    assert sh.read_untested_baseline(tmp_path) == []


def test_the_baseline_is_not_vendored(tmp_path):
    """It is one repo's debt. Vendoring it would ship devkit's list into every
    consumer and mark their untested code as covered."""
    assert sh.UNTESTED_BASELINE_FILE not in sh.MANIFEST


# --- seeding the structure ratchet ---------------------------------------------------
#
# Same shape as the untested-symbol seeding above, for the same reason: the pull that
# delivers the gate must not be the pull that reddens it.

STRUCTURE_CHECKER = "scripts/hooks/structure_check.py"
STRUCTURE_SCANNER = "scripts/hooks/structure_scan.py"
# The checker imports it plainly, so a project that received one without the other has
# a gate that raises inside a hook rather than one that judges. Copied here for the
# same reason the MANIFEST ships them together.
STRUCTURE_BASELINE = "scripts/hooks/structure_baseline.py"


def _structure_project(root: Path, source: str = "x = 1  # noqa\n") -> Path:
    for rel in (STRUCTURE_CHECKER, STRUCTURE_SCANNER, STRUCTURE_BASELINE, CONFIG_MODULE):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((sh.REPO_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
    # `paths` narrowed to the project's own tree, so the vendored hooks copied in
    # above are not measured as the consumer's debt.
    _seed(root, ".devkit.toml", '[paths]\napp = "src/"\n\n[structure]\npaths = ["src"]\n')
    _seed(root, "src/main.py", source)
    return root


def test_structure_seeding_records_the_debt_the_project_already_has(tmp_path):
    root = _structure_project(tmp_path)
    assert sh.seed_structure_baseline(root) == 1
    assert "suppressions::src/main.py = 1" in sh.read_structure_baseline(root)


def test_structure_seeding_is_skipped_when_the_project_has_already_adopted(tmp_path):
    root = _structure_project(tmp_path)
    _seed(root, sh.STRUCTURE_BASELINE_FILE, "")
    assert sh.seed_structure_baseline(root) is None
    assert sh.read_structure_baseline(root) == []


def test_structure_seeding_is_skipped_when_the_checker_was_not_vendored(tmp_path):
    _seed(tmp_path, ".devkit.toml", "")
    assert sh.seed_structure_baseline(tmp_path) is None
    assert not (tmp_path / sh.STRUCTURE_BASELINE_FILE).exists()


def test_a_checker_that_fails_leaves_no_structure_baseline(tmp_path):
    root = _structure_project(tmp_path)
    _seed(root, STRUCTURE_CHECKER, "raise SystemExit(3)\n")
    assert sh.seed_structure_baseline(root) is None


def test_the_structure_baseline_reader_drops_comments_and_blank_lines(tmp_path):
    _seed(tmp_path, sh.STRUCTURE_BASELINE_FILE, "# header\n\nfile_lines::src/a.py = 900\n")
    assert sh.read_structure_baseline(tmp_path) == ["file_lines::src/a.py = 900"]


# --- tightening: the seed's mirror, on every pull after the first ----------------
# A release that shrinks a vendored module, or stops scanning vendored paths at all,
# leaves an adopted baseline holding lines its code no longer earns, and the vendored
# stale-line test reddens the adoption PR on files the consumer never edited. v0.11.13,
# v0.11.14 and v0.11.15 were each re-tightened by hand in the consumers.


def test_structure_tightening_drops_a_line_the_code_no_longer_earns(tmp_path):
    root = _structure_project(tmp_path)
    _seed(
        root,
        sh.STRUCTURE_BASELINE_FILE,
        "suppressions::src/gone.py = 1\nsuppressions::src/main.py = 1\n",
    )
    assert sh.tighten_structure_baseline(root) == (1, 0)
    assert sh.read_structure_baseline(root) == ["suppressions::src/main.py = 1"]


def test_structure_tightening_lowers_a_value_that_shrank(tmp_path):
    root = _structure_project(tmp_path)
    _seed(root, sh.STRUCTURE_BASELINE_FILE, "suppressions::src/main.py = 3\n")
    assert sh.tighten_structure_baseline(root) == (0, 1)
    assert sh.read_structure_baseline(root) == ["suppressions::src/main.py = 1"]


def test_structure_tightening_leaves_an_exact_baseline_alone(tmp_path):
    root = _structure_project(tmp_path)
    _seed(root, sh.STRUCTURE_BASELINE_FILE, "suppressions::src/main.py = 1\n")
    assert sh.tighten_structure_baseline(root) == (0, 0)
    assert (root / sh.STRUCTURE_BASELINE_FILE).read_text(encoding="utf-8") == (
        "suppressions::src/main.py = 1\n"
    )


def test_structure_tightening_is_skipped_before_adoption(tmp_path):
    """No baseline means the seed's turn, not the tightener's; it must not create one."""
    root = _structure_project(tmp_path)
    assert sh.tighten_structure_baseline(root) is None
    assert not (root / sh.STRUCTURE_BASELINE_FILE).exists()


def test_structure_tightening_is_skipped_when_the_checker_was_not_vendored(tmp_path):
    _seed(tmp_path, ".devkit.toml", "")
    _seed(tmp_path, sh.STRUCTURE_BASELINE_FILE, "suppressions::src/gone.py = 1\n")
    assert sh.tighten_structure_baseline(tmp_path) is None
    assert sh.read_structure_baseline(tmp_path) == ["suppressions::src/gone.py = 1"]


def test_a_checker_that_crashes_reports_no_tightening(tmp_path):
    root = _structure_project(tmp_path)
    _seed(root, sh.STRUCTURE_BASELINE_FILE, "suppressions::src/gone.py = 1\n")
    _seed(root, STRUCTURE_CHECKER, "raise SystemExit(3)\n")
    assert sh.tighten_structure_baseline(root) is None


def test_structure_tightening_still_drops_when_the_project_has_new_debt_of_its_own(tmp_path):
    """`--tighten` judges after it rewrites, so a consumer whose own code got worse
    sees exit 1 from the checker. The stale lines are still gone -- that debt is the
    gate's to report, not a reason to leave devkit's numbers in the file."""
    root = _structure_project(tmp_path)
    _seed(root, sh.STRUCTURE_BASELINE_FILE, "suppressions::src/gone.py = 1\n")
    assert sh.tighten_structure_baseline(root) == (1, 0)
    assert sh.read_structure_baseline(root) == []


def test_structure_baseline_values_parse_only_finding_lines(tmp_path):
    _seed(
        tmp_path,
        sh.STRUCTURE_BASELINE_FILE,
        "# header\n\nfile_lines::src/a.py = 900\nnot a finding\nsuppressions::src/b.py = x\n",
    )
    assert sh.structure_baseline_values(tmp_path) == {"file_lines::src/a.py": 900}


def test_the_structure_baseline_is_not_vendored():
    assert sh.STRUCTURE_BASELINE_FILE not in sh.MANIFEST
    assert STRUCTURE_CHECKER in sh.MANIFEST
    assert STRUCTURE_SCANNER in sh.MANIFEST


def test_pull_adopts_the_ratchet_and_says_so(tmp_path, monkeypatch, capsys):
    """End to end, because the ordering is the part that can go wrong: seeding runs the
    scanner the same pull just copied in, so it has to happen after the copy."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _ratchet_project(dst)
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert "untested-symbol ratchet" in capsys.readouterr().out
    assert sh.read_untested_baseline(dst) == ["src/acme.py::alpha"]


def test_a_second_pull_does_not_say_it_again(tmp_path, monkeypatch, capsys):
    """Adoption happens once. Reporting it on every pull would read as the debt being
    rewritten each time, which is the one thing the seeder must never do."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _ratchet_project(dst)
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    sh.main(["--pull", "--src", str(src), "--allow-untagged"])
    capsys.readouterr()
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert "untested-symbol ratchet" not in capsys.readouterr().out


def test_pull_tightens_an_adopted_structure_baseline_and_says_so(tmp_path, monkeypatch, capsys):
    """End to end, because the ordering is the part that can go wrong: the tighten runs
    the checker the same pull just copied in, after the stamp that tells it which paths
    are vendored, and only when there was no seed to make the file exact already."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _structure_project(dst)
    _seed(
        dst,
        sh.STRUCTURE_BASELINE_FILE,
        "suppressions::src/gone.py = 1\nsuppressions::src/main.py = 1\n",
    )
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    out = capsys.readouterr().out
    assert "(tightened the structure ratchet)" in out
    assert "dropped 1 line(s)" in out
    assert sh.read_structure_baseline(dst) == ["suppressions::src/main.py = 1"]


def test_a_pull_with_nothing_to_tighten_says_nothing(tmp_path, monkeypatch, capsys):
    """An exact baseline is the ordinary case; naming a rewrite that did not happen
    would read as the pull touching a project-owned file it left alone."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _structure_project(dst)
    _seed(dst, sh.STRUCTURE_BASELINE_FILE, "suppressions::src/main.py = 1\n")
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert "tightened the structure ratchet" not in capsys.readouterr().out


# --- the settings pass, from the two modes that drive it ----------------------
# `project_settings.py` owns the edits and is tested there; these two hold the wiring
# between the modes and that tier, which is the half that was missing for a release --
# the shim shipped in the MANIFEST and no command anywhere ran it.


def test_the_two_modules_name_the_same_settings_file():
    """The one constant that is spelled twice, and why. `sync-devkit.py` must import the
    settings tier lazily -- a project's first pull runs it before that file exists -- so
    it cannot read the path from there at module scope. Two copies with no gate is how a
    rename lands in one of them; this is the gate."""
    assert sh.SETTINGS_FILE == ps.SETTINGS_FILE


def test_the_bootstrap_pull_runs_without_the_settings_tier(tmp_path, monkeypatch, capsys):
    """A generated project runs the copy of `sync-devkit.py` the generator placed there,
    at a moment when nothing else in the MANIFEST exists. An import at module scope made
    that pull a traceback -- the one pull that cannot be retried differently."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    monkeypatch.setitem(sys.modules, "project_settings", None)
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert sh.settings_pass(dst) == []
    assert sh.retired_hook_paths() == ()
    assert sh.local_faults(dst) == ([], "")
    assert "Traceback" not in capsys.readouterr().err


def _hooked_project(root: Path) -> Path:
    """A project that vendors the guard shim and still wires a hook."""
    _seed(root, "scripts/hooks/worktree-guard-launch.py", "# the shim\n")
    _seed(
        root,
        sh.SETTINGS_FILE,
        json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "python3 x.py"}]}]}}),
    )
    return root


def test_pull_unwires_every_hook_and_says_so(tmp_path, monkeypatch, capsys):
    """End to end: the pull is what reaches every consumer's settings."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _hooked_project(dst)
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    monkeypatch.setattr(sh, "git_head", lambda p: "abc1234")
    assert sh.main(["--pull", "--src", str(src), "--allow-untagged"]) == 0
    assert "unwired agent hooks" in capsys.readouterr().out
    assert "hooks" not in json.loads((dst / sh.SETTINGS_FILE).read_text(encoding="utf-8"))


def test_check_passes_with_the_guard_shim_unwired(tmp_path, monkeypatch, capsys):
    """There is no guard to expect. This used to fail `--check` with UNWIRED for a
    project holding the shim and running no hook."""
    src, dst = tmp_path / "shared", tmp_path / "proj"
    _seed(src, "scripts/x.py", "v1")
    _seed(dst, "scripts/x.py", "v1")
    _seed(dst, "scripts/hooks/worktree-guard-launch.py", "# the shim\n")
    _seed(dst, sh.SETTINGS_FILE, "{}")
    monkeypatch.setattr(sh, "REPO_ROOT", dst)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/x.py",))
    assert sh.main(["--src", str(src)]) == 0
    assert "UNWIRED" not in capsys.readouterr().err


# --- the gated tier -------------------------------------------------------------


def _consumer(root: Path, frontend: str) -> Path:
    """A project with the given `[frontend]` block. The gate reads `harness_config`
    relative to the SCRIPT, not to `root`, so through devkit's own `sh` it always finds
    devkit's copy -- which is the production shape, where the script is inside the
    consumer. `_consumer_script` below is the fixture for the case where it is not."""
    _seed(root, ".devkit.toml", frontend)
    return root


def _consumer_script(root: Path, with_config: bool):
    """`sync-devkit.py` as a consumer actually holds it: a copy under `root/scripts/`,
    loaded by path, with or without the `scripts/hooks/harness_config.py` beside it that
    the gate resolves through `__file__`."""
    import importlib.util

    # Bytes, not `_seed`: that helper writes in the platform codec, and a script that
    # carries an em dash would arrive as cp1252 and refuse to import as UTF-8.
    for rel in ("scripts/sync-devkit.py",) + (
        ("scripts/hooks/harness_config.py",) if with_config else ()
    ):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / rel).read_bytes())
    name = f"_consumer_sync_{'with' if with_config else 'without'}_{abs(hash(str(root)))}"
    spec = importlib.util.spec_from_file_location(name, root / "scripts" / "sync-devkit.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ON = "[frontend]\nenabled = true\n"
ON_WEB = '[frontend]\nenabled = true\ndir = "web"\nsrc = "web/src/"\n'
ON_FLAT = '[frontend]\nenabled = true\ndir = "."\nsrc = "src/"\n'
OFF = "[frontend]\nenabled = false\n"
# The frontend tier's one file at the same path on both sides, whatever `src` says.
SHOW_SKILL = ".claude/skills/show/SKILL.md"


def test_the_gated_tier_is_absent_where_the_frontend_tier_is_off(tmp_path):
    """Skipped, not MISSING: that is the whole difference between a gate and an
    unconditional entry, and it is what lets devkit itself and every stackless project
    hold a manifest that names a Vite file."""
    off = _consumer(tmp_path / "off", OFF)
    assert sh.gated_paths(off) == ()
    assert sh.manifest_for(off) == tuple(sh.MANIFEST)
    assert sh.gated_paths(tmp_path / "never-configured") == ()


def test_the_gated_tier_resolves_at_the_consumers_own_source_prefix(tmp_path):
    on = _consumer(tmp_path / "on", ON_WEB)
    assert sh.frontend_src(on) == "web/src/"
    assert sh.gated_paths(on) == (
        "web/src/worktreePort.ts",
        "web/src/worktreePort.test.ts",
        SHOW_SKILL,
    )
    assert set(sh.MANIFEST) < set(sh.manifest_for(on))


def test_the_source_prefix_is_normalised_to_the_manifests_spelling(tmp_path):
    """Forward slashes and exactly one trailing `/`, whatever the TOML said: every path
    in the manifest is spelled that way, and a gated entry joins onto the prefix."""
    assert (
        sh.frontend_src(
            _consumer(tmp_path / "a", '[frontend]\nenabled = true\nsrc = "web\\\\src"\n')
        )
        == "web/src/"
    )
    assert (
        sh.frontend_src(
            _consumer(tmp_path / "b", '[frontend]\nenabled = true\nsrc = "web/src//"\n')
        )
        == "web/src/"
    )
    assert sh.frontend_src(_consumer(tmp_path / "c", OFF)) == ""


def test_the_gated_tier_is_off_until_the_bootstrap_pull_has_landed(tmp_path):
    """`sync-devkit.py` is copied into a project as the bootstrap of its FIRST pull, at
    which moment `scripts/hooks/harness_config.py` is not there to read the gate from.
    The gate answers "off" rather than raising, the first pull delivers the helper the
    gate needs, and the second pull delivers what the gate selects."""
    root = tmp_path / "fresh"
    _seed(root, ".devkit.toml", ON)
    bootstrap = _consumer_script(root, with_config=False)
    assert bootstrap.gated_paths(root) == ()
    delivered = _consumer_script(root, with_config=True)
    assert delivered.gated_paths(root) == (
        "frontend/src/worktreePort.ts",
        "frontend/src/worktreePort.test.ts",
        SHOW_SKILL,
    )


def test_devkits_own_paths_for_the_gated_tier_never_depend_on_a_consumer():
    """The unreleased-change check asks about devkit's files, and devkit keeps its own
    frontend tier off -- so `manifest_for(devkit)` would hide exactly the edits that
    check exists to catch.

    The answer is a property of `GATED_MANIFEST`, not of the repo this runs in, so it
    is asserted everywhere. Whether the files are actually *there* is the half that
    only devkit can answer -- see below."""
    assert sh.gated_source_paths() == (
        "frontend/src/worktreePort.ts",
        "frontend/src/worktreePort.test.ts",
        SHOW_SKILL,
        "scripts/desktop.py",
        "scripts/hooks/tests/test_desktop.py",
        "scripts/devkit_notify.py",
        "scripts/hooks/tests/test_devkit_notify.py",
    )


DESKTOP_ON = '[desktop]\nenabled = true\nsolution = "App.slnx"\n'
DESKTOP_FILES = ("scripts/desktop.py", "scripts/hooks/tests/test_desktop.py")
NOTIFY_FILES = ("scripts/devkit_notify.py", "scripts/hooks/tests/test_devkit_notify.py")


def test_the_desktop_gate_delivers_its_files_from_the_repo_root(tmp_path):
    """The second gate, and the reason `gated_paths` became a loop: its files are named
    from the root on both sides, so a consumer holds them where devkit does."""
    on = _consumer(tmp_path / "desk", DESKTOP_ON)
    assert sh.desktop_on(on) is True
    assert sh.gate_prefixes(on) == {"desktop": ""}
    assert sh.gated_paths(on) == DESKTOP_FILES
    assert sh.source_map(on) == {}, "the same path on both sides needs no translation"


def test_the_two_gates_resolve_independently(tmp_path):
    """One tier on says nothing about the other: a desktop project gets no Vite helper,
    and a project with both gets both, each at its own prefix."""
    both = _consumer(tmp_path / "both", ON_WEB + DESKTOP_ON)
    assert sh.gated_paths(both) == (
        "web/src/worktreePort.ts",
        "web/src/worktreePort.test.ts",
        SHOW_SKILL,
        *DESKTOP_FILES,
    )
    desk = _consumer(tmp_path / "desk", DESKTOP_ON)
    assert set(sh.gated_source_paths_off(desk)) == {
        "frontend/src/worktreePort.ts",
        "frontend/src/worktreePort.test.ts",
        SHOW_SKILL,
        "scripts/devkit_notify.py",
        "scripts/hooks/tests/test_devkit_notify.py",
    }


NOTIFY_ON = '[paths]\napp = "src/pkg/"\n[notify]\nenabled = true\n'


def test_the_notify_gate_puts_the_sender_in_the_app_package(tmp_path):
    """The sender lands where a container image built from the app package holds it, and
    is read from devkit's `scripts/`; its test is named from the root on both sides."""
    on = _consumer(tmp_path / "app", NOTIFY_ON)
    assert sh.notify_app(on) == "src/pkg/"
    assert sh.gate_prefixes(on) == {"notify": "src/pkg/", "notify-tests": ""}
    assert sh.gated_paths(on) == (
        "src/pkg/devkit_notify.py",
        "scripts/hooks/tests/test_devkit_notify.py",
    )
    assert sh.source_map(on) == {"src/pkg/devkit_notify.py": "scripts/devkit_notify.py"}


def test_the_notify_gate_is_off_unless_the_table_says_true(tmp_path):
    for table in ("", "[notify]\nenabled = false\n", '[notify]\nenabled = "yes"\n'):
        off = _consumer(tmp_path / str(len(table)), '[paths]\napp = "pkg/"\n' + table)
        assert sh.notify_app(off) == ""
        assert sh.gated_paths(off) == ()
        assert set(sh.gated_source_paths_off(off)) >= {
            "scripts/devkit_notify.py",
            "scripts/hooks/tests/test_devkit_notify.py",
        }


def test_a_consumer_whose_app_is_scripts_needs_no_translation(tmp_path):
    """devkit's own layout: the sender is at the same path on both sides."""
    same = _consumer(tmp_path / "same", '[paths]\napp = "scripts"\n[notify]\nenabled = true\n')
    assert sh.gated_paths(same) == (
        "scripts/devkit_notify.py",
        "scripts/hooks/tests/test_devkit_notify.py",
    )
    assert sh.source_map(same) == {}


def test_a_desktop_tier_typo_is_off(tmp_path):
    """`enabled = "yes"` must not vendor a release driver into the project."""
    typo = _consumer(tmp_path / "typo", '[desktop]\nenabled = "yes"\n')
    assert sh.desktop_on(typo) is False
    assert sh.gated_paths(typo) == ()


def _gated_expectations(root: Path, vendored: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(must_be_present, must_be_absent)` for the gated tier at `root`.

    Pure, and split out so the *decision* can be tested against a consumer layout. The
    check that used it inline could only ever run against the repo it lives in, and
    devkit's own frontend tier is off -- so the consumer branch was never executed by
    devkit's suite, which is how it shipped in v0.11.18 asking for devkit's path on a
    consumer's disk.
    """
    if not vendored:
        # devkit itself. The question is about ITS copy, so ask at devkit's layout.
        return sh.gated_source_paths(), ()
    # A consumer. `gated_paths` answers the present half at THIS project's layout, for
    # every tier it turns on. devkit keeps the frontend file under `frontend/src/`; a
    # project with `dir = "."` and `src = "src/"` holds the same file at
    # `src/worktreePort.ts`, and asking its disk with devkit's name is asking for
    # something it was never meant to have. Each tier it keeps off is looked for at
    # devkit's layout -- where a file delivered by mistake would have landed.
    return sh.gated_paths(root), sh.gated_source_paths_off(root)


def test_a_consumers_gated_path_is_not_devkits_and_the_two_are_not_interchangeable(tmp_path):
    """The distinction the on-disk check below was missing.

    `gated_source_paths()` answers "where does devkit keep it" and `gated_paths(root)`
    answers "where should THIS project hold it". For a single-package consumer --
    `dir = "."`, `src = "src/"`, which is roguelike -- those are different strings, and
    asking the consumer's disk with devkit's string is asking for a file that project
    was never meant to have.

    Shipped in v0.11.18 and caught by roguelike's adoption PR, whose gate went red over
    a file that was present, tracked and in the right place. Every consumer whose
    frontend is not laid out like devkit's would have failed the same way, and a
    vendored test cannot be fixed downstream -- the drift hook refuses the edit -- so
    the only way out was another release.
    """
    flat = _consumer(tmp_path / "flat", ON_FLAT)
    assert sh.gated_paths(flat) == (
        "src/worktreePort.ts",
        "src/worktreePort.test.ts",
        SHOW_SKILL,
    )
    assert set(sh.gated_paths(flat)) & set(sh.gated_source_paths()) == {SHOW_SKILL}

    # Where a consumer's layout DOES match devkit's the two agree, which is why the bug
    # survived review and every default-layout project's gate stayed green.
    same = _consumer(tmp_path / "same", ON)
    assert sh.gated_paths(same) + sh.gated_source_paths_off(same) == sh.gated_source_paths()


def test_the_on_disk_check_asks_a_flat_consumer_for_its_own_path(tmp_path):
    """The reversion check for the bug itself, not just for the two helpers.

    This is what shipped in v0.11.18: the on-disk check probed `gated_source_paths()` in
    a consumer, so roguelike -- `dir = "."`, `src = "src/"` -- had its adoption gate go
    red over a file that was present, tracked and in the right place. devkit's own suite
    could not catch it, because devkit's frontend tier is off and the consumer branch
    never ran here; extracting the decision is what makes it reachable.
    """
    flat = _consumer(tmp_path / "flat", ON_FLAT)
    _seed(flat, sh.VERSION_FILE, "abc123")

    present, absent = _gated_expectations(flat, vendored=True)

    assert present == ("src/worktreePort.ts", "src/worktreePort.test.ts", SHOW_SKILL)
    # Derived, not listed: a literal here went red the day a third gate (notify) landed.
    on = ("frontend/", SHOW_SKILL)
    off = tuple(p for p in sh.gated_source_paths() if not p.startswith(on))
    assert absent == off, "only the tiers it keeps off are looked for as a leak"
    assert set(DESKTOP_FILES + NOTIFY_FILES) <= set(absent)
    assert "frontend/src/worktreePort.ts" not in present


def test_the_on_disk_check_still_asks_devkit_for_devkits_own_path(tmp_path):
    """The other side: with no `DEVKIT_VERSION` the subject is devkit, whose copy really
    does live under `frontend/src/`."""
    present, absent = _gated_expectations(REPO_ROOT, vendored=False)
    assert present == sh.gated_source_paths()
    assert absent == ()


def test_a_consumer_with_the_tier_off_is_checked_for_a_leak_at_devkits_layout(tmp_path):
    """With the tier off there is no consumer-side path to name, so the only useful
    question is whether devkit's copy leaked in."""
    off = _consumer(tmp_path / "off", OFF)
    _seed(off, sh.VERSION_FILE, "abc123")

    present, absent = _gated_expectations(off, vendored=True)

    assert present == ()
    assert absent == sh.gated_source_paths()


def test_every_gated_path_is_on_disk_exactly_where_it_should_be():
    """Whether a gated file is present is a question with an answer in every checkout --
    a different answer, which is why this is one assertion and not a skip.

    In devkit there is no `DEVKIT_VERSION` (the stamp records the upstream commit a
    vendored copy came from, and the source of truth has no upstream) and the file must
    be there: the release check in `new-project.py` reads these paths off devkit's own
    worktree, so a name with no file behind it reports "no unreleased change" about a
    file that cannot be vendored at all. devkit's own `[frontend]` tier being off is
    exactly why `gated_source_paths()` exists and does not gate on it.

    In a consumer the file is present iff that project's frontend tier is on, which is
    the gate doing its job in both directions -- a `bare` project that received it would
    mean the gate leaks, and a `fullstack` one that did not would mean the pull skipped
    a file it was supposed to deliver. Asserting bare presence here instead is what
    turned every generated project's first gate red on arrival.
    """
    present, absent = _gated_expectations(REPO_ROOT, (REPO_ROOT / sh.VERSION_FILE).exists())
    for rel in present:
        assert (REPO_ROOT / rel).is_file(), f"{rel} is missing -- run sync-devkit.py --pull"
    for rel in absent:
        assert not (REPO_ROOT / rel).is_file(), f"{rel} arrived -- the manifest gate leaks"


def test_a_pull_delivers_the_gated_file_only_where_the_tier_is_on(tmp_path, monkeypatch):
    """End to end through `main`, against a source repo that carries the file."""
    src = _repo(
        tmp_path / "src",
        tag="v0.5.3",
        files={
            "scripts/hooks/x.py": "upstream",
            "frontend/src/worktreePort.ts": "vendored",
            "frontend/src/worktreePort.test.ts": "vendored test",
            SHOW_SKILL: "vendored skill",
        },
    )
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    on = _consumer(tmp_path / "on", ON)
    _seed(on, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", on)
    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert (on / "frontend" / "src" / "worktreePort.ts").read_text(encoding="utf-8") == "vendored"
    assert "frontend/src/worktreePort.ts" in sh.read_receipt(on)
    assert sh.main(["--check", "--src", str(src)]) == 0

    off = _consumer(tmp_path / "off", OFF)
    _seed(off, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", off)
    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert not (off / "frontend").exists()
    assert sh.main(["--check", "--src", str(src)]) == 0


# --- the two layouts are not the same path ------------------------------------
#
# devkit keeps its copy at `frontend/src/`; a single-package consumer sets
# `dir = "."` and wants it at `src/`. Both sides used to be probed with the
# consumer's spelling, so devkit was asked for a file it has never had at that name.


def test_the_source_map_is_empty_where_both_layouts_agree(tmp_path):
    """Every MANIFEST entry, and a consumer whose `src` is devkit's own, need no
    translation -- an entry in the map would be a rename waiting to happen."""
    assert sh.source_map(_consumer(tmp_path / "off", OFF)) == {}
    assert sh.source_map(_consumer(tmp_path / "default", ON)) == {}


def test_the_source_map_translates_a_consumer_whose_layout_differs(tmp_path):
    """Keyed by the consumer's path, valued at devkit's -- the direction every caller
    needs, since the manifest is spelled at the consumer's layout throughout."""
    assert sh.source_map(_consumer(tmp_path / "web", ON_WEB)) == {
        "web/src/worktreePort.ts": "frontend/src/worktreePort.ts",
        "web/src/worktreePort.test.ts": "frontend/src/worktreePort.test.ts",
    }


def test_copy_ends_remaps_only_the_devkit_side_of_each_direction():
    """The direction is the whole of it. `manifest` is spelled at the consumer's layout,
    so a pull reads devkit's spelling and writes the consumer's, and a push does the
    reverse -- remapping both ends, or the wrong one, silently relocates the file."""
    sources = {"src/worktreePort.ts": "frontend/src/worktreePort.ts"}

    assert sh.copy_ends("src/worktreePort.ts", sources, pull=True) == (
        "frontend/src/worktreePort.ts",
        "src/worktreePort.ts",
    )
    assert sh.copy_ends("src/worktreePort.ts", sources, pull=False) == (
        "src/worktreePort.ts",
        "frontend/src/worktreePort.ts",
    )


def test_copy_ends_leaves_an_unmapped_entry_identical_on_both_sides():
    """Every MANIFEST entry takes this path, so the untranslated case is the common one
    and must not depend on the map having a key for it."""
    for pull in (True, False):
        assert sh.copy_ends("scripts/hooks/stop.py", {}, pull=pull) == (
            "scripts/hooks/stop.py",
            "scripts/hooks/stop.py",
        )


def test_a_single_package_consumer_adopts_the_gated_tier(tmp_path, monkeypatch):
    """The regression, and it is roguelike's exact shape: `dir = "."`, `src = "src/"`.

    It stopped the v0.11.17 adoption pass after the release itself had succeeded -- the
    pull skipped both files as absent from the shared repo, and the commit gate then
    reported them MISSING from a repo that has always carried them at `frontend/src/`.
    """
    src = _repo(
        tmp_path / "src",
        tag="v0.5.3",
        files={
            "scripts/hooks/x.py": "upstream",
            "frontend/src/worktreePort.ts": "vendored",
            "frontend/src/worktreePort.test.ts": "vendored test",
            SHOW_SKILL: "vendored skill",
        },
    )
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    flat = _consumer(tmp_path / "flat", '[frontend]\nenabled = true\ndir = "."\nsrc = "src/"\n')
    _seed(flat, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", flat)

    assert sh.main(["--pull", "--src", str(src)]) == 0
    assert (flat / "src" / "worktreePort.ts").read_text(encoding="utf-8") == "vendored"
    assert (flat / "src" / "worktreePort.test.ts").read_text(encoding="utf-8") == "vendored test"
    # Never at devkit's layout: the consumer's own prefix is the whole point of the gate.
    assert not (flat / "frontend").exists()
    assert "src/worktreePort.ts" in sh.read_receipt(flat)
    # The half that actually failed: the gate must not call these MISSING.
    assert sh.main(["--check", "--src", str(src)]) == 0


def test_a_check_reports_real_drift_at_the_translated_path(tmp_path, monkeypatch):
    """The mapping may not become a blind spot: an edit to the consumer's copy is still
    drift against devkit's, even though the two are at different paths."""
    src = _repo(
        tmp_path / "src",
        tag="v0.5.3",
        files={
            "scripts/hooks/x.py": "upstream",
            "frontend/src/worktreePort.ts": "vendored",
            "frontend/src/worktreePort.test.ts": "vendored test",
            SHOW_SKILL: "vendored skill",
        },
    )
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    flat = _consumer(tmp_path / "flat", '[frontend]\nenabled = true\ndir = "."\nsrc = "src/"\n')
    _seed(flat, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", flat)
    assert sh.main(["--pull", "--src", str(src)]) == 0

    (flat / "src" / "worktreePort.ts").write_text("locally edited", encoding="utf-8")
    drifted, missing, _ = sh.classify(src, flat, sh.manifest_for(flat))

    assert "src/worktreePort.ts" in drifted
    assert missing == []


def test_a_push_sends_the_gated_file_back_to_devkits_layout(tmp_path, monkeypatch):
    """The mirror direction. A project that authored a fix to its copy has to land it
    where devkit keeps it, or the next release vendors the old bytes back out."""
    src = _repo(
        tmp_path / "src",
        tag="v0.5.3",
        files={
            "scripts/hooks/x.py": "upstream",
            "frontend/src/worktreePort.ts": "vendored",
            "frontend/src/worktreePort.test.ts": "vendored test",
            SHOW_SKILL: "vendored skill",
        },
    )
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    flat = _consumer(tmp_path / "flat", '[frontend]\nenabled = true\ndir = "."\nsrc = "src/"\n')
    _seed(flat, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", flat)
    assert sh.main(["--pull", "--src", str(src)]) == 0
    (flat / "src" / "worktreePort.ts").write_text("authored here", encoding="utf-8")

    assert sh.main(["--push", "--src", str(src)]) == 0
    assert (src / "frontend" / "src" / "worktreePort.ts").read_text(
        encoding="utf-8"
    ) == "authored here"
    assert not (src / "src").exists()


# --- the seams main() was split along -----------------------------------------
# Seven consecutive raises of this module's structural baseline recorded the same
# deferral, each citing the bootstrap constraint -- `sync-devkit.py` is copied ALONE
# into a project for its first `--pull`, so it cannot import a sibling. That was never
# why `main` was 271 lines at complexity 74: the shape was one function holding four
# independent modes, and splitting *within the file* costs the bootstrap nothing. The
# end-to-end tests above still drive `main`; these name the pieces, so a later change
# to one of them fails here rather than somewhere downstream of a mode nobody ran.


def test_the_parser_answers_every_mode_and_defaults_to_check():
    parser = sh.build_parser()
    assert parser.parse_args([]).check is False, "--check is the default by absence"
    for flag in ("--pull", "--push", "--list", "--check"):
        chosen = parser.parse_args([flag])
        assert getattr(chosen, flag.lstrip("-")) is True
    assert parser.parse_args(["--pull", "--allow-dirty"]).allow_dirty is True
    assert parser.parse_args(["--pull", "--allow-untagged"]).allow_untagged is True


def test_the_modes_are_mutually_exclusive(capsys):
    """One argparse group, so a contradictory invocation fails at parse time rather
    than picking whichever branch `main` happened to test first."""
    with pytest.raises(SystemExit):
        sh.build_parser().parse_args(["--pull", "--push"])
    assert "not allowed with" in capsys.readouterr().err


def test_run_list_prints_the_manifest_and_where_it_would_compare(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "local")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)

    assert sh.run_list(tmp_path / "src", ("scripts/hooks/x.py",)) == 0
    out = capsys.readouterr().out
    assert "scripts/hooks/x.py" in out
    assert str(tmp_path / "src") in out


def test_run_list_without_a_source_still_lists(tmp_path, monkeypatch, capsys):
    """`--list` is the one mode that must answer before adoption: it is how somebody
    finds out what adopting would copy."""
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)
    assert sh.run_list(None, ("scripts/hooks/x.py",)) == 0
    assert "(unset)" in capsys.readouterr().out


def test_an_unadopted_project_with_no_source_is_clean(tmp_path, monkeypatch, capsys):
    """Before adoption there is nothing to compare, and every mode no-ops clean -- so a
    project generated an hour ago passes its own PR gate."""
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)
    assert sh.unconfigured_verdict() == 0
    assert "nothing to do" in capsys.readouterr().out


def test_an_adopted_project_with_no_source_says_nothing_was_checked(tmp_path, monkeypatch, capsys):
    """The same silence is a lie once the stamp exists: the project HAS vendored files
    and `--check` is the gate over them, so exit 0 would report a comparison that never
    ran. `DEVKIT_VERSION` is what separates the two, and it is committed -- an unset
    source is a property of the machine."""
    (tmp_path / sh.VERSION_FILE).write_text("abc1234\n", encoding="utf-8")
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)

    assert sh.unconfigured_verdict() == 1
    assert "NOTHING WAS CHECKED" in capsys.readouterr().out


def test_pull_refusal_names_each_refusal_and_each_override(tmp_path, capsys):
    """Both guards, at the seam rather than through `main`, including that each
    `--allow-` flag lifts exactly its own refusal and not the other's."""
    dirty = _repo(tmp_path / "dirty", tag="v9.9.9")
    (dirty / "f.txt").write_text("uncommitted")
    assert sh.pull_refusal(dirty, allow_dirty=False, allow_untagged=False) == 2
    assert "uncommitted changes" in capsys.readouterr().err
    assert sh.pull_refusal(dirty, allow_dirty=True, allow_untagged=False) == 0

    untagged = _repo(tmp_path / "untagged")
    assert sh.pull_refusal(untagged, allow_dirty=False, allow_untagged=False) == 2
    said = capsys.readouterr().err
    assert "not tagged" in said
    assert "--src <a clean clone at that tag>" in said, "b5fabd41: the way through is named"
    assert sh.pull_refusal(untagged, allow_dirty=True, allow_untagged=False) == 2, (
        "--allow-dirty must not excuse an untagged source"
    )
    assert sh.pull_refusal(untagged, allow_dirty=False, allow_untagged=True) == 0

    clean = _repo(tmp_path / "clean", tag="v9.9.9")
    assert sh.pull_refusal(clean, allow_dirty=False, allow_untagged=False) == 0


def test_copy_manifest_swaps_only_the_ends(tmp_path, monkeypatch):
    """The one genuinely symmetric half, which is why both directions share it and
    nothing else."""
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "local")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)

    copied, _, failed = sh.copy_manifest(src, ("scripts/hooks/x.py",), pull=True)
    assert copied == ["scripts/hooks/x.py"] and not failed
    assert (repo / "scripts/hooks/x.py").read_text() == "upstream"

    (repo / "scripts/hooks/x.py").write_text("authored here", encoding="utf-8")
    sh.copy_manifest(src, ("scripts/hooks/x.py",), pull=False)
    assert (src / "scripts/hooks/x.py").read_text() == "authored here"


def test_apply_push_does_none_of_what_adoption_does(tmp_path, monkeypatch):
    """A push is a devkit author sending one change home. Every other side effect in
    `apply_pull` describes a consumer adopting a release, and doing any of them here
    would have this project rewrite its own source."""
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "authored here")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)

    outcome = sh.apply_push(src, ("scripts/hooks/x.py",))
    assert outcome.pull is False
    assert outcome.copied == ["scripts/hooks/x.py"]
    assert (outcome.removed, outcome.unwired, outcome.seeded) == ([], [], None)
    assert not (repo / sh.VERSION_FILE).exists(), "a push must never stamp the pusher"


def test_apply_sync_routes_to_the_direction_it_was_given(tmp_path, monkeypatch):
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "local")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.apply_sync(src, ("scripts/hooks/x.py",), pull=False).pull is False
    assert sh.apply_sync(src, ("scripts/hooks/x.py",), pull=True).pull is True


def test_apply_pull_stamps_before_it_seeds(tmp_path, monkeypatch):
    """The ordering constraint the ternaries used to hide. `structure_check` keys its
    vendored-path skip off `DEVKIT_VERSION`, so a baseline seeded while the stamp is
    absent grandfathers every vendored module into the consumer's numbers -- and the
    moment the stamp lands the gate stops scanning them, so every one of those keys
    reads as stale and a freshly generated project is red on arrival."""
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "local")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))
    order: list[str] = []

    def note_seed(_root):
        order.append("seed")
        assert (repo / sh.VERSION_FILE).is_file(), "the stamp must land before the seeds"
        return None

    monkeypatch.setattr(sh, "seed_untested_baseline", note_seed)
    monkeypatch.setattr(sh, "seed_structure_baseline", lambda _root: order.append("structure"))
    monkeypatch.setattr(sh, "tighten_structure_baseline", lambda _root: None)

    outcome = sh.apply_pull(src, ("scripts/hooks/x.py",))
    assert order == ["seed", "structure"]
    assert outcome.pull is True


def test_finalise_pull_records_the_tag_in_the_receipt_not_the_stamp(tmp_path, monkeypatch):
    """`DEVKIT_VERSION` is the SHA, always. The tag goes in the receipt, where
    `stale_pin` reads it."""
    src = _repo(tmp_path / "src", tag="v0.5.3")
    repo = tmp_path / "proj"
    _seed(repo, sh.PRECOMMIT_FILE, CONFIG)
    monkeypatch.setattr(sh, "REPO_ROOT", repo)

    sh.finalise_pull(src, ("scripts/hooks/x.py",))
    assert "v0.5.3" in (repo / sh.RECEIPT_FILE).read_text(encoding="utf-8")
    assert "v0.5.3" in (repo / sh.PRECOMMIT_FILE).read_text(encoding="utf-8")


def test_report_sync_names_every_file_a_reader_could_act_on(capsys):
    outcome = sh.SyncOutcome(
        copied=["a.py"],
        skipped=["b.py"],
        removed=[],
        preserved=["c.py"],
        unvendored=["d.py"],
        unwired=["unwired a hook"],
        blocks_written=[],
        blocks_failed=[],
        codex_regenerated=True,
        seeded=3,
        seeded_structure=4,
        tightened=(2, 1),
        pull=True,
        reconciled=(5, 6),
    )
    sh.report_sync(outcome)
    out = capsys.readouterr().out
    assert "pulled 1 file(s)" in out
    assert "(absent) b.py" in out
    assert "(preserved local edit) c.py" in out
    assert "now yours" in out and "d.py" in out
    assert "unwired a hook" in out
    assert sh.CODEX_HOOKS_FILE in out
    assert "3 symbol(s)" in out
    assert "4 finding(s) grandfathered" in out
    assert "dropped 2 line(s)" in out
    assert "dropped 5 line(s) now covered, recorded 6 gap(s) this pull revealed" in out


def test_report_failed_blocks_is_silent_and_green_when_every_block_landed(capsys):
    assert sh.report_failed_blocks([]) == 0
    assert capsys.readouterr().err == ""


def test_a_block_that_did_not_land_is_red_and_names_the_missing_markers(capsys):
    """`--pull` cannot fix this and the exit code must not claim success: a configured
    block that could not be spliced leaves the destination carrying no policy at all."""
    assert sh.report_failed_blocks(["CLAUDE.md#engineering"]) == 1
    err = capsys.readouterr().err
    assert "CLAUDE.md#engineering" in err
    assert "devkit:begin" in err


def test_check_findings_gathers_without_saying_anything(tmp_path, monkeypatch, capsys):
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "upstream"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "drifted")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)

    found = sh.check_findings(src, ("scripts/hooks/x.py",))
    assert found.drifted == ["scripts/hooks/x.py"]
    assert found.upstream is True and found.clean is False
    assert capsys.readouterr().out == "", "gathering must not print; reporting prints"


def test_findings_with_nothing_wrong_are_clean(tmp_path, monkeypatch):
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "same"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "same")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)

    found = sh.check_findings(src, ("scripts/hooks/x.py",))
    assert found.clean and not found.upstream


def test_local_faults_alone_are_red_but_not_upstream_drift(tmp_path, monkeypatch):
    """`--pull` fixes a local fault only incidentally. Telling someone to adopt upstream
    when nothing upstream differs is the advice that gets a red gate reclassified as
    noise, so the two are separate properties."""
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "same"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "same")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "local_faults", lambda _root: ([("x", "a hook is unwired")], "1 fault"))

    found = sh.check_findings(src, ("scripts/hooks/x.py",))
    assert not found.upstream
    assert not found.clean


def test_report_findings_gives_upstream_drift_the_pull_remedy(capsys):
    sh.report_findings(
        sh.CheckFindings(
            drifted=["a.py"],
            missing=["b.py"],
            retired=["c.py"],
            receipt_retired=["d.py"],
            block_drifted=["CLAUDE.md#x"],
            block_unusable=["CLAUDE.md#y"],
            block_ok=[],
            local=[],
            local_summary="",
        )
    )
    err = capsys.readouterr().err
    assert "DRIFT   a.py" in err
    assert "MISSING b.py" in err
    assert "RETIRED c.py" in err and "RETIRED d.py" in err
    assert "--pull cannot fix this" in err
    assert "to adopt upstream" in err


def test_report_findings_does_not_send_a_local_fault_at_upstream(capsys):
    sh.report_findings(
        sh.CheckFindings(
            drifted=[],
            missing=[],
            retired=[],
            receipt_retired=[],
            block_drifted=[],
            block_unusable=[],
            block_ok=[],
            local=[("x", "a hook is unwired")],
            local_summary="1 local fault",
        )
    )
    err = capsys.readouterr().err
    assert "a hook is unwired" in err
    assert "adopt upstream" not in err
    assert "1 local fault" in err


def test_report_stale_pin_is_silent_when_the_pin_is_current(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)
    sh.report_stale_pin()
    assert capsys.readouterr().err == ""


def test_a_stale_pin_is_named_before_the_file_list(tmp_path, monkeypatch, capsys):
    """It changes what the file list *means*: every file added upstream since the pin
    looks like drift, and re-pulling -- the fix the listing implies -- fixes none of it."""
    monkeypatch.setattr(sh, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sh, "stale_pin", lambda _root: ("v0.1.0", "v0.9.9"))
    sh.report_stale_pin()
    err = capsys.readouterr().err
    assert "pins v0.1.0" in err and "bump the pin to v0.9.9" in err
    assert "re-pulling will not fix them" in err


def test_run_check_and_run_sync_are_what_main_dispatches_to(tmp_path, monkeypatch):
    """The dispatch itself, so a mode wired to the wrong helper fails here."""
    src = _repo(tmp_path / "src", tag="v9.9.9", files={"scripts/hooks/x.py": "same"})
    repo = tmp_path / "proj"
    _seed(repo, "scripts/hooks/x.py", "same")
    monkeypatch.setattr(sh, "REPO_ROOT", repo)
    monkeypatch.setattr(sh, "MANIFEST", ("scripts/hooks/x.py",))

    assert sh.run_check(src, ("scripts/hooks/x.py",)) == 0
    assert sh.main(["--check", "--src", str(src)]) == 0
    assert sh.run_sync(src, ("scripts/hooks/x.py",), pull=False) == 0


# --- the path lists live in `devkit_manifest.py` ------------------------------
# Cut out of the tool because every vendored file was a raise of its `file_lines`
# baseline. The tool re-exports the names, and exactly one pull per consumer can see
# the tool without the list: the one whose OLD tool copied the new tool in and did not
# know the list existed. That pull must take the list from its source or not run --
# an empty list reads every receipt entry as retired and deletes it.

dm = load_module("scripts/devkit_manifest.py")


def test_the_path_lists_are_devkit_manifests_own():
    """Re-exported rather than copied, so there is one list; and bound in this module's
    globals, so every `monkeypatch.setattr(sh, "MANIFEST", ...)` above still drives it."""
    assert sh.MANIFEST is dm.MANIFEST
    assert sh.RETIRED_PATHS is dm.RETIRED_PATHS
    assert sh.GATED_MANIFEST is dm.GATED_MANIFEST
    assert (sh.FRONTEND_GATE, sh.DEFAULT_FRONTEND_SRC, sh.DESKTOP_GATE) == (
        dm.FRONTEND_GATE,
        dm.DEFAULT_FRONTEND_SRC,
        dm.DESKTOP_GATE,
    )


def test_every_gate_names_where_devkit_keeps_its_files():
    """A gate with no prefix entry would resolve from the root by default -- right for the
    desktop gate, silently wrong for one whose files live under a tier's own source."""
    assert set(sh.GATED_MANIFEST) == set(sh.DEFAULT_GATE_PREFIX)


def test_a_list_that_predates_the_desktop_gate_still_loads():
    """The list a first pull loads can be the consumer's old one, with no `DESKTOP_GATE`
    and no desktop entry: the tool must still resolve every gate it knows of."""
    assert BOOTSTRAP_LISTS.count("DESKTOP_GATE") == 0
    assert sh.GATED_MANIFEST.get("desktop") is not None
    assert {"frontend": ()}.get(sh.DESKTOP_GATE, ()) == ()


def test_the_list_is_vendored_beside_the_tool_that_reads_it():
    assert {"scripts/sync-devkit.py", "scripts/devkit_manifest.py"} <= set(sh.MANIFEST)


def test_the_lists_structure_check_reads_stay_literals():
    """`structure_check.vendored_paths` reads these off the SOURCE with
    `ast.literal_eval` in every consumer; an expression here is an empty exemption."""
    tree = ast.parse((REPO_ROOT / "scripts" / "devkit_manifest.py").read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            if node.target.id in ("MANIFEST", "GATED_MANIFEST"):
                found[node.target.id] = ast.literal_eval(node.value)
    assert tuple(found["MANIFEST"]) == sh.MANIFEST
    assert found["GATED_MANIFEST"] == sh.GATED_MANIFEST


BOOTSTRAP_LISTS = """\
MANIFEST = ("scripts/hooks/x.py", "scripts/sync-devkit.py", "scripts/devkit_manifest.py")
RETIRED_PATHS = ()
FRONTEND_GATE = "frontend"
DEFAULT_FRONTEND_SRC = "frontend/src/"
GATED_MANIFEST = {"frontend": ()}
"""


def _bootstrap(tmp_path: Path) -> tuple[Path, Path]:
    """`(src, proj)`: a consumer holding the new tool and not its list, and the source.

    A short list in the source, so a run that read it is told apart from one that read
    the real MANIFEST; a plain directory, hence `--allow-untagged` on every pull.
    """
    tool = (REPO_ROOT / "scripts" / "sync-devkit.py").read_bytes()
    src, proj = tmp_path / "src", tmp_path / "proj"
    for root in (src, proj):
        _seed(root, "scripts/hooks/x.py", "vendored\n")
        (root / "scripts" / "sync-devkit.py").write_bytes(tool)
    _seed(src, "scripts/devkit_manifest.py", BOOTSTRAP_LISTS)
    return src, proj


def _run_copy(proj: Path, *args: str, env: dict[str, str] | None = None):
    """The consumer's own copy, as a process: only a fresh interpreter has no list."""
    clean = {k: v for k, v in os.environ.items() if k != sh.SRC_ENV}
    return subprocess.run(
        [sys.executable, str(proj / "scripts" / "sync-devkit.py"), *args],
        capture_output=True,
        text=True,
        env={**clean, **(env or {})},
        check=False,
    )


def test_a_bootstrap_run_reads_the_list_from_src(tmp_path):
    src, proj = _bootstrap(tmp_path)
    result = _run_copy(proj, "--list", "--src", str(src))
    assert result.returncode == 0, result.stderr
    assert "scripts/hooks/x.py" in result.stdout
    assert "scripts/hooks/harness_config.py" not in result.stdout, "not the source's list"


def test_a_bootstrap_run_reads_the_list_from_devkit_dir(tmp_path):
    src, proj = _bootstrap(tmp_path)
    result = _run_copy(proj, "--list", env={sh.SRC_ENV: str(src)})
    assert result.returncode == 0, result.stderr
    assert "scripts/hooks/x.py" in result.stdout


def test_a_bootstrap_run_with_no_source_refuses_rather_than_running_on_nothing(tmp_path):
    _, proj = _bootstrap(tmp_path)
    sh.write_receipt(proj, ("scripts/hooks/x.py",))
    for args in (("--pull", "--allow-untagged"), ("--list", "--src", str(tmp_path / "none"))):
        result = _run_copy(proj, *args)
        assert result.returncode != 0, args
        assert "devkit_manifest.py" in result.stderr
        assert "--src" in result.stderr and sh.SRC_ENV in result.stderr
        assert "Traceback" not in result.stderr
    assert (proj / "scripts/hooks/x.py").is_file()


def test_the_bootstrap_pull_keeps_every_vendored_file_and_delivers_the_list(tmp_path):
    """The regression the refusal exists for: the receipt names files the list must
    still name, or `remove_receipt_retired` deletes them as retired."""
    src, proj = _bootstrap(tmp_path)
    sh.write_receipt(proj, ("scripts/hooks/x.py", "scripts/sync-devkit.py"))

    result = _run_copy(proj, "--pull", "--src", str(src), "--allow-untagged")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (proj / "scripts/hooks/x.py").read_text() == "vendored\n"
    assert (proj / "scripts/devkit_manifest.py").read_bytes() == (
        src / "scripts/devkit_manifest.py"
    ).read_bytes()
    assert "scripts/devkit_manifest.py" in sh.read_receipt(proj)
    # The run after it imports the list it now holds, with no source at all.
    assert _run_copy(proj, "--list").returncode == 0


def test_a_by_path_load_without_the_list_raises_import_error(tmp_path, monkeypatch):
    """Not a `SystemExit`: `new-project.py` and `workspace-status.py` load this script
    in-process and handle `ImportError`, and an exit would take them down with it."""
    _, proj = _bootstrap(tmp_path)
    scripts = (REPO_ROOT / "scripts").resolve()
    monkeypatch.delitem(sys.modules, "devkit_manifest")
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p and Path(p).resolve() != scripts])
    monkeypatch.setattr(sys, "argv", ["tool"])
    monkeypatch.delenv(sh.SRC_ENV, raising=False)
    spec = importlib.util.spec_from_file_location(
        "_bootstrap_copy", proj / "scripts/sync-devkit.py"
    )
    assert spec is not None and spec.loader is not None
    with pytest.raises(ImportError, match=r"devkit_manifest\.py"):
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
