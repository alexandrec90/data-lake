#!/usr/bin/env python3
"""Append-only ledger of harness events, so a block is diagnosable without the chat.

Until now, most of what the harness *does to an agent* left its only record in that
agent's conversation: the capped-Bash gate blocked a command, the worktree guard routed
an edit into a box, a box spawn failed -- and the sole account of it was prose in a
session someone else has to be told to go read. The one exception proved the pattern:
`worktree.py`'s reap ledger exists because a box vanished and nothing on the machine
could say which pass took it. This module generalises that ledger to the rest of the
harness, so a devkit-scoped session diagnoses from a file instead of from hearsay.

Format follows the reap ledger, and for its reasons: one line per event, an ISO stamp
followed by tab-separated `key=value` pairs. The file is read by grepping for a project
or a session id months later, which rules out JSON (an interrupted write leaves an
unparseable document) and prose. Append-only, never rotated -- a record that the next
run overwrites is not a record.

Where the ledger lives decides who can write to it, and there are two callers:

- **Workspace scripts** (`worktree-guard.py`) know their devkit checkout by `__file__`
  and pass `root` explicitly.
- **Vendored copies** in consuming projects know nothing about this machine's layout.
  They reach the ledger through `$DEVKIT_DIR` -- the same machine-level seam
  `sync-devkit.py` reads -- with one fallback: unset, a copy that *is* devkit writes
  to its own checkout, because there the ledger and the copy are the same repo. Unset
  anywhere else (CI, a fresh clone, anyone else's machine) `record` is a silent no-op.
  A diagnostic ledger must never be a reason a hook fails, so unlike the drift gate
  there is no "stamped but unset" failure mode here: silence is always the right
  degradation.

That checkout holds **one shard per machine** rather than one file: `record` appends to
`harness-events-<host>.log` and the read half unions every `harness-events*.log` beside
it. `HOST_ENV` below carries why, and why the host is not part of a defect's identity.
A machine that shares its ledger with another names the shared directory in
`POOL_POINTER`, and its shard lives there instead.

Event names and their fields belong to the writers; this module only owns the format.
`record` never raises -- it is called from hooks on paths where they are already
reporting something else, and from blocking flows that must still block.

Tested in `scripts/hooks/tests/test_harness_events.py`.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import platform
import re
import sys
from collections.abc import Mapping
from pathlib import Path

# Where each agent CLI cuts a `--worktree` checkout, and how to get from one back to the
# repo it belongs to. A sibling in `scripts/hooks/` because it is vendored too:
# `sweep.py`, which owned the nested half first, is a workspace script a consumer
# checkout does not have.
#
# Unguarded, the way every hook imports `harness_config`: the two files are in one
# `MANIFEST` and arrive in one `--pull`, and a `try` here would buy nothing but a second
# code path that only a hand-assembled copy can reach. The `sys.path` line is required
# even so -- this module is loaded BY PATH from `worktree-guard.py`, where
# `scripts/hooks/` is not otherwise importable.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import worktree_tiers

LEDGER_DIR = Path("logs")
LEDGER_STEM = "harness-events"

# Every shard the read half unions. Matches the legacy name below as well as any
# `harness-events-<host>.log`, so a machine that syncs its `logs/` in beside another's
# is read without either of them being told about the other.
LEDGER_GLOB = f"{LEDGER_STEM}*.log"

# The unsharded name every row was written to before a machine had one of its own. Kept
# readable forever -- the ledger is append-only, and that history is most of it.
LEDGER = LEDGER_DIR / f"{LEDGER_STEM}.log"

# The pooled directory's address, one line naming an absolute path, and the transport
# the shards were designed for without anything to point at it. Sharding made a pooled
# directory conflict-free, but the only directory the shards could live in was the
# checkout's whole `logs/`, which no machine can share: it also holds every job's own
# per-machine artifact. So a second machine ran for a while with its defects on a ledger
# nothing here read, and the fix pass took that for an empty backlog.
#
# A file in `logs/` rather than an environment variable, because every writer is not
# started the same way -- a scheduled job, a hook under either agent runtime, a CLI --
# and an address only some of them see splits one machine's rows across two places. It
# also cannot leak out of a test: a test's ledger root is a scratch directory with no
# pointer in it. `scripts/ledger-pool.py` writes it and moves the shard across.
POOL_POINTER = LEDGER_DIR / "ledger-pool"

# The repo this copy is vendored into -- devkit itself, when nobody vendored it. Read by
# `ledger_path` on the branch where `$DEVKIT_DIR` says nothing.
REPO_ROOT = Path(__file__).resolve().parents[2]

# A blocked command or a lint finding can be pages long; the ledger wants enough to
# recognise it, not to replay it. Grep the session transcript for the rest.
VALUE_LIMIT = 300

# Two fields are the exception, and the flat 300 cut exactly the half that mattered.
#
# `message` is an agent's *report*: a diagnosis followed by what it thinks the fix is.
# The proposal is at the end by the nature of the sentence, so a uniform cap deleted the
# actionable half of every report long enough to need one -- three of the four
# agent-reports open on this machine on 2026-08-24 ended mid-word, and one lost its
# entire recommendation ("... Slug the branc"). `detail` is a spawn exception, where
# git's own reason is likewise the tail: five `guard-spawn-failed` rows recorded the
# command that failed and truncated before saying why.
#
# The line format is one record per line with tabs between fields, so length costs
# nothing but disk, and `clean` still collapses newlines. These are ceilings against a
# pathological value reaching the file, not an editorial budget.
#
# `evidence` is paths, made absolute so a sweep in another tree can open them
# (`report-harness-defect.py`); two under a worktree already pass the flat cap, and a
# path cut short names nothing at all.
FIELD_LIMITS = {"message": 4000, "detail": 2000, "evidence": 2000}

# `command` keeps the flat cap but loses its *middle*, not its end. Its head is an
# interpreter and absolute paths, its tail the arguments that say which invocation it
# was -- and how much of the cap the paths eat depends on how deep the checkout is. Cut
# from the end, `sweep.py ... --branch --slug lint-autofix --yes` filed from a long
# `.claude/worktrees/<name>` lost every argument that told its step apart (10b3cce0).
# A value at or under the cap is untouched, so a writer that pre-cuts to the cap
# (`session_friction`) still reads back exactly what it wrote.
TAIL_KEPT = frozenset({"command"})
ELISION = " ... "


# The line every *block* message ends with: how to report the block itself as wrong.
#
# `report-harness-defect.py` has existed since this ledger did, and the instruction to
# use it lives in `.claude/rules/engineering.md`. That reaches exactly one runtime.
# **Codex reads every `CLAUDE.md` and reads straight past `.claude/rules/`**, no
# `CLAUDE.md` names the reporter, `sync-codex-context.py` mirrors only `.claude/skills/`
# to `.agents/`, and `codex-hook-adapter.py` discards SessionStart output outright -- so
# there was no path by which a Codex session could learn the channel exists. The ledger
# shows the result rather than implying it: on 2026-08-28, across 1176 rows, Codex had
# filed **zero** agent-reports while its sessions were hitting the guard the same day.
# Every report on the backlog is Claude's, and the Codex half of the harness -- the half
# with a whole translation tier that can only be judged from a session running under it
# -- was reporting nothing at all.
#
# So the pointer goes where neither runtime can miss it and no document has to be
# loaded: in the block itself, at the moment an agent has been stopped and is deciding
# between reporting the gate and routing around it. Block paths only. An allow says
# nothing an agent might dispute, and a route already tells it where to re-issue.
REPORT_HINT = (
    "If this block was wrong, report it rather than working around it:\n"
    '  python3 scripts/hooks/report-harness-defect.py --message "<what went wrong>" '
    '--command "<the exact command>"'
)


# `<project>--<slug>-<MMDD>` is `worktree.py`'s box-naming rule, and `project_of` there
# owns it. This is the stdlib-only half a hook can reach: hooks run before the venv
# exists, so importing that module is not available to them.
BOX_NAME_SEP = "--"

# Which agent runtime the hook ran under. Spelled here as a literal for the reason
# `codex-hook-adapter.py` spells it as one: that file is vendored and this one is too,
# but neither may import the other -- a hook loads this module by path from
# `worktree-guard.py`, where `scripts/hooks/` is not on `sys.path`.
ADAPTER_ENV = "DEVKIT_HOOK_ADAPTER"
NATIVE_AGENT = "claude"
UNKNOWN_AGENT = "unknown"


# Which machine wrote a row, and which file it wrote it to.
#
# One ledger per machine was correct while there was one machine. Working the same
# projects from two of them makes it wrong in both directions: a defect filed on the
# laptop is invisible to a triage pass on the desktop, and -- worse, because it is
# silent -- a resolution is itself an event, so a group fixed and retired on one machine
# stays open on the other forever. The second machine re-verifies, and may re-fix, work
# that already shipped.
#
# Pooling wants a single directory that both machines write into, which a single file
# cannot survive: two hosts appending to one synced `harness-events.log` is the case
# every file-sync tool resolves by making conflict copies. So the *filename* carries the
# host and each machine only ever appends to its own, which makes the pooled directory
# conflict-free for any transport -- a synced folder, a private repo, an rsync.
#
# `host=` on the row is the other half, and it is deliberately **not** in
# `harness_triage.Item.signature`: one defect hit on both machines is one defect, and a
# single `--resolve-like` has to retire both machines' copies of it. That is the whole
# point of pooling, and putting the host in the signature would undo it. Which hosts a
# group was seen on is triage evidence -- `render` shows it -- not identity.
HOST_ENV = "DEVKIT_HOST"
UNKNOWN_HOST = "unknown-host"

# The host goes in a filename, so it is reduced to what is portable in one: ASCII
# alphanumerics and dashes. The cap is against a pathological name, not an opinion --
# a corporate hostname can be long, and the shard still has to be a legal path.
HOST_LIMIT = 32


def host_slug(raw: object) -> str:
    """`raw` reduced to a filename-safe token, or `""` when nothing survives.

    ASCII-only on purpose: `str.isalnum` is true for accented and CJK characters, which
    are legal in a filename and a poor thing to have decide whether two machines'
    shards collide after a round trip through a sync tool that normalises them.
    """
    kept = "".join(c if (c.isascii() and c.isalnum()) else "-" for c in str(raw).strip().lower())
    while "--" in kept:
        kept = kept.replace("--", "-")
    return kept.strip("-")[:HOST_LIMIT].strip("-")


def host_name(env: Mapping[str, str] | None = None) -> str:
    """This machine's name for the ledger: `$DEVKIT_HOST`, else the hostname.

    The override exists because the hostname is not always the name a person thinks of
    the machine by, and because a shard filename is durable -- renaming a machine should
    not silently start a second shard that reads as a third machine.
    """
    source = os.environ if env is None else env
    raw = (source.get(HOST_ENV, "") or "").strip()
    if not raw:
        with contextlib.suppress(Exception):  # pragma: no branch - platform-dependent
            raw = platform.node()
    return host_slug(raw) or UNKNOWN_HOST


def ledger_name(env: Mapping[str, str] | None = None) -> str:
    """The shard filename this machine appends to."""
    return f"{LEDGER_STEM}-{host_name(env)}.log"


def agent_name(env: Mapping[str, str] | None = None) -> str:
    """The agent runtime this hook is running under: `claude`, `codex`, ...

    Every row on this ledger was written by a hook, and until now no row said **which
    agent's** hook. That is not bookkeeping: the same hook does not behave the same
    under both. A Claude session's PreToolUse response can re-aim a call, a Codex
    session's cannot; the capped-Bash gate is wired for one and deliberately unported
    to the other. So a block recorded under Codex is evidence about the *translation*,
    and a triage pass that reads it as evidence about Claude retires a defect nobody
    fixed -- and the reverse loses a Codex-only one behind a Claude fix.

    The answer is not inferred. `codex-hook-adapter.py` exports `DEVKIT_HOOK_ADAPTER`
    before it spawns a ported hook, precisely so a hook can tell; unset means nothing
    translated this call, which is Claude Code running the hook natively.
    """
    source = os.environ if env is None else env
    return (source.get(ADAPTER_ENV, "") or "").strip().lower() or NATIVE_AGENT


def project_name(root: Path) -> str:
    """The project a checkout belongs to -- the repo name, never a box directory's.

    Every writer used `root.name`, which for an agent session is usually an *ephemeral
    box*: `devkit--guard-quoted-redirect-0823`. Grouping by project months later is the
    ledger's whole purpose, and 28% of its rows named a project that does not exist and
    never will -- twenty pseudo-projects in three days, one per box, none of them
    greppable as the repo the work was actually in. The guard already recorded the real
    name because it resolves a project to decide anything at all; the three writers that
    had no such reason to know were the ones that got it wrong.

    A `--worktree` checkout is the same mistake in a second shape: Claude's lives at
    `<repo>/.claude/worktrees/<random-name>/`, so `root.name` is a name like
    `glowing-sparking-swing` that no grep for the repo will ever find. Five of one
    week's thirteen open triage groups were filed under one. Codex's is the same failure
    with none of the same path arithmetic available -- `<CODEX_HOME>/worktrees/<digest>/`
    names no repo at all -- which is why `worktree_tiers` owns the resolution and this
    only recurses on the answer. A hook still never asks git: the detached case is one
    read of the worktree's `.git` pointer.
    """
    checkout = worktree_tiers.owning_checkout(root)
    if checkout is not None:
        return project_name(checkout)
    return root.name.split(BOX_NAME_SEP, 1)[0] or root.name


def limit_for(key: str) -> int:
    """How much of `key`'s value the ledger keeps. See `FIELD_LIMITS`."""
    return FIELD_LIMITS.get(key, VALUE_LIMIT)


def clean(value: object, limit: int = VALUE_LIMIT, *, keep_tail: bool = False) -> str:
    """One field value, made safe for the line format: whitespace collapsed (tabs and
    newlines are the field and record separators), truncated, never empty.

    `keep_tail` truncates from the middle, joining both ends with `ELISION`. See
    `TAIL_KEPT`."""
    text = " ".join(str(value).split()) or "-"
    if len(text) <= limit or not keep_tail or limit <= len(ELISION):
        return text[:limit]
    head = (limit - len(ELISION)) // 2
    tail = limit - len(ELISION) - head
    return text[:head] + ELISION + text[-tail:]


def event_line(stamp: str, event: str, fields: tuple[tuple[str, object], ...]) -> str:
    """One ledger record. Pure, so the format is testable."""
    pairs = (("event", event), *fields)
    return (
        stamp
        + "\t"
        + "\t".join(
            f"{key}={clean(value, limit_for(key), keep_tail=key in TAIL_KEPT)}"
            for key, value in pairs
        )
    )


def _main_checkout(root: Path) -> Path:
    """`root`, or -- when it is a git worktree -- the checkout it was cut from.

    One read of the worktree's `.git` pointer rather than a `git` subprocess in a hook,
    which is `worktree_tiers.git_checkout`'s job now that a second caller needs it. It
    matters because the fallback below fires inside ephemeral boxes too, and a ledger
    written into a box is destroyed with it: `worktree.py reconcile` reaps the box, and
    the report an agent filed from it was never on the machine's ledger at all.

    `root` rather than None when it is not a worktree, which is the difference from the
    shared helper: this is asked where an answer is mandatory.
    """
    return worktree_tiers.git_checkout(root) or root


def _own_checkout_is_devkit() -> bool:
    """Whether the copy this module belongs to is devkit itself.

    Delegated to `harness_config` rather than re-implemented, and imported here rather
    than at module scope: this module is loaded by path from `worktree-guard.py`, where
    `scripts/hooks/` is not on `sys.path`, and a ledger helper must not make an import
    error out of a hook that was already reporting something else.
    """
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import harness_config
    except Exception:  # pragma: no cover - a checkout missing the sibling module
        return False
    return harness_config.is_devkit_source(REPO_ROOT)


def ledger_root(root: Path | None = None) -> Path | None:
    """The checkout whose `logs/` holds the ledger, or None when there is none.

    Split out of `ledger_path` when the ledger became one file per machine: resolving
    *which checkout* is unchanged and is what every caller shared, while the filename
    below is now the part that varies.

    `root` is for callers that already know the devkit checkout; without it the answer
    comes from `$DEVKIT_DIR`.

    Unset, it used to mean "this machine keeps no central ledger" -- true of a consumer
    and of CI, and false in the one place it cost a report: **devkit itself**, where the
    ledger is this very checkout's `logs/`. `$DEVKIT_DIR` is a Claude-settings variable
    on the machine this was written for, so a Codex session filing a defect report with
    `report-harness-defect.py` was told there was nowhere to file it, standing in the
    directory the ledger lives in. So when the env says nothing, this copy answers for
    itself if it *is* devkit, and keeps quiet if it is not.
    """
    if root is not None:
        return root
    devkit = os.environ.get("DEVKIT_DIR", "").strip()
    if not devkit:
        return _main_checkout(REPO_ROOT) if _own_checkout_is_devkit() else None
    base = Path(devkit)
    if not base.is_dir():
        return None
    return base


def pool_named(base: Path) -> Path | None:
    """The pooled directory `base`'s pointer names, reachable or not; None when unset.

    A relative or blank address is no address: it would resolve against whatever
    directory the writer happened to start in.
    """
    try:
        named = (base / POOL_POINTER).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    path = Path(named) if named else None
    return path if path is not None and path.is_absolute() else None


def pool_dir(base: Path) -> Path | None:
    """The pooled directory when it is set and reachable; None otherwise.

    Unreachable -- a synced folder not mounted yet, a share that is offline -- degrades
    to the checkout's own `logs/` rather than losing the row, for `record`'s reason.
    """
    named = pool_named(base)
    try:
        return named if named is not None and named.is_dir() else None
    except OSError:
        return None


def ledger_path(root: Path | None = None) -> Path | None:
    """The shard this machine appends to, or None when it has no ledger at all."""
    base = ledger_root(root)
    if base is None:
        return None
    return (pool_dir(base) or base / LEDGER_DIR) / ledger_name()


def ledger_paths(root: Path | None = None) -> list[Path]:
    """Every shard the read half should union, this machine's included.

    The write target is always in the list even before it exists, so a caller can report
    "nothing open" against a real path rather than against nothing. Everything else in
    the list is whatever is present: the legacy unsharded file, any other machine's shard
    in the pooled directory, and whatever the checkout's own `logs/` still holds -- the
    history from before the pool, and rows written while it was unreachable.

    Never raises, for `record`'s reasons -- an unreadable `logs/` degrades to this
    machine's own shard rather than taking a hook down with it.
    """
    target = ledger_path(root)
    base = ledger_root(root)
    if target is None or base is None:
        return []
    found = {target}
    for where in {target.parent, base / LEDGER_DIR}:
        with contextlib.suppress(OSError):
            found.update(p for p in where.glob(LEDGER_GLOB) if p.is_file())
    return sorted(found)


def record(
    event: str, fields: tuple[tuple[str, object], ...], root: Path | None = None
) -> Path | None:
    """Append one event. Returns the ledger path, or None when nothing was written.

    Best-effort by contract: every caller is a hook mid-block or a CLI mid-report, and
    failing *their* work over bookkeeping would invert the priorities this file exists
    to serve.

    `agent=` and `host=` are stamped **here** rather than passed by each writer, for the
    reason the workspace states as a rule: a remedy that depends on every caller
    remembering is the same defect again. Several writers reach this ledger and most of
    them have no reason to know what a hook adapter is, or that the machine they are on
    is one of several. A caller recording an event on some *other* runtime's or machine's
    behalf passes its own `agent` or `host` field, and that one is kept.
    """
    try:
        path = ledger_path(root)
        if path is None:
            return None
        if not any(key == "host" for key, _ in fields):
            fields = (("host", host_name()), *fields)
        if not any(key == "agent" for key, _ in fields):
            fields = (("agent", agent_name()), *fields)
        stamp = _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(event_line(stamp, event, fields) + "\n")
    except Exception:
        return None
    return path


# --- a machine cut off is not a defect --------------------------------------------------
#
# What a failure says when the name it needed could not be looked up: git, curl, gh,
# Python's socket and httpx, Node, Rust's reqwest. Name resolution only, deliberately:
# that is what `resolves` can confirm, and a refused or reset connection is as often a
# service's own outage as this machine's, which is worth a session.
UNRESOLVED_SAYS = (
    "could not resolve host",
    "could not resolve hostname",
    "enotfound",
    "eai_again",
    "getaddrinfo failed",
    "name or service not known",
    "temporary failure in name resolution",
    # Windows' "No such host is known" and Go's "lookup <name>: no such host", which is
    # Docker's build: one PC's redeploys on 2026-12-10 (78bab25a, f663640d).
    "no such host",
    "nodename nor servname",
    "failed to lookup address",
    "dns error",
    # gh's own words for the same: "error connecting to api.github.com" followed by
    # "check your internet connection or https://githubstatus.com".
    "check your internet connection",
)
# Each said as whole words: `FileNotFoundError` holds `enotfound` mid-word, and a program
# off PATH was probed as an outage and filed as one on a runner slow to answer.
_UNRESOLVED_WORDS = re.compile("|".join(rf"\b{re.escape(said)}\b" for said in UNRESOLVED_SAYS))
# The name `resolves` looks up: every job the ledger hears from fetches from it.
PROBE_HOST = "github.com"
# `getaddrinfo` takes no timeout, and a resolver that answers nothing holds it for the
# system's own; the lookup runs on a thread this long, and one still waiting is a no.
PROBE_SECONDS = 5.0
# git's and curl's words for `PROBE_HOST` itself not resolving. That name does not go
# away, so a failure saying it is this machine's network at that moment, whatever the
# probe says a minute later: on 2026-12-10 one PC's DNS came and went, and three
# `Worktree Reconcile` runs that said it were filed because the lookup answered again by
# the time the job ended (549bac9e, 7da61ba8, 46cd52f0).
PROBE_UNRESOLVED = f"could not resolve host: {PROBE_HOST}"


def says_unresolved(text: str) -> bool:
    """Whether `text` reports a name that could not be looked up (`UNRESOLVED_SAYS`)."""
    return _UNRESOLVED_WORDS.search(text.lower()) is not None


def resolves(host: str = PROBE_HOST, lookup=None, seconds: float = PROBE_SECONDS) -> bool:
    """Whether this machine can look `host` up now, within `seconds`.

    `lookup` is `socket.getaddrinfo` unless a test hands one in. A lookup error
    (`socket.gaierror` is an `OSError`; a name IDNA cannot encode a `UnicodeError`) is a
    no."""
    import socket
    import threading

    look = lookup or socket.getaddrinfo
    answered: list[bool] = []

    def ask() -> None:
        try:
            answered.append(bool(look(host, 443)))
        except (OSError, UnicodeError):
            answered.append(False)

    worker = threading.Thread(target=ask, name="harness-events-probe", daemon=True)
    worker.start()
    worker.join(seconds)
    return bool(answered and answered[0])


def cut_off(text: str, lookup=None) -> bool:
    """Whether a failure saying `text` is this machine having no network, not a defect:
    it names a lookup that failed, and `PROBE_HOST` does not resolve now either.

    Both halves, so neither alone files nothing. On 2026-11-12 a night without DNS filed
    32 `Worktree Reconcile` failures, the same job's earlier outages had been retired as
    "not a defect: offline" seven times, and each fixer sent at it died on the API it
    could not reach. A lookup failing while github.com resolves is a bad host or a
    container's own DNS, which stays a finding, and a job that fails for a different
    reason while offline is filed by its next run on a network.

    A failure that could not look up `PROBE_HOST` itself (`PROBE_UNRESOLVED`) needs no
    probe: the probe runs after the job, and a network that came back in between filed it.
    """
    if PROBE_UNRESOLVED in text.lower():
        return True
    return says_unresolved(text) and not resolves(lookup=lookup)
