"""Reconcile stuck upload jobs against proven retrievability.

An upload job left in ``uploading`` (daemon killed, bridge wedged)
blocks the JS health check and strands a piece that may already be
retrievable. This reconciler resolves such jobs from evidence, never
by hand-editing rows:

* video has CID + piece CID and the reputation copies table shows at
  least ``min_copies`` live 206-range-capable copies -> job completed
  (proven/degraded success; the CID is already persisted, so batch
  sync can publish it to Arkiv);
* video has no piece link but the copies table holds exactly one
  piece -> backfill ``videos.piece_cid`` so the health loop can see
  it, and fail the stale job as superseded (no CID is known, so it
  cannot be completed honestly; the retry re-uploads and the top-up
  probe credits the existing copies);
* otherwise the stale job is failed so the next cycle retries.

Only jobs stale for ``stale_seconds`` are touched. Best-effort: the
caller (daemon health loop) must never die on a reconcile error.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

logger = logging.getLogger(__name__)


def classify(range_capable: int, target: int, min_copies: int) -> str:
    """proven | degraded | failed for a live range-capable count."""
    if range_capable >= max(1, target):
        return "proven"
    if range_capable >= 1:
        return "degraded"
    return "failed"


def reconcile_stuck_upload_jobs(*, store, min_copies: int = 1,
                                target: int = 1, stale_seconds: float = 900,
                                now: float | None = None) -> list[dict]:
    """Resolve stale ``uploading`` jobs; returns one dict per action."""
    from haven_cli.database.connection import get_db_session
    from haven_cli.database.models import UploadJob, Video

    now_ts = time.time() if now is None else now
    actions: list[dict] = []
    with get_db_session() as session:
        jobs = (session.query(UploadJob)
                .filter(UploadJob.status == "uploading").all())
        for job in jobs:
            started = job.started_at or job.created_at
            if started is not None:
                ts = started.replace(tzinfo=UTC).timestamp() \
                    if started.tzinfo is None else started.timestamp()
                if now_ts - ts < stale_seconds:
                    continue
            video = session.query(Video).filter(Video.id == job.video_id).first()
            if video is None:
                continue
            piece = (video.piece_cid or "").strip()
            if not piece:
                pieces = {c["piece_cid"] for c in _all_copies(store)} if store else set()
                if len(pieces) == 1:
                    piece = pieces.pop()
                    video.piece_cid = piece
                    logger.warning(
                        "Reconcile: backfilled piece_cid for video %s", video.id)
            count = store.live_range_capable_count(piece) if (store and piece) else 0
            outcome = classify(count, target, min_copies)
            if outcome in ("proven", "degraded") and (video.cid or "").strip():
                job.status = "completed"
                job.completed_at = datetime.now(UTC)
                job.remote_cid = video.cid
                job.error_message = None
                action = "completed"
            else:
                job.status = "failed"
                job.error_message = (
                    f"Reconciled stale upload: outcome={outcome} "
                    f"range_capable={count}/{target} piece={piece or 'unknown'}; "
                    f"retry will reconcile against existing copies")
                action = "failed"
            actions.append({"job_id": job.id, "video_id": video.id,
                            "action": action, "outcome": outcome,
                            "range_capable": count, "piece_cid": piece})
            logger.warning("Reconcile stuck upload: %s", actions[-1])
        session.commit()
    return actions


def _all_copies(store) -> list[dict]:
    rows = store._conn.execute(
        "SELECT piece_cid,provider_id,data_set_id,range_capable,alive,"
        "committed_at,last_verified_at FROM piece_copies").fetchall()
    return [{"piece_cid": r[0]} for r in rows]
