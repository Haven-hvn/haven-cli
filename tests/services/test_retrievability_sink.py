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

import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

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


def _stored_row(store_path: Path, piece_cid: str) -> tuple | None:
    conn = sqlite3.connect(str(store_path))
    try:
        row = conn.execute(
            "SELECT attempts, created_at, updated_at, video_path"
            " FROM retrievability_dishes WHERE piece_cid = ?",
            (piece_cid,),
        ).fetchone()
    finally:
        conn.close()
    return tuple(row) if row is not None else None


@pytest.mark.asyncio
async def test_persistence_restart_recovery(tmp_path: Path) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(store_path=store_path)
    sink.add(_dish(filecoin_uploaded_at="2026-01-01T00:00:00+00:00"))

    async def probe(_piece: str) -> bool:
        return False

    await sink.drain_once(probe_status=probe)
    recovered = RetrievabilitySink(store_path=store_path)
    pending = recovered.pending()
    assert len(pending) == 1
    dish = pending[0]
    assert dish.piece_cid == PIECE
    assert dish.video_id == 7 and dish.job_id == 11
    assert dish.root_cid == "bafyroot"
    assert dish.filecoin_data_set_id == "42"
    assert dish.filecoin_uploaded_at == "2026-01-01T00:00:00+00:00"
    assert dish.video_path == "/tmp/v.mp4"
    assert dish.attempts == 1


@pytest.mark.asyncio
async def test_persistence_budget_across_restart(tmp_path: Path) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(max_iterations=3, store_path=store_path)
    sink.add(_dish())

    async def probe(_piece: str) -> bool:
        return False

    for _ in range(3):
        outcomes = await sink.drain_once(
            probe_status=probe, consume_failure_budget=False)
        assert outcomes[0]["outcome"] == "pending"
    row = _stored_row(store_path, PIECE)
    assert row is not None and row[0] == 0

    recovered = RetrievabilitySink(max_iterations=3, store_path=store_path)
    assert recovered.pending()[0].attempts == 0
    for expected in (1, 2):
        await recovered.drain_once(probe_status=probe)
        row = _stored_row(store_path, PIECE)
        assert row is not None and row[0] == expected

    permanent: list[Dish] = []

    def on_permanent(dish: Dish) -> None:
        permanent.append(dish)

    outcomes = await recovered.drain_once(
        probe_status=probe, on_permanent=on_permanent)
    assert outcomes[0]["outcome"] == "permanent"
    assert [d.piece_cid for d in permanent] == [PIECE]
    assert recovered.pending() == []
    assert _stored_row(store_path, PIECE) is None


@pytest.mark.asyncio
async def test_persistence_flip_persist_failure_retains(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(store_path=store_path)
    sink.add(_dish())

    async def probe(_piece: str) -> bool:
        return True

    def failing(_dish: Dish) -> bool:
        return False

    outcomes = await sink.drain_once(
        probe_status=probe, on_retrievable=failing)
    assert outcomes[0]["outcome"] == "pending"
    assert [d.piece_cid for d in sink.pending()] == [PIECE]
    assert _stored_row(store_path, PIECE) is not None

    flipped: list[Dish] = []

    def succeeding(dish: Dish) -> bool:
        flipped.append(dish)
        return True

    outcomes = await sink.drain_once(
        probe_status=probe, on_retrievable=succeeding)
    assert outcomes[0]["outcome"] == "retrievable"
    assert [d.piece_cid for d in flipped] == [PIECE]
    assert sink.pending() == []
    assert _stored_row(store_path, PIECE) is None


@pytest.mark.asyncio
async def test_persistence_permanent_failure_retains(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(max_iterations=1, store_path=store_path)
    sink.add(_dish())

    async def probe(_piece: str) -> bool:
        return False

    def failing(_dish: Dish) -> bool:
        return False

    outcomes = await sink.drain_once(
        probe_status=probe, on_permanent=failing)
    assert outcomes[0]["outcome"] == "pending"
    assert [d.piece_cid for d in sink.pending()] == [PIECE]
    row = _stored_row(store_path, PIECE)
    assert row is not None and row[0] == 1

    marked: list[Dish] = []

    def succeeding(dish: Dish) -> bool:
        marked.append(dish)
        return True

    outcomes = await sink.drain_once(
        probe_status=probe, on_permanent=succeeding)
    assert outcomes[0]["outcome"] == "permanent"
    assert [d.piece_cid for d in marked] == [PIECE]
    assert sink.pending() == []
    assert _stored_row(store_path, PIECE) is None


@pytest.mark.asyncio
async def test_persistence_no_write_on_unknown_or_probe_only(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(max_iterations=3, store_path=store_path)
    sink.add(_dish())
    before = _stored_row(store_path, PIECE)
    assert before is not None

    probe = await _probe_sequence([RuntimeError("rpc down"), None])

    async def false_probe(_piece: str) -> bool:
        return False

    outcomes = await sink.drain_once(probe_status=probe)
    assert outcomes[0]["outcome"] == "unknown"
    assert _stored_row(store_path, PIECE) == before
    outcomes = await sink.drain_once(probe_status=probe)
    assert outcomes[0]["outcome"] == "unknown"
    assert _stored_row(store_path, PIECE) == before
    outcomes = await sink.drain_once(
        probe_status=false_probe, consume_failure_budget=False)
    assert outcomes[0]["outcome"] == "pending"
    assert _stored_row(store_path, PIECE) == before


@pytest.mark.asyncio
async def test_persistence_duplicate_add_preserves_attempts(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(max_iterations=3, store_path=store_path)
    sink.add(_dish())

    async def probe(_piece: str) -> bool:
        return False

    await sink.drain_once(probe_status=probe)
    before = _stored_row(store_path, PIECE)
    assert before is not None and before[0] == 1

    sink.add(_dish())
    assert sink.pending()[0].attempts == 1
    after = _stored_row(store_path, PIECE)
    assert after is not None
    assert after[0] == 1
    assert after[1] == before[1]


@pytest.mark.asyncio
async def test_persistence_missing_and_corrupt_store_fallback(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "nested" / "retrievability_sink.db"
    sink = RetrievabilitySink(store_path=missing)
    assert sink.pending() == []

    async def probe(_piece: str) -> bool:
        return False

    sink.add(_dish())
    await sink.drain_once(probe_status=probe)
    assert sink.pending()[0].attempts == 1
    assert missing.exists()

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")
    fallback = RetrievabilitySink(store_path=corrupt)
    assert fallback.pending() == []
    fallback.add(_dish())
    await fallback.drain_once(probe_status=probe)
    assert fallback.pending()[0].attempts == 1


@pytest.mark.asyncio
async def test_persistence_age_cap_sweeps_at_load(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "retrievability_sink.db"
    sink = RetrievabilitySink(store_path=store_path)
    sink.add(_dish())
    sink.add(_dish(piece_cid="bafkzcibfresh"))
    now = time.time()
    conn = sqlite3.connect(str(store_path))
    try:
        conn.execute(
            "UPDATE retrievability_dishes SET created_at = ?"
            " WHERE piece_cid = ?", (now - 31 * 86400, PIECE))
        conn.execute(
            "UPDATE retrievability_dishes SET created_at = ?"
            " WHERE piece_cid = ?", (now - 29 * 86400, "bafkzcibfresh"))
        conn.commit()
    finally:
        conn.close()

    recovered = RetrievabilitySink(store_path=store_path)
    assert [d.piece_cid for d in recovered.pending()] == ["bafkzcibfresh"]
    assert _stored_row(store_path, PIECE) is None
    assert _stored_row(store_path, "bafkzcibfresh") is not None

    permanent: list[Dish] = []

    def on_permanent(dish: Dish) -> None:
        permanent.append(dish)

    async def probe_unknown(_piece: str) -> None:
        return None

    outcomes = await recovered.drain_once(
        probe_status=probe_unknown, on_permanent=on_permanent)
    assert outcomes[0]["outcome"] == "unknown"
    assert permanent == []


@pytest.mark.asyncio
async def test_flip_outcome_and_log_carry_age_attempts_and_probe_source(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def true_probe(_piece: str) -> bool:
        return True

    # Tick flip (probe-only budget): age from durable created_at.
    tick_path = tmp_path / "tick_sink.db"
    tick_sink = RetrievabilitySink(store_path=tick_path)
    tick_sink.add(_dish(piece_cid="bafkzcibtick"))
    conn = sqlite3.connect(str(tick_path))
    try:
        conn.execute(
            "UPDATE retrievability_dishes SET created_at = ?"
            " WHERE piece_cid = ?",
            (time.time() - 7200, "bafkzcibtick"))
        conn.commit()
    finally:
        conn.close()
    tick_recovered = RetrievabilitySink(store_path=tick_path)
    with caplog.at_level(
            logging.INFO,
            logger="haven_cli.services.retrievability_sink"):
        outcomes = await tick_recovered.drain_once(
            probe_status=true_probe, consume_failure_budget=False)
    assert outcomes[0]["outcome"] == "retrievable"
    assert 7200 <= outcomes[0]["age_seconds"] < 7260
    assert outcomes[0]["attempts"] == 0
    assert outcomes[0]["probe_source"] == "tick"
    assert "age_clock_anomaly" not in outcomes[0]
    assert "dish flipped retrievable piece=bafkzcibtick" in caplog.text
    assert "age_seconds=" in caplog.text
    assert "attempts=0" in caplog.text
    assert "probe_source=tick" in caplog.text
    caplog.clear()

    # Kickoff flip after a definitive miss: attempts carried over.
    kickoff_path = tmp_path / "kickoff_sink.db"
    kickoff_sink = RetrievabilitySink(store_path=kickoff_path)
    kickoff_sink.add(_dish(piece_cid="bafkzcibkickoff"))
    conn = sqlite3.connect(str(kickoff_path))
    try:
        conn.execute(
            "UPDATE retrievability_dishes SET created_at = ?"
            " WHERE piece_cid = ?",
            (time.time() - 3600, "bafkzcibkickoff"))
        conn.commit()
    finally:
        conn.close()
    kickoff_recovered = RetrievabilitySink(store_path=kickoff_path)
    probe = await _probe_sequence([False, True])
    with caplog.at_level(
            logging.INFO,
            logger="haven_cli.services.retrievability_sink"):
        outcomes = await kickoff_recovered.drain_once(probe_status=probe)
        assert outcomes[0]["outcome"] == "pending"
        assert outcomes[0]["attempts"] == 1
        outcomes = await kickoff_recovered.drain_once(probe_status=probe)
    assert outcomes[0]["outcome"] == "retrievable"
    assert 3600 <= outcomes[0]["age_seconds"] < 3660
    assert outcomes[0]["attempts"] == 1
    assert outcomes[0]["probe_source"] == "kickoff"
    assert "age_seconds=" in caplog.text
    assert "attempts=1" in caplog.text
    assert "probe_source=kickoff" in caplog.text


@pytest.mark.asyncio
async def test_flip_future_created_at_clamps_age_and_marks_anomaly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store_path = tmp_path / "skew_sink.db"
    sink = RetrievabilitySink(store_path=store_path)
    sink.add(_dish())
    conn = sqlite3.connect(str(store_path))
    try:
        conn.execute(
            "UPDATE retrievability_dishes SET created_at = ?"
            " WHERE piece_cid = ?", (time.time() + 3600, PIECE))
        conn.commit()
    finally:
        conn.close()
    recovered = RetrievabilitySink(store_path=store_path)

    async def true_probe(_piece: str) -> bool:
        return True

    with caplog.at_level(
            logging.INFO,
            logger="haven_cli.services.retrievability_sink"):
        outcomes = await recovered.drain_once(probe_status=true_probe)
    assert outcomes[0]["outcome"] == "retrievable"
    assert outcomes[0]["age_seconds"] == 0
    assert outcomes[0]["attempts"] == 0
    assert outcomes[0]["probe_source"] == "kickoff"
    assert outcomes[0]["age_clock_anomaly"] is True
    assert recovered.pending() == []
    assert "clock anomaly" in caplog.text
    assert PIECE in caplog.text
    assert any(
        record.levelno >= logging.WARNING
        and "clock anomaly" in record.getMessage()
        for record in caplog.records)
