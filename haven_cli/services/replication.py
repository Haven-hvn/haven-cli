"""Top-up replication loop: reach ``target`` distinct 206-verified copies.

The initial multi-copy upload is done by the JS wrapper (explicit
``providerIds``). This loop tops up from there: pick the next candidates
by reputation (failed/committed providers excluded) and issue ONE
batched multi-provider upload per round (``upload_batch``). The SDK's
``executeUpload`` uploads to a primary and lets secondaries pull
SP-to-SP, so client cost (CAR builds, bytes streamed, local files) is
constant in the number of providers topped up per round -- it must
never fan out into one upload call per provider. Only range-capable
copies count toward the target; non-206 copies stay for durability but
earn the provider a strike. Never re-uploads to a provider that already
committed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from haven_cli.services.reputation import ReputationStore

logger = logging.getLogger(__name__)


class MinCopiesNotMet(RuntimeError):
    """No copy committed at all; there is no seed to accept, even degraded."""


def metadata_signature(metadata: dict[str, Any] | None) -> str:
    """Stable signature keying the per-provider data set mapping."""
    blob = json.dumps(metadata or {}, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


@dataclass
class ReplicationResult:
    target_copies: int
    copies: list[dict[str, Any]] = field(default_factory=list)
    failed_providers: list[int] = field(default_factory=list)
    non_public_providers: list[int] = field(default_factory=list)

    @property
    def committed_copies(self) -> int:
        return len({int(c["providerId"]) for c in self.copies
                    if c.get("providerId") not in (None, "")})

    @property
    def range_capable_copy_count(self) -> int:
        providers = {int(c["providerId"]) for c in self.copies
                     if c.get("rangeCapable") is True
                     and c.get("providerId") not in (None, "")}
        return len(providers)

    @property
    def degraded(self) -> bool:
        return self.range_capable_copy_count < self.target_copies

    def as_dict(self) -> dict[str, Any]:
        return {
            "targetCopies": self.target_copies,
            "committedCopies": self.committed_copies,
            "rangeCapableCopyCount": self.range_capable_copy_count,
            "failedProviders": list(self.failed_providers),
            "nonPublicProviders": list(self.non_public_providers),
            "degraded": self.degraded,
        }


# One batched call for a whole round of providers: returns the copies
# that committed (each a dict with providerId/dataSetId/rangeCapable).
UploadBatch = Callable[[list[int]], Awaitable[list[dict[str, Any]]]]


async def top_up_replication(
    *,
    initial_copies: list[dict[str, Any]],
    target: int,
    min_copies: int,
    candidates: list[int],
    store: ReputationStore,
    upload_batch: UploadBatch,
    piece_cid: str = "",
    rng: random.Random | None = None,
    exclude: set[int] | frozenset[int] = frozenset(),
    probe_copy: Callable[[int], Awaitable[bool | None]] | None = None,
    non_public_providers: set[int] | frozenset[int] = frozenset(),
) -> ReplicationResult:
    """Top up ``initial_copies`` to ``target`` range-capable copies.

    Raises MinCopiesNotMet only when no copy committed at all. Below
    ``min_copies`` but with at least one commit, returns a result flagged
    ``degraded``: eager quarantine keeps the eligible pool small, so a
    thin seed is accepted rather than failing the upload. Reputation
    outcomes are recorded as copies commit/fail, here at upload time --
    never deferred to CID persistence or the Arkiv sync.
    """
    result = ReplicationResult(target_copies=target, copies=list(initial_copies))
    result.non_public_providers = sorted(set(non_public_providers))
    for copy in result.copies:
        _record_copy(store, piece_cid, copy)

    committed_ids = {int(c["providerId"]) for c in result.copies
                     if c.get("providerId") not in (None, "")}
    # A provider gets at most 2 consecutive attempts in-run: the first
    # miss may be timing (secondaries still pulling), the second strike
    # quarantines it in the store and it leaves the pool. Non-public
    # providers (auth-gated staging boxes) are never attempted at all.
    attempts: dict[int, int] = {}
    blocked: set[int] = set(exclude) | set(non_public_providers) | committed_ids

    while result.range_capable_copy_count < target:
        remaining = target - result.range_capable_copy_count
        picks = store.pick_providers(
            candidates, remaining, exclude=blocked, rng=rng)
        if not picks:
            break
        # Single batched upload for the whole round: the SDK streams to
        # one primary and secondaries pull SP-to-SP, so this is O(1)
        # client uploads/CAR builds regardless of len(picks).
        try:
            batch = await upload_batch(list(picks))
        except Exception:
            batch = []
        committed: set[int] = set()
        for copy in batch or []:
            if not isinstance(copy, dict):
                continue
            try:
                pid = int(copy["providerId"])
            except (KeyError, TypeError, ValueError):
                continue
            if pid in committed_ids:
                continue
            committed.add(pid)
            committed_ids.add(pid)
            blocked.add(pid)
            result.copies.append(copy)
            _record_copy(store, piece_cid, copy)
        for pid in picks:
            if pid not in committed:
                # A non-commit inside one round is timing, not proof of
                # absence: secondaries may still be pulling. Re-probe by
                # PieceCID before blaming; a serving provider becomes a
                # recorded copy instead of a failure.
                serving = None
                if probe_copy is not None and piece_cid:
                    try:
                        serving = await probe_copy(pid)
                    except Exception:
                        serving = None
                if serving:
                    copy = {"providerId": pid, "rangeCapable": True}
                    result.copies.append(copy)
                    committed_ids.add(pid)
                    blocked.add(pid)
                    _record_copy(store, piece_cid, copy)
                else:
                    attempts[pid] = attempts.get(pid, 0) + 1
                    store.record_outcome(pid, success=False, verified=False)
                    if attempts[pid] >= 2:
                        # Second consecutive strike: quarantined by the
                        # store; out of the pool for the rest of the run.
                        blocked.add(pid)
                        result.failed_providers.append(pid)

    if result.committed_copies == 0:
        raise MinCopiesNotMet(
            f"only 0 committed copies, "
            f"below synapse_min_copies={min_copies} "
            f"(failedProviders={result.failed_providers})"
        )
    if result.committed_copies < min_copies:
        logger.warning(
            "Replication below synapse_min_copies: %s committed copies, "
            "below synapse_min_copies=%s (failedProviders=%s); "
            "accepting degraded seed",
            result.committed_copies, min_copies, result.failed_providers)
    return result


def _record_copy(store: ReputationStore, piece_cid: str,
                 copy: dict[str, Any]) -> None:
    try:
        pid = int(copy["providerId"])
    except (KeyError, TypeError, ValueError):
        return
    store.record_outcome(pid, success=True)
    capable = copy.get("rangeCapable")
    if capable is not None:
        store.record_range(pid, capable=bool(capable))
    if piece_cid:
        store.record_copy(
            piece_cid, pid,
            data_set_id=str(copy["dataSetId"]) if copy.get("dataSetId") else None,
            range_capable=None if capable is None else bool(capable),
        )
        sig = metadata_signature(copy.get("metadata") if isinstance(copy.get("metadata"), dict) else None)
        if copy.get("dataSetId"):
            store.set_data_set(pid, sig, str(copy["dataSetId"]))
