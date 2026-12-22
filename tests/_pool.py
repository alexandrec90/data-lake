"""What both end-to-end tiers read a SeaweedFS pool through.

`tests/test_e2e_seaweedfs.py` (`ci_e2e`) starts a one-node pool of its own on the runner;
`tests/test_e2e_pool.py` (`local`) reaches the real one on the desktops. Either way the
tests see a `Pool` and ask the same master and filer the same questions.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from data_lake.archive.store import S3ObjectStore, store_from_settings
from data_lake.testing import FakeLakeSettings
from test_project_scripts import load_script

sn = load_script("storage-node.py")

BUCKET = "data-lake"


@dataclass(frozen=True)
class Pool:
    """What the pool looks like from this machine, right now."""

    # Holds the secret key, and pytest prints a failing fixture value's repr.
    settings: FakeLakeSettings = field(repr=False)
    primary: str
    # The volume servers the master can see, which is every PC that is on.
    hosts: tuple[str, ...]
    # How many PCs the archive bucket's placement wants a copy on.
    copies: int
    # The storage PCs the primary has recorded that the master cannot see: the ones off.
    away: tuple[str, ...] = ()


def store(settings: FakeLakeSettings) -> S3ObjectStore:
    found = store_from_settings(settings)
    assert isinstance(found, S3ObjectStore)
    return found


def holders(pool: Pool, key: str) -> list[tuple[int, set[str]]]:
    """For each chunk of `key`, its volume and the PCs that are on and hold a copy of it."""
    path = urllib.parse.quote(f"/buckets/{BUCKET}/{key}", safe="/=")
    url = f"http://{pool.primary}:{sn.FILER_PORT}{path}?metadata=true"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - the pool's filer
        chunks = json.load(response)["chunks"]
    assert chunks, f"the filer lists no chunks for {key}"
    found = []
    for chunk in chunks:
        volume = chunk["file_id"].partition(",")[0]
        master = f"http://{pool.primary}:{sn.MASTER_PORT}"
        located = sn._get_json(f"{master}/dir/lookup?volumeId={volume}")
        on = {entry["url"].rpartition(":")[0] for entry in located["locations"]}
        found.append((int(volume), on))
    return found


def placed_copies(status: dict) -> dict[int, int]:
    """How many copies each volume was placed with, from the master's `/vol/status`."""
    return {
        volume["Id"]: 1 + sum(volume["ReplicaPlacement"].values())
        for racks in status["Volumes"]["DataCenters"].values()
        for nodes in racks.values()
        for volumes in nodes.values()
        for volume in volumes or []
    }


def assert_copies(pool: Pool, key: str) -> None:
    """Every chunk of `key` is on as many PCs as the bucket's placement promises.

    Counting the PCs that are on is not enough to excuse a PC that is off: with two of
    three on, a volume shared with the third shows one holder and has both its copies. The
    master forgets what a PC held once it leaves, so a missing copy is put down to one that
    is away only if the volume was placed with that copy. One written as `000` never had
    it, and is short whoever is off.
    """
    wanted = min(pool.copies, len(pool.hosts) + len(pool.away))
    short = [(volume, on) for volume, on in holders(pool, key) if len(on) < wanted]
    if not short:
        return
    placed = placed_copies(sn._get_json(f"http://{pool.primary}:{sn.MASTER_PORT}/vol/status"))
    for volume, on in short:
        excused = on and len(on) + len(pool.away) >= wanted and placed[volume] >= wanted
        assert excused, (
            f"{key} is on {on}, wanted {wanted} PCs "
            f"(volume {volume} placed with {placed.get(volume)}, away: {pool.away})"
        )
