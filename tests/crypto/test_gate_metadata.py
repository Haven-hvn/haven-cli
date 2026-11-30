"""Gate metadata tests — modes 1 (per-CID) + 3 (per-epoch).

Both modes share the FEE wire format; only the KEK derivation and the
gate record differ. ``1`` is the standalone 1:1 mode (no epoch),
``3`` is the per-epoch rotation mode.
"""

from __future__ import annotations

import pytest

from haven_cli.crypto.gate_metadata import (
    GATE_METADATA_VERSION,
    GATE_METADATA_VERSION_V3,
    build_gate_metadata,
    build_gate_metadata_v3,
    gate_metadata_any_to_json,
    gate_metadata_to_json,
    is_gate_metadata,
    is_gate_metadata_any,
    is_gate_metadata_v3,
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


def _v1_gate(**overrides):
    gate = build_gate_metadata(
        cid="bafyOld", chain=CHAIN, token_address=TOKEN, threshold=1,
        encrypted_aes_key_b64=KEY_B64,
    )
    gate.update(overrides)
    return gate


def test_build_and_parse_round_trip() -> None:
    gate = _v3_gate()
    assert gate["version"] == GATE_METADATA_VERSION_V3
    assert parse_gate_metadata(gate) == gate
    assert parse_gate_metadata(gate_metadata_any_to_json(gate))["epoch"] == 7
    assert is_gate_metadata_any(gate)
    assert is_gate_metadata_v3(gate)


def test_v1_build_and_parse_round_trip() -> None:
    gate = _v1_gate()
    assert gate["version"] == GATE_METADATA_VERSION
    assert gate["threshold"] == "1"
    assert "epoch" not in gate
    assert parse_gate_metadata(gate) == gate
    assert parse_gate_metadata(gate_metadata_any_to_json(gate)) == gate
    assert parse_gate_metadata(gate_metadata_to_json(gate)) == gate
    assert is_gate_metadata(gate)
    assert is_gate_metadata_any(gate)
    assert not is_gate_metadata_v3(gate)


def test_parse_accepts_both_modes() -> None:
    assert parse_gate_metadata(_v1_gate()) is not None
    assert parse_gate_metadata(_v3_gate()) is not None
    assert is_gate_metadata_any(_v1_gate())
    assert is_gate_metadata_any(_v3_gate())
    assert parse_gate_metadata_v3(_v1_gate()) is None
    assert parse_gate_metadata({"version": True}) is None
    assert parse_gate_metadata("not json") is None
    assert parse_gate_metadata({"version": 2}) is None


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


def test_merge_dispatches_on_version() -> None:
    merged_v1 = merge_encrypt_result_gate(_v1_gate(), KEY_B64)
    assert merged_v1["version"] == GATE_METADATA_VERSION
    assert "epoch" not in merged_v1
    merged_v3 = merge_encrypt_result_gate(_v3_gate(), KEY_B64)
    assert merged_v3["version"] == GATE_METADATA_VERSION_V3
    assert merged_v3["encryptedAesKey"] == KEY_B64
