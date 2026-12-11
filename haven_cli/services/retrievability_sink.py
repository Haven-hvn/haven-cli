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

The sink optionally persists pending dishes in an actor-local
SQLite file (``{data_dir}/retrievability_sink.db``, stdlib
``sqlite3``), so a daemon restart recovers them with their attempt
counts instead of dropping them; ``store_path=None`` (the default)
keeps the pure in-memory semantics above for tests and legacy
callers. Recovery happens at construction; rows older than 30 days
are dropped at load and at drain start without marking the job
permanently failed (expiry only, exactly as a restart-drop left
it). No main-DB schema change is required -- persistence on a
flip writes only the existing ``videos`` / ``upload_jobs``
columns. There is no cross-store atomicity between the sink file
and the main DB: a crash after a flip persisted but before its
sink row was deleted re-probes and re-persists the dish on the
next drain. Any store failure (missing/corrupt/unwritable file)
logs a warning, disables the store for this instance, and falls
back to in-memory semantics; construction, ``add``, and drain
never raise for store reasons.
"""

from __future__ import annotations

import inspect
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_MAX_ITERATIONS = 3

# Rank-1 actor-local persistence: pending dishes live in a separate
# SQLite file (mirroring services/reputation.py), never in the main
# DB. Rows whose created_at is older than this cap are dropped at
# recovery load and at drain start (expiry only -- the job is NOT
# marked permanently failed, exactly as a restart-drop left it).
_STORE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60

_STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS retrievability_dishes (
    piece_cid TEXT PRIMARY KEY,
    video_id INTEGER NULL,
    job_id INTEGER NULL,
    root_cid TEXT NOT NULL,
    filecoin_data_set_id TEXT NULL,
    filecoin_uploaded_at TEXT NULL,
    video_path TEXT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1
)
"""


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
    """Set of pending dishes, keyed by piece CID, optionally persisted."""

    def __init__(
        self,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        store_path: Path | str | None = None,
    ) -> None:
        self.max_iterations = max(1, int(max_iterations))
        self._dishes: dict[str, Dish] = {}
        self._pending_since: dict[str, float] = {}
        self._store_enabled = False
        self._conn: sqlite3.Connection | None = None
        self._store_path: Path | None = None
        if store_path is None:
            return
        self._store_path = Path(store_path)
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self._store_path))
            self._conn.executescript(_STORE_SCHEMA)
            self._conn.commit()
            self._store_enabled = True
            self._load_pending()
        except Exception as exc:  # never raise: start empty, in-memory
            self._disable_store("initialisation", exc)
            self._dishes.clear()
            self._pending_since.clear()

    def add(self, dish: Dish) -> None:
        if not dish.piece_cid:
            return
        now = time.time()
        existing = self._dishes.get(dish.piece_cid)
        if existing is not None:
            # Duplicate piece: attempts carry over and the original
            # created_at (pending-since / store row) is preserved.
            dish.attempts = existing.attempts
            created_at = self._pending_since.get(dish.piece_cid, now)
        else:
            created_at = now
        self._dishes[dish.piece_cid] = dish
        self._pending_since[dish.piece_cid] = created_at
        self._persist_add(dish, created_at, now)
        logger.info(
            "Sink: added dish piece=%s video=%s attempts=%s/%s",
            dish.piece_cid, dish.video_id, dish.attempts, self.max_iterations,
        )

    def pending(self) -> list[Dish]:
        return list(self._dishes.values())

    def __len__(self) -> int:
        return len(self._dishes)

    def _drop_dish(self, piece_cid: str) -> None:
        self._dishes.pop(piece_cid, None)
        self._pending_since.pop(piece_cid, None)
        self._persist_delete(piece_cid)

    def _sweep_expired(self, now: float) -> None:
        cutoff = now - _STORE_MAX_AGE_SECONDS
        for piece_cid, created_at in list(self._pending_since.items()):
            if created_at >= cutoff:
                continue
            logger.warning(
                "Sink: expired dish piece=%s age=%.1fd dropped "
                "(30d cap); job left as-is",
                piece_cid, (now - created_at) / 86400)
            self._drop_dish(piece_cid)

    def _load_pending(self) -> None:
        if self._conn is None:
            return
        now = time.time()
        cutoff = now - _STORE_MAX_AGE_SECONDS
        rows = self._conn.execute(
            "SELECT piece_cid, video_id, job_id, root_cid,"
            " filecoin_data_set_id, filecoin_uploaded_at, video_path,"
            " attempts, created_at FROM retrievability_dishes"
        ).fetchall()
        expired: list[str] = []
        for row in rows:
            (piece_cid, video_id, job_id, root_cid, data_set_id,
             uploaded_at, video_path, attempts, created_at) = row
            if not piece_cid:
                continue
            created = float(created_at)
            if created < cutoff:
                expired.append(piece_cid)
                logger.warning(
                    "Sink: expired dish piece=%s age=%.1fd dropped "
                    "(30d cap); job left as-is",
                    piece_cid, (now - created) / 86400)
                continue
            self._dishes[piece_cid] = Dish(
                video_id=video_id,
                job_id=job_id,
                video_path=video_path or "",
                root_cid=root_cid,
                piece_cid=piece_cid,
                filecoin_data_set_id=data_set_id,
                filecoin_uploaded_at=uploaded_at,
                attempts=int(attempts),
            )
            self._pending_since[piece_cid] = created
        if expired:
            self._conn.executemany(
                "DELETE FROM retrievability_dishes WHERE piece_cid = ?",
                [(piece_cid,) for piece_cid in expired])
            self._conn.commit()

    def _persist_add(
        self, dish: Dish, created_at: float, updated_at: float
    ) -> None:
        if not self._store_enabled or self._conn is None:
            return
        try:
            self._conn.execute(
                "INSERT INTO retrievability_dishes"
                " (piece_cid, video_id, job_id, root_cid,"
                " filecoin_data_set_id, filecoin_uploaded_at,"
                " video_path, attempts, created_at, updated_at,"
                " schema_version)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)"
                " ON CONFLICT(piece_cid) DO UPDATE SET"
                " video_id=excluded.video_id,"
                " job_id=excluded.job_id,"
                " root_cid=excluded.root_cid,"
                " filecoin_data_set_id=excluded.filecoin_data_set_id,"
                " filecoin_uploaded_at=excluded.filecoin_uploaded_at,"
                " video_path=excluded.video_path,"
                " attempts=excluded.attempts,"
                " updated_at=excluded.updated_at",
                (dish.piece_cid, dish.video_id, dish.job_id,
                 dish.root_cid, dish.filecoin_data_set_id,
                 dish.filecoin_uploaded_at, dish.video_path,
                 dish.attempts, created_at, updated_at))
            self._conn.commit()
        except Exception as exc:
            self._disable_store("add", exc)

    def _persist_attempts(self, dish: Dish, updated_at: float) -> None:
        if not self._store_enabled or self._conn is None:
            return
        try:
            self._conn.execute(
                "UPDATE retrievability_dishes"
                " SET attempts = ?, updated_at = ?"
                " WHERE piece_cid = ?",
                (dish.attempts, updated_at, dish.piece_cid))
            self._conn.commit()
        except Exception as exc:
            self._disable_store("attempts update", exc)

    def _persist_delete(self, piece_cid: str) -> None:
        if not self._store_enabled or self._conn is None:
            return
        try:
            self._conn.execute(
                "DELETE FROM retrievability_dishes WHERE piece_cid = ?",
                (piece_cid,))
            self._conn.commit()
        except Exception as exc:
            self._disable_store("delete", exc)

    def _disable_store(self, context: str, exc: Exception) -> None:
        self._store_enabled = False
        logger.warning(
            "Sink store disabled (%s); continuing in-memory only: %s",
            context, exc)
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                logger.debug("Sink store close failed", exc_info=True)
            self._conn = None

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
        # 30d age cap: expired dishes drop before any probing, with
        # no permanent-fail callback (expiry is row+memory removal).
        self._sweep_expired(time.time())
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
                # Persist BEFORE delete: memory+row are removed only
                # after the callback signals success. False means the
                # persist failed and the dish is retained for retry
                # (providers were already credited above, so a retry
                # may double-credit them -- accepted and logged);
                # True/None (legacy callers) mean success.
                signal = None
                if on_retrievable is not None:
                    signal = await _maybe_await(on_retrievable(dish))
                if signal is False:
                    logger.warning(
                        "Sink: persist failed for flipped dish "
                        "piece=%s; retaining for retry -- providers "
                        "may be double-credited on retry (accepted)",
                        dish.piece_cid)
                    outcomes.append({"piece_cid": dish.piece_cid,
                                     "outcome": "pending",
                                     "attempts": dish.attempts})
                    continue
                created_at = self._pending_since.get(dish.piece_cid)
                raw_age_seconds = (
                    time.time() - created_at if created_at is not None else 0.0
                )
                age_clock_anomaly = (
                    created_at is None or raw_age_seconds < 0
                )
                age_seconds = 0.0 if age_clock_anomaly else raw_age_seconds
                probe_source = (
                    "tick" if not consume_failure_budget else "kickoff"
                )
                if age_clock_anomaly:
                    logger.warning(
                        "Sink: clock anomaly on flip piece=%s "
                        "(created_at=%s); age_seconds clamped to 0",
                        dish.piece_cid, created_at)
                self._drop_dish(dish.piece_cid)
                logger.info(
                    "Sink: dish flipped retrievable piece=%s video=%s "
                    "age_seconds=%s attempts=%s probe_source=%s",
                    dish.piece_cid, dish.video_id, age_seconds,
                    dish.attempts, probe_source)
                outcome: dict[str, Any] = {"piece_cid": dish.piece_cid,
                                 "outcome": "retrievable",
                                 "attempts": dish.attempts,
                                 "age_seconds": age_seconds,
                                 "probe_source": probe_source}
                if age_clock_anomaly:
                    outcome["age_clock_anomaly"] = True
                outcomes.append(outcome)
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
            # Committed in the same step as the increment (never
            # batched at drain end); unknown and probe-only verdicts
            # above write nothing.
            self._persist_attempts(dish, time.time())
            if dish.attempts >= self.max_iterations:
                # Persist-before-delete, as on the flip branch:
                # False retains memory+row so the next
                # budget-consuming False re-attempts the mark
                # (attempts may then exceed max_iterations);
                # True/None mean success.
                signal = None
                if on_permanent is not None:
                    signal = await _maybe_await(on_permanent(dish))
                if signal is False:
                    logger.warning(
                        "Sink: permanent-fail mark failed piece=%s; "
                        "retaining dish attempts=%s for retry",
                        dish.piece_cid, dish.attempts)
                    outcomes.append({"piece_cid": dish.piece_cid,
                                     "outcome": "pending",
                                     "attempts": dish.attempts})
                    continue
                self._drop_dish(dish.piece_cid)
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
