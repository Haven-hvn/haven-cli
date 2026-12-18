"""
Filecoin Onchain Cloud (FOC) upload verification for haven-cli.

Success is retrievability, not SDK bookkeeping: ``complete`` in the JS
result is arithmetic (committed copies == requested target), so a run
that committed fewer copies than target is a degraded success, not a
failure. An upload is proven when it has a valid piece CID, a known
IPFS (root) CID, and at least one 206-range-capable committed copy --
the same evidence the reputation/health machinery uses. Only the
absence of that evidence fails the upload.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


class FocUploadError(ValueError):
    """Raised when an upload result does not prove FOC retrievability."""


@dataclass(frozen=True)
class FocUploadVerification:
    """Verified FOC commit metadata from a Synapse / filecoin-pin upload."""

    piece_cid: str
    complete: bool
    copy_count: int
    data_set_id: str
    service_provider: str
    catalog_owner: str
    copies: tuple[Mapping[str, Any], ...]
    # Multi-source readiness reported by the JS wrapper (consumers stripe
    # HTTP Range reads across every distinct, 206-capable provider).
    distinct_provider_count: int = 0
    range_capable_copy_count: int = 0
    target_copies: int = 0
    committed_copies: int = 0
    failed_providers: tuple[str, ...] = ()
    # Per-provider failed attempts incl. SDK-preserved ``cause`` (timeout vs
    # refused vs other commit errors); empty on older SDKs without ``cause``.
    failed_attempts: tuple[Mapping[str, Any], ...] = ()
    degraded: bool = False
    ipfs_cid: str = ""
    outcome: str = "proven"  # proven | degraded (failed raises)
    min_copies: int = 1


def _copy_count(copies: Sequence[object] | None) -> int:
    if copies is None:
        return 0
    return len(copies)


def _primary_copy(copies: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    return copies[0]


def verify_foc_upload_js_result(
    result: Mapping[str, Any],
    *,
    context: str = "Filecoin upload",
    min_copies: int = 1,
) -> FocUploadVerification:
    """
    Validate JS ``synapse.upload`` payload proves the piece retrievable.

    ``complete=false`` alone never raises: with at least one
    range-capable (HTTP 206) copy committed and both CIDs known, the
    content is retrievable and the upload succeeds (flagged degraded
    when below target). Legacy single-copy results carry no range
    verdict per copy; one committed copy suffices there, with live
    retrievability polled separately by the caller.

    Raises:
        FocUploadError: If the piece CID is invalid, the IPFS CID is
            unknown, or no copy proves retrievability.
    """
    piece_raw = result.get("pieceCid") or result.get("piece_cid") or result.get("dealId")
    piece_cid = str(piece_raw or "").strip()
    if not piece_cid.startswith("bafkzcib"):
        raise FocUploadError(
            f"{context}: missing or invalid pieceCid in upload result "
            f"(got {piece_cid[:32] + '…' if piece_cid else '(empty)'})"
        )

    complete = bool(result.get("complete"))

    ipfs_cid = str(result.get("cid") or result.get("rootCid") or "").strip()
    if not ipfs_cid:
        raise FocUploadError(
            f"{context}: upload result missing IPFS cid -- without the "
            f"known root CID there is nothing for Arkiv sync to publish"
        )

    copies_raw = result.get("copies")
    if not isinstance(copies_raw, list) or len(copies_raw) == 0:
        raise FocUploadError(
            f"{context}: FOC upload returned no copies — piece was not committed to warm storage"
        )

    copies: tuple[Mapping[str, Any], ...] = tuple(
        c for c in copies_raw if isinstance(c, dict)
    )
    if not copies:
        raise FocUploadError(f"{context}: FOC copies list contained no valid copy objects")

    # Retrievability evidence: a copy counts only if it proved HTTP
    # 206 range service. When the payload reports an aggregate count
    # (post top-up merge), trust the larger of reported/derived.
    derived_range = sum(1 for c in copies if c.get("rangeCapable") is True)
    range_capable = max(derived_range, _int_or(result.get("rangeCapableCopyCount"), 0)
                         if result.get("rangeCapableCopyCount") is not None else derived_range)
    target = _int_or(result.get("targetCopies"), 0)
    committed = len({str(c.get("providerId") or i) for i, c in enumerate(copies)})
    # Fast path: a complete SDK commit is the strongest signal there is
    # -- on-chain PDP proof for every requested copy. HTTP range probes
    # are weaker, secondary evidence and must never veto it; they only
    # rescue an incomplete (degraded) run below.
    proven_fast = complete and (target == 0 or committed >= target)
    multi_copy = target > 1 or len(copies) > 1 or result.get("rangeCapableCopyCount") is not None
    # Legacy single-copy payloads carry no per-copy range verdict; the
    # committed copy itself is the evidence (live probe follows in caller).
    effective_range = range_capable if multi_copy else max(range_capable, len(copies))
    # Note: proven_fast bypasses the floor below without inflating
    # range_capable_copy_count -- that field stays an honest HTTP count.
    # Hard floor is one proven copy (replication.py: a thin seed is
    # accepted degraded rather than failed); min_copies only marks
    # the degraded threshold below.
    floor = 1
    if not proven_fast and effective_range < floor:
        failed = result.get("failedAttempts") or []
        raise FocUploadError(
            f"{context}: FOC upload not retrievable -- {effective_range} "
            f"206-range-capable copies, below floor of {floor} "
            f"(complete={complete}, copies={len(copies)}, "
            f"failedAttempts={len(failed) if isinstance(failed, list) else '?'})"
        )

    primary = _primary_copy(copies)
    data_set_id = str(
        result.get("dataSetId")
        or next((c.get("dataSetId") or c.get("data_set_id") for c in copies
                 if c.get("dataSetId") or c.get("data_set_id")), "")
        or ""
    ).strip()
    service_provider = str(
        result.get("serviceProvider")
        or primary.get("serviceProvider")
        or primary.get("providerId")
        or primary.get("provider")
        or ""
    ).strip()
    catalog_owner = str(result.get("catalogOwner") or result.get("catalog_owner") or "").strip()

    if not data_set_id:
        raise FocUploadError(f"{context}: upload result missing dataSetId from FOC copies")

    degraded = not proven_fast and (
        bool(result.get("degraded", False)) or not complete or (
            target > 0 and effective_range < target) or (
            effective_range < max(1, int(min_copies or 1))))
    return FocUploadVerification(
        piece_cid=piece_cid,
        complete=complete,
        ipfs_cid=ipfs_cid,
        copy_count=_copy_count(copies),
        data_set_id=data_set_id,
        service_provider=service_provider,
        catalog_owner=catalog_owner,
        copies=copies,
        distinct_provider_count=_int_or(
            result.get("distinctProviderCount"),
            len({str(c.get("providerId") or "") for c in copies}),
        ),
        range_capable_copy_count=effective_range,
        target_copies=_int_or(result.get("targetCopies"), _copy_count(copies)),
        committed_copies=_int_or(
            result.get("committedCopies"),
            len({str(c.get("providerId") or "") for c in copies}),
        ),
        failed_providers=tuple(
            str(p) for p in (result.get("failedProviders") or [])
        ),
        failed_attempts=tuple(
            c for c in (result.get("failedAttempts") or [])
            if isinstance(c, Mapping)
        ),
        degraded=degraded,
        outcome="degraded" if degraded else "proven",
        min_copies=floor,
    )


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
