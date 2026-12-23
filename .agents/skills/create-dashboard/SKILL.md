---
name: create-dashboard
description: Give this project a dashboard on devkit's shared rigging (the gateway, the vendored dashboard tests, the scripts page) instead of building one from scratch. Use when the user asks to create, add or build a dashboard, status page or web view for this project.
argument-hint: '[what the dashboard should show]'
disable-model-invocation: false
---

# Create this project's dashboard

> Depends on a devkit checkout on this machine, at `$DEVKIT_DIR` or in the `devkit`
> folder beside this project's main checkout. It is read here, never edited.

What to show: `$ARGUMENTS`. If that is empty and the conversation does not say, choose
from what the project's jobs already write, and say what you chose.

**This project writes a page, a small server and their tests. devkit already has the
rest**, so build none of it:

| Already there | Where |
| --- | --- |
| a fixed local URL, start on first request, stop when idle, restart after a merge, the "starting" page, access from the other PCs | devkit's gateway, `scripts/dashboards.py` in devkit |
| a page that runs the project's scripts with buttons | the same gateway, at `/.devkit-gateway/scripts` on the dashboard's port |
| the check that the tests exist, and the request timer | `scripts/hooks/dashboard_tests.py`, vendored here |

So no scheduled task, tray icon, daemon, container or launcher to keep it up, no port
picked in code, and no hosted page or artifact in its place.

## 1. Look before writing

- Read `.claude/rules/dashboards.md`. It is the contract; this skill is the order of work.
- **If the project already has a dashboard, extend it** and skip what is done. Look for
  its entry under `devkit.dashboards` in devkit's `projects.toml`, and for `[dashboard]`
  in `.devkit.toml`.
- Read the reference in devkit: `State`, `handler`, `watch_parent` and `main` in
  `scripts/devkit_dashboard.py`, the page `scripts/devkit_dashboard.html`, and the
  `served` fixture in `tests/test_devkit_dashboard_served.py`. Copy their shape, not
  devkit's sections.

## 2. The server

- One command that takes `--port N`, serves on `127.0.0.1:N` and stays in the
  foreground. Make it a subcommand of the project's CLI if it has one, else a script
  under `scripts/`.
- Use the web framework the project already depends on. With none, use the standard
  library's `ThreadingHTTPServer`, as the reference does. Add no dependency for this.
- A worker thread, or a job the project already runs, computes. A request returns the
  last result, and says so when the first one is not ready yet. The reference's `State`
  is that split.
- A source that is down shows as a message on the page, with the reason. It never hangs
  the page or stops the server.

## 3. The page

- One self-contained HTML file: no build step or CDN, unless the project already has a
  frontend, in which case add the dashboard there.
- Take the layout and colours from `scripts/devkit_dashboard.html`, light and dark, so the
  dashboards look alike. Show when the data was last computed.
- Link to `/.devkit-gateway/scripts`. An action belongs there, as a `[[scripts.run]]`
  entry. Keep the dashboard itself read-only.

## 4. The project's side of the contract

- In `.devkit.toml`, set `enabled = true` under both `[dashboard]` and `[scripts]`. Then
  list or exempt every script that `python scripts/hooks/script_index.py` names.
- Write at least one `dashboard_e2e` and one `dashboard_perf` test, over the real handler
  on a free port with a stand-in for the slow read. Register both markers in the pytest
  configuration if they are missing. `python scripts/hooks/dashboard_tests.py` prints
  what is still owed.

## 5. Register it with the gateway

The registry is devkit's `projects.toml`, which this session does not edit. Commit a task
in the same change, and a devkit session adds the entry once this merges. Fill in every
`<...>`:

```toml
# .devkit-queue/register-<project>-dashboard.toml
when = "merged"
agent = """
In a devkit worktree, add <project>'s dashboard to `projects.toml`, beside the other
`[settings."devkit.dashboards".*]` entries, with a comment saying what it shows, and land
it as a devkit PR:

    [settings."devkit.dashboards".<project>]
    command = ["uv", "run", "<project-cli>", "dashboard", "--port", "{port}"]

Port: <one of the two cases below>.
Update the test of the committed registry in `tests/test_dashboards.py` in the same
change. Finished means the entry is on devkit's default branch and devkit's
`scripts/dashboards.py` lists <project> with its URL and no note about it.
"""
```

- **`command`** runs from this project's main checkout. `{port}` is required, and the
  gateway fills it in. For a script that needs only the standard library, start with
  `"{python}"` in place of `uv run`. A dashboard that lives in a compose service gives
  `service` and `backendPort` instead of `command`.
- **Port.** If the project has a slot in devkit's `ports.toml`, the URL uses its `app`
  port and the entry needs no `port`, unless something in the project already listens on
  that port. Otherwise the entry needs `port`: tell the devkit session to pin one that no
  entry in `projects.toml` or `ports.toml` uses.
- **Optional keys:** `startSeconds` when a first start builds, migrates or installs
  (default 120), `idleMinutes`, `path`, and `host`. Dashboards run on the PC named by
  `devkit.dashboardHost` and read that PC's files. Set `host` only when the data exists
  on another PC alone.

## 6. Finish

Report what the page shows, which worker computes it, and that its URL starts working
once the queued registration lands. Give the URL if the port is already known.
