"""Haven-AOL gate metadata — v3 (corpus-scoped) surface only.

Gate metadata is the key-management record for FEE ciphertexts: it names
the ``(chain, tokenAddress, threshold, epoch)`` VetKD bucket and carries
the IBE-wrapped epoch KEK in ``encryptedAesKey``. The ciphertext itself is
always FEE (FRC-0120); see :mod:`haven_cli.crypto.fee`.

Builder/parser/serializer are re-exported from the shared Python SDK
(:mod:`haven_aol.v3`) so haven-cli never owns a second copy of the
derivation / metadata logic.
"""

from __future__ import annotations

import json
from typing import Any

from haven_aol.v3 import (
    GATE_METADATA_VERSION_V3,
    build_gate_metadata_v3,
    gate_metadata_v3_to_json,
    parse_gate_metadata_v3,
)

#: Required keys for a v3 gate metadata record (mirrors the SDK builder).
REQUIRED_GATE_KEYS_V3 = frozenset(
    {"version", "cid", "chain", "tokenAddress", "threshold", "epoch", "encryptedAesKey"}
)


def merge_encrypt_result_gate(
    gate_partial: dict[str, Any],
    encrypted_aes_key_b64: str,
) -> dict[str, Any]:
    """Normalize an encrypt result's gate record with its wrapped KEK.

    FEE encryptors already produce a fully-populated v3 gate, so this is
    normally a normalizing passthrough; it exists so pipeline steps can
    swap in the epoch-cache wrapped KEK uniformly.
    """
    if not isinstance(gate_partial, dict) or gate_partial.get("version") != GATE_METADATA_VERSION_V3:
        raise ValueError("Expected a v3 gate metadata record")
    return build_gate_metadata_v3(
        cid=str(gate_partial["cid"]),
        chain=str(gate_partial["chain"]),
        token_address=str(gate_partial["tokenAddress"]),
        threshold=int(gate_partial.get("threshold", 1)),
        epoch=int(gate_partial["epoch"]),
        encrypted_aes_key_b64=encrypted_aes_key_b64,
    )


def is_gate_metadata_v3(data: Any) -> bool:
    """Return True if *data* is a valid gate v3 metadata object.

    Structural check only. Deep validation (chain enum, base64 shape,
    threshold-zero parity) lives in :func:`haven_aol.v3.parse_gate_metadata_v3`.
    """
    if not isinstance(data, dict):
        return False
    if isinstance(data.get("version"), bool):
        return False
    if data.get("version") != GATE_METADATA_VERSION_V3:
        return False
    return REQUIRED_GATE_KEYS_V3.issubset(data.keys())


def is_gate_metadata_any(data: Any) -> bool:
    """Return True if *data* is a valid gate metadata record (v3 only)."""
    return is_gate_metadata_v3(data)


def parse_gate_metadata(raw: Any) -> dict[str, Any] | None:
    """Parse gate metadata. Returns the v3 record dict, or ``None``.

    Only version-3 records are accepted; anything else returns ``None``.
    """
    if not raw:
        return None
    parsed: Any
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
    else:
        parsed = raw
    if not isinstance(parsed, dict):
        return None
    if isinstance(parsed.get("version"), bool):
        return None
    if parsed.get("version") != GATE_METADATA_VERSION_V3:
        return None
    return parse_gate_metadata_v3(parsed)


def gate_metadata_any_to_json(gate: dict[str, Any]) -> str:
    """Serialize a v3 gate metadata record to canonical JSON."""
    if not isinstance(gate, dict):
        raise ValueError("Invalid gate metadata: expected dict")
    return gate_metadata_v3_to_json(gate)


__all__ = [
    "REQUIRED_GATE_KEYS_V3",
    "is_gate_metadata_v3",
    "is_gate_metadata_any",
    "merge_encrypt_result_gate",
    "parse_gate_metadata",
    "gate_metadata_any_to_json",
    "GATE_METADATA_VERSION_V3",
    "build_gate_metadata_v3",
    "gate_metadata_v3_to_json",
    "parse_gate_metadata_v3",
]
