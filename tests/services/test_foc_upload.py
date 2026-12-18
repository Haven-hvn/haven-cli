"""Tests for FOC upload verification."""

import pytest

from haven_cli.services.foc_upload import FocUploadError, verify_foc_upload_js_result

PIECE = "bafkzcibe2hzbcd4t6clvsb3mfrezyxl75gl3gzcsqi42dd27gktq4nk75rr62ciuaq"
OWNER = "0xb24ca10fb6907a2d94b0dc5dbea6b5e379d19ffd"


class TestVerifyFocUploadJsResult:
    def test_accepts_complete_upload_with_copies(self) -> None:
        foc = verify_foc_upload_js_result(
            {
                "cid": "bafybeigtest",
                "pieceCid": PIECE,
                "complete": True,
                "copies": [{"dataSetId": "99", "providerId": "0xprov"}],
                "catalogOwner": OWNER,
            }
        )
        assert foc.piece_cid == PIECE
        assert foc.copy_count == 1
        assert foc.data_set_id == "99"
        assert foc.catalog_owner == OWNER

    def test_incomplete_but_retrievable_is_degraded_success(self) -> None:
        # complete=false is SDK arithmetic (copies < target); a
        # 206-verified copy + known IPFS cid means retrievable, so the
        # upload succeeds degraded and may proceed to Arkiv sync.
        foc = verify_foc_upload_js_result(
            {
                "cid": "bafybeigtest",
                "pieceCid": PIECE,
                "complete": False,
                "targetCopies": 15,
                "copies": [
                    {"dataSetId": "1", "providerId": "2", "rangeCapable": True},
                    {"dataSetId": "2", "providerId": "9", "rangeCapable": True},
                ],
            }
        )
        assert foc.complete is False
        assert foc.degraded is True
        assert foc.ipfs_cid == "bafybeigtest"
        assert foc.range_capable_copy_count == 2

    def test_rejects_incomplete_without_range_capable_copy(self) -> None:
        with pytest.raises(FocUploadError, match="not retrievable"):
            verify_foc_upload_js_result(
                {
                    "cid": "bafybeigtest",
                    "pieceCid": PIECE,
                    "complete": False,
                    "targetCopies": 15,
                    "copies": [
                        {"dataSetId": "1", "providerId": "2", "rangeCapable": False},
                    ],
                }
            )

    def test_rejects_missing_ipfs_cid(self) -> None:
        with pytest.raises(FocUploadError, match="missing IPFS cid"):
            verify_foc_upload_js_result(
                {
                    "pieceCid": PIECE,
                    "complete": True,
                    "copies": [{"dataSetId": "1", "rangeCapable": True}],
                }
            )

    def test_rejects_empty_copies(self) -> None:
        with pytest.raises(FocUploadError, match="no copies"):
            verify_foc_upload_js_result(
                {
                    "pieceCid": PIECE,
                    "cid": "bafybeigtest", "complete": True,
                    "copies": [],
                }
            )

    def test_rejects_missing_piece_cid(self) -> None:
        with pytest.raises(FocUploadError, match="invalid pieceCid"):
            verify_foc_upload_js_result(
                {
                    "cid": "bafybeigtest",
                    "complete": True,
                    "copies": [{"dataSetId": "1"}],
                }
            )


def test_multi_source_counts_reported_and_derived():
    from haven_cli.services.foc_upload import verify_foc_upload_js_result

    copies = [
        {"providerId": "2", "dataSetId": "1", "rangeCapable": True},
        {"providerId": "9", "dataSetId": "2", "rangeCapable": False},
    ]
    base = {"cid": "bafybeigtest", "pieceCid": "bafkzcibexample", "complete": True, "copies": copies}
    derived = verify_foc_upload_js_result(base)
    assert derived.distinct_provider_count == 2
    assert derived.range_capable_copy_count == 1
    reported = verify_foc_upload_js_result(
        {**base, "distinctProviderCount": 2, "rangeCapableCopyCount": 2}
    )
    assert reported.range_capable_copy_count == 2


def test_replication_fields_reported():
    from haven_cli.services.foc_upload import verify_foc_upload_js_result

    result = verify_foc_upload_js_result({
        "cid": "bafybeigtest", "pieceCid": "bafkzcibexample", "complete": True,
        "copies": [{"providerId": "2", "dataSetId": "1", "rangeCapable": True}],
        "targetCopies": 15, "committedCopies": 12,
        "failedProviders": ["4", "5"], "degraded": True,
    })
    assert result.target_copies == 15
    assert result.committed_copies == 12
    assert result.failed_providers == ("4", "5")
    assert result.degraded is True


def test_failed_attempts_cause_surfaced_for_caller_classification():
    # synapse-sdk preserves failedAttempts[].cause so callers can separate
    # timeouts from other commit errors; wrapper serializes it as text.
    foc = verify_foc_upload_js_result({
        "cid": "bafy1", "pieceCid": PIECE, "complete": False, "targetCopies": 15,
        "copies": [{"dataSetId": "1", "providerId": "2", "rangeCapable": True}],
        "failedAttempts": [
            {"providerId": "4", "role": "secondary", "error": "Commit failed",
             "cause": "Error: timeout after 30s"},
            {"providerId": "5", "role": "secondary", "error": "Commit failed",
             "cause": "Error: connection refused"},
            {"providerId": "9", "role": "secondary", "error": "Commit failed"},
        ],
    })
    assert [a.get("providerId") for a in foc.failed_attempts] == ["4", "5", "9"]
    timeouts = [a for a in foc.failed_attempts if "timeout" in str(a.get("cause", ""))]
    assert [a["providerId"] for a in timeouts] == ["4"]
    assert foc.failed_attempts[2].get("cause") is None  # older SDK: no cause


def test_below_min_copies_is_degraded_not_failed():
    # Existing replication contract: >=1 proven copy is an accepted
    # thin seed; min_copies marks degradation, it is not a hard floor.
    foc = verify_foc_upload_js_result(
        {"cid": "bafy1", "pieceCid": PIECE, "complete": False,
         "targetCopies": 15,
         "copies": [{"dataSetId": "1", "providerId": "2", "rangeCapable": True}]},
        min_copies=5)
    assert foc.outcome == "degraded"


def test_outcome_proven_at_target():
    foc = verify_foc_upload_js_result(
        {"cid": "bafy1", "pieceCid": PIECE, "complete": True, "targetCopies": 2,
         "copies": [{"dataSetId": "1", "providerId": "2", "rangeCapable": True},
                    {"dataSetId": "2", "providerId": "9", "rangeCapable": True}]},
        min_copies=1)
    assert foc.outcome == "proven" and foc.degraded is False


def test_complete_commit_needs_no_range_probes():
    # Strongest signal: complete on-chain PDP commit. Flaky/absent HTTP
    # range probes must not veto it.
    foc = verify_foc_upload_js_result(
        {"cid": "bafy1", "pieceCid": PIECE, "complete": True, "targetCopies": 2,
         "rangeCapableCopyCount": 0,
         "copies": [{"dataSetId": "1", "providerId": "2", "rangeCapable": False},
                    {"dataSetId": "2", "providerId": "9", "rangeCapable": False}]},
        min_copies=1)
    assert foc.outcome == "proven" and foc.degraded is False
