"""Reputation scorecard, quarantine, picker, datasets, copies."""
import random

import pytest

from haven_cli.services.reputation import (
    QUARANTINE_BACKOFF_SECONDS,
    ReputationStore,
)


@pytest.fixture()
def store(tmp_path):
    s = ReputationStore(tmp_path / "reputation.db")
    yield s
    s.close()


def test_unknown_provider_scores_neutral(store):
    score = store.score(42, now=1000.0)
    assert score.score == 0.5
    assert score.known is False
    assert score.quarantined is False


def test_failure_quarantines_with_escalating_backoff(store):
    store.record_outcome(7, success=False, now=1000.0)
    assert store.is_quarantined(7, now=1000.0)
    assert not store.is_quarantined(7, now=1000.0 + QUARANTINE_BACKOFF_SECONDS[0] + 1)
    store.record_outcome(7, success=False, now=5000.0)
    assert store.is_quarantined(7, now=5000.0 + QUARANTINE_BACKOFF_SECONDS[0] + 1)
    assert store.is_quarantined(7, now=5000.0 + QUARANTINE_BACKOFF_SECONDS[1] - 1)


def test_unverified_failure_does_not_quarantine_on_first_miss(store):
    store.record_outcome(7, success=False, now=1000.0, verified=False)
    assert not store.is_quarantined(7, now=1000.0)
    assert store.score(7, now=1000.0).score < 0.5
    # A repeated unverified miss does quarantine.
    store.record_outcome(7, success=False, now=2000.0, verified=False)
    assert store.is_quarantined(7, now=2000.0)


def test_success_clears_quarantine_and_raises_score(store):
    store.record_outcome(7, success=False, now=1000.0)
    store.record_outcome(7, success=True, now=2000.0)
    assert not store.is_quarantined(7, now=2000.0)
    assert store.score(7, now=2000.0).score > 0.5


def test_picker_skips_quarantined_and_excluded(store):
    store.record_outcome(1, success=False, now=1000.0)
    picks = store.pick_providers([1, 2, 3], 5, exclude={3},
                                 rng=random.Random(0), now=1000.0)
    assert picks == [2]


def test_picker_weighted_toward_reputable(store):
    for _ in range(10):
        store.record_outcome(1, success=True, now=1000.0)
        store.record_outcome(2, success=True, now=1000.0)
    store.record_outcome(2, success=False, now=1000.0)  # quarantined
    firsts = [store.pick_providers([1, 2, 3], 1, rng=random.Random(i),
                                   now=1000.0, exploration_rate=0.0)[0]
              for i in range(60)]
    assert 2 not in firsts  # quarantined
    assert firsts.count(1) > firsts.count(3)  # weighted toward reputation


def test_picker_explores_unknown_providers(store):
    for _ in range(5):
        store.record_outcome(1, success=True, now=1000.0)
    picks = store.pick_providers([1, 99], 2, rng=random.Random(3),
                                 now=1000.0, exploration_rate=1.0)
    assert picks[0] == 99  # forced exploration picks the unknown first


def test_dataset_mapping_survives_and_drops(store):
    assert store.get_data_set(9, "sig") is None
    store.set_data_set(9, "sig", "52242")
    assert store.get_data_set(9, "sig") == "52242"
    store.drop_data_set(9, "sig")
    assert store.get_data_set(9, "sig") is None


def test_copies_table_counts_only_live_range_capable(store):
    store.record_copy("bafkzcibx", 1, data_set_id="10", range_capable=True)
    store.record_copy("bafkzcibx", 2, data_set_id="11", range_capable=False)
    store.record_copy("bafkzcibx", 3, data_set_id="12", range_capable=True)
    store.mark_copy("bafkzcibx", 3, alive=False)
    assert store.live_range_capable_count("bafkzcibx") == 1
    assert len(store.copies_for_piece("bafkzcibx")) == 3


def test_range_strike_quarantines(store):
    store.record_range(5, capable=False, now=1000.0)
    assert store.is_quarantined(5, now=1000.0)
    store.record_range(6, capable=True, now=1000.0)
    assert not store.is_quarantined(6, now=1000.0)
