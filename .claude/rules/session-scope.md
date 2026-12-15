---
description: How a coding session ships (/land) and what it leaves to CI and the fix pass — no tests, no provisioning, no waiting on a gate — and the fixer sessions that are exempt
---

# Rule: Stop at the change

Deliberately **unscoped**, and vendored from devkit like `engineering.md`: change it
there.

Shipping is Claude Code's own business. Asked to ship, create a PR or merge, use the
`/land` skill: it commits, opens the PR and gets it merged, with no person in the loop.
An unattended session, or a task for later, goes as
[`.claude/ship-intent.md`](../ship-intent.md) says.

A session does **not**:

- run the whole test suite — `pytest tests`, or any run naming no test file, however
  few tests it holds — or wait on a CI gate;
- run any tests at all, or the linter by hand — not a single file;
- provision the tree to run them: no `uv sync`, no `.venv`, no `node_modules`, no
  `worktree.py provision`. A `claude --worktree` tree arrives bare and stays bare;
- exercise the change by hand: no scratch script importing it, no other checkout's
  `.venv` to run it. Running something *outside* the change to learn how it behaves is
  research, and allowed.

Write the tests the change needs, and stop there. CI and the scheduled jobs run every
check after you stop, and a red one goes to a fresh fixer session, failures named.

**Fixer sessions are exempt:** one the fix pass dispatched, as its prompt's first
sentence says, follows that prompt and [`.claude/fixer.md`](../fixer.md), tests and
provisioning included.

**Run an elevated command yourself**, never hand it over: on Windows, one
`Start-Process pwsh -Verb RunAs -Wait`, which the person approves at the UAC prompt.

A fix the owner asks for starts with `checks/<id>.toml` (`.claude/rules/local-e2e.md`).
