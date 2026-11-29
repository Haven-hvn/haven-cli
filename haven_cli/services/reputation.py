"""Reputation scorecard for reputation-driven high replication.

Tracks pull/commit/206/upload-throughput/health outcomes per registered
PDP provider in SQLite, recency-weighted, with quarantine on failure
(backoff 7d -> 30d -> 90d per consecutive failure). Providers are picked by
weighted-random draw over non-quarantined providers; ~10% of picks
explore unknown or quarantine-expired providers so the pool keeps
growing. Unknown providers score neutral (0.5).

Also owns the ``provider_datasets`` mapping (one data set per provider,
keyed by metadata signature, kept for quarantined/empty sets, dropped
only when terminated or its payment rail is gone) and the copies table
(every committed copy, for the health loop).
"""

from __future__ import annotations

import random
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

NEUTRAL_SCORE = 0.5
EXPLORATION_RATE = 0.10
QUARANTINE_BACKOFF_SECONDS = (7 * 86400, 30 * 86400, 90 * 86400)
# Counts decay toward neutral with a 30-day half-life.
_HALF_LIFE_SECONDS = 30 * 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_reputation (
  provider_id INTEGER PRIMARY KEY,
  successes REAL NOT NULL DEFAULT 0,
  failures REAL NOT NULL DEFAULT 0,
  throughput_sum REAL NOT NULL DEFAULT 0,
  throughput_count INTEGER NOT NULL DEFAULT 0,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  quarantine_level INTEGER NOT NULL DEFAULT 0,
  quarantined_until REAL NOT NULL DEFAULT 0,
  last_event_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS provider_datasets (
  provider_id INTEGER NOT NULL,
  metadata_signature TEXT NOT NULL,
  data_set_id TEXT NOT NULL,
  created_at REAL NOT NULL,
  PRIMARY KEY (provider_id, metadata_signature)
);
CREATE TABLE IF NOT EXISTS piece_copies (
  piece_cid TEXT NOT NULL,
  provider_id INTEGER NOT NULL,
  data_set_id TEXT,
  range_capable INTEGER,
  alive INTEGER NOT NULL DEFAULT 1,
  committed_at REAL NOT NULL,
  last_verified_at REAL,
  PRIMARY KEY (piece_cid, provider_id)
);
"""


@dataclass(frozen=True)
class ProviderScore:
    provider_id: int
    score: float
    known: bool
    quarantined: bool
    avg_throughput: float | None = None


@dataclass
class ReputationStore:
    """SQLite-backed provider reputation, datasets, and copies."""

    path: Path
    _conn: sqlite3.Connection = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- outcomes ----------------------------------------------------
    def record_outcome(
        self,
        provider_id: int,
        *,
        success: bool,
        throughput: float | None = None,
        now: float | None = None,
        verified: bool = True,
    ) -> None:
        """Record one outcome; a failure quarantines with backoff.

        An unverified failure (a provider merely did not commit inside
        one upload round, where secondaries may still be pulling) does
        not quarantine on the first miss: it counts toward the score
        and only quarantines once it repeats consecutively. Verified
        failures (e.g. a PieceCID probe showing the provider does not
        serve a piece it should) quarantine immediately, as before.
        """
        now = time.time() if now is None else now
        row = self._row(provider_id)
        successes, failures = (row[0], row[1]) if row else (0.0, 0.0)
        if row and row[7]:
            decay = 0.5 ** (max(0.0, now - row[7]) / _HALF_LIFE_SECONDS)
            successes, failures = successes * decay, failures * decay
        if success:
            successes += 1.0
            consecutive, level, until = 0, 0, 0.0
        else:
            failures += 1.0
            consecutive = (row[4] if row else 0) + 1
            if not verified and consecutive < 2:
                level, until = 0, 0.0
            else:
                level = min((row[5] if row else 0) + 1, len(QUARANTINE_BACKOFF_SECONDS))
                until = now + QUARANTINE_BACKOFF_SECONDS[level - 1]
        t_sum = (row[2] if row else 0.0) + (throughput or 0.0)
        t_cnt = (row[3] if row else 0) + (1 if throughput is not None else 0)
        self._conn.execute(
            "INSERT INTO provider_reputation VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(provider_id) DO UPDATE SET successes=excluded.successes,"
            "failures=excluded.failures,throughput_sum=excluded.throughput_sum,"
            "throughput_count=excluded.throughput_count,"
            "consecutive_failures=excluded.consecutive_failures,"
            "quarantine_level=excluded.quarantine_level,"
            "quarantined_until=excluded.quarantined_until,"
            "last_event_at=excluded.last_event_at",
            (provider_id, successes, failures, t_sum, t_cnt,
             consecutive if not success else 0, level if not success else 0,
             until, now),
        )
        self._conn.commit()

    def record_range(self, provider_id: int, *, capable: bool, now=None) -> None:
        """206 outcome: capable is a success, non-206 is a strike."""
        self.record_outcome(provider_id, success=capable, now=now)

    # -- scoring -----------------------------------------------------
    def _row(self, provider_id: int):
        return self._conn.execute(
            "SELECT successes,failures,throughput_sum,throughput_count,"
            "consecutive_failures,quarantine_level,quarantined_until,last_event_at "
            "FROM provider_reputation WHERE provider_id=?",
            (provider_id,),
        ).fetchone()

    def score(self, provider_id: int, *, now: float | None = None) -> ProviderScore:
        now = time.time() if now is None else now
        row = self._row(provider_id)
        if row is None:
            return ProviderScore(provider_id, NEUTRAL_SCORE, False, False)
        successes, failures = row[0], row[1]
        if row[7]:
            decay = 0.5 ** (max(0.0, now - row[7]) / _HALF_LIFE_SECONDS)
            successes, failures = successes * decay, failures * decay
        # Laplace-smoothed success rate; no evidence -> neutral.
        value = (successes + 1.0) / (successes + failures + 2.0)
        avg = (row[2] / row[3]) if row[3] else None
        return ProviderScore(provider_id, value, True, row[6] > now, avg)

    def is_quarantined(self, provider_id: int, *, now: float | None = None) -> bool:
        return self.score(provider_id, now=now).quarantined

    # -- selection ---------------------------------------------------
    def pick_providers(
        self,
        candidates: list[int],
        count: int,
        *,
        exclude: set[int] | frozenset[int] = frozenset(),
        rng: random.Random | None = None,
        now: float | None = None,
        exploration_rate: float = EXPLORATION_RATE,
    ) -> list[int]:
        """Weighted-random draw without replacement, by reputation.

        Quarantined and excluded providers are skipped. About
        ``exploration_rate`` of picks go to unknown/expired providers.
        """
        rng = rng or random.Random()
        now = time.time() if now is None else now
        pool = [p for p in dict.fromkeys(candidates)
                if p not in exclude and not self.is_quarantined(p, now=now)]
        picked: list[int] = []
        while pool and len(picked) < count:
            explore = [p for p in pool if not self.score(p, now=now).known]
            if explore and rng.random() < exploration_rate:
                choice = rng.choice(explore)
            else:
                weights = [self.score(p, now=now).score for p in pool]
                choice = rng.choices(pool, weights=weights, k=1)[0]
            picked.append(choice)
            pool.remove(choice)
        return picked

    # -- provider_datasets -------------------------------------------
    def get_data_set(self, provider_id: int, metadata_signature: str) -> str | None:
        row = self._conn.execute(
            "SELECT data_set_id FROM provider_datasets "
            "WHERE provider_id=? AND metadata_signature=?",
            (provider_id, metadata_signature),
        ).fetchone()
        return row[0] if row else None

    def set_data_set(self, provider_id: int, metadata_signature: str,
                     data_set_id: str, *, now: float | None = None) -> None:
        self._conn.execute(
            "INSERT INTO provider_datasets VALUES (?,?,?,?) "
            "ON CONFLICT(provider_id,metadata_signature) "
            "DO UPDATE SET data_set_id=excluded.data_set_id",
            (provider_id, metadata_signature, str(data_set_id),
             time.time() if now is None else now),
        )
        self._conn.commit()

    def drop_data_set(self, provider_id: int, metadata_signature: str) -> None:
        """Drop a mapping whose set terminated or lost its payment rail."""
        self._conn.execute(
            "DELETE FROM provider_datasets WHERE provider_id=? AND metadata_signature=?",
            (provider_id, metadata_signature),
        )
        self._conn.commit()

    # -- copies --------------------------------------------------------
    def record_copy(self, piece_cid: str, provider_id: int, *,
                    data_set_id: str | None = None,
                    range_capable: bool | None = None,
                    now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._conn.execute(
            "INSERT INTO piece_copies VALUES (?,?,?,?,1,?,?) "
            "ON CONFLICT(piece_cid,provider_id) DO UPDATE SET "
            "data_set_id=excluded.data_set_id,range_capable=excluded.range_capable,"
            "alive=1,last_verified_at=excluded.last_verified_at",
            (piece_cid, provider_id, data_set_id,
             None if range_capable is None else int(range_capable), now, now),
        )
        self._conn.commit()

    def mark_copy(self, piece_cid: str, provider_id: int, *, alive: bool,
                  range_capable: bool | None = None, now: float | None = None) -> None:
        self._conn.execute(
            "UPDATE piece_copies SET alive=?, last_verified_at=?,"
            "range_capable=COALESCE(?,range_capable) WHERE piece_cid=? AND provider_id=?",
            (int(alive), time.time() if now is None else now,
             None if range_capable is None else int(range_capable),
             piece_cid, provider_id),
        )
        self._conn.commit()

    def copies_for_piece(self, piece_cid: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT provider_id,data_set_id,range_capable,alive,committed_at,"
            "last_verified_at FROM piece_copies WHERE piece_cid=? ORDER BY provider_id",
            (piece_cid,),
        ).fetchall()
        return [
            {"provider_id": r[0], "data_set_id": r[1],
             "range_capable": None if r[2] is None else bool(r[2]),
             "alive": bool(r[3]), "committed_at": r[4], "last_verified_at": r[5]}
            for r in rows
        ]

    def live_range_capable_count(self, piece_cid: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM piece_copies WHERE piece_cid=? AND alive=1 "
            "AND range_capable=1",
            (piece_cid,),
        ).fetchone()
        return int(row[0])
