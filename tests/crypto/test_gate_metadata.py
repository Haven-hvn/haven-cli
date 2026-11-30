"""Gate metadata tests — v3-only surface.

Gate metadata is the key-management record for FEE ciphertexts. Only
version-3 records exist; the parser rejects everything else.
"""

from __future__ import annotations

import pytest

from haven_cli.crypto.gate_metadata import (
    GATE_METADATA_VERSION_V3,
    build_gate_metadata_v3,
    gate_metadata_any_to_json,
    is_gate_metadata_any,
    merge_encrypt_result_gate,
    parse_gate_metadata,
    parse_gate_metadata_v3,
)

CHAIN = "EthMainnet"
TOKEN = "0x" + "ab" * 20
KEY_B64 = "QUJDZA=="  # "ABCD"


def _v3_gate(**overrides):
    gate = build_gate_metadata_v3(
        cid="bafyTest", chain=CHAIN, token_address=TOKEN, threshold=1,
        epoch=7, encrypted_aes_key_b64=KEY_B64,
    )
    gate.update(overrides)
    return gate


def test_build_and_parse_round_trip() -> None:
    gate = _v3_gate()
    assert gate["version"] == GATE_METADATA_VERSION_V3
    assert parse_gate_metadata(gate) == gate
    assert parse_gate_metadata(gate_metadata_any_to_json(gate))["epoch"] == 7
    assert is_gate_metadata_any(gate)


def test_parse_rejects_non_v3() -> None:
    legacy = {
        "version": 1, "cid": "bafyOld", "chain": CHAIN, "tokenAddress": TOKEN,
        "threshold": "1", "encryptedAesKey": KEY_B64,
    }
    assert parse_gate_metadata(legacy) is None
    assert not is_gate_metadata_any(legacy)
    assert parse_gate_metadata_v3(legacy) is None
    assert parse_gate_metadata({"version": True}) is None
    assert parse_gate_metadata("not json") is None


def test_threshold_zero_requires_epoch_zero() -> None:
    with pytest.raises(ValueError):
        build_gate_metadata_v3(
            cid="bafyTest", chain=CHAIN, token_address=TOKEN, threshold=0,
            epoch=3, encrypted_aes_key_b64=KEY_B64,
        )
    gate = build_gate_metadata_v3(
        cid="bafyTest", chain=CHAIN, token_address=TOKEN, threshold=0,
        epoch=0, encrypted_aes_key_b64=KEY_B64,
    )
    assert parse_gate_metadata(gate)["epoch"] == 0


def test_merge_rejects_non_v3() -> None:
    with pytest.raises(ValueError):
        merge_encrypt_result_gate({"version": 1, "cid": "x"}, KEY_B64)
    merged = merge_encrypt_result_gate(_v3_gate(), KEY_B64)
    assert merged["encryptedAesKey"] == KEY_B64
