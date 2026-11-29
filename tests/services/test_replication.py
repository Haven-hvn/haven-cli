"""Top-up loop: batched pull-first upload, 206 gating, min-copies, degraded."""
import random

import pytest

from haven_cli.services.replication import MinCopiesNotMet, top_up_replication
from haven_cli.services.reputation import ReputationStore


@pytest.fixture()
def store(tmp_path):
    s = ReputationStore(tmp_path / "reputation.db")
    yield s
    s.close()


def _copy(pid, capable=True):
    return {"providerId": str(pid), "dataSetId": str(100 + pid),
            "rangeCapable": capable}


def _batch(calls, fn=None):
    async def upload_batch(pids):
        calls.append(list(pids))
        make = fn or (lambda pid: _copy(pid))
        return [c for pid in pids if (c := make(pid)) is not None]
    return upload_batch


@pytest.mark.asyncio
async def test_top_up_reaches_target_and_skips_committed(store):
    calls = []
    result = await top_up_replication(
        initial_copies=[_copy(1)], target=3, min_copies=1,
        candidates=[1, 2, 3, 4], store=store, upload_batch=_batch(calls),
        piece_cid="bafkzcibx", rng=random.Random(0))
    assert result.range_capable_copy_count == 3
    assert result.committed_copies == 3
    assert result.degraded is False
    assert all(1 not in call for call in calls)  # never re-upload committed
    assert store.live_range_capable_count("bafkzcibx") == 3


@pytest.mark.asyncio
async def test_top_up_is_one_batched_call_per_round(store):
    """O(1) in copy count: one upload_batch call, not one per provider."""
    calls = []
    result = await top_up_replication(
        initial_copies=[], target=3, min_copies=1,
        candidates=[1, 2, 3], store=store, upload_batch=_batch(calls),
        rng=random.Random(0))
    assert result.range_capable_copy_count == 3
    assert len(calls) == 1
    assert sorted(calls[0]) == [1, 2, 3]


@pytest.mark.asyncio
async def test_non_206_copies_do_not_count_toward_target(store):
    calls = []
    result = await top_up_replication(
        initial_copies=[], target=1, min_copies=1,
        candidates=[1, 2], store=store,
        upload_batch=_batch(calls, lambda pid: _copy(pid, capable=False)),
        rng=random.Random(0))
    assert result.committed_copies == 2
    assert result.range_capable_copy_count == 0
    assert result.degraded is True  # committed but none 206-verified


@pytest.mark.asyncio
async def test_below_min_copies_fails_early(store):
    calls = []
    with pytest.raises(MinCopiesNotMet):
        await top_up_replication(
            initial_copies=[], target=3, min_copies=1,
            candidates=[1, 2], store=store,
            upload_batch=_batch(calls, lambda pid: None),
            rng=random.Random(0))


@pytest.mark.asyncio
async def test_below_min_copies_with_a_commit_returns_degraded(store):
    """1+ committed copies is a thin seed, not a failure.

    Eager quarantine shrinks the eligible pool, so falling below
    synapse_min_copies must warn-and-continue (degraded), and the
    outcomes are still recorded to reputation immediately.
    """
    calls = []
    result = await top_up_replication(
        initial_copies=[_copy(1)], target=3, min_copies=2,
        candidates=[1, 2], store=store,
        upload_batch=_batch(calls, lambda pid: None),
        piece_cid="bafkzcibx", rng=random.Random(0))
    assert result.committed_copies == 1
    assert result.degraded is True
    assert store.live_range_capable_count("bafkzcibx") == 1
    # Retried once in-run; the second consecutive miss quarantines.
    assert store.is_quarantined(2)


@pytest.mark.asyncio
async def test_probe_converts_noncommit_to_recorded_copy(store):
    """A pick that missed the round but serves the piece by CID is a copy."""
    calls = []

    async def probe_copy(pid):
        return pid == 2

    result = await top_up_replication(
        initial_copies=[_copy(1)], target=2, min_copies=1,
        candidates=[1, 2], store=store,
        upload_batch=_batch(calls, lambda pid: None),
        piece_cid="bafkzcibx", rng=random.Random(0), probe_copy=probe_copy)
    assert result.committed_copies == 2
    assert result.failed_providers == []
    assert store.live_range_capable_count("bafkzcibx") == 2
    assert not store.is_quarantined(2)


@pytest.mark.asyncio
async def test_exhausted_retries_report_degraded_and_failed(store):
    async def upload_batch(pids):
        raise RuntimeError("providers down")

    result = await top_up_replication(
        initial_copies=[_copy(1)], target=3, min_copies=1,
        candidates=[1, 2], store=store, upload_batch=upload_batch,
        rng=random.Random(0))
    assert result.degraded is True
    assert result.failed_providers == [2]
    assert result.as_dict()["targetCopies"] == 3
    # Two consecutive unverified misses quarantine (2 strikes is enough).
    assert store.is_quarantined(2)


@pytest.mark.asyncio
async def test_failed_provider_retried_once_then_succeeds(store):
    """A first miss is timing: the provider gets one retry in-run."""
    calls = []

    async def upload_batch(pids):
        calls.append(list(pids))
        if len(calls) == 1:
            return []
        return [_copy(pid) for pid in pids]

    result = await top_up_replication(
        initial_copies=[_copy(1)], target=2, min_copies=1,
        candidates=[1, 2], store=store, upload_batch=upload_batch,
        rng=random.Random(0))
    assert result.range_capable_copy_count == 2
    assert result.failed_providers == []
    assert not store.is_quarantined(2)


@pytest.mark.asyncio
async def test_non_public_providers_never_picked(store):
    calls = []
    result = await top_up_replication(
        initial_copies=[_copy(1)], target=3, min_copies=1,
        candidates=[1, 2, 3], store=store, upload_batch=_batch(calls),
        rng=random.Random(0), non_public_providers={2})
    assert all(2 not in call for call in calls)
    assert result.committed_copies == 2  # 1 + provider 3 only
