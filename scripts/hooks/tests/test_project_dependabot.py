"""Tests for scripts/project_dependabot.py -- the pull's pass over `.github/dependabot.yml`.

The file is rendered once from a template and never vendored, while the vendored contract
test holds every consumer to a floor-keeping strategy. The pass is what lets a project
generated before the template carried one survive the pull that delivers the test.
"""

from pathlib import Path

from conftest import load_module
from test_ci_workflow_contract import FLOOR_KEEPING, FLOOR_RAISING_ECOSYSTEMS, _floor_raisers

pd = load_module("scripts/project_dependabot.py")

# What the template rendered before it carried a strategy: the v0.11.31 shape the upgrade
# rehearsal adopts this tree into.
RENDERED_BEFORE = """\
# Dependency updates, one ecosystem per manifest this project actually has.
version: 2
updates:
  - package-ecosystem: uv
    directory: /
    schedule:
      interval: weekly
    assignees:
      - owner
    groups:
      minor-and-patch:
        update-types:
          - "minor"
          - "patch"

  # The actions the workflows pin.
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
"""


def _project(root: Path, text: str) -> Path:
    path = root / pd.DEPENDABOT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return root


def _read(root: Path) -> str:
    return (root / pd.DEPENDABOT_FILE).read_bytes().decode("utf-8")


def test_the_pass_agrees_with_the_contract_it_exists_to_satisfy():
    """Two copies of one policy, one per vendored file; this is what holds them together."""
    assert pd.FLOOR_RAISING_ECOSYSTEMS == FLOOR_RAISING_ECOSYSTEMS
    assert pd.FLOOR_KEEPING_STRATEGY in FLOOR_KEEPING


def test_a_project_rendered_before_the_strategy_passes_the_contract_after_the_pull(tmp_path):
    """The upgrade rehearsal's failure: adopting the contract test from v0.11.31."""
    root = _project(tmp_path, RENDERED_BEFORE)
    assert _floor_raisers(_read(root)) == ["uv (no versioning-strategy)"]

    notes = pd.dependabot_pass(root)

    assert notes == [f"(floor-keeping versioning-strategy) {pd.DEPENDABOT_FILE}: uv"]
    assert _floor_raisers(_read(root)) == []


def test_the_line_lands_under_the_head_at_the_entrys_key_column():
    text, added = pd.with_floor_keeping(RENDERED_BEFORE)
    assert added == ["uv"]
    assert "  - package-ecosystem: uv\n    versioning-strategy: lockfile-only\n" in text
    # Everything else is the project's own and comes back untouched, comments included.
    assert text.replace("    versioning-strategy: lockfile-only\n", "") == RENDERED_BEFORE


def test_a_second_pass_changes_nothing(tmp_path):
    root = _project(tmp_path, RENDERED_BEFORE)
    pd.dependabot_pass(root)
    once = _read(root)
    assert pd.dependabot_pass(root) == []
    assert _read(root) == once


# The pre-commit entry the template rendered until 2026-12-24, between two neighbours.
RENDERED_PRE_COMMIT = """\
updates:
  - package-ecosystem: uv
    versioning-strategy: lockfile-only
    groups:
      minor-and-patch:
        update-types:
          - "minor"
          - "patch"

  # The revs `.pre-commit-config.yaml` pins.
  - package-ecosystem: pre-commit
    directory: /
    ignore:
      - dependency-name: "*devkit*"
    groups:
      minor-and-patch:
        update-types:
          - "minor"
          - "patch"

  - package-ecosystem: github-actions
    directory: /
    groups:
      minor-and-patch:
        update-types:
          - "minor"
          - "patch"
"""
BY_TYPE = '        update-types:\n          - "minor"\n          - "patch"\n'
BY_NAME = '        patterns:\n          - "*"\n'
LESS_ONE = BY_NAME + '        exclude-patterns:\n          - "*/pre-commit-hooks"\n'


def test_the_pre_commit_group_devkit_rendered_is_regrouped_by_name(tmp_path):
    """819f3d96: Dependabot's version class rejects `v0.16.0`, so an `update-types` group
    held no hook, and ruff's minor came as a PR of its own in four projects."""
    head, pre_commit, actions = RENDERED_PRE_COMMIT.partition("  - package-ecosystem: pre-commit")
    expected = head + pre_commit + actions.replace(BY_TYPE, BY_NAME, 1)
    root = _project(tmp_path, RENDERED_PRE_COMMIT)

    assert pd.dependabot_pass(root) == [f"(pre-commit group by name) {pd.DEPENDABOT_FILE}"]

    assert _read(root) == expected, "the uv and actions groups are kept: their versions parse"
    assert pd.dependabot_pass(root) == [], "a second pull has nothing to change"


def test_the_exclusion_devkit_rendered_for_a_day_is_dropped_with_its_reason(tmp_path):
    """f032dc4e: `pre-commit-hooks` was left out as mostly majors; v4.0.1 to v4.6.0 were
    seven minors and patches in a row, and each would have come as a PR of its own."""
    grouped = RENDERED_PRE_COMMIT.replace(
        BY_TYPE + "\n  - package-ecosystem: github-actions",
        LESS_ONE + "\n  - package-ecosystem: github-actions",
    )
    pins = "  # The revs `.pre-commit-config.yaml` pins.\n"
    why = " `pre-commit-hooks` stays out: its{}releases are mostly majors.\n"
    # On one line as the template had it, and wrapped as one project copied it.
    for number, gap in enumerate((" ", "\n  # ")):
        text = grouped.replace(pins, pins.rstrip("\n") + why.format(gap))
        assert text.count("stays out") == 1
        root = _project(tmp_path / str(number), text)

        assert pd.dependabot_pass(root) == [f"(pre-commit group by name) {pd.DEPENDABOT_FILE}"]

        assert _read(root) == grouped.replace(LESS_ONE, BY_NAME)
        assert pd.dependabot_pass(root) == []


def test_a_wrapped_reason_is_dropped_from_a_crlf_file_too():
    entry = "  - package-ecosystem: pre-commit\n    groups:\n      minor-and-patch:\n"
    why = (
        "  # Grouped by name. `pre-commit-hooks` stays out: its\n  # releases are mostly majors.\n"
    )
    text = ("updates:\n" + why + entry + LESS_ONE).replace("\n", "\r\n")
    kept = "updates:\n  # Grouped by name.\n" + entry + BY_NAME
    assert pd.with_named_hook_group(text) == kept.replace("\n", "\r\n")


def test_both_edits_are_made_and_noted_in_one_pass(tmp_path):
    root = _project(
        tmp_path,
        RENDERED_PRE_COMMIT.replace("    versioning-strategy: lockfile-only\n", ""),
    )
    assert pd.dependabot_pass(root) == [
        f"(floor-keeping versioning-strategy) {pd.DEPENDABOT_FILE}: uv",
        f"(pre-commit group by name) {pd.DEPENDABOT_FILE}",
    ]
    text = _read(root)
    assert "versioning-strategy: lockfile-only\n" in text
    assert text.count(BY_NAME) == 1


def test_a_regrouped_file_keeps_its_line_endings_and_needs_no_last_newline():
    crlf = RENDERED_PRE_COMMIT.replace("\n", "\r\n")
    assert pd.with_named_hook_group(crlf) == pd.with_named_hook_group(RENDERED_PRE_COMMIT).replace(
        "\n", "\r\n"
    )
    entry = "updates:\n  - package-ecosystem: pre-commit\n    groups:\n      minor-and-patch:\n"
    assert pd.with_named_hook_group(entry + BY_TYPE.rstrip("\n")) == entry + BY_NAME


def test_a_pre_commit_group_the_project_wrote_is_kept():
    """Only the exact block devkit rendered is devkit's mistake to fix."""
    entry = "updates:\n  - package-ecosystem: pre-commit\n    groups:\n"
    group = "      minor-and-patch:\n"
    for own in (
        "      hooks:\n" + BY_TYPE,
        group + BY_NAME,
        group + LESS_ONE + '          - "*/mirrors-mypy"\n',
        group + LESS_ONE.replace("pre-commit-hooks", "mirrors-mypy"),
        group + '        update-types:\n          - "patch"\n',
        group + BY_TYPE + '        patterns:\n          - "*ruff*"\n',
        group + BY_TYPE + '      rest:\n        patterns:\n          - "*"\n',
        group + "        # one PR for the lot\n" + BY_TYPE,
    ):
        assert pd.with_named_hook_group(entry + own) == entry + own


def test_a_strategy_the_project_chose_is_kept_whatever_it_is():
    """Its decision, as with a settings key: the contract test names a bad one."""
    for strategy in ("lockfile-only", "increase", "widen"):
        text = RENDERED_BEFORE.replace(
            "    directory: /\n", f"    versioning-strategy: {strategy}\n    directory: /\n", 1
        )
        assert pd.with_floor_keeping(text) == (text, [])


def test_every_python_entry_is_given_one_and_nothing_else_is():
    text = (
        "version: 2\nupdates:\n"
        "  - package-ecosystem: github-actions\n    directory: /\n"
        "  - package-ecosystem: 'pip'\n    directory: /docs\n"
        "  - package-ecosystem: uv\n    directory: /\n"
        "  - package-ecosystem: npm\n    directory: /frontend\n"
    )
    updated, added = pd.with_floor_keeping(text)
    assert added == ["pip", "uv"]
    assert updated.count("versioning-strategy: lockfile-only") == 2
    assert _floor_raisers(updated) == []


def test_a_strategy_on_a_sibling_or_nested_under_groups_does_not_count():
    """Read per entry, at the entry's own key column, like the contract test."""
    text = (
        "updates:\n"
        "  - package-ecosystem: github-actions\n    versioning-strategy: increase-if-necessary\n"
        "  - package-ecosystem: uv\n    groups:\n      g:\n        versioning-strategy: widen\n"
    )
    assert pd.unset_python_entries(text.splitlines(keepends=True)) == [(3, "uv", 4)]


def test_a_commented_out_strategy_does_not_count():
    text = "updates:\n  - package-ecosystem: uv\n    # versioning-strategy: widen\n"
    assert pd.with_floor_keeping(text)[1] == ["uv"]


def test_line_endings_survive(tmp_path):
    root = _project(tmp_path, RENDERED_BEFORE.replace("\n", "\r\n"))
    pd.dependabot_pass(root)
    text = _read(root)
    assert "\n" not in text.replace("\r\n", "")
    assert "    versioning-strategy: lockfile-only\r\n" in text


def test_an_entry_on_the_files_last_line_without_a_newline_still_gets_one():
    text, added = pd.with_floor_keeping("updates:\n  - package-ecosystem: uv")
    assert added == ["uv"]
    assert text == "updates:\n  - package-ecosystem: uv\n    versioning-strategy: lockfile-only\n"


# What every consumer held on 2026-10-19: the strategy devkit itself rendered, under which
# Dependabot's uv updater rewrote data-lake's `pyarrow>=17` as `pyarrow>=26.0.0`.
RENDERED_RETIRED = RENDERED_BEFORE.replace(
    "      - owner\n",
    "      - owner\n    # Bump uv.lock, never the pyproject floors.\n"
    "    versioning-strategy: increase-if-necessary\n",
    1,
)


def test_the_strategy_devkit_once_rendered_is_rewritten_to_the_floor_keeping_one(tmp_path):
    root = _project(tmp_path, RENDERED_RETIRED)
    assert _floor_raisers(_read(root)) == ["uv (increase-if-necessary)"]

    notes = pd.dependabot_pass(root)

    assert notes == [f"(floor-keeping versioning-strategy) {pd.DEPENDABOT_FILE}: uv"]
    text = _read(root)
    assert _floor_raisers(text) == []
    # One value changed in place: the comment above it and every other line survive.
    assert text == RENDERED_RETIRED.replace("increase-if-necessary", "lockfile-only")
    assert pd.dependabot_pass(root) == [], "a second pull has nothing to change"


def test_a_retired_value_keeps_its_quoting_trailing_comment_and_line_ending():
    text = "updates:\r\n  - package-ecosystem: pip\r\n    versioning-strategy: 'increase-if-necessary'  # x\r\n"
    updated, changed = pd.with_floor_keeping(text)
    assert changed == ["pip"]
    assert updated == text.replace("increase-if-necessary", "lockfile-only")


def test_a_retired_value_off_a_python_entry_or_under_groups_is_not_touched():
    text = (
        "updates:\n"
        "  - package-ecosystem: github-actions\n    versioning-strategy: increase-if-necessary\n"
        "  - package-ecosystem: uv\n    versioning-strategy: lockfile-only\n"
        "    groups:\n      g:\n        versioning-strategy: increase-if-necessary\n"
    )
    assert pd.retired_strategy_lines(text.splitlines(keepends=True)) == []
    assert pd.with_floor_keeping(text) == (text, [])


def test_entries_are_reported_in_file_order_whether_added_or_rewritten():
    text = (
        "updates:\n"
        "  - package-ecosystem: pip\n    directory: /docs\n"
        "  - package-ecosystem: uv\n    versioning-strategy: increase-if-necessary\n"
    )
    lines = text.splitlines(keepends=True)
    assert pd.python_entries(lines) == [(1, "pip", 4, None), (3, "uv", 4, 4)]
    assert pd.retired_strategy_lines(lines) == [(4, "uv")]
    updated, changed = pd.with_floor_keeping(text)
    assert changed == ["pip", "uv"]
    assert updated.count("versioning-strategy: lockfile-only") == 2
    assert "increase-if-necessary" not in updated


def test_an_absent_or_undecodable_file_is_left_alone(tmp_path):
    assert pd.dependabot_pass(tmp_path) == []
    path = tmp_path / pd.DEPENDABOT_FILE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe not utf-8 package-ecosystem: uv")
    assert pd.dependabot_pass(tmp_path) == []
    assert path.read_bytes() == b"\xff\xfe not utf-8 package-ecosystem: uv"


def test_update_entries_reads_each_ecosystem_and_directory_as_the_file_spells_them():
    assert pd.update_entries(RENDERED_BEFORE) == [("uv", "/"), ("github-actions", "/")]
    text = (
        "version: 2\n"
        "registries:\n"
        "  - package-ecosystem: not-an-update\n"
        "updates:\r\n"
        "  # commented:\n"
        "  - package-ecosystem: 'npm'  # the frontend\n"
        "    ignore:\n"
        "      - dependency-name: react\n"
        "        directory: /nested-under-ignore\n"
        '    directory: "/frontend"  # the app\n'
        "  - directory: /svc\n"
        "    package-ecosystem: gomod\n"
        "  - package-ecosystem: docker\n"
        "    directories:\n"
        "      - /a\n"
        "      - /b/*\n"
        "  - package-ecosystem: pip\n"
        "    directory: /docs\n"
        "other-top-level:\n"
        "  - package-ecosystem: ignored\n"
    )
    assert pd.update_entries(text) == [
        ("npm", "/frontend"),
        ("gomod", "/svc"),
        ("docker", ""),
        ("pip", "/docs"),
    ]


def test_update_entries_reads_a_list_flush_with_its_key():
    text = "updates:\n- package-ecosystem: uv\n  directory: /\n"
    assert pd.update_entries(text) == [("uv", "/")]


def test_update_entries_says_nothing_rather_than_part_of_a_file():
    """A caller drops a job the answer leaves out, so a partial answer drops a live job."""
    head = "updates:\n  - package-ecosystem: uv\n    directory: /\n"
    assert pd.update_entries(head + "  - {package-ecosystem: npm, directory: /x}\n") == []
    assert pd.update_entries(head + "  - <<: *shared\n    directory: /x\n") == []
    assert pd.update_entries(head + "  -\n    package-ecosystem: npm\n") == []
    assert pd.update_entries("updates: []\n") == []
    assert pd.update_entries("version: 2\n") == []
    assert pd.update_entries("") == []
