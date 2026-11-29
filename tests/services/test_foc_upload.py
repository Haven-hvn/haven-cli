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

    def test_rejects_incomplete_upload(self) -> None:
        with pytest.raises(FocUploadError, match="incomplete"):
            verify_foc_upload_js_result(
                {
                    "pieceCid": PIECE,
                    "complete": False,
                    "copies": [{"dataSetId": "1"}],
                }
            )

    def test_rejects_empty_copies(self) -> None:
        with pytest.raises(FocUploadError, match="no copies"):
            verify_foc_upload_js_result(
                {
                    "pieceCid": PIECE,
                    "complete": True,
                    "copies": [],
                }
            )

    def test_rejects_missing_piece_cid(self) -> None:
        with pytest.raises(FocUploadError, match="invalid pieceCid"):
            verify_foc_upload_js_result(
                {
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
    base = {"pieceCid": "bafkzcibexample", "complete": True, "copies": copies}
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
        "pieceCid": "bafkzcibexample", "complete": True,
        "copies": [{"providerId": "2", "dataSetId": "1", "rangeCapable": True}],
        "targetCopies": 15, "committedCopies": 12,
        "failedProviders": ["4", "5"], "degraded": True,
    })
    assert result.target_copies == 15
    assert result.committed_copies == 12
    assert result.failed_providers == ("4", "5")
    assert result.degraded is True
