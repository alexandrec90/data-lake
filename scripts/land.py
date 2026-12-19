#!/usr/bin/env python3
"""Land the work in this checkout: commit it, open its PR, get it merged, sync the checkout.

What the `/land` skill runs, so a session ends with its change on the default branch and
in the person's own checkout, with nobody asked to merge anything. The owner's decision
(2026-11-24): a PR merges as it opens, except one touching the code that transacts money.

1. Commit everything with the given message, on a fresh branch when the checkout is on
   the default one. No local hook gates it: `git_policy` runs no framework at all.
2. Push, and open the branch's PR, or reuse the one already open -- unless a changed file
   is one nothing could read (`land_check.py`), which is said and nothing is pushed.
   **Version skew** holds instead: a `.devkit.toml` key the project's own vendored
   `harness_config.py` does not know would redden its contract test until a release, so
   the PR opens with `hold`, `land_check.SKEW_LABEL` and a line naming the keys, and the
   fix pass releases it once an adopted release knows them (`fix_release`).
3. **Money.** A change to a path `[delivery] guarded` names (`.devkit.toml`) is labelled
   `automerge`: it merges itself once its gate is green, and this script does not wait.
4. **Everything else** is labelled `merge-now`, which the merge queue
   (`merge-dependabot-prs.py`, started by that very label) merges with no gate. This
   waits for it, `QUEUE_WAIT` at most, then merges the PR itself if it is still open and
   mergeable: a repository whose queue is not there yet must not strand it either.
5. A conflict is left open and labelled: the scheduled fix pass sends a resolver, and
   the queue merges it after. Nothing here rebases or waits on a person.
6. Once merged, the checkout the worktrees hang off fast-forwards to the merge, when it
   sits clean on the default branch -- or on the `land/` branch this run moved it to,
   which it leaves for the default branch first. The line it prints then tells the
   session to open a fresh worktree before its next change (`NEXT_CHANGE`).

Vendored from devkit (`sync-devkit.py`'s MANIFEST), stdlib only, and everything it asks
GitHub goes through `gh`. Tested in `scripts/hooks/tests/test_land.py`.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
MERGER_PATH = HERE / "merge-dependabot-prs.py"
CHECK_PATH = HERE / "land_check.py"

# How long the queue gets before this merges the PR itself. A drain is an Actions job: it
# starts in tens of seconds, and merges one PR at a time per repository.
QUEUE_WAIT = 180.0
POLL_EVERY = 5.0
# What git says when another fetch holds the ref this one would move, and how many
# fetches `fetch` makes before that refusal is the run's.
REF_LOCKED = "cannot lock ref"
FETCH_TRIES = 3

# The branch a commit made on the default branch moves to.
BRANCH_PREFIX = "land/"

# Read by no current `git_policy`, which runs no framework; set for a machine whose hooks
# were installed from a tag that still ran it at the commit and the push.
SKIP_ENV = {"DEVKIT_SKIP_PRE_COMMIT_FRAMEWORK": "1"}

# Said after every merge. The harness reaps a merged session tree, and a session that
# carries on without one goes to the checkout every tab of the project shares: on
# 2026-12-18 an agent-terminal session cut a branch there and left 27 uncommitted files.
# Said here rather than kept from the reaper, because the tree is spent either way: its
# branch is retired (`git_policy` refuses a commit on it), so the next change needs a new
# tree off the default branch whatever becomes of this one.
NEXT_CHANGE = (
    "Before the next change, open a fresh worktree (EnterWorktree): this one's branch "
    "is retired and the harness reaps the tree. Never carry on in {checkout}, which "
    "every session on this project shares."
)

LANDED = "landed"
GATED = "waits-for-gate"
CONFLICT = "conflict"
QUEUED = "queued"
HELD = "held"


def load_merger():
    """`merge-dependabot-prs.py`, which is vendored beside this file: its REST helpers and
    its reading of `[delivery] guarded`, so the two can never disagree on what is money."""
    return load_beside("merge_dependabot_prs", MERGER_PATH)


def load_beside(name: str, path: Path):
    """A script vendored beside this one, as a module."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # before exec: see scripts/CLAUDE.md
    spec.loader.exec_module(module)
    return module


class LandError(RuntimeError):
    """A step that failed, with what it said."""


@dataclass
class Repo:
    root: Path
    slug: str
    default: str


def utf8_run(argv, **kwargs):
    """`subprocess.run` decoding UTF-8: on Windows `text=True` means cp1252, and a PR body
    it cannot decode comes back as no output at all."""
    kwargs = {key: value for key, value in kwargs.items() if key not in ("text", "check")}
    return subprocess.run(argv, encoding="utf-8", errors="replace", check=False, **kwargs)


def git(args: list[str], run, cwd: Path, check: bool = True) -> str:
    result = run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **SKIP_ENV},
    )
    if check and result.returncode != 0:
        raise LandError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip() if result.returncode == 0 else ""


def slug_of(url: str) -> str:
    """`owner/name` from a GitHub remote URL, https or ssh."""
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url.strip())
    if not match:
        raise LandError(f"origin is not a GitHub repository: {url!r}")
    return match.group(1)


def read_repo(cwd: Path, run) -> Repo:
    root = Path(git(["rev-parse", "--show-toplevel"], run, cwd))
    slug = slug_of(git(["remote", "get-url", "origin"], run, root))
    head = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], run, root, check=False)
    return Repo(root, slug, head.removeprefix("origin/") or "main")


def branch_name(title: str, now: float) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-")
    return f"{BRANCH_PREFIX}{words or 'change'}-{time.strftime('%m%d-%H%M%S', time.localtime(now))}"


def merged_before(repo: Repo, branch: str, merger, run) -> bool:
    """Whether a PR from `branch` has already merged. `git_policy` refuses every push to
    that name for good, and a fresh `claude --worktree` tree can be handed one an earlier
    PR used (c15b7baa), so the work moves to a new name instead. A question GitHub does
    not answer reads as no: the push then says what is wrong itself."""
    owner = repo.slug.split("/", 1)[0]
    head = quote(f"{owner}:{branch}", safe=":")
    try:
        pulls = merger.gh_json(f"repos/{repo.slug}/pulls?state=closed&head={head}", run)
    except (merger.GhError, ValueError):
        return False
    return any(isinstance(pr, dict) and pr.get("merged_at") for pr in pulls or [])


def commit(repo: Repo, title: str, body: str, run, now: float, retired=None) -> str:
    """Commit every change in the tree; the branch the commit is on. `retired(branch)`
    says the current branch's name may not take a push (`merged_before`)."""
    branch = git(["branch", "--show-current"], run, repo.root, check=False)
    if not branch or branch == repo.default or (retired and retired(branch)):
        branch = branch_name(title, now)
        git(["switch", "-c", branch], run, repo.root)
    git(["add", "-A"], run, repo.root)
    staged = git(["diff", "--cached", "--name-only"], run, repo.root)
    if staged:
        message = f"{title}\n\n{body}".strip() + "\n"
        git(["commit", "--quiet", "-m", message], run, repo.root)
    return branch


def fetch(repo: Repo, run, sleep=time.sleep) -> None:
    """`git fetch origin <default>`, waited out while another fetch holds the ref.

    Every worktree shares the checkout's refs, so a scheduled sync or a second session
    fetching at the same moment makes git refuse with `REF_LOCKED`, which is gone a
    moment later (81293b9c). Any other failure is raised at once."""
    for attempt in range(1, FETCH_TRIES + 1):
        try:
            git(["fetch", "--quiet", "origin", repo.default], run, repo.root)
            return
        except LandError as failed:
            if REF_LOCKED not in str(failed) or attempt == FETCH_TRIES:
                raise
            sleep(POLL_EVERY)


def changed_files(repo: Repo, run) -> list[str]:
    fetch(repo, run)
    # No rename detection, which lists only the new path; `-z`, or git quotes non-ASCII.
    # Either would hide a guarded path from `needs_gate`.
    span = f"origin/{repo.default}...HEAD"
    listed = git(["diff", "--name-only", "--no-renames", "-z", span], run, repo.root)
    return [path for path in listed.split("\0") if path]


def refuse_unreadable(repo: Repo, files: list[str], run, check=None) -> None:
    """Raise `LandError` naming what `land_check` finds: a file nothing could read once
    it landed. The commit stays; the session fixes the file and runs this again."""

    def on_base(path: str) -> str | None:
        return git(["show", f"origin/{repo.default}:{path}"], run, repo.root, check=False) or None

    check = check or load_beside("land_check", CHECK_PATH)
    found = check.problems(repo.root, files, on_base)
    if found:
        raise LandError("fix these and run this again, nothing was pushed:\n" + "\n".join(found))


def skew_keys(repo: Repo, files: list[str], merger, run, check) -> list[str]:
    """The `.devkit.toml` keys this change adds that the project's pinned devkit does not
    know (`land_check.skew`). Only a change to `.devkit.toml` can add one; any error is
    none, so this never stands in a change's way."""
    if ".devkit.toml" not in files:
        return []
    try:
        return check.skew(repo.root, settings_at(repo, f"origin/{repo.default}", merger, run))
    # Fail-open by contract, like `land_check.skew` itself: reading the base's copy is the
    # one part that can still raise, as a git that cannot run or a failed `git` call.
    except (OSError, subprocess.SubprocessError, LandError):
        return []


def hold_for_skew(repo: Repo, pr: dict, keys: list[str], merger, run, check):
    """Hold `pr` (as `gh_json` read it, with its `number`) until a release knows `keys`:
    the `hold` label, which the queue honours, `land_check.SKEW_LABEL`, which the fix pass
    releases by, and the skew line in the body, which names what it waits for. Applied
    before the routing label, so the queue's run for that label already sees the hold."""
    number = int(pr["number"])
    body = str(pr.get("body") or "")
    if not check.named_keys(body):
        path = f"repos/{repo.slug}/pulls/{number}"
        merged_body = check.with_skew_line(body, keys)
        merger.gh(["api", "--method", "PATCH", path, "-f", f"body={merged_body}"], run)
    label(repo, number, merger.HOLD_LABEL, merger, run)
    label(repo, number, check.SKEW_LABEL, merger, run)


def open_pr(repo: Repo, branch: str, title: str, body: str, merger, run) -> int:
    """The number of `branch`'s open PR, opened here when there is none."""
    owner = repo.slug.split("/", 1)[0]
    found = merger.gh_json(f"repos/{repo.slug}/pulls?state=open&head={owner}:{branch}", run)
    if found:
        return int(found[0]["number"])
    created = merger.gh(
        [
            "api",
            "--method",
            "POST",
            f"repos/{repo.slug}/pulls",
            "-f",
            f"title={title}",
            "-f",
            f"body={body}",
            "-f",
            f"head={branch}",
            "-f",
            f"base={repo.default}",
            "--jq",
            ".number",
        ],
        run,
    )
    return int(created.strip())


def label(repo: Repo, number: int, name: str, merger, run) -> None:
    """GitHub creates a label the repository has never had when it is first applied."""
    path = f"repos/{repo.slug}/issues/{number}/labels"
    merger.gh(["api", "--method", "POST", path, "-f", f"labels[]={name}"], run)


def await_merge(repo: Repo, number: int, merger, run, sleep, clock) -> dict:
    """The PR once the queue merged it, or as it stands when `QUEUE_WAIT` ran out."""
    deadline = clock() + QUEUE_WAIT
    while True:
        pr = merger.gh_json(f"repos/{repo.slug}/pulls/{number}", run) or {}
        if pr.get("merged") or pr.get("state") == "closed" or clock() >= deadline:
            return pr
        sleep(POLL_EVERY)


def merge_it(repo: Repo, number: int, merger, run, sleep, clock) -> str:
    """Wait for the queue, then merge it here if the queue never came."""
    pr = await_merge(repo, number, merger, run, sleep, clock)
    if pr.get("merged"):
        return LANDED
    pr = merger.settled(repo.slug, number, run, sleep, pr)
    if pr.get("mergeable") is False:
        return CONFLICT
    if pr.get("mergeable") is not True or pr.get("state") == "closed":
        return QUEUED
    merger.merge_pr(repo.slug, number, run, str(pr.get("title") or ""), str(pr.get("body") or ""))
    merger.delete_branch(repo.slug, pr, run)
    merger.cancel_gate(repo.slug, pr, run)
    return LANDED


def main_checkout(repo: Repo, run) -> Path:
    """The checkout every worktree of this repository hangs off: the first one listed."""
    listing = git(["worktree", "list", "--porcelain"], run, repo.root)
    first = next((line for line in listing.splitlines() if line.startswith("worktree ")), "")
    return Path(first.removeprefix("worktree ")) if first else repo.root


def sync_checkout(repo: Repo, run, branch: str = "") -> str:
    """Fast-forward the main checkout to the merge; a sentence saying what happened.

    Never raises on the fetch: the PR has merged by now, and a failure here reported as
    the run's failure hid the merge and sent a retry into a retired branch (81293b9c).

    `branch` is the branch this run landed from. When `/land` ran in the main checkout
    itself, `commit` moved that checkout off the default branch onto `branch`, and only
    this run can know to move it back: nothing else treats `land/` as a task branch, so
    the sweep read the merged commit as work stranded on a home branch. tvshell's
    checkout sat on its spent `land/` branch for eleven days, and the local end-to-end
    tier, which runs only in a checkout on its default branch, skipped it every night.
    """
    target = main_checkout(repo, run)
    try:
        fetch(repo, run)
    except LandError as failed:
        return f"{target} left for the scheduled sync: {failed}"
    on = git(["branch", "--show-current"], run, target, check=False)
    if branch.startswith(BRANCH_PREFIX) and on == branch:
        if git(["status", "--porcelain", "--untracked-files=no"], run, target, check=False):
            return f"{target} has uncommitted changes on {branch}: left for the scheduled sync"
        git(["switch", "--quiet", repo.default], run, target, check=False)
        on = git(["branch", "--show-current"], run, target, check=False)
        if on == repo.default:
            # Merged by now, and a squash leaves its commit unreachable from the default
            # branch, so `-d` would refuse it.
            git(["branch", "-D", branch], run, target, check=False)
    if on != repo.default:
        return f"{target} is on {on or 'a detached HEAD'}, not {repo.default}: left as it is"
    if git(["status", "--porcelain", "--untracked-files=no"], run, target, check=False):
        return f"{target} has uncommitted changes: left for the scheduled sync"
    git(["merge", "--ff-only", "--quiet", f"origin/{repo.default}"], run, target, check=False)
    tip = git(["rev-parse", f"origin/{repo.default}"], run, target, check=False)
    if git(["rev-parse", "HEAD"], run, target, check=False) != tip:
        return f"{target} has diverged from origin/{repo.default}: left for the scheduled sync"
    return f"{target} is at origin/{repo.default}"


def settings_at(repo: Repo, ref: str, merger, run) -> dict:
    """`.devkit.toml` as `ref` has it; nothing when it is absent or unreadable."""
    shown = git(["show", f"{ref}:.devkit.toml"], run, repo.root, check=False)
    try:
        return merger.tomllib.loads(shown) if shown else {}
    except merger.tomllib.TOMLDecodeError:
        return {}


def needs_gate(repo: Repo, files: list[str], merger, run) -> str:
    """Why this change waits for its gate, or "" when it merges now.

    The flow is the default branch's, as the merge queue reads it, so a branch cannot
    switch its own gate off. The guarded paths are both sides', so it cannot drop its
    guard either.
    """
    base = settings_at(repo, f"origin/{repo.default}", merger, run)
    if not merger.flows_directly(base):
        return f'is in a gated project ({repo.default} is not `flow = "direct"`)'
    globs = merger.guarded_globs(base) + merger.guarded_globs(
        settings_at(repo, "HEAD", merger, run)
    )
    money = merger.guarded_paths(files, globs)
    return f"touches {', '.join(money)}" if money else ""


def land(
    args, run=utf8_run, sleep=time.sleep, clock=time.monotonic, merger=None, check=None
) -> str:
    """Every step; the outcome: `LANDED`, `GATED`, `CONFLICT`, `QUEUED` or `HELD`."""
    merger = merger or load_merger()
    repo = read_repo(Path(args.cwd), run)

    def retired(name: str) -> bool:
        return merged_before(repo, name, merger, run)

    branch = commit(repo, args.title, args.body, run, time.time(), retired)
    files = changed_files(repo, run)
    if not files:
        raise LandError(f"nothing differs from origin/{repo.default}: there is nothing to land")
    check = check or load_beside("land_check", CHECK_PATH)
    refuse_unreadable(repo, files, run, check)
    skew = skew_keys(repo, files, merger, run, check)
    body = check.with_skew_line(args.body, skew) if skew else args.body
    git(["push", "--quiet", "-u", "origin", f"HEAD:refs/heads/{branch}"], run, repo.root)
    number = open_pr(repo, branch, args.title, body, merger, run)
    # A reused PR may already be held, whatever this run was told.
    pr = merger.gh_json(f"repos/{repo.slug}/pulls/{number}", run) or {}
    if merger.held({"body": args.body, "labels": []}) or merger.held(pr) or pr.get("draft"):
        print(f"#{number} is held or a draft: it waits for the person.")
        return HELD
    gate_for = needs_gate(repo, files, merger, run)
    if skew:
        # Merged now, it reddens the project's vendored contract test until a release
        # carrying the keys is adopted; held, the fix pass releases it at that adoption.
        hold_for_skew(repo, {**pr, "number": number}, skew, merger, run, check)
        routing = merger.AUTOMERGE_LABEL if gate_for else merger.MERGE_NOW_LABEL
        label(repo, number, routing, merger, run)
        print(
            f"#{number} uses {', '.join(skew)}, which this project's devkit does not know: "
            "held, it waits for the devkit release that adds them."
        )
        return HELD
    if gate_for:
        label(repo, number, merger.AUTOMERGE_LABEL, merger, run)
        print(f"#{number} {gate_for}: it merges itself once its gate is green.")
        return GATED
    label(repo, number, merger.MERGE_NOW_LABEL, merger, run)
    outcome = merge_it(repo, number, merger, run, sleep, clock)
    url = f"https://github.com/{repo.slug}/pull/{number}"
    if outcome == LANDED:
        synced = sync_checkout(repo, run, branch)
        next_change = NEXT_CHANGE.format(checkout=main_checkout(repo, run))
        print(f"{url} merged. {synced}.\n{next_change}")
    elif outcome == CONFLICT:
        print(f"{url} conflicts: the fix pass resolves it, and it merges itself after.")
    else:
        print(f"{url} is labelled merge-now and the queue merges it.")
    return outcome


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--title", required=True, help="the commit subject and PR title")
    body = parser.add_mutually_exclusive_group()
    body.add_argument("--body", default="", help="the commit body and PR description")
    body.add_argument("--body-file", type=Path, help="read the body from this file")
    parser.add_argument("--cwd", default=".", help="a directory inside the checkout")
    args = parser.parse_args(argv)
    if args.body_file:
        args.body = args.body_file.read_text(encoding="utf-8")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        land(args)
    except (LandError, RuntimeError) as failed:
        print(f"land: {failed}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
