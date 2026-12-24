# Evidence behind `.claude/rules/engineering.md`

The measurements and the incidents that produced the policies in
[`rules/engineering.md`](rules/engineering.md). It is a **reference file, not a rule**:
nothing loads it automatically, and each policy section over there carries a one-line
pointer to the heading here that explains it.

It lives outside `rules/` deliberately. Every `.md` under `.claude/rules/` is loaded as
a rule — unscoped ones on **every API call of every session** — and this is exactly the
prose that should be paid for only when someone goes looking for it. Same argument as
[`scripts/windowless-jobs.md`](../scripts/windowless-jobs.md) and
[`scripts/worktree-guard.md`](../scripts/worktree-guard.md).

This file is vendored (it is in `sync-devkit.py`'s `MANIFEST`), because the pointers
that reach it are vendored too. A local edit here is drift.

## Which side of the split each rule family falls on

The policy is correctness and security on, anything a formatter can decide off. In
practice that means **on** for undefined names, unreachable code, shadowed builtins and
mutable default arguments; for injection sinks, unsafe deserialisation and hard-coded
secrets; and for unclosed files and bare `except`. **Off** for line length, quote style
and import order, which `ruff format` settles before a review ever sees them.

## Rule families are how cosmetic rules get in

**Adding a family prefix to `select` enables every member, including the cosmetic
ones.** `"E"` is not one rule; it is nineteen, and `E501` (line-too-long) is one of
them. Nobody in this workspace ever decided to cap line length — `select = ["E", "F",
"I", "UP"]` was added once, E501 came along, and the same commit already carried two
`per-file-ignores` entries turning it back off. It spread to every generated project
from there and was suppressed one directory at a time for years.

So, when adding a family: **read its members and ignore the cosmetic ones in the same
change.** A rule already exempted in two or three directories is not a rule anyone
wants — that is the signal it should be off globally, not exempted a fourth time.

Currently off by this policy, and they are not to be re-enabled without a reason that
names a defect they would catch:

| Selector | What it enforces |
| --- | --- |
| `I` | import ordering |
| `UP` | preferred modern syntax |
| `SIM` | readability rewrites |
| `N` | naming conventions |
| `T20` | stray `print()` calls |
| `E101 E401 E501 E701 E702 E703 E731 E741 E742 E743` | the cosmetic members of `E` |

`E402`, `E711`–`E714`, `E721`, `E722`, `E902` and `E999` stay on: those catch real
defects. So do `F`, `B`, `ASYNC`, `S` and `RUF`.

`line-length` is a **formatter** setting and stays. Dropping E501 does not stop code
being wrapped; it stops the wrapping being a commit failure.

Two things make this stick rather than drift back:

- devkit's `test_generated_projects_do_not_enforce_cosmetic_rules` fails if a newly
  generated project would enforce any of the above. It tests *reachability*, because
  dropping a family from `select` and listing a code in `ignore` are equally effective
  and a check on one spelling would miss the other.
- Selectors do not span linters. `S` is flake8-bandit and does **not** select `SIM108`
  from flake8-simplify; only the numeric part matches as a prefix, which is why `E5`
  covers `E501`. Assume otherwise and you will disable, or fail to disable, the wrong
  set.

Turning these off is a deliberate deletion of obsolete checks, which the closing
paragraph of *When a linter is wrong* in [`rules/engineering.md`](rules/engineering.md)
permits explicitly. It is **not** licence to skip a failing check: everything still
enabled gets fixed or reported, never ignored.

## What polling a CI gate cost

The expensive part of waiting is not the `gh` command — it is that **every poll is a
full API round trip that re-sends the whole conversation**. Measured over ~16k API calls
in the workspace this rule was written for (2026-08): 307 polling calls burned 36M
billed input tokens, ~2.5% of all spend, at an average context of 117k tokens per poll.
Polls land at the *end* of a session, where context is largest, so they are the most
expensive place a call can go — one late poll cost more than five whole sessions did.

### Reading "no checks reported": ask `mergeStateStatus` once

`gh pr view <N> --json mergeStateStatus,statusCheckRollup`, once, after a push:

| What you see | What it is | What to do |
| --- | --- | --- |
| `CONFLICTING` | no merge ref to build against, so the gate never will run | merge `origin/<default>` and push |
| `BLOCKED`/`CLEAN` | the run exists | `--watch` is right |
| `UNKNOWN` | the ordinary answer in the seconds after a push | says nothing either way; ask again |
| `UNSTABLE` **with an empty rollup** | a run exists that the PR cannot show you | `gh run list --branch <head> --event workflow_dispatch` |

That last row is the one that reads as the first and is its opposite. **A push made with
`GITHUB_TOKEN` raises no `pull_request` event**, so a workflow that commits to a PR branch
— a lock repair, a generated-file sync — leaves the only gate evidence on a run it
dispatched itself, and a `workflow_dispatch` run is not in the PR's check rollup. The PR
reads exactly like one whose gate has not started. carameli #347 sat four days that way
while its dispatched gate had *failed*, on a real test, with the fix a one-line command.
`UNSTABLE` is the tell: a gate that has not started yet cannot make a PR unstable.

Moved here from `engineering.md` on 2026-09-26: the always-loaded tier had 12 tokens of
headroom, and this table is read only by a session waiting on a gate, which
`session-scope.md` keeps project sessions from doing at all.

### The foreground call Claude Code moves

A `timeout` of 590000 does not keep a Bash call in the foreground: Claude Code answers
`Command was moved to the background (ID: …) after running for 180s`, names an output file
and promises a notice. A top-level session takes the notice and stops. A subagent cannot
stop: ending its turn is returning, so it reads nothing after that. One `until` loop on
that file, in the foreground, is the wait left to it, and
`session_friction.MOVED_TO_BACKGROUND` excuses exactly that loop (ledger `2d4d52ac`).

**The notice does reach a subagent that is still working.** A sweep's subagent on Claude
Code 2.1.322 (ledger `977b93dc`) had a background command's and a `Monitor`'s
`<task-notification>` delivered between two of its own `Read` calls, and acted on it. So
a subagent with other work to do backgrounds the job and keeps working, as a top-level
session would; only one left with nothing but the wait needs the foreground loop. A
leading `sleep` is never that loop: `Start-Sleep 170; Get-Content <the task file>` was
refused with "Blocked: Start-Sleep 170 followed by: Get-Content ... To wait for a
condition, use Monitor with an until-loop", and three turns went to finding the shape
the rule had already named.

### devkit#180: "no checks reported" was a gate that would never start

GitHub builds a `pull_request` run against the *merge* ref, and a PR that has gone
`CONFLICTING` has no merge ref to build — so no workflow is queued for the head commit
at all, and `--watch` waits on something nothing will ever produce. The PR page does not
read that way: it keeps showing the last green gate, from an **older** commit, so
devkit#180 sat for hours with zero check runs on its head commit and read as gated and
passing.

### devkit#222: the same message, from a gate that had not started *yet*

For the first seconds after a push, GitHub has accepted the commit and not yet attached
a run to it, so `gh pr checks --watch` finds nothing to watch and **returns immediately**
saying "no checks reported" — on a healthy PR, with nothing wrong and nothing to fix. It
happened twice on devkit#222 and cost an extra `gh pr view` and a second watch each
time, because the paragraph documenting devkit#180 framed that message as the
`CONFLICTING` case alone.

Tell them apart by **how long the call took, not by what it said**: a `--watch` that
returns in about a second never waited for anything. A `CONFLICTING` PR gives the same
message and does not get better on a retry — which is what asking `mergeStateStatus`
once, at the front, settles before the ambiguity can arise.

## Why a subagent's `until` loop has a deadline

On 2026-11-22 a top-level fixer waited on its own backgrounded pytest run with
`until grep -qE "[0-9]+ (passed|failed)" <file>; do sleep 10; done` (044e15bd), although
Claude Code had answered that call with "You will be notified when it completes — do
not poll that file". The rule's loop is for a subagent left with nothing but the wait.
A top-level session ends its turn, and the notice wakes it.

A second loop from the same session matched `passed|failed|error`. pytest's `-x` run
ends on "stopping after 1 failures", so that loop never ended. It outlived the session,
and its Git Bash held `git.exe` open until an elevated `winget upgrade Git.Git` failed
with "Installer failed with exit code: 1" (26022937). A pattern is a guess at a job's
last line, and a wrong guess costs nothing until the loop is orphaned, so the loop's
condition ends `|| [ $SECONDS -gt 900 ]`. `$SECONDS` is the shell's own clock, so this
takes no command substitution and no `for` loop, neither of which the worktree guard
would pass.

## The worktree isolation guard: what it actually reads

Read out of the installed Claude Code binary and reproduced by hand in a worktree
session. The guard is one function, reached only when the session has an isolation root,
and the call site selects it on the shell: the PowerShell tool reaches the
working-directory check that sits above it and nothing else.

Two spellings of one path, one session, the same target directory:

```
git -C ~/…/eager-kindling-russell rev-parse       → refused, "computed at runtime"
git -C "$HOME/…/eager-kindling-russell" rev-parse → C:/Users/…/eager-kindling-russell
```

The tilde is never expanded before the check — the path predicate rejects any string
containing `~` outright, alongside `/proc/self`, `/dev/fd` and a leading `/../`.

`$HOME` resolves as an *argument*, not as the program. For an interpreter the script is
the program, so the same variable is refused one operand earlier (10-08, a supervisor
session):

```
python scripts/harness_triage.py --agent "$HOME/x"           → runs
python "$HOME/…/devkit/scripts/harness_triage.py" --agent claude → refused: "a computed
    argument goes after the script or --"
```

The substring match is the expensive one. A statement the parser cannot reduce to a
simple list is tested against `/git/i` over the entire line, unanchored:

```
for f in a b; do echo "$f"; done && echo done-ok     → runs
for f in a b; do echo "$f"; done && echo legitimate  → "names git in a form too complex"
```

Both ran seconds apart in the same session. **The earlier wording of this rule was wrong
on two of its three examples** — it named a heredoc and a `$HOME` argument as refusals in
their own right, and each of them runs. Only the `cd … &&` example held up, and the guard
has a branch for exactly that shape. The two wrong ones pointed the wrong way: an agent
reading them avoids `$HOME` for the tilde, which is the one spelling that is actually
refused. Nothing gates a sentence like that, which is why it survived until a session
ran the commands instead of believing it.

## A container's command line, read as the host's

Both tools judge the text of a `docker exec … sh -c "…"` as if the host would run it. A
carameli session (ledger groups `9a2a5478` and its Bash twin, 2026-10-27) met each in
turn:

```
Bash:       docker exec mutmut-probe sh -c '… tar --exclude=./.git …'
            → "hands sh text naming git in a plain command … Refusing to run it"
PowerShell: docker exec … mutmut-probe sh -c "rm -rf mutants; …"
            → "Remove-Item on system path '/work' is blocked. This path is protected
               from removal."
```

The second is the PowerShell tool's own protected-path check, not the isolation guard
and not devkit: it reads `rm` as the `Remove-Item` alias and the container's `/work` as a
host root. The rule's "PowerShell for a compound statement" sends a session straight
into it. What passes both is what the session found: write the container's commands to a
script file with the Write tool and run that file with `sh` in the container (a
bind-mounted path, or `docker cp` first), so neither tool sees the text.

The same check reads the whole call, not the `Remove-Item`'s own arguments. Reproduced
2026-11-06 (ledger `1da8bf60`, `a8f9b83e`) on a scratch path that did not exist, the
literal spelling and a `;` between the statements settling nothing:

```
Remove-Item -Recurse -Force 'C:\…\tmp\nope'; robocopy 'C:\…\a' 'C:\…\b' /E /L
    → "Remove-Item on system path '/E' is blocked. This path is protected from removal."
Remove-Item -Recurse -Force "$s\hl"; Start-Process -FilePath "C:\Program Files\…"
    → "system path '"C:\Program'"
```

So a removal goes in a call of its own, which also leaves the rest of the call to run.

## An `rm` whose target is built from variables

Neither the isolation guard nor devkit: a built-in Claude Code safety check, on a target
it cannot show stays away from the filesystem root. Reproduced 2026-11-04 (ledger
`b945aedf`), each line a separate Bash call on a scratch path that did not exist:

```
for f in a b; do rm -f $A/$f/x; done            → "Dangerous rm operation detected … a
                                                   shell variable expansion"
for f in a b; do rm -f "$A/$f/x"; done          → the same; quoting does not settle it
for f in a b; do rm -f "${A:?}/${f:?}/x"; done  → runs
A=…; rm -f $A/x                                 → runs
```

The refusal names both ways through: the `:?` form, which stops the shell when a variable
is empty, and a literal absolute path. Take one of those. The rule's "PowerShell for a
compound statement" does not apply here: the refusal says not to re-issue the removal
through another tool or shell, and when it offers no rewrite the removal is left for a
person to do, and the report says so.

## Git Bash rewrites a `rev:path` whose path starts with a dot

Not the guard: the MSYS layer under Git Bash converting what it takes for a POSIX path
list before `git.exe` sees it. Reproduced in one worktree, 2026-09-26:

```
git rev-parse origin/main:.devkit.toml    → ambiguous argument 'origin\main;.devkit.toml'
git rev-parse origin/main:README.md       → the blob
git rev-parse origin/main:./.devkit.toml  → the blob
```

Spell the path `./.name`, or issue it through the PowerShell tool, which has no such
layer. `MSYS2_ARG_CONV_EXCL` in `.claude/settings.json` exempts revs opening `origin/`,
`upstream/` or `refs/`, so only another rev needs the `./` spelling
(`feature/x:./.devkit.toml`). A container's `/tmp/x` becomes `C:/…/Temp/x` the same way:
prefix `docker exec` with `MSYS_NO_PATHCONV=1`. Setting it in the agent env was
proposed and is not the fix: it also stops `$HOME` becoming `C:/Users/…` for a native
program, and `$HOME` is the spelling the isolation guard above requires.

## Why capped Bash is a blocklist, not a proof obligation

`enforce-capped-bash.py` is vendored but no longer wired as a hook; this is the record
of why its design is what it is, should it ever be wired again.

**This gate used to work the other way round**, and the reversal is worth knowing
because the old design is the intuitive one. It required every call to *prove* it was
bounded and blocked whatever it could not recognise — which means modelling the shell,
and 46% of every block it ever issued turned out to be its own false positive rather
than a command anyone needed to change.

That is why a block on anything outside the closed list is a defect in the gate, to be
reported with the exact command rather than worked around, and why a correct command is
never rewritten to satisfy it.

The mirror-image waste is preemptive wrapping, which the gate cannot teach anyone out of
because it never fires on it: 42% of one month's Bash calls in this workspace carried a
wrapper they did not need, paying visible indirection for no second bound.

## `$DEVKIT_DIR` unset: why the stamp decides

Before adoption every mode of `sync-devkit.py` no-ops clean (exit 0): nothing is
vendored, so the gate has nothing to miss. Once `DEVKIT_VERSION` exists, the same
silence would report a comparison that never ran, so it **fails** instead.

`$DEVKIT_DIR` is a property of the machine and `DEVKIT_VERSION` is committed, which is
what makes the distinction reliable: a second workstation, a fresh clone or a CI job
missing its `env:` block is where the gate would otherwise go quiet.

On a machine with no devkit clone at all, the drift check that still works is
`pre-commit run devkit-drift --all-files` — the same comparison, made against the rev
pinned in `.pre-commit-config.yaml` rather than against a checkout.

## Reporting a *harness* defect: name the copy's age

The harness scripts are a **vendored copy**, and every consuming project is routinely weeks
of fixes behind devkit — so a refusal or a crash you hit there may already be fixed
upstream, and a report of one costs a human a relay and a false-positive triage. Spend
one command before reporting one, and put its answer in the report:

```bash
python scripts/sync-devkit.py --check     # clean = this copy matches upstream
```

A report that names `DEVKIT_VERSION` and what `--check` said can be triaged; one that
does not cannot. An old copy is still worth reporting once you know that is what it is —
this is **not** a reason to route around the defect.

## Why a vendored file may depend on one the project owns

`lint-all.py` and `run-tests.py` are the project's, not devkit's, and vendored scripts
call them. Those dependencies are asserted by
`scripts/hooks/tests/test_repo_contract.py`, because at runtime a missing one is a
silent skip by design — the gate reports green having run nothing.

## Switching the harness off: `DEVKIT_HOOKS_OFF`

**No coding-agent hook is wired** — not in devkit, not in a generated project, and
`sync-devkit.py --pull` strips a consumer's `hooks` block — so today this switch has
nothing live to stand down. The hook scripts that consult it are still vendored, and
the switch is kept so that re-wiring one would come back switchable. It is read from the
**environment** so one line reaches every project, and deleting the line restores them.

| Value | Effect |
| --- | --- |
| unset, or `0`/`false`/`no`/`off` | every hook runs — the default, and the only thing a value that reads as "off" to a human may mean |
| `1`, `all`, `*`, `true`, `yes`, `on` | every switchable hook stands down |
| `stop`, `lint-fix`, `capped-bash`, `session-start`, `branch-tier` | that hook only; comma- or semicolon-separated for several |

`SWITCHABLE_HOOKS` in `harness_config.py` is the list this table copies, and the one to
believe when the two disagree. A name in it that no hook script reads would be a value
an operator can set and watch do nothing, so
`test_every_switchable_hook_is_a_hook_that_actually_consults_the_switch` searches the
hook sources for each. Shell callers ask through `harness_config.py --hook-off <name>`
rather than re-reading the variable, so the aliases and the off-values asymmetry have
one owner.

`branch-tier` covers both `worktree-guard.py` and `task_slug.py`: the slug exists to name
the box the guard cuts. With neither wired, a box is cut on purpose — `claude
--worktree`, `/ship`, or `agent-box.py spawn`/`ship` behind the `Agent:` workspace tasks.
`test_the_branch_tier_consults_the_harness_kill_switch` and
`test_a_stood_down_branch_tier_returns_before_it_reads_stdin` in
`tests/test_worktree_guard.py` keep the scripts honouring it.

CI is unaffected either way: the PR gate runs the same checks server-side.

The vendored suite clears the variable in an autouse fixture, on the same reasoning as
the ledger fixture beside it: the switch lives in the environment of every agent session
on a machine where it is set, so a suite that inherits it is one whose end-to-end hook
tests pass by agreeing that nothing happened.

## The Bash tool collapses a doubled backslash: why file writes go through Write or Edit

Not the guard, and not devkit: Claude Code's Bash tool delivers a doubled backslash as a
single one, inside `<<'EOF'` as well as in a single-quoted argument, so a Python patch
script written that way arrives with its escapes changed. The one spelling it leaves
alone is a run of backslashes ending at a `"` (`"\\"` arrives intact, `'\\'` does not),
which is why the same write is damaged in one file and not the next. Its `assert old in text` fails,
or worse, the replacement writes a different regex than the one reviewed. On 2026-09-26
alone five sessions filed it (ledger `f5f07c62`, `c979d748`, `f0997a7c`, `b957e0cf`, and
the session that retired those), each after the rule already said "use Write or Edit"
without saying why. What devkit owns is putting the reason where the instruction is read.

With no `assert`, nothing fails at all. A d2-trader session on 2026-11-06 (ledger
`c04b397c`) patched with `s.replace('''…"\\\\_"…''', …)`, so the tool's halving left a
search text the file did not hold, `replace` changed nothing, and it took three more
heredocs to see why. That session was typed by a person, so it had the rule and not
`agent_tabs.FILE_WRITES`, which only a launch through devkit carries.

Edit has a quirk of its own: it drops `new_string`'s trailing space but not
`old_string`'s, turning `x = 1` into `y =1`: end both on a non-space character. The rule
once only pointed here, and a session that had read the pointer hit it (`bca140ec`).
