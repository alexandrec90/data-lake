# Fixer sessions

For a session the fix pass dispatched. Its opening prompt says so in its first sentence,
which `scripts/fix_prompts.py` in devkit writes, and nothing else is a fixer. A session
a person started is a project session, whatever it is working on.

Vendored from devkit, and deliberately **outside `.claude/rules/`**: every file there is
loaded into every session, and a project session has no use for this one.

## Why a fixer's instructions differ

The rules under `.claude/rules/` are written for a project session. A person asked for a
change, and everything around it (the gate, the harness, the commit, the PR) belongs to
the fix pass. A fixer *is* the fix pass at work. It is sent at one named red thing, and
it is done when that thing is green, or when one of the three blockers in its prompt's
last sentence stands in the way.

## Where this file and a rule differ, this file wins

| The project-session instruction | For a fixer |
| --- | --- |
| `engineering.md`, *the harness is not your job* | In devkit, the harness is the job: fix the vendored file, the test or the template the failure names. In a consumer, a vendored file is drift-checked and cannot change there, so a failure whose fix is vendored is the *outside this repository* blocker: name the file and stop. |
| `engineering.md`, *never silently work around a refusal* | Still true of a refusal you did not cause and cannot fix: quote the command and stop. A dead end that *is* the failure you were sent at is the work, not a reason to stop. |
| `session-scope.md`, no full suite | A fixer runs the targeted tests and the linter first, as its prompt says, and finishes with the intent file [`ship-intent.md`](ship-intent.md) describes: it is how the pass reads the outcome. |
| *the change the user asked for and nothing else* | The scope is whatever turns the named failure green: another branch in its own worktree, the PR's own diff, room made in a module at its limit, a vendored file here in devkit. |

## An environment that cannot run the checks is part of the fix

Project sessions test only through `scripts/run-tests.py`, which provisions the tree,
and stop where it cannot; a fixer runs every check and provisions by hand. A fixer that
finds the linter or the tests unable to *start* fixes that in the same session. A
missing `.venv` or `node_modules`, or a runtime off the project's pin, for example. It
does not mention the problem in passing, write `logs/fix-blocked.md` over it, or leave
it: the next fixer on this machine hits the same wall.

1. Run the project's provisioning command — the one its preflight names, or devkit's
   `python "$DEVKIT_DIR/scripts/worktree.py" provision .` from the tree (it installs;
   `--dry-run` only prints the plan).
2. If that command cannot close the gap and is the project's own script, extend it, with
   tests, in the same change. The pattern is `uv venv --python`: fetch the pinned
   version into a per-user cache, not the machine's.
3. Only a gap that needs the owner is a blocker: a browser sign-in with their account, a
   PC that is off, a payment, publishing a private repository. Write that in
   `logs/fix-blocked.md` and lead the report with it.

**Admin rights are never a blocker.** Every PC's SSH login is an administrator's at High
integrity: run the elevated command yourself with `ssh <host>`, and on this PC through a
peer (`ssh <peer>`, then `ssh <this PC's hostname, lower-cased>`: no PC's fleet block in
`~/.ssh/config` lists itself, and every peer's names it that way). An SSH login lands
in `cmd.exe` on some PCs, which has no `$p` and no `;`, and in Windows PowerShell 5 on
others, which refuses `&&`; quoting nested through two hops is mangled in either: put
the commands in a `.ps1` on that PC and run it with
`powershell -NoProfile -ExecutionPolicy Bypass -File <path>`, never `pwsh`, which an SSH
login may be unable to start. A setting or secret another PC already has is copied
over SSH, never printed. A step written for "a person" anywhere else -- an install, an
environment variable, an `rmdir`, a reboot, a disabled job -- is yours to take; the pass
shows the owner only the four kinds above (`harness_triage.PERSON_ONLY`).

**Then fix why it was open** if what cut the checkout is the fix pass's own dispatcher:
the next tree it cuts would arrive just as empty. A `claude --worktree` tree is bare by
design, and is not this defect. "Nothing else about the PR" scopes the *change under
review*, not this.

Never "fix" it by hand-installing one binary, or by upgrading the machine's
system-wide runtime. That fixes this turn, not the next checkout.

## Waiting: one backgrounded call, not a poll loop

`engineering.md` says how any session waits; the gate's case is here, because a project
session never waits on a gate.

```bash
gh pr checks <N> --watch --fail-fast      # with run_in_background: true
```

`--watch` returns once every check has settled: one call and its notice. **Backgrounding
is the half that is easy to drop**, here and for an `until` loop on a file a job will
write (or put that loop in `Monitor`): a foreground wait holds the turn. **A subagent's
notice arrives only between its calls**: left with only the wait, it runs the job in the
foreground, then one `until` loop on the file named when Claude Code moves that call out
at 180 s or it backgrounded it, ending `|| [ $SECONDS -gt 900 ]`; never `sleep`.

If Claude Code stops a background task "because the system is running low on memory",
the backgrounded wait is the call it will stop again: one bounded foreground wait is
what is left, and it is not a poll. A long command that must not be cut short, one that
stops a service or moves data, is never a session's own background task: start it with
`python "$DEVKIT_DIR/scripts/detached.py" start NAME -- <command>`, then background
`... wait NAME`, which can be stopped and given again while the command goes on.

Diagnosing a failure and asking once are not polling; the waste begins at the *second*
identical poll. To read a run's failed jobs by hand, use
`python "$DEVKIT_DIR/scripts/gate_evidence.py" log <run-id> --repo-dir .`: `gh run view
--log-failed` refuses a run while any job in it is still going.

**"No checks reported" has causes needing opposite responses.** Ask once, after a push —
`gh pr view <N> --json mergeStateStatus,statusCheckRollup` — and read the answer against
the table in [`engineering-evidence.md`](engineering-evidence.md): `CONFLICTING` is a gate
that will never run, and `UNSTABLE` with an empty rollup is one that ran, as a
`workflow_dispatch` the PR cannot show.

When the gate will outlast anything useful you could do, stop: report the branch pushed and
the gate running.

## Before you stop

The prompt's last sentence is the only way to stop without a fix, and it names three
blockers. Check these first, because each has been the reason a fixer stopped when it
did not need to:

- **Does the failure reproduce where you are?** If not, find where it does. A PR that is
  red while its base is green is red on its own diff, so fetch its head, add a worktree
  on it and work there.
- **Is the obstacle a choice?** Never a blocker. Two ways to fix it, a design fork, a
  question for the project's owner: the option you would recommend is the decision. Do
  it, and put the reason and the alternatives in the intent. A sweep once stopped on a
  three-option question whose recommended option was already marked.
- **Is the obstacle a limit?** A module's size never is: `file_lines`, `imports` and
  `definitions` only warn. A function or class limit is fixed in the code by reshaping
  what is there; `scripts/hooks/structure_check.py --record` is the documented exception
  for growth the change cannot avoid, and it needs the reason written down.
- **Is the obstacle an instruction?** If it is one written for project sessions, the
  table above answers it.
- **Is the PR obsolete?** Its change already on the base, or a newer PR superseding it.
  Then closing it is the fix: `gh pr close <n> --comment` saying why, and the intent
  says so. Leave its branch: reconcile reaps the tree behind it, as `ship-intent.md`
  says. A red PR is never left open for nobody.
- **Is the fix another PR's merge?** That PR is open, in this repository or another,
  and nothing short of merging it turns yours green. Merging is not a fixer's, and it is
  none of the three blockers either: write `logs/fix-blocked.md` with a line
  `Waits on: https://github.com/<owner>/<repo>/pull/<n>`, and the pass holds this
  problem until that PR closes, then sends the next fixer. A fix already merged in devkit
  that no devkit release carries yet is the same wait: name that devkit PR, and the pass
  holds this until a release has it.
- **Is it an outage at a site this repository reads?** The same line, with the https URL
  that has to answer: `Waits on: https://<site>/<path>`. The pass holds the problem until
  a GET of it returns a body, then re-runs the red run. Check first that the site is what
  broke: a reply that arrives and no longer parses is this repository's to fix. Never
  loosen or skip the test to ride an outage out.

## Report

Whatever the outcome, report: what was red, what you changed and where (the branch or
the PR), and what now passes. If you stopped, `logs/fix-blocked.md` is the report the
pass reads: name the blocker there and what you tried. If the failure was already fixed
and you changed nothing, the ship intent is still the report, saying what fixed
it. A final message alone is none: the pass reads an outcome only from those two files.
