---
description: How a coding session ships (/land), tests its change through scripts/run-tests.py alone, and what it leaves to CI and the fix pass — no whole suite, no hand provisioning, no waiting on a gate — and the fixer sessions that are exempt
---

# Rule: Stop at the change

Deliberately **unscoped**, and vendored from devkit like `engineering.md`: change it
there.

Shipping is Claude Code's own business. Asked to ship, create a PR or merge, use the
`/land` skill: it commits, opens the PR and gets it merged, with no person in the loop.
An unattended session, or a task for later, goes as
[`.claude/ship-intent.md`](../ship-intent.md) says.

**Run the tests for your change through the project's runner, and only through it.**
`python scripts/run-tests.py` bare runs the tests for what changed;
`python scripts/run-tests.py <test file>...` runs the files you name. In a bare
tree it first builds the `.venv`, which can take a minute or two. Never `pytest`,
`uv run pytest` or another checkout's `.venv` directly: those skip that step, or half-do
it.

If the runner exits saying it could not give the tree what it needs, that is the
harness's defect, and it is already in `logs/friction.md`. Say so in your report and
stop testing; install nothing. A test that *fails* is yours: fix the code or the test,
then run it again.

A session does **not**:

- run the whole test suite — `pytest tests`, or any run naming no test file, however
  few tests it holds, the runner run bare aside — or wait on a CI gate;
- run the linter by hand;
- provision the tree by hand: no `uv sync`, `uv venv`, `pip install`, `npm ci` or
  `worktree.py provision`. The runner does that, and a hand install is filed as
  friction;
- exercise the change by hand: no scratch script importing it, no other checkout's
  `.venv` to run it. Running something *outside* the change to learn how it behaves is
  research, and allowed.

Write the tests the change needs, run them as above, and stop there. CI and the scheduled
jobs run every other check after you stop, and a red one goes to a fresh fixer session,
failures named.

**Fixer sessions are exempt:** one the fix pass dispatched, as its prompt's first
sentence says, follows that prompt and [`.claude/fixer.md`](../fixer.md), tests and
provisioning included.

**Run an elevated command yourself**, never hand it over: on Windows, one
`Start-Process pwsh -Verb RunAs -Wait`, which the person approves at the UAC prompt.

A fix the owner asks for starts with `checks/<id>.toml` (`.claude/rules/local-e2e.md`).
