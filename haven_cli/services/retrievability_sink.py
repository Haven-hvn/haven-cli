"""In-memory retrievability sink for committed-but-unretrievable uploads.

A piece that is not retrievable at upload time often turns retrievable
later (indexer propagation, secondaries still pulling), so failing the
upload permanently at first verdict loses live storage and wrongly
quarantines its providers. Instead, such an upload becomes a "dish" in
this sink: it is re-probed once per drain (drains happen when later
pipeline jobs kick off). A dish that turns retrievable heals its
providers' reputation, persists the Tier-1 dedup proofs (video CID /
piece CID plus a completed upload job) and leaves the sink so its
pipeline can be requeued straight to Arkiv sync. A dish that is
definitively not retrievable for ``max_iterations`` drains is dropped
and its job is permanently failed. Transport errors (RPC down, probe
timeout) are "unknown" and never consume an iteration.

The sink is deliberately in-memory only: a daemon restart drops every
dish, leaving the upload job ``failed`` in the DB, and the next
scheduled run re-uploads exactly as before this module existed. No DB
schema change is required -- persistence on a flip writes only the
existing ``videos`` / ``upload_jobs`` columns.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_MAX_ITERATIONS = 3


@dataclass
class Dish:
    """One committed upload whose piece was not retrievable (yet)."""

    video_id: int | None
    job_id: int | None
    video_path: str
    root_cid: str
    piece_cid: str
    filecoin_data_set_id: str | None = None
    filecoin_uploaded_at: str | None = None
    attempts: int = 0


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class RetrievabilitySink:
    """Bounded in-memory set of dishes, keyed by piece CID."""

    def __init__(self, max_iterations: int = DEFAULT_MAX_ITERATIONS) -> None:
        self.max_iterations = max(1, int(max_iterations))
        self._dishes: dict[str, Dish] = {}

    def add(self, dish: Dish) -> None:
        if not dish.piece_cid:
            return
        existing = self._dishes.get(dish.piece_cid)
        if existing is not None:
            dish.attempts = existing.attempts
        self._dishes[dish.piece_cid] = dish
        logger.info(
            "Sink: added dish piece=%s video=%s attempts=%s/%s",
            dish.piece_cid, dish.video_id, dish.attempts, self.max_iterations,
        )

    def pending(self) -> list[Dish]:
        return list(self._dishes.values())

    def __len__(self) -> int:
        return len(self._dishes)

    async def drain_once(
        self,
        *,
        probe_status: Callable[[str], Any],
        probe_providers: Callable[[str], Any] | None = None,
        store: Any = None,
        on_retrievable: Callable[[Dish], Any] | None = None,
        on_permanent: Callable[[Dish], Any] | None = None,
        consume_failure_budget: bool = True,
    ) -> list[dict[str, Any]]:
        """Probe every dish once; returns one outcome dict per dish.

        ``probe_status(piece_cid)`` returns True (retrievable), False
        (definitively not), or None/raises (unknown -- no iteration is
        consumed). ``consume_failure_budget=False`` makes a definitive
        False verdict probe-only: the dish's attempts are not
        incremented, it is never dropped, and ``on_permanent`` is not
        called (outcome stays "pending" with attempts unchanged).
        ``probe_providers(piece_cid)`` maps providerId ->
        range-capable and is used only to heal reputation on a flip.
        """
        outcomes: list[dict[str, Any]] = []
        for dish in list(self._dishes.values()):
            try:
                verdict = await _maybe_await(probe_status(dish.piece_cid))
            except Exception as exc:  # transport error: unknown, no strike
                logger.warning("Sink probe failed for %s: %s", dish.piece_cid, exc)
                verdict = None

            if verdict is None:
                outcomes.append({"piece_cid": dish.piece_cid,
                                 "outcome": "unknown",
                                 "attempts": dish.attempts})
                continue

            if verdict:
                if store is not None and probe_providers is not None:
                    try:
                        providers = await _maybe_await(
                            probe_providers(dish.piece_cid)) or {}
                    except Exception as exc:
                        logger.warning(
                            "Sink provider probe failed for %s: %s",
                            dish.piece_cid, exc)
                        providers = {}
                    _credit_providers(store, dish, providers)
                del self._dishes[dish.piece_cid]
                if on_retrievable is not None:
                    await _maybe_await(on_retrievable(dish))
                logger.info(
                    "Sink: dish flipped retrievable piece=%s video=%s",
                    dish.piece_cid, dish.video_id)
                outcomes.append({"piece_cid": dish.piece_cid,
                                 "outcome": "retrievable",
                                 "attempts": dish.attempts})
                continue

            if not consume_failure_budget:
                logger.info(
                    "Sink: dish still not retrievable (probe-only) "
                    "piece=%s attempts=%s/%s",
                    dish.piece_cid, dish.attempts, self.max_iterations)
                outcomes.append({"piece_cid": dish.piece_cid,
                                 "outcome": "pending",
                                 "attempts": dish.attempts})
                continue

            dish.attempts += 1
            if dish.attempts >= self.max_iterations:
                del self._dishes[dish.piece_cid]
                if on_permanent is not None:
                    await _maybe_await(on_permanent(dish))
                logger.error(
                    "Sink: dish permanently failed piece=%s video=%s "
                    "after %s iterations",
                    dish.piece_cid, dish.video_id, dish.attempts)
                outcomes.append({"piece_cid": dish.piece_cid,
                                 "outcome": "permanent",
                                 "attempts": dish.attempts})
            else:
                logger.info(
                    "Sink: dish still not retrievable piece=%s (%s/%s)",
                    dish.piece_cid, dish.attempts, self.max_iterations)
                outcomes.append({"piece_cid": dish.piece_cid,
                                 "outcome": "pending",
                                 "attempts": dish.attempts})
        return outcomes

def _credit_providers(store: Any, dish: Dish, providers: dict) -> None:
    for raw_pid, capable in providers.items():
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if not capable:
            continue
        try:
            store.record_outcome(pid, success=True)
            store.record_range(pid, capable=True)
            store.record_copy(dish.piece_cid, pid, range_capable=True)
        except Exception as exc:  # healing must never fail the flip
            logger.warning("Sink could not heal provider %s: %s", pid, exc)


def persist_retrievable_dish(dish: Dish) -> bool:
    """Write the dedup proofs for a flipped dish; True when persisted.

    Sets ``videos.cid``/``piece_cid``/``filecoin_data_set_id`` and flips
    the dish's upload job to ``completed`` with ``remote_cid`` -- exactly
    the two proofs Tier-1 dedup requires before a requeued pipeline
    skips encrypt/upload and runs only Arkiv sync.
    """
    try:
        from datetime import UTC, datetime

        from haven_cli.database.connection import get_db_session
        from haven_cli.database.models import UploadJob, Video

        with get_db_session() as session:
            video = None
            if dish.video_id is not None:
                video = session.query(Video).filter(
                    Video.id == dish.video_id).first()
            if video is None and dish.video_path:
                video = session.query(Video).filter(
                    Video.source_path == dish.video_path).first()
            if video is None:
                logger.warning("Sink persist: no video for dish %s", dish.piece_cid)
                return False
            video.cid = dish.root_cid
            video.piece_cid = dish.piece_cid
            if dish.filecoin_data_set_id:
                video.filecoin_data_set_id = str(dish.filecoin_data_set_id)
            if dish.filecoin_uploaded_at:
                try:
                    uploaded = datetime.fromisoformat(dish.filecoin_uploaded_at)
                    video.filecoin_uploaded_at = uploaded
                except ValueError:
                    pass
            job = None
            if dish.job_id is not None:
                job = session.query(UploadJob).filter(
                    UploadJob.id == dish.job_id).first()
            if job is None:
                job = (session.query(UploadJob)
                       .filter(UploadJob.video_id == video.id)
                       .order_by(UploadJob.created_at.desc()).first())
            if job is not None:
                job.status = "completed"
                job.remote_cid = dish.root_cid
                job.error_message = None
                job.completed_at = datetime.now(UTC)
            session.commit()
        return True
    except Exception as exc:
        logger.warning("Sink persist failed for %s: %s", dish.piece_cid, exc)
        return False


def mark_permanently_failed(dish: Dish) -> bool:
    """Permanently fail a dish's upload job (the video gets no CID)."""
    try:
        from haven_cli.database.connection import get_db_session
        from haven_cli.database.models import UploadJob

        with get_db_session() as session:
            job = None
            if dish.job_id is not None:
                job = session.query(UploadJob).filter(
                    UploadJob.id == dish.job_id).first()
            if job is None and dish.video_id is not None:
                job = (session.query(UploadJob)
                       .filter(UploadJob.video_id == dish.video_id)
                       .order_by(UploadJob.created_at.desc()).first())
            if job is None:
                return False
            job.status = "failed"
            job.error_message = (
                f"Permanently failed: piece {dish.piece_cid} not "
                f"retrievable after {dish.attempts} sink iterations; "
                f"a fresh upload is required")
            session.commit()
        return True
    except Exception as exc:
        logger.warning(
            "Sink permanent-fail failed for %s: %s", dish.piece_cid, exc)
        return False
