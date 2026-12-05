---
description: A dashboard serves what workers already computed, and keeps its own end-to-end and performance tests
paths:
  - "**/*dashboard*"
  - "**/test_*.py"
  - "**/*.spec.*"
  - .devkit.toml
---

# Rule: Dashboards read, workers compute

Vendored from devkit, like `engineering.md`: change it there.

**A dashboard request hands over what a worker already computed. It never computes.**
The worker is a scheduled job, a collector, or a background thread of the server that
writes its result where the request reads it. A request that aggregates, scans files,
queries a scheduler or calls an API is a page that loads forever the day its input
grows. When the first full result is not ready yet, the page draws the cheap part and
polls. Making that wait shorter is not the fix.

**Each dashboard keeps its own tests of both kinds.** Once this project serves one, set
`[dashboard] enabled = true` in `.devkit.toml`. From then on the vendored
`scripts/hooks/tests/test_dashboard_tests.py` fails the suite unless it holds at least:

| Kind | Mark | What it shows |
| --- | --- | --- |
| end to end | `@pytest.mark.dashboard_e2e`, or the tag `@dashboard-e2e` on a spec under `[frontend] dir` | the dashboard served over real HTTP: the page, the data it fetches, a page opened before the data is ready |
| performance | `@pytest.mark.dashboard_perf`, or the tag `@dashboard-perf` | every request a page load makes answers within `[dashboard] budget_ms`, **while the worker's computation is still running** |

Time requests with `scripts/hooks/dashboard_tests.py`: `budget_seconds` reads the budget
and `too_slow` names the request that went over. A perf test that only times a warm
cache proves nothing. Hold the worker's computation open (a stand-in that blocks, or the
real server's first read) and time requests during it.

**Both kinds are tests, so they follow the tiers in `.claude/rules/local-e2e.md`.** A test over a stand-in
worker runs in the default suite. One that needs the real stack goes in `ci_e2e`, and one
that needs this workstation's data goes in `local`. A mark says what kind of test it is,
and the tier decides where it runs. When devkit's gateway serves this project's
dashboard, adopting a devkit release turns the switch on here, in the adoption's own PR.

Raising `budget_ms` relaxes a gate, so the ceiling rule in
`.claude/rules/engineering.md` applies to it.
