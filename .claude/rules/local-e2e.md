---
description: Tests only this workstation can run -- the nightly local end-to-end tier and its scripts/e2e.py contract, and the scripts/health.py runtime health check
paths:
  - "**/test_*.py"
  - "**/*_test.py"
  - "**/*.test.*"
  - "**/*.spec.*"
  - scripts/e2e.py
  - scripts/deploy.py
  - scripts/health.py
---

# Rule: The local end-to-end tier

Vendored from devkit, like `engineering.md`: change it there.

A test that needs this workstation cannot run in CI, and a skip there is not coverage.
That means a test that needs the machine's registered checkouts, a GUI, the Docker stack,
a browser or a credential. Before this tier such tests ran only when a person happened to run the
suite on the default branch.

**Reach them from `scripts/e2e.py`.** devkit's `devkit-local-e2e` job runs that
script in this checkout, fast-forwarded to origin's default-branch tip, once the PC has
been idle for a while. A red run reaches the fix pass as this project's red default branch, and its
fixer is told to run the script again.

| The contract | |
| --- | --- |
| exit code | 0 green, anything else red |
| each failure | printed as pytest's `FAILED <id>` line: the signature the fix pass groups and dedupes by. The id is read up to the first whitespace, so a runner whose test names have spaces must replace them |
| cwd | the checkout root |
| environment | `DEVKIT_E2E=1` under the scheduler; the checkout's own `.venv` interpreter, else the machine's Python, so a project with no `.venv` keeps the script stdlib-only |
| a run that executed nothing | exits non-zero, since a green from zero tests is a skip reported as a pass |

The usual shape is a pytest marker that `addopts` deselects and `scripts/e2e.py`
selects; devkit's is `local`. Another runner works the same way, for example a Vitest
config whose include pattern the default run never matches.

**Deselection keeps a tier test out of CI, so the test needs no skip of its own.** Where
the machine is missing what it needs, fail and name what is missing (`pytest.fail`, say).
`scripts/hooks/structure_check.py` refuses a new skip here as anywhere, through its
`skipped_tests` counter, which `--record` cannot pass. And under `DEVKIT_E2E` a skip in
the tier is a failure: the checkout is the one the tests were written for, so nothing
has a reason left to skip.

**What a hosted runner can run goes to CI, not to this tier.** A service container, Docker
on `ubuntu-latest`, a headless browser or a `windows-latest` desktop is not this
workstation; its signed-in accounts, credentials, hardware and live data are. Mark the
first kind `ci_e2e`, deselected by `addopts` beside `local`, and select it with
`scripts/e2e.py --ci` from an `E2E` job that runs on the default branch only, inside the
`PR Gate` workflow: the fix pass reads a red from no other. When no
`local` test is left, `e2e = "ci"` under `[delivery]` in `.devkit.toml` tells the PC's
job to record the project as run in CI rather than run it.

**Every project owes the script.** One whose default branch on origin has none is red
at the next run, as a missing tier, and the fix pass sends its fixer to write one. It is
never a skip: a skip reads as green, which is the state this tier exists to end.

**What has to be installed to take effect goes in `scripts/deploy.py`, not in this
tier.** This tier waits for an idle PC and a checkout on its default branch, so an
install hung off it waits for both: a merged crash fix once sat uninstalled through a day
of use. The same job runs `scripts/deploy.py`, when origin's default branch has one, on
every fire, idle or not, in a detached tree at origin's tip, once per tip, with
`DEVKIT_DEPLOY=1` and the machine's Python (`deploy_merged.py` in devkit). So the script
is stdlib-only or hands itself to the project's toolchain, does nothing when what is
installed is already that tip, and is safe while someone is using the PC. Exit non-zero
for a failed install; it is retried an hour on, and this tier is where it shows red.

**What a program crashes on in use goes in `scripts/health.py`, not in a test.** A
crash in use breaks no test, so nothing sent a fixer at it. The same job runs this
script, when origin's default branch has one, on every fire, right after the deploy and
the same way: a detached tree at origin's tip, the machine's Python, `DEVKIT_HEALTH=1`.
A red one sends this project's fixer, which is told to write the test that should have
failed. The script is optional: a project with nothing running has none.

| The contract | |
| --- | --- |
| exit code | 0 healthy, anything else not |
| each problem | a `FAILED <id>` line, the id stable across recurrences: the kind and where, never a time or a count, so forty of one crash are one fixer |
| window | what happened since `DEVKIT_HEALTH_SINCE`, the time this machine installed the code it runs now, when the job sets it; a fix once deployed must make the crash it fixed history |
| evidence | `logs/runtime-health.json` in the tree, which the fixer reads first |
| a program not run on this machine | healthy |

A Python program gets all of it from the vendored `scripts/hooks/runtime_errors.py`:
`runtime_errors.install("<app>")` at startup records every unhandled exception and every
log record at `ERROR`, and the whole `scripts/health.py` can be
`sys.exit(runtime_errors.main(["--app", "<app>"]))`. A program in another language
writes its own log and the script reads it, building `runtime_errors.Finding`s for
`runtime_errors.report`. Log `ERROR` only for a defect someone has to fix: every such
line sends a fixer.

By hand: `python scripts/e2e.py` here. From devkit's checkout,
`python scripts/e2e-pass.py run --no-wait <project>` shows what the night will see, and
`python scripts/e2e-pass.py health <project>` runs the health check alone.
