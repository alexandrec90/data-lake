"""When `_pool.assert_copies` calls an object short of a copy, with the master faked.

The end-to-end tiers only meet the pool as it is that night, so which PCs are on decides
which branch runs. These hold every case still.
"""

from __future__ import annotations

import pytest

import _pool
from _pool import Pool, assert_copies, placed_copies
from data_lake.testing import lake_settings

PRIMARY, ALEX, DESK = "100.0.0.1", "100.0.0.2", "100.0.0.3"
VOLUME = 19


def _status(placement: dict[str, int]) -> dict:
    volume = {"Id": VOLUME, "ReplicaPlacement": placement}
    # A server holding nothing lists null, not an empty list.
    nodes = {f"{PRIMARY}:8080": [volume], f"{ALEX}:8080": None}
    return {"Volumes": {"DataCenters": {"dc": {"rack": nodes}}}}


@pytest.fixture
def check(monkeypatch):
    """`assert_copies` for one object on `on`, in a pool of `hosts` with `away` off."""

    def run(on: set[str], hosts, away=(), placement=None) -> None:
        status = _status({"node": 1} if placement is None else placement)
        monkeypatch.setattr(_pool, "holders", lambda pool, key: [(VOLUME, on)])
        monkeypatch.setattr(_pool.sn, "_get_json", lambda url: status)
        assert_copies(Pool(lake_settings(), PRIMARY, tuple(hosts), 2, tuple(away)), "k")

    return run


def test_placed_copies_counts_the_original_and_its_replicas():
    assert placed_copies(_status({"node": 1})) == {VOLUME: 2}
    assert placed_copies(_status({})) == {VOLUME: 1}


def test_two_holders_pass(check):
    check({PRIMARY, ALEX}, hosts=[PRIMARY, ALEX, DESK])


def test_a_copy_on_the_pc_that_is_off_is_not_missing(check):
    """2026-12-22: ML5F3PJ, off at night, held the second copy while two PCs were on."""
    check({PRIMARY}, hosts=[PRIMARY, ALEX], away=[DESK])


def test_a_two_pc_pool_with_one_off_passes(check):
    check({PRIMARY}, hosts=[PRIMARY], away=[ALEX])


def test_one_holder_with_every_pc_on_fails(check):
    with pytest.raises(AssertionError, match="wanted 2 PCs"):
        check({PRIMARY}, hosts=[PRIMARY, ALEX, DESK])


def test_a_volume_placed_with_one_copy_fails_whoever_is_off(check):
    with pytest.raises(AssertionError, match="placed with 1"):
        check({PRIMARY}, hosts=[PRIMARY, ALEX], away=[DESK], placement={})


def test_no_holder_at_all_fails_even_with_enough_pcs_off(check):
    with pytest.raises(AssertionError, match="wanted 2 PCs"):
        check(set(), hosts=[PRIMARY], away=[ALEX, DESK])
