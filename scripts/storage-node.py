#!/usr/bin/env python3
"""Join this PC to the home SeaweedFS pool that backs the data-lake archive.

The archive's `s3` backend talks to any S3-compatible store, so pooling the disks of
several PCs needs no change to the package: SeaweedFS runs on each one, and consumers
point `ARCHIVE_S3_ENDPOINT_URL` at the pool. One PC is the **primary** -- it runs the
master, the filer (the name -> chunk index) and the S3 gateway, plus a volume server.
Every other PC is a **volume** node: a volume server that stores chunks and registers
with the primary. Adding a PC later is `install --role volume` on it and nothing else.

Everything listens on the Tailscale address only, so the pool is reachable from the
tailnet and from nowhere else -- not the LAN, not the WARP tunnel.

Two buckets, two placements, set once on the primary with `configure-buckets`:

- `data-lake` -- the archive. `001`: a second copy on another server, because past the
  Postgres window the archive is the only copy there is.
- `raw-dumps` -- downloaded source dumps (StockTwits CSVs, Reddit `.zst`). `000`: one
  copy, because they can be downloaded again and doubling them halves the pool.

With only two storage PCs, a `001` write needs both up: while one is off the archive
reads but does not accept new files. That was the accepted trade for not running a third
coordinator.

A **backup** node (`install --role backup --primary IP`) is the way out when only one PC
stays on: the pool keeps one copy (`000`) on the primary, and the backup node runs
`weed filer.backup`, which follows the primary's filer and copies the archive bucket into
`backup/` under its home as plain files named by their keys. It keeps its checkpoint on
the primary's filer, so a PC that is off at night catches up when it is on again: what
the primary took in since the backup last ran is the only part held once. It stores
nothing in the pool, opens no port, and copies no deletions. Its first start walks the
whole bucket (`-initialSnapshot`), and once weed says that walk is done the supervisor
records it in `backup-seeded.json`, naming the primary whose checkpoint it resumes from.

From two copies to a backup node, every volume first having a copy on the primary:

    primary:      configure-buckets --replication 000 --pin data-lake=PRIMARY
    volume PCs:   stop, then delete the task and %LOCALAPPDATA%\\seaweedfs
                  (the one that will back up: install --role backup --primary PRIMARY)
    primary:      configure-buckets      relabels every volume 000 once it is the only
                                         storage node; until then the old 001 volumes are
                                         read-only and new writes grow 000 volumes there

After losing the primary with only a backup node left, a new primary is `install --role
primary` on any PC, and the archive goes back in from `backup/`, whose tree is the
bucket's keys.

A bucket can be pinned to one node (`configure-buckets --pin raw-dumps=IP`), so the dumps
that fill a small drive land on a big one. The pin is kept in `pins.json` beside
`node.json`, so a later `configure-buckets` re-applies it rather than dropping it. Pin a
bucket before it has volumes elsewhere: the master hands out an existing writable volume
before growing one on the pinned node, so until those are deleted every write fails.

The filer's index -- which chunks make up which key -- exists on the primary only, so
every node's supervisor saves a copy of it daily to its own `meta/`, the volume nodes over
the tailnet. If the primary's drive dies, a volume node still holds the bytes (`001`) and
the index: a new primary restores it with `fs.meta.load` in `weed shell`.

To look at the pool by hand, `shell "volume.list" "fs.configure"` runs each argument as a
`weed shell` line against the primary. Do not pipe into `weed.exe shell` from
PowerShell: its pipe never delivers EOF there, and the shell waits forever.

Losing or retiring the primary PC
---------------------------------

`promote`, run on a volume node, makes it the primary over the volumes it already holds:

- **The index.** If the old primary still answers, a fresh one is pulled from it first.
  Otherwise the newest `meta/filer-*.meta` is restored, and keys written after that save
  are lost: their bytes stay in the volumes, but no name reaches them.
- **The S3 keys.** An `s3.json` copied into this node's home is kept. Otherwise it is
  rebuilt from the keys a consumer `.env` on this PC already holds -- every consumer has
  them -- so consumers keep their keys and change only the endpoint. With neither, new
  keys are minted and `credentials` prints them for every `.env` on every PC.
- **Copies.** One storage node cannot place `001`, so every bucket drops to `000` (one
  copy), loudly. Pins naming the old primary are dropped. Back to two copies: `install
  --role volume --primary NEW` on a second PC, then `configure-buckets --replication 001`
  on the primary, which also re-copies the single-copy volumes onto the new node.

Every consumer's `.env` names the endpoint by IP, so `point-consumers` rewrites that one
line in each sibling checkout's `.env` on this PC (a dry run until `--apply`).

Planned retirement, both PCs up:

    both PCs:  point-consumers --to NEW --apply    writes now fail instead of landing on
                                                   the old primary after its index is read
    new PC:    promote                             pulls a fresh index, so nothing is lost
    old PC:    demote --primary NEW                or uninstall it; its data is all on NEW
    new PC:    prune-empty                         the old master's empty volumes go

`promote` first has the still-running old master grow one empty volume here, so the new
master numbers its volumes past every id the old one issued; demote the old PC straight
after, since a volume its master grows in between can still share an id with a new one.
`prune-empty` is also the step before evacuating a node: an empty volume needs a slot too.

Sudden loss of the primary:

    new PC:    promote, then point-consumers --apply
    old PC:    if it ever boots again, its supervisor finds a peer it recorded running a
               master and rejoins as that peer's volume node; `demote --primary NEW` does
               the same by hand

Restart whatever read the old `.env` at start (the scheduler containers) after a repoint.

Subcommands:

    install --role primary|volume|backup           download weed, write config, start
            [--primary IP]
    firewall                                        print the one admin-only step
    status [--primary IP]                           every node, its volumes and free slots
    configure-buckets [--pin BUCKET=IP]             primary only: create buckets, placement
                      [--replication 000|001]       the copies the pool can give
    credentials                                     primary only: the consumer .env lines
    backup-meta                                     save the filer index to this node now
    promote [--root DIR]                            volume node: become the primary
    demote --primary IP                             old primary: rejoin as a volume node
    prune-empty                                     delete empty volumes, freeing slots
    point-consumers [--to IP] [--root DIR] [--apply]  repoint sibling checkouts' .env
    run                                             the supervisor the logon task starts
    stop                                            stop the supervisor and weed

Stdlib only: a fresh PC runs it before any project venv exists. The supervisor runs from
a copy under `%LOCALAPPDATA%\\seaweedfs`, so deleting the checkout that installed it
does not take the pool down. Failures are written to `logs/storage-node.log`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path

# Dependabot reads no version a script downloads, so this moves by hand or by devkit's fix
# pass. Moving it changes nothing on a PC until `install` runs there, and until then the
# checkout's `shell` and `fsck` look for a weed the PC lacks: queue that install in
# `.devkit-queue/` in the same change, `when = "green"`, so the `E2E` job has run it first.
VERSION = "4.60"
# The large-disk build allows volumes past 32 GB. Every node must run the same build: the
# two disagree on the on-disk offset width.
ASSET = "windows_amd64_large_disk.zip"
RELEASE_URL = f"https://github.com/seaweedfs/seaweedfs/releases/download/{VERSION}/{ASSET}"

HOME = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "seaweedfs"
_HERE = Path(__file__).resolve().parent
# A checkout's `logs/`, or the pool's own when this is the supervisor's copy under HOME.
LOG_FILE = (_HERE.parent if _HERE.name == "scripts" else _HERE) / "logs" / "storage-node.log"
# Where the consumer checkouts sit: beside this one. The supervisor's copy has no checkout.
CONSUMER_ROOT = _HERE.parent.parent if _HERE.name == "scripts" else None
TASK_NAME = "SeaweedFS data-lake pool"
# The System log's "the attempt to restart/shutdown computer failed" (User32, 1073). A
# shutdown ends the windowless supervisor (exit 0x40010004) before an application vetoes
# it, and the machine then stays up with `weed` orphaned and nothing watching it: on
# 2026-11-22 a shutdown aborted at 09:15 left the pool unsupervised for the day
# (68357ee3). The logon trigger cannot fire again without a logon, so this one does.
SHUTDOWN_ABORTED_QUERY = (
    "<QueryList><Query Id='0' Path='System'><Select Path='System'>"
    "*[System[Provider[@Name='User32'] and EventID=1073]]"
    "</Select></Query></QueryList>"
)

TAILNET = "100.64.0.0/10"
MASTER_PORT = 9333
VOLUME_PORT = 8080
FILER_PORT = 8888
S3_PORT = 8333
# Every node lives on its OS drive, so leave the OS room. Below this the volume server
# marks its volumes read-only rather than filling the disk.
MIN_FREE = "100GiB"
# Smaller than the 30 GB default so a node's free space is used in finer steps and a
# vacuum rewrites less at a time.
VOLUME_SIZE_MB = 8192
# Seconds a stopping volume server stops heartbeating before it exits. weed's default is
# 10, and Windows calls anything still running 5 s into a shutdown a program that "is
# delaying system shutdown" (winsrvext 100): ML5F3PJ's shutdowns of 2026-12-15 and
# 2026-12-16 both sat on a nameless entry, weed.exe having no window to name it by.
PRE_STOP_S = 1
# A volume server's slots bound how many volumes it may hold, empty or full. weed's own
# `-max=0` derives them from *free* space, so a node with 140 GB free got 17 and could not
# take 30 mostly-empty volumes in an evacuation (b8d02dce). Slots come from the disk's
# size instead, never fewer than this; `-minFreeSpace` is what stops the disk filling.
MIN_VOLUME_SLOTS = 64
DEFAULT_REPLICATION = "001"
# What the pool can give: `001` needs two storage nodes, `000` is all one node can hold.
REPLICATIONS = ("000", "001")
BUCKETS = {"data-lake": "001", "raw-dumps": "000"}
# A backup node stores nothing in the pool: it follows the primary's filer and copies the
# archive bucket to its own disk, catching up whenever it is on (`backup_args`).
ROLES = ("primary", "volume", "backup")
RESTART_DELAY_S = 10
META_BACKUP_EVERY_S = 24 * 3600
META_KEEP = 7
# How often a primary looks for a peer that was promoted over it while it was away.
SUPERSEDE_CHECK_EVERY_S = 300
# A backup node copies this filer path -- the archive bucket -- into a plain folder.
BACKUP_PATH = "/buckets/data-lake"
# Multipart uploads in flight: the finished object arrives on its own.
BACKUP_EXCLUDE = f"{BACKUP_PATH}/.uploads"
# weed's line once `-initialSnapshot` has walked the whole tree and saved its checkpoint.
SEED_DONE = "initialSnapshot done"
# Which primary's filer holds the checkpoint this backup resumes from. A new primary's
# filer holds none, so the copy is seeded again.
SEEDED_FILE = "backup-seeded.json"
BACKUP_LOG = "filer-backup.log"
# The supervisor's copy of this script, in the node's home: what the task runs.
SCRIPT_NAME = "storage-node.py"

ENDPOINT_KEY = "ARCHIVE_S3_ENDPOINT_URL"
# Only an endpoint shaped like the pool's is repointed: a consumer on R2 is left alone.
_POOL_URL = re.compile(rf"^http://[^/:\s]+:{S3_PORT}/?$")
_ENV_LINE = re.compile(
    r"^(?P<lead>\s*(?:export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*)"
    r"(?P<q>[\"']?)(?P<value>[^\"'#\s]*)(?P=q)(?P<tail>\s*(?:#.*)?)$"
)


@dataclass(frozen=True)
class Node:
    """What this PC is in the pool, persisted to `node.json` for the supervisor."""

    role: str  # "primary" | "volume" | "backup"
    ip: str  # this PC's Tailscale address
    primary: str  # the primary's Tailscale address (== ip on the primary)
    # The copies the pool can give; read on the primary only. A node.json written before
    # the field existed reads as the two-node default.
    replication: str = DEFAULT_REPLICATION

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}, not {self.role!r}")
        if self.role != "primary" and self.primary == self.ip:
            raise ValueError(f"a {self.role} node needs --primary set to the primary's address")
        if self.replication not in REPLICATIONS:
            raise ValueError(f"replication must be one of {REPLICATIONS}")


def promoted(node: Node) -> Node:
    """This volume node as the primary of a pool it is, for now, the only storage node of."""
    return Node(role="primary", ip=node.ip, primary=node.ip, replication="000")


def demoted(node: Node, primary: str) -> Node:
    """This node as a volume node of `primary`."""
    return Node(role="volume", ip=node.ip, primary=primary)


def volume_slots(disk_total: int) -> int:
    """The volumes a server on a disk of `disk_total` bytes may hold."""
    return max(MIN_VOLUME_SLOTS, disk_total // (VOLUME_SIZE_MB * 1024 * 1024))


def _disk_total(path: Path) -> int:
    """The size of the disk `path` is on, or 0 when no part of it exists yet."""
    for candidate in (path, *path.parents):
        try:
            return shutil.disk_usage(candidate).total
        except OSError:
            continue
    return 0


def replication_toml(directory: Path) -> str:
    """`replication.toml` for `filer.backup`: the primary's filer into a plain folder.

    weed reads it from its working directory, so the supervisor starts a backup there.
    Not incremental: the folder mirrors the bucket's keys, so it can be read as a `local`
    archive or copied into a new pool as it stands.
    """
    return (
        "[source.filer]\n"
        "enabled = true\n"
        "\n"
        "[sink.local]\n"
        "enabled = true\n"
        f'directory = "{directory.as_posix()}"\n'
        "is_incremental = false\n"
    )


def backup_args(node: Node, seeded: bool) -> list[str]:
    """`weed filer.backup` following the primary's archive bucket, without the executable.

    weed keeps the checkpoint on the source filer and resumes from it on every start, so
    a PC that is off at night catches up when it is on again. A fresh start would only
    replay the filer's metadata log, which need not reach back to the archive's first
    key (a `promote` loads the index whole), so the first start walks the live tree
    instead (`-initialSnapshot`); it re-walks on every start it is given, so once
    `SEED_DONE` is seen it is left off.

    Deletions are not copied (`-doDeleteFiles` off): the backup keeps what the bucket
    drops, which is the point of it. Logging goes to stderr, which the supervisor writes
    to `BACKUP_LOG` and reads for `SEED_DONE`.
    """
    args = [
        "-logtostderr=true",
        "filer.backup",
        f"-filer={node.primary}:{FILER_PORT}",
        f"-filerPath={BACKUP_PATH}",
        f"-filerExcludePaths={BACKUP_EXCLUDE}",
    ]
    if not seeded:
        args.append("-initialSnapshot")
    return args


def seeded_for(home: Path, node: Node) -> bool:
    """Whether this backup was seeded from `node.primary`'s filer, whose checkpoint it
    resumes from. Seeded from another primary means seeding again."""
    marker = home / SEEDED_FILE
    if not marker.is_file():
        return False
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8")).get("primary")
    except (OSError, ValueError, AttributeError):
        return False
    return recorded == node.primary


def seed_finished(log_text: str) -> bool:
    """Whether a backup's log says its initial walk finished and its checkpoint is saved."""
    return SEED_DONE in log_text


RELABEL_SCRIPT = "lock\nvolume.configure.replication -replication=000\nunlock\n"


def weed_args(node: Node, home: Path) -> list[str]:
    """The `weed` command line for this node, without the executable."""
    if node.role == "backup":
        return backup_args(node, seeded_for(home, node))
    data = str(home / "data")
    slots = volume_slots(_disk_total(home))
    # Logging options are weed's own and precede the command; the 1.8 GB default rotation
    # size would let five of them take 9 GB of the OS drive.
    logging = [f"-logdir={home / 'logs'}", "-alsologtostderr=false", "-log_max_size_mb=100"]
    common = [f"-ip={node.ip}", f"-ip.bind={node.ip}"]
    if node.role == "volume":
        return [
            *logging,
            "volume",
            *common,
            f"-mserver={node.primary}:{MASTER_PORT}",
            f"-dir={data}",
            f"-port={VOLUME_PORT}",
            f"-max={slots}",
            f"-minFreeSpace={MIN_FREE}",
            f"-preStopSeconds={PRE_STOP_S}",
        ]
    return [
        *logging,
        "server",
        *common,
        f"-dir={data}",
        f"-master.port={MASTER_PORT}",
        f"-master.defaultReplication={node.replication}",
        f"-master.volumeSizeLimitMB={VOLUME_SIZE_MB}",
        f"-volume.port={VOLUME_PORT}",
        f"-volume.max={slots}",
        f"-volume.minFreeSpace={MIN_FREE}",
        f"-volume.preStopSeconds={PRE_STOP_S}",
        "-filer",
        f"-filer.port={FILER_PORT}",
        "-s3",
        f"-s3.port={S3_PORT}",
        f"-s3.config={home / 's3.json'}",
        # Off: neither catalog nor the IAM/STS API is used, and each is one more surface.
        # Identities come from -s3.config either way.
        "-s3.port.iceberg=0",
        "-s3.port.lance=0",
        "-s3.iam=false",
    ]


def s3_identities(access_key: str, secret_key: str) -> dict:
    """The gateway's identity file: one admin identity every consumer shares."""
    return {
        "identities": [
            {
                "name": "data-lake",
                "credentials": [{"accessKey": access_key, "secretKey": secret_key}],
                "actions": ["Admin", "Read", "Write", "List", "Tagging"],
            }
        ]
    }


def new_credentials() -> tuple[str, str]:
    return secrets.token_hex(10).upper(), secrets.token_urlsafe(30)


def bucket_script(buckets: dict[str, str], pins: dict[str, str] | None = None) -> str:
    """`weed shell` input creating each bucket and setting its placement.

    `pins` maps a bucket to the Tailscale IP of the one node its new volumes go to.
    `fs.configure` *merges* into a prefix's existing rule, and a flag left empty keeps the
    old value: a rule written without `-dataNode` keeps a removed pin's node. So each rule
    is deleted first, and a pin removed from `pins` is removed from the pool too.
    """
    pins = pins or {}
    lines = []
    for name, replication in buckets.items():
        lines.append(f"s3.bucket.create -name {name}")
        lines.append(f"fs.configure -locationPrefix=/buckets/{name}/ -delete -apply")
        rule = f"fs.configure -locationPrefix=/buckets/{name}/ -replication={replication}"
        if name in pins:
            rule += f" -dataNode={pins[name]}:{VOLUME_PORT}"
        lines.append(f"{rule} -apply")
    return "\n".join(lines) + "\n"


def bucket_replication(buckets: dict[str, str], pool: str) -> dict[str, str]:
    """Each bucket's placement, capped at what the pool can give.

    One storage node cannot place a second copy, and the master does not degrade a `001`
    write to one copy -- it fails it. So a one-node pool writes every bucket as `000`.
    """
    if pool == "000":
        return dict.fromkeys(buckets, "000")
    return dict(buckets)


def reprotect_script(buckets: dict[str, str]) -> str:
    """`weed shell` input giving every volume of each multi-copy bucket its copies again.

    Volumes written while the pool had one node are `000`; relabelling them and running
    the fix copies each onto the other node. Empty when no bucket wants a second copy.
    """
    lines = []
    for name, replication in buckets.items():
        if replication == "000":
            continue
        lines.append(
            f"volume.configure.replication -collectionPattern={name} -replication={replication}"
        )
        lines.append(f"volume.fix.replication -collectionPattern={name} -apply")
    if not lines:
        return ""
    return "\n".join(["lock", *lines, "unlock"]) + "\n"


def merge_pins(
    saved: dict[str, str], requested: list[str], buckets: dict[str, str]
) -> dict[str, str]:
    """Apply `--pin BUCKET=IP` arguments to the saved pins; `BUCKET=` removes one."""
    pins = dict(saved)
    for item in requested:
        name, sep, ip = item.partition("=")
        if not sep or name not in buckets:
            raise ValueError(f"--pin wants BUCKET=IP with BUCKET one of {sorted(buckets)}")
        if ip:
            pins[name] = ip
        else:
            pins.pop(name, None)
    return pins


def drop_pins(pins: dict[str, str], gone: str) -> tuple[dict[str, str], list[str]]:
    """The pins that do not name `gone`, and the buckets whose pin did."""
    kept = {name: ip for name, ip in pins.items() if ip != gone}
    return kept, sorted(set(pins) - set(kept))


def meta_load_script(meta: Path) -> str:
    # weed shell reads a backslash as an escape, so a Windows path loses every one.
    return f"fs.meta.load {meta.as_posix()}\n"


def newest_meta(meta_dir: Path) -> Path | None:
    """The newest non-empty saved index, or None."""
    saved = sorted(p for p in meta_dir.glob("filer-*.meta") if p.stat().st_size)
    return saved[-1] if saved else None


def pool_url(ip: str) -> str:
    """Plain http: the tailnet is already encrypted, and the lens reads the scheme."""
    return f"http://{ip}:{S3_PORT}"


def env_lines(node: Node, access_key: str, secret_key: str) -> list[str]:
    """What a consumer's `.env` needs to archive into the pool."""
    return [
        "ARCHIVE_BACKEND=s3",
        "ARCHIVE_S3_BUCKET=data-lake",
        f"{ENDPOINT_KEY}={pool_url(node.primary)}",
        "ARCHIVE_S3_REGION=us-east-1",
        f"ARCHIVE_S3_ACCESS_KEY_ID={access_key}",
        f"ARCHIVE_S3_SECRET_ACCESS_KEY={secret_key}",
        "ARCHIVE_S3_PREFIX=",
    ]


def env_values(text: str) -> dict[str, str]:
    """The assignments in a `.env`, the last one winning; comments are not assignments."""
    values = {}
    for line in text.splitlines():
        m = _ENV_LINE.match(line)
        if m:
            values[m["key"]] = m["value"]
    return values


def pool_keys(text: str) -> tuple[str, str] | None:
    """The S3 keys of a `.env` that points at the pool, or None."""
    values = env_values(text)
    if not _POOL_URL.match(values.get(ENDPOINT_KEY, "")):
        return None
    access = values.get("ARCHIVE_S3_ACCESS_KEY_ID", "")
    secret = values.get("ARCHIVE_S3_SECRET_ACCESS_KEY", "")
    return (access, secret) if access and secret else None


def rewrite_endpoint(text: str, url: str) -> tuple[str, int]:
    """`text` with each pool endpoint assignment set to `url`, and how many changed.

    Every other byte is kept: other keys, comments (one naming the key included), quotes,
    a trailing comment and each line's own ending.
    """
    out = []
    changed = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        end = line[len(body) :]
        m = _ENV_LINE.match(body)
        if m and m["key"] == ENDPOINT_KEY and _POOL_URL.match(m["value"]) and m["value"] != url:
            body = f"{m['lead']}{m['q']}{url}{m['q']}{m['tail']}"
            changed += 1
        out.append(body + end)
    return "".join(out), changed


def firewall_script(weed: Path) -> str:
    """The elevated PowerShell that admits the tailnet to weed.exe, and only the tailnet."""
    return (
        f"New-NetFirewallRule -DisplayName '{TASK_NAME}' -Direction Inbound -Action Allow "
        f"-Protocol TCP -Program '{weed}' -RemoteAddress {TAILNET} -Profile Any"
    )


def _firewall_admits(weed: Path) -> bool:
    """Whether this PC's firewall rule already admits `weed` -- readable unelevated, so
    install names the elevated step only on a PC that still needs it."""
    command = (
        f"Get-NetFirewallRule -DisplayName '{TASK_NAME}' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.Enabled -eq 'True' } | Get-NetFirewallApplicationFilter | "
        "ForEach-Object { $_.Program }"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True
    )
    programs = {line.strip().lower() for line in result.stdout.splitlines() if line.strip()}
    return str(weed).lower() in programs


def task_script(pythonw: Path, script: Path) -> str:
    """PowerShell registering the task that starts the supervisor, hidden: at logon, and
    again whenever a shutdown that already ended it is called off."""
    return "; ".join(
        [
            f"$a = New-ScheduledTaskAction -Execute '{pythonw}' -Argument '\"{script}\" run'",
            # The session's own token, not $env:USERDOMAIN: over SSH a Microsoft-account
            # user's USERDOMAIN reads WORKGROUP, which maps to no SID (4470b03d).
            "$u = [Security.Principal.WindowsIdentity]::GetCurrent().Name",
            "$t = New-ScheduledTaskTrigger -AtLogOn -User $u",
            # New-ScheduledTaskTrigger has no event trigger; the CIM class is the cmdlet's.
            "$e = Get-CimClass -ClassName MSFT_TaskEventTrigger"
            " -Namespace Root/Microsoft/Windows/TaskScheduler | New-CimInstance -ClientOnly",
            "$e.Enabled = $true",
            f'$e.Subscription = "{SHUTDOWN_ABORTED_QUERY}"',
            "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew",
            f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $a -Trigger @($t, $e) "
            "-Settings $s -Force | Out-Null",
        ]
    )


def task_denied_hint(stderr: str) -> str | None:
    """What to do when Register-ScheduledTask was refused, or None for another failure.

    A task first registered from an elevated shell is owned by Administrators, and its
    user may only read it: an unelevated `install` can neither replace nor delete it, so
    every re-install fails the same way until the old task is removed once, elevated.
    """
    if "Access is denied" not in stderr and "0x80070005" not in stderr:
        return None
    return (
        f"the scheduled task '{TASK_NAME}' was registered from an elevated shell, so this "
        "unelevated install cannot replace it. Once, in an elevated PowerShell (Run as "
        f"administrator): Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false"
        " -- then re-run this install unelevated"
    )


def _data_nodes(payload: dict) -> Iterator[dict]:
    topology = payload.get("Topology", {})
    for dc in topology.get("DataCenters") or []:
        for rack in dc.get("Racks") or []:
            yield from rack.get("DataNodes") or []


def summarize_topology(payload: dict) -> list[str]:
    """One line per volume server from the master's `/dir/status`."""
    lines = []
    for dn in _data_nodes(payload):
        used, most = dn.get("Volumes", 0), dn.get("Max", 0)
        lines.append(
            f"{dn.get('Url', '?'):24} volumes {used:>4} / {most:<4} "
            f"(~{(most - used) * VOLUME_SIZE_MB / 1024:.0f} GB unallocated)"
        )
    if not lines:
        lines.append("no volume servers registered")
    return lines


def topology_hosts(payload: dict) -> list[str]:
    """The address of each volume server in the master's `/dir/status`."""
    return [dn["Url"].rpartition(":")[0] for dn in _data_nodes(payload) if dn.get("Url")]


def merge_peers(saved: list[str], seen: list[str], own: str) -> list[str]:
    """Every peer ever seen, never this node. Kept when it goes away: that is the case."""
    return sorted({*saved, *seen} - {own})


def superseded_by(node: Node, peers: list[str], answers: Callable[[str], bool]) -> str | None:
    """The peer running a master over this primary, or None.

    Only `promote` starts a master on a peer, so a peer answering on the master port means
    this node was replaced while it was away, and must not run as a second primary.
    """
    if node.role != "primary":
        return None
    for peer in peers:
        if peer != node.ip and answers(peer):
            return peer
    return None


# --- side effects ---------------------------------------------------------------------


def _log_failure(message: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text(
        json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "error": message}) + "\n",
        encoding="utf-8",
    )


def _warn(message: str) -> None:
    print(f"WARNING: {message}", file=sys.stderr)


def _read_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _get_json(url: str, timeout: float = 10) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - tailnet node
        return json.load(resp)


def _master_answers(ip: str) -> bool:
    """Whether a master runs at `ip`. A volume node does not listen on the master port."""
    try:
        payload = _get_json(f"http://{ip}:{MASTER_PORT}/cluster/status", timeout=5)
    except (OSError, ValueError):
        return False
    return bool(payload.get("IsLeader") or payload.get("Leader"))


def _tailscale_ip() -> str:
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, check=True)
    return out.stdout.split()[0]


def _download(home: Path) -> Path:
    weed = home / VERSION / "weed.exe"
    if weed.is_file():
        return weed
    weed.parent.mkdir(parents=True, exist_ok=True)
    archive = weed.parent / ASSET
    urllib.request.urlretrieve(RELEASE_URL, archive)  # noqa: S310 - pinned https release URL
    with urllib.request.urlopen(f"{RELEASE_URL}.md5") as resp:  # noqa: S310 - same release
        expected = resp.read().decode().split()[0].lower()
    actual = hashlib.md5(archive.read_bytes()).hexdigest()  # noqa: S324 - release publishes md5
    if actual != expected:
        archive.unlink()
        raise RuntimeError(f"{ASSET}: md5 {actual} does not match the release's {expected}")
    with zipfile.ZipFile(archive) as zf:
        zf.extract("weed.exe", weed.parent)
    return weed


def _weed(home: Path) -> Path:
    return home / VERSION / "weed.exe"


def _read_node(home: Path) -> Node:
    return Node(**json.loads((home / "node.json").read_text(encoding="utf-8")))


def _write_node(home: Path, node: Node) -> None:
    _write_json(home / "node.json", asdict(node))


def _deploy_script(home: Path) -> Path:
    """Copy this script to where the logon task runs it from."""
    script = home / SCRIPT_NAME
    if Path(__file__).resolve() != script.resolve():
        shutil.copyfile(Path(__file__), script)
    return script


def _restart_supervisor(home: Path) -> None:
    """Start the supervisor again, on the node.json just written and this script's code.

    The logon task ignores a start while one runs (`IgnoreNew`), so the running one is
    ended first -- `install` alone would leave the old role running until the next logon.
    """
    _deploy_script(home)
    stop(home)
    subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], check=True, capture_output=True)


def _register_task(pythonw: Path, script: Path) -> None:
    argv = ["powershell", "-NoProfile", "-Command", task_script(pythonw, script)]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode == 0:
        return
    hint = task_denied_hint(out.stderr or "")
    if hint:
        raise RuntimeError(hint)
    detail = (out.stderr or out.stdout or "").strip()
    raise RuntimeError(f"Register-ScheduledTask exited {out.returncode}: {detail}")


def install(role: str, primary: str | None, home: Path = HOME) -> Node:
    ip = _tailscale_ip()
    prior = _read_node(home) if (home / "node.json").exists() else None
    # A re-install of a one-node primary must not put back a second copy it cannot place.
    replication = DEFAULT_REPLICATION
    if prior is not None and prior.role == role == "primary":
        replication = prior.replication
    node = Node(role=role, ip=ip, primary=primary or ip, replication=replication)
    weed = _download(home)
    (home / ("backup" if role == "backup" else "data")).mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)
    _write_node(home, node)
    if role == "primary" and not (home / "s3.json").exists():
        _write_json(home / "s3.json", s3_identities(*new_credentials()))
    script = _deploy_script(home)
    pythonw = Path(sys.base_prefix) / "pythonw.exe"
    _register_task(pythonw, script)
    # Re-registering leaves the old instance running, and the task ignores a start while
    # one runs, so the old supervisor has to go first -- registered or orphaned.
    stop(home)
    subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], check=True, capture_output=True)
    print(f"{role} node on {ip}: weed {VERSION} at {weed}, logon task '{TASK_NAME}' started")
    if role == "backup":
        # It only dials out to the primary's filer, so it needs no firewall rule.
        print(f"backing up {BACKUP_PATH} from {node.primary} into {home / 'backup'}")
        return node
    if not _firewall_admits(weed):
        print(f"one admin step remains on this PC -- run: python {Path(__file__)} firewall")
    return node


def shell_args(node: Node, home: Path) -> list[str]:
    """`weed shell` against the primary, naming the filer rather than discovering it.

    Discovery asks the master for a registered filer, and one that has not registered yet
    -- the first half-minute after a start -- fails as "dial tcp: missing address".
    """
    return [
        str(_weed(home)),
        "shell",
        f"-master={node.primary}:{MASTER_PORT}",
        f"-filer={node.primary}:{FILER_PORT}",
    ]


def shell_failed(returncode: int, output: str) -> bool:
    """Whether a `weed shell` run failed, from its exit code and stdout + stderr.

    The exit code alone misleads both ways: a failed command can still exit 0, and an
    existing bucket exits non-zero although it is not a failure -- `configure-buckets` is
    meant to be re-run, and the `fs.configure` after it still re-applies the placement.
    So the `error:` lines decide, and the exit code only when there are none.
    """
    errors = [line for line in output.splitlines() if line.startswith("error:")]
    if not errors:
        return returncode != 0
    return any(not line.endswith("already exists") for line in errors)


def _shell_output(node: Node, home: Path, script: str, timeout: float = 120) -> str:
    """Feed `script` to `weed shell` on the primary and return what it printed; raise,
    after printing it, if it reports an error."""
    out = subprocess.run(
        shell_args(node, home),
        input=script,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if shell_failed(out.returncode, out.stdout + out.stderr):
        print(out.stdout.strip())
        raise RuntimeError(out.stderr.strip() or "weed shell reported an error (above)")
    return out.stdout


def _shell(node: Node, home: Path, script: str, timeout: float = 120) -> None:
    """Feed `script` to `weed shell` on the primary, printing what it says."""
    print(_shell_output(node, home, script, timeout).strip())


def shell_script(commands: list[str]) -> str:
    """`weed shell` input running each command, then `exit` so it never waits on EOF."""
    return "\n".join([*commands, "exit"]) + "\n"


def shell(commands: list[str], home: Path = HOME, timeout: float = 600) -> None:
    """Run `commands` in `weed shell` against the primary, printing what it says."""
    _shell(_read_node(home), home, shell_script(commands), timeout=timeout)


# `volume.fsck` in the direction that finds data loss: filer entries whose chunks no
# volume server holds. It reports and changes nothing without a `-really...` flag, and
# it refuses to run outside the shell's admin lock.
FSCK_COMMANDS = ["lock", "volume.fsck -findMissingChunksInFiler", "unlock"]


def lost_entries(output: str) -> list[str]:
    """The filer paths `volume.fsck -findMissingChunksInFiler` named, once each.

    It prints a lost entry as its bare path, once per volume server it checked; every
    other line it prints ("checking directory /...", "find missing file chunks in ...",
    "total ...") opens with a word.
    """
    return sorted({line.strip() for line in output.splitlines() if line.startswith("/")})


def fsck(home: Path = HOME, timeout: float = 1800) -> list[str]:
    """Every filer entry whose bytes are gone from every volume server.

    Such an entry still lists, and while the filer's chunk cache holds it may even read,
    but an S3 GET of it fails as `InternalError` once the cache lets go -- which is how
    the pool reported three partitions and the manifest of
    `social_scraper_polymarket_markets` lost when their 2026-11-12 writes went to a
    volume node being switched off. A lost entry cannot be repaired from the pool: the
    bytes are re-written by whoever produced them, and the entry deleted if they cannot.
    """
    script = shell_script(FSCK_COMMANDS)
    return lost_entries(_shell_output(_read_node(home), home, script, timeout=timeout))


def report_fsck(home: Path = HOME) -> None:
    """Print each lost entry; raise if there is one, so `storage-node fsck` exits 1."""
    lost = fsck(home)
    for path in lost:
        print(path)
    if lost:
        raise RuntimeError(f"lost entries, with no copy of their bytes: {len(lost)}")
    print("fsck: every filer entry's chunks are on a volume server")


# Volumes a master grows in batches and never fills -- a promote leaves the old primary's
# behind (00fc65a7), and each holds a slot an evacuation needs. Deleted only once nothing
# has touched them for an hour, so a volume just grown for a write is left alone.
PRUNE_COMMANDS = ["lock", "volume.deleteEmpty -quietFor=1h -force", "unlock"]


def prune_empty(home: Path = HOME) -> None:
    """Delete every empty volume in the pool, freeing its slot; the master regrows them."""
    _shell(_read_node(home), home, shell_script(PRUNE_COMMANDS), timeout=600)


def _wait_for_filer(node: Node, timeout_s: float = 180) -> None:
    """Block until the filer on `node` answers HTTP at all; it starts after the master."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with urllib.request.urlopen(f"http://{node.ip}:{FILER_PORT}/", timeout=5):  # noqa: S310 - tailnet
                return
        except urllib.error.HTTPError:
            return  # an error status is still the filer answering
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"the filer on {node.ip}:{FILER_PORT} did not answer in {timeout_s:.0f}s: {exc}"
                ) from exc
        time.sleep(3)


def stale_backups(meta_dir: Path, keep: int = META_KEEP) -> list[Path]:
    """The saved indexes past the newest `keep`, oldest first."""
    return sorted(meta_dir.glob("filer-*.meta"))[:-keep]


def backup_meta(home: Path = HOME) -> Path:
    """Save the filer's index to this node: without it the volumes are chunks with no names.

    On a volume node this pulls over the tailnet, which is the point -- the copy is then
    on a different drive from the primary's filer. A failed save leaves no file behind, so
    a broken run never displaces a good copy from the ones kept.
    """
    node = _read_node(home)
    out = home / "meta" / f"filer-{time.strftime('%Y%m%d')}.meta"
    out.parent.mkdir(exist_ok=True)
    result = subprocess.run(
        shell_args(node, home),
        # weed shell reads a backslash as an escape, so a Windows path loses every one.
        input=f"fs.meta.save -o={out.as_posix()}\n",
        capture_output=True,
        text=True,
        timeout=3600,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    output = result.stdout + result.stderr
    if shell_failed(result.returncode, output) or not out.is_file() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"fs.meta.save from {node.primary} failed: {output.strip()[-500:]}")
    for old in stale_backups(out.parent):
        old.unlink()
    return out


def _check_superseded(home: Path, node: Node, record: bool) -> Node:
    """`node`, or -- if a peer now runs the pool's master -- this node demoted to its volume.

    `record` first adds every volume server this primary's own master sees to
    `peers.json`, which is what a returning old primary checks against.
    """
    if node.role != "primary":
        return node
    peers_file = home / "peers.json"
    peers = _read_json(peers_file, [])
    if record:
        try:
            seen = topology_hosts(_get_json(f"http://{node.ip}:{MASTER_PORT}/dir/status"))
        except (OSError, ValueError):
            seen = []
        merged = merge_peers(peers, seen, node.ip)
        if merged != peers:
            _write_json(peers_file, merged)
            peers = merged
    leader = superseded_by(node, peers, _master_answers)
    if leader is None:
        return node
    new = demoted(node, leader)
    _write_node(home, new)
    _log_failure(
        f"run: {leader} runs the pool's master, so this primary was superseded while away; "
        "it rejoins as a volume node"
    )
    return new


def run(home: Path = HOME) -> None:
    """Keep weed running: restart it whenever it exits, until the task is stopped.

    A weed already running is an orphan -- the task starts one supervisor at a time
    (`IgnoreNew`), so a live one means the last supervisor was ended without its child,
    as a shutdown that was then called off does -- and it holds the ports the new weed
    needs, so it is ended first.
    """
    _end_orphans()
    now = time.monotonic()
    next_backup = now + 3600
    next_check = now + SUPERSEDE_CHECK_EVERY_S
    while True:
        node = _check_superseded(home, _read_node(home), record=False)
        args = [str(_weed(home)), *weed_args(node, home)]
        if node.role == "backup":
            proc = _start_backup(home, args)
        else:
            proc = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        while proc.poll() is None:
            time.sleep(5)
            if node.role == "backup":
                _note_seed(home, node)
            now = time.monotonic()
            if now >= next_backup:
                next_backup = now + META_BACKUP_EVERY_S
                try:
                    backup_meta(home)
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    # The next day's run tries again; the pool itself is unaffected.
                    _log_failure(f"backup-meta: {exc}")
            if node.role == "primary" and now >= next_check:
                next_check = now + SUPERSEDE_CHECK_EVERY_S
                if _check_superseded(home, node, record=True) != node:
                    proc.terminate()
                    proc.wait()
        time.sleep(RESTART_DELAY_S)


def _start_backup(home: Path, args: list[str]) -> subprocess.Popen:
    """Start `filer.backup` in `home`, where its `replication.toml` is, logging to
    `BACKUP_LOG`; the log is started afresh, so `_note_seed` reads this run's lines."""
    (home / "backup").mkdir(parents=True, exist_ok=True)
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (home / "replication.toml").write_text(replication_toml(home / "backup"), encoding="utf-8")
    with (home / "logs" / BACKUP_LOG).open("wb") as log:
        # The child holds its own handle to the file once started.
        return subprocess.Popen(
            args,
            cwd=home,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _note_seed(home: Path, node: Node) -> None:
    """Record that the backup is seeded from `node.primary` once this run's log says so,
    so the next start resumes from the checkpoint instead of walking the tree again."""
    if seeded_for(home, node):
        return
    try:
        text = (home / "logs" / BACKUP_LOG).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if seed_finished(text):
        _write_json(home / SEEDED_FILE, {"primary": node.primary})


def stop(home: Path = HOME) -> None:
    subprocess.run(["schtasks", "/End", "/TN", TASK_NAME], capture_output=True)
    _end_supervisors(home)
    _end_orphans()


def _end_supervisors(home: Path) -> None:
    """End every supervisor running `home`'s deployed script, whatever task started it.

    `schtasks /End` reaches only the instance of the task registered now. A task removed
    by hand, the elevated step `task_denied_hint` names, leaves its supervisor orphaned,
    and 2026-11-22 the install after it ran a second one: two weed volume servers over one
    data directory. Only `pythonw.exe` is matched, so a CLI run of this script, a console
    `python`, never ends itself.
    """
    pattern = f"*{home / SCRIPT_NAME}* run*".replace("'", "''")
    command = (
        "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '{pattern}' }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True)
    _end_orphans()


def _end_orphans() -> None:
    """End every weed on this PC; none running is the usual case, not an error."""
    subprocess.run(["taskkill", "/F", "/IM", "weed.exe"], capture_output=True)


def backup_status(home: Path, node: Node) -> str:
    """One line on what this backup node holds and whether its first walk finished."""
    state = "resuming from its checkpoint" if seeded_for(home, node) else "seeding (first walk)"
    return f"backup of {BACKUP_PATH} from {node.primary} into {home / 'backup'}: {state}"


def status(primary: str | None, home: Path = HOME) -> None:
    node = _read_node(home) if (home / "node.json").exists() else None
    host = primary or (node.primary if node else None)
    if host is None:
        raise RuntimeError("no node.json here: pass --primary")
    payload = _get_json(f"http://{host}:{MASTER_PORT}/dir/status")
    for line in summarize_topology(payload):
        print(line)
    if node is not None and node.role == "backup":
        print(backup_status(home, node))


def configure_buckets(pin: list[str], home: Path = HOME, replication: str | None = None) -> None:
    node = _read_node(home)
    if node.role != "primary":
        raise RuntimeError("configure-buckets runs on the primary")
    pins_file = home / "pins.json"
    pins = merge_pins(_read_json(pins_file, {}), pin, BUCKETS)
    _write_json(pins_file, pins)
    reprotect = False
    if replication is not None and replication != node.replication:
        if replication != "000":
            hosts = set(topology_hosts(_get_json(f"http://{node.ip}:{MASTER_PORT}/dir/status")))
            if len(hosts) < 2:
                raise RuntimeError(
                    f"{replication} needs a second storage node and the master sees "
                    f"{len(hosts)}: run `install --role volume --primary {node.ip}` on "
                    "another PC first"
                )
            reprotect = True
        node = replace(node, replication=replication)
        _write_node(home, node)
        # The master's default replication is a start flag.
        _restart_supervisor(home)
        _wait_for_filer(node)
    if node.replication == "000":
        _warn(
            "one copy of everything in the pool (000): losing this PC's drive loses what "
            "no backup node (`install --role backup`) has copied yet"
        )
    _shell(node, home, bucket_script(bucket_replication(BUCKETS, node.replication), pins))
    if node.replication == "000":
        _relabel_single_copy(node, home)
    if reprotect:
        # Copying every single-copy volume to the other node takes as long as the bytes do.
        _shell(node, home, reprotect_script(BUCKETS), timeout=12 * 3600)


def relabel_now(hosts: list[str], primary: str) -> bool:
    """Whether every volume may be relabelled to one copy: only once the primary is the
    one storage node. A volume labelled `000` writes to whichever replica it is handed,
    with no copy made, so relabelling while another node still holds replicas could put
    new writes on a PC about to leave the pool."""
    return set(hosts) == {primary}


def _relabel_single_copy(node: Node, home: Path) -> None:
    """Relabel every volume `000` on a one-node pool, so the `001` volumes written before
    the others left take writes again; until then they are read-only for want of their
    second replica, and the master grows `000` volumes for new writes."""
    hosts = topology_hosts(_get_json(f"http://{node.ip}:{MASTER_PORT}/dir/status"))
    if relabel_now(hosts, node.ip):
        _shell(node, home, RELABEL_SCRIPT, timeout=600)
        return
    others = ", ".join(sorted(set(hosts) - {node.ip})) or "none"
    _warn(
        f"other storage nodes still registered ({others}): volumes keep their labels. "
        "Once only this node is left, run configure-buckets again to relabel them 000"
    )


def _ensure_identity(home: Path, root: Path | None) -> None:
    """Give the gateway an `s3.json`: the one copied here, the consumers' keys, or new keys."""
    s3 = home / "s3.json"
    if s3.exists():
        print("S3 keys: kept the s3.json already in this node's home")
        return
    for env in sorted(root.glob("*/.env")) if root else []:
        keys = pool_keys(env.read_text(encoding="utf-8", errors="replace"))
        if keys:
            _write_json(s3, s3_identities(*keys))
            print(f"S3 keys: the ones {env} holds, so consumers change only the endpoint")
            return
    _write_json(s3, s3_identities(*new_credentials()))
    _warn(
        "no s3.json here and no consumer .env with the pool's keys: minted new ones. Run "
        "`credentials` and put them in every consumer .env on every PC"
    )


def _index_to_restore(home: Path, old: str) -> Path:
    """A fresh index from the old primary while it answers, else the newest saved one."""
    if _master_answers(old):
        fresh = backup_meta(home)
        print(f"index: pulled fresh from {old} ({fresh.name})")
        return fresh
    meta = newest_meta(home / "meta")
    if meta is None:
        raise RuntimeError(
            f"{old} does not answer and {home / 'meta'} holds no saved index: a primary "
            "without one would serve empty buckets over volumes full of nameless chunks"
        )
    saved = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta.stat().st_mtime))
    _warn(
        f"{old} does not answer, so the index restored is the copy saved {saved} "
        f"({meta.name}). Keys written after that are lost: their bytes stay in the "
        "volumes, but no name reaches them"
    )
    return meta


# The collection of the one empty volume a planned promote has the old master grow here.
HANDOVER_COLLECTION = "pool-handover"


def grow_url(master: str, data_node: str) -> str:
    """The old master's call growing one empty volume on `data_node`'s volume server."""
    query = urllib.parse.urlencode(
        {
            "count": 1,
            "collection": HANDOVER_COLLECTION,
            "replication": "000",
            "dataNode": f"{data_node}:{VOLUME_PORT}",
        }
    )
    return f"http://{master}:{MASTER_PORT}/vol/grow?{query}"


def _reserve_volume_ids(old: str, node: Node) -> None:
    """Carry the old master's volume ids over to the master this node is about to start.

    A new master numbers volumes from the highest id its own volume server reports, and
    knows nothing of the volumes only the old primary holds until that PC is demoted: in
    between, both grew a volume 52 (00fc65a7, and the 2026-12-01 promote before it). A
    volume the old master grows here carries its newest id, so the new master's first
    grown volume comes after every one the old master handed out. One the old master
    grows *after* this, before its PC is demoted, can still clash: demote it promptly.
    """
    try:
        reply = _get_json(grow_url(old, node.ip), timeout=60)
    except (OSError, ValueError) as exc:
        reply = {"error": str(exc)}
    if reply.get("error"):
        _warn(
            f"{old} did not grow the volume that carries its ids over ({reply['error']}): "
            "the new master may reuse an id the old primary still holds"
        )


def promote(home: Path = HOME, root: Path | None = None) -> Node:
    """Make this volume node the primary, over the volumes and index copy it holds.

    Re-running it after a failure resumes from `promote-pending.json`; on a primary that
    was never promoted it refuses, since loading an old index over a live one would undo
    every write since.
    """
    node = _read_node(home)
    if node.role == "backup":
        raise RuntimeError(
            "a backup node holds no volumes to serve: promote a volume node, or after a "
            f"loss build a new primary and copy {home / 'backup'} into it"
        )
    pending_file = home / "promote-pending.json"
    if node.role == "primary":
        if not pending_file.exists():
            raise RuntimeError("this node is the primary already; promote runs on a volume node")
        pending = _read_json(pending_file, {})
        old, meta = pending["old"], Path(pending["meta"])
        print(f"resuming the promotion over {old}")
    else:
        old = node.primary
        meta = _index_to_restore(home, old)
        if _master_answers(old):
            _reserve_volume_ids(old, node)
        _ensure_identity(home, root)
        pins, dropped = drop_pins(_read_json(home / "pins.json", {}), old)
        for bucket in dropped:
            _warn(f"{bucket} was pinned to {old}, which is leaving: unpinned")
        _write_json(home / "pins.json", pins)
        # This node must not take the old primary, still up in a planned handover, for a
        # primary that superseded it.
        peers = [p for p in _read_json(home / "peers.json", []) if p != old]
        _write_json(home / "peers.json", peers)
        _write_json(pending_file, {"old": old, "meta": str(meta)})
        node = promoted(node)
        _write_node(home, node)
        _restart_supervisor(home)
    _wait_for_filer(node)
    _shell(node, home, meta_load_script(meta), timeout=3600)
    pins = _read_json(home / "pins.json", {})
    _shell(node, home, bucket_script(bucket_replication(BUCKETS, node.replication), pins))
    pending_file.unlink()
    print(f"{node.ip} is the primary: master, filer and S3 at {pool_url(node.ip)}")
    _warn(
        "one storage node, so every bucket keeps one copy (000). For two again: `install "
        f"--role volume --primary {node.ip}` on another PC, then here "
        "`configure-buckets --replication 001`"
    )
    print(f"next, on every PC: storage-node.py point-consumers --to {node.ip} --apply")
    if _master_answers(old):
        print(
            f"and on {old}, which still runs a master: storage-node.py demote --primary {node.ip}"
            " -- now, before it grows another volume -- then here: storage-node.py prune-empty"
        )
    return node


def demote(primary: str, home: Path = HOME) -> Node:
    """Rejoin the pool as a volume node of `primary`; the volumes here stay and register."""
    node = demoted(_read_node(home), primary)
    _write_node(home, node)
    _restart_supervisor(home)
    print(f"{node.ip} is a volume node of {primary} now")
    return node


def point_consumers(to: str, root: Path, apply: bool) -> list[Path]:
    """Repoint the pool endpoint in each `.env` beside this checkout; a dry run by default."""
    url = pool_url(to)
    changed = []
    for env in sorted(root.glob("*/.env")):
        text = env.read_bytes().decode("utf-8")
        new, count = rewrite_endpoint(text, url)
        if not count:
            continue
        changed.append(env)
        if apply:
            env.write_bytes(new.encode("utf-8"))
        print(f"{'rewrote' if apply else 'would rewrite'} {env}: {ENDPOINT_KEY}={url}")
    if not changed:
        print(f"no .env under {root} names the pool at another address")
    elif not apply:
        print("dry run: nothing written; re-run with --apply")
    else:
        print("restart anything that read the old .env when it started")
    return changed


def credentials(home: Path = HOME) -> None:
    node = _read_node(home)
    ident = json.loads((home / "s3.json").read_text(encoding="utf-8"))["identities"][0]
    cred = ident["credentials"][0]
    print("\n".join(env_lines(node, cred["accessKey"], cred["secretKey"])))


def firewall(home: Path = HOME) -> None:
    print("In an elevated PowerShell (Run as administrator):")
    print(firewall_script(_weed(home)))


def _consumer_root(root: str | None) -> Path:
    if root:
        return Path(root)
    if CONSUMER_ROOT is None:
        raise RuntimeError("run this from a data-lake checkout, or pass --root")
    return CONSUMER_ROOT


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_install = sub.add_parser("install")
    p_install.add_argument("--role", choices=list(ROLES), required=True)
    p_install.add_argument("--primary", help="the primary's Tailscale IP (volume, backup)")
    sub.add_parser("firewall")
    p_status = sub.add_parser("status")
    p_status.add_argument("--primary")
    p_buckets = sub.add_parser("configure-buckets")
    p_buckets.add_argument(
        "--pin", action="append", default=[], help="BUCKET=IP; BUCKET= unpins (repeatable)"
    )
    p_buckets.add_argument(
        "--replication", choices=REPLICATIONS, help="the copies the pool can give"
    )
    p_promote = sub.add_parser("promote")
    p_promote.add_argument("--root", help="where the consumer checkouts are (their .env keys)")
    p_demote = sub.add_parser("demote")
    p_demote.add_argument("--primary", required=True, help="the new primary's Tailscale IP")
    p_point = sub.add_parser("point-consumers")
    p_point.add_argument("--to", help="the primary's Tailscale IP (default: node.json's)")
    p_point.add_argument("--root", help="where the consumer checkouts are")
    p_point.add_argument("--apply", action="store_true", help="write; without it, a dry run")
    p_shell = sub.add_parser("shell", help="run weed shell lines against the primary")
    p_shell.add_argument("commands", nargs="+", help='one line each, e.g. "volume.list"')
    sub.add_parser("fsck", help="name every filer entry whose bytes no volume holds")
    sub.add_parser("prune-empty", help="delete the pool's empty volumes, freeing their slots")
    for name in ("credentials", "backup-meta", "run", "stop"):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    # HOME is read here, not bound as each function's default, so a test can move it.
    commands = {
        "install": lambda: install(args.role, args.primary, HOME),
        "firewall": lambda: firewall(HOME),
        "status": lambda: status(args.primary, HOME),
        "configure-buckets": lambda: configure_buckets(args.pin, HOME, args.replication),
        "shell": lambda: shell(args.commands, HOME),
        "fsck": lambda: report_fsck(HOME),
        "prune-empty": lambda: prune_empty(HOME),
        "credentials": lambda: credentials(HOME),
        "backup-meta": lambda: print(backup_meta(HOME)),
        "promote": lambda: promote(HOME, Path(args.root) if args.root else CONSUMER_ROOT),
        "demote": lambda: demote(args.primary, HOME),
        "point-consumers": lambda: point_consumers(
            args.to or _read_node(HOME).primary, _consumer_root(args.root), args.apply
        ),
        "run": lambda: run(HOME),
        "stop": stop,
    }
    try:
        commands[args.cmd]()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _log_failure(f"{args.cmd}: {exc}")
        print(f"storage-node {args.cmd} failed: {exc} (see {LOG_FILE})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
