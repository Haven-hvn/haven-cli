"""In-memory retrievability sink ("kitchen sink") for failed uploads.

A piece that is not retrievable at upload time often turns retrievable
later (indexer propagation, secondaries still pulling). Dishes (failed
uploads with a committed piece) sit in the sink and are re-probed once
per drain iteration: retrievable -> heal reputation + persist the
dedup proofs so a requeued pipeline skips to sync; definitively not
retrievable for ``max_iterations`` drains -> permanently failed.
Transport errors are "unknown" and never consume an iteration.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from haven_cli.services.reputation import ReputationStore
from haven_cli.services.retrievability_sink import (
    Dish,
    RetrievabilitySink,
    mark_permanently_failed,
    persist_retrievable_dish,
)

PIECE = "bafkzcibtestpiece"


def _dish(**kw):
    base = dict(
        video_id=7,
        job_id=11,
        video_path="/tmp/v.mp4",
        root_cid="bafyroot",
        piece_cid=PIECE,
        filecoin_data_set_id="42",
    )
    base.update(kw)
    return Dish(**base)


async def _probe_sequence(values):
    it = iter(values)

    async def probe(_piece):
        v = next(it)
        if isinstance(v, Exception):
            raise v
        return v

    return probe


@pytest.mark.asyncio
async def test_retrievable_on_second_iteration_heals_and_persists(tmp_path):
    store = ReputationStore(tmp_path / "reputation.db")
    # Provider 5 starts quarantined from a verified failure.
    store.record_outcome(5, success=False, verified=True, now=1000.0)
    assert store.is_quarantined(5, now=1000.0)
    store.record_copy(PIECE, 5, range_capable=False, now=1000.0)

    sink = RetrievabilitySink()
    sink.add(_dish())
    flipped, permanent = [], []

    probe = await _probe_sequence([False, True])

    async def probe_providers(_piece):
        return {5: True}

    outcomes = await sink.drain_once(
        probe_status=probe, probe_providers=probe_providers, store=store,
        on_retrievable=flipped.append, on_permanent=permanent.append,
    )
    assert outcomes[0]["outcome"] == "pending"
    assert sink.pending()[0].attempts == 1

    outcomes = await sink.drain_once(
        probe_status=probe, probe_providers=probe_providers, store=store,
        on_retrievable=flipped.append, on_permanent=permanent.append,
    )
    assert outcomes[0]["outcome"] == "retrievable"
    assert [d.piece_cid for d in flipped] == [PIECE]
    assert permanent == []
    assert sink.pending() == []
    # Reputation healed: quarantine cleared, copy alive + range-capable.
    assert not store.is_quarantined(5, now=2000.0)
    copies = store.copies_for_piece(PIECE)
    assert copies[0]["alive"] is True and copies[0]["range_capable"] is True
    assert copies[0]["last_verified_at"] > copies[0]["committed_at"]


@pytest.mark.asyncio
async def test_permanent_after_max_definitive_misses():
    sink = RetrievabilitySink(max_iterations=3)
    sink.add(_dish())
    permanent = []

    async def probe(_piece):
        return False

    for expected_attempts in (1, 2):
        outcomes = await sink.drain_once(
            probe_status=probe, on_permanent=permanent.append)
        assert outcomes[0]["outcome"] == "pending"
        assert sink.pending()[0].attempts == expected_attempts

    outcomes = await sink.drain_once(
        probe_status=probe, on_permanent=permanent.append)
    assert outcomes[0]["outcome"] == "permanent"
    assert [d.piece_cid for d in permanent] == [PIECE]
    assert sink.pending() == []


@pytest.mark.asyncio
async def test_transport_error_does_not_consume_iteration():
    sink = RetrievabilitySink(max_iterations=1)
    sink.add(_dish())

    probe = await _probe_sequence([RuntimeError("rpc down"), None])
    for _ in range(2):
        outcomes = await sink.drain_once(probe_status=probe)
        assert outcomes[0]["outcome"] == "unknown"
    # Even with max_iterations=1, unknown verdicts never fail the dish.
    assert sink.pending()[0].attempts == 0


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from haven_cli.database.models import Base

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    @contextmanager
    def fake_session():
        s = Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    import haven_cli.database.connection as conn

    original = conn.get_db_session
    conn.get_db_session = fake_session
    try:
        yield Session
    finally:
        conn.get_db_session = original
        engine.dispose()


def test_persist_and_permanent_write_existing_columns_only(db):
    from haven_cli.database.models import UploadJob, Video

    s = db()
    v = Video(source_path="/tmp/v.mp4", title="v")
    s.add(v)
    s.commit()
    vid, jid = v.id, None
    job = UploadJob(video_id=vid, target="filecoin", status="failed",
                    error_message="retrievability NOT confirmed")
    s.add(job)
    s.commit()
    jid = job.id
    s.close()

    dish = _dish(video_id=vid, job_id=jid)
    assert persist_retrievable_dish(dish) is True

    s = db()
    v = s.query(Video).filter(Video.id == vid).one()
    job = s.query(UploadJob).filter(UploadJob.id == jid).one()
    # Both Tier-1 dedup proofs are now present, with no new columns.
    assert v.cid == "bafyroot" and v.piece_cid == PIECE
    assert v.filecoin_data_set_id == "42"
    assert job.status == "completed" and job.remote_cid == "bafyroot"
    assert job.completed_at is not None and job.error_message is None

    job.status = "failed"
    s.commit()
    s.close()

    dish.attempts = 3
    assert mark_permanently_failed(dish) is True
    s = db()
    job = s.query(UploadJob).filter(UploadJob.id == jid).one()
    v = s.query(Video).filter(Video.id == vid).one()
    assert job.status == "failed"
    assert "not retrievable after 3" in job.error_message
    # Permanent failure of the job never invents a CID for the video.
    assert v.cid == "bafyroot"  # unchanged from the earlier flip
    s.close()
