"""VetKD key-unwrap primitives shared by Haven's key management.

Ciphertext formats no longer live here: FEE (FRC-0120) in
:mod:`haven_cli.crypto.fee` is Haven's only encryption format. This module
keeps the pieces the FEE key composition reuses:

  * :func:`derivation_threshold_from_access_condition` — access-condition
    threshold mapping used by the pipeline.
  * :func:`_vetkd_unwrap_aes_key` — transport-unwrap + IBE-decrypt chain
    that recovers a wrapped key from a canister key release.
  * v1 (per-CID, ``gate_type=1``) KEK helpers — :func:`mint_cid_kek` and
    :func:`_unwrap_aes_key_v1` — for standalone 1:1 gating with no epoch.
    v3 (per-epoch, ``gate_type=3``) KEK helpers live in
    :mod:`haven_cli.crypto.haven_aol_v3`.
"""

from __future__ import annotations

import base64
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def derivation_threshold_from_access_condition(
    gate_condition: dict[str, Any],
) -> int:
    """Map on-chain ``returnValueTest.value`` to the VetKD derivation threshold.

    On-chain conditions may use value ``"0"`` (e.g. ``balanceOf > 0`` for NFT
    gating). The Haven-AOL canister rejects ``threshold=0`` in
    ``requestDecryptionKey``, so the derivation input always uses
    ``threshold >= 1`` while the stored access-condition value is unchanged.
    """
    threshold_raw = gate_condition.get("returnValueTest", {}).get("value", "1")
    try:
        threshold = int(str(threshold_raw))
    except (ValueError, TypeError):
        threshold = 1
    return max(1, threshold)


def _load_transport_secret_key() -> bytearray:
    """Load and validate the transport secret key from environment.

    Returns the key as a mutable bytearray so callers can zero it after use.
    CPython does not guarantee immediate collection of ``bytes`` objects, so
    using ``bytearray`` + explicit zeroing provides best-effort protection
    against memory-residue attacks.

    Returns:
        Mutable bytearray containing the transport secret key (32 bytes).

    Raises:
        RuntimeError: If env var is missing or invalid.
    """
    secret_b64 = os.environ.get("HAVEN_AOL_TRANSPORT_SECRET_KEY_B64", "").strip()
    if not secret_b64:
        raise RuntimeError(
            "HAVEN_AOL_TRANSPORT_SECRET_KEY_B64 is required for decryption. "
            "Generate a transport keypair with vetkd_py and set both "
            "HAVEN_AOL_TRANSPORT_SECRET_KEY_B64 and HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64."
        )
    try:
        return bytearray(base64.b64decode(secret_b64))
    except Exception as exc:
        raise RuntimeError(
            "HAVEN_AOL_TRANSPORT_SECRET_KEY_B64 is not valid base64"
        ) from exc


def _validate_transport_keypair_consistency() -> None:
    """Validate that transport public key matches secret key (if both set).

    Raises:
        RuntimeError: If keys are inconsistent.
    """
    secret_b64 = os.environ.get("HAVEN_AOL_TRANSPORT_SECRET_KEY_B64", "").strip()
    public_b64 = os.environ.get("HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64", "").strip()
    if not secret_b64 or not public_b64:
        return  # Validation will fail elsewhere if needed

    try:
        import vetkd_py
    except ImportError:
        return  # Can't validate without vetkd_py; will fail later at use
    if not hasattr(vetkd_py, "transport_public_key_from_secret"):
        return  # Namespace dir on sys.path without compiled native extension

    secret_bytes = base64.b64decode(secret_b64)
    public_bytes = base64.b64decode(public_b64)
    derived_public = vetkd_py.transport_public_key_from_secret(secret_bytes)
    if derived_public != public_bytes:
        raise RuntimeError(
            "HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64 does not match "
            "HAVEN_AOL_TRANSPORT_SECRET_KEY_B64. The keypair is inconsistent. "
            "Regenerate with vetkd_py.generate_transport_secret_key() and "
            "vetkd_py.transport_public_key_from_secret()."
        )


def _vetkd_unwrap_aes_key(
    encrypted_canister_key: bytes,
    verification_key_b64: str,
    derivation_input: bytes,
    encrypted_aes_key_b64: str,
) -> bytes:
    """Perform full VetKD unwrap chain to recover the AES key.

    Chain: EncryptedVetKey -> VetKey -> IBE decrypt -> AES key

    Args:
        encrypted_canister_key: Raw bytes from requestDecryptionKey canister call.
        verification_key_b64: Base64-encoded DerivedPublicKey from getVetKDPublicKey.
        derivation_input: 32-byte SHA-256 derivation hash.
        encrypted_aes_key_b64: Base64-encoded IBE ciphertext of the AES key.

    Returns:
        32-byte AES key.

    Raises:
        RuntimeError: On any cryptographic failure (fail-closed).
    """
    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for VetKD transport-key unwrapping. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc
    if not hasattr(vetkd_py, "unwrap_and_derive"):
        raise RuntimeError(
            "vetkd_py native extension is not built/installed. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        )

    transport_secret_key = _load_transport_secret_key()
    _validate_transport_keypair_consistency()

    verification_key_bytes = base64.b64decode(verification_key_b64)
    ibe_ciphertext_bytes = base64.b64decode(encrypted_aes_key_b64)

    try:
        aes_key = vetkd_py.unwrap_and_derive(
            encrypted_key_bytes=encrypted_canister_key,
            transport_secret_key_bytes=bytes(transport_secret_key),
            verification_key_bytes=verification_key_bytes,
            derivation_input=derivation_input,
            ibe_ciphertext_bytes=ibe_ciphertext_bytes,
        )
    except ValueError as exc:
        raise RuntimeError(
            f"VetKD unwrap failed (fail-closed): {exc}"
        ) from exc
    finally:
        # Best-effort zeroing of transport secret key in Python memory
        for i in range(len(transport_secret_key)):
            transport_secret_key[i] = 0

    if len(aes_key) != 32:
        raise RuntimeError(
            f"VetKD unwrap produced {len(aes_key)}-byte key, expected 32. "
            "This indicates a protocol mismatch."
        )

    return bytes(aes_key)


_cached_derived_public_key_v1: bytes | None = None


def compute_derivation_input_v1(
    *, chain: str, token_address: str, threshold: int, cid: str
) -> bytes:
    """Compute the v1 (per-CID) derivation input.

    Format: ``SHA-256("accessol:{chain}:{tokenAddress}:{threshold}:{cid}")``.
    Validates inputs identically to ``haven_aol.core.compute_derivation_input``
    without importing the native ``haven_aol_vetkeys`` extension.
    """
    import hashlib
    import re

    from haven_aol.v3 import VALID_CHAINS

    if chain not in VALID_CHAINS:
        raise ValueError(f"Invalid chain: {chain!r}")
    if not isinstance(token_address, str) or not re.match(r"^0x[0-9a-fA-F]{40}$", token_address):
        raise ValueError(f"Invalid token address: {token_address!r}")
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0:
        raise ValueError(f"Threshold must be a non-negative integer, got {threshold!r}")
    if not isinstance(cid, str) or not cid:
        raise ValueError("CID must be a non-empty string")
    preimage = f"accessol:{chain}:{token_address}:{threshold}:{cid}"
    return hashlib.sha256(preimage.encode("utf-8")).digest()


def _get_or_cache_derived_public_key_v1() -> bytes:
    """Return the cached v1 VetKD derived public key (context ``accessol_v1``)."""
    global _cached_derived_public_key_v1
    if _cached_derived_public_key_v1 is not None:
        return _cached_derived_public_key_v1
    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for Haven-AOL v1 IBE encryption. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc
    from haven_cli.services.haven_aol_icp import get_vetkd_public_key_b64

    verification_key_b64 = get_vetkd_public_key_b64()
    verification_key_bytes = base64.b64decode(verification_key_b64)
    derived_public_key = vetkd_py.deserialize_derived_public_key(
        verification_key_bytes
    )
    _cached_derived_public_key_v1 = derived_public_key
    logger.debug("VetKD v1 derived public key cached (first fetch)")
    return derived_public_key


def _ibe_encrypt_aes_key_v1(aes_key: bytes, derivation_input: bytes) -> bytes:
    """IBE-wrap an AES key under the v1 derived public key."""
    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for Haven-AOL v1 IBE encryption. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc
    derived_public_key = _get_or_cache_derived_public_key_v1()
    return vetkd_py.ibe_encrypt(
        derived_public_key_bytes=derived_public_key,
        identity_bytes=derivation_input,
        plaintext=aes_key,
    )


def mint_cid_kek(
    *, chain: str, token_address: str, threshold: int, cid: str
) -> tuple[bytes, str]:
    """Mint a fresh per-CID (gate mode 1) KEK and IBE-wrap it under v1."""
    kek = os.urandom(32)
    derivation_input = compute_derivation_input_v1(
        chain=chain, token_address=token_address, threshold=threshold, cid=cid
    )
    wrapped = _ibe_encrypt_aes_key_v1(kek, derivation_input)
    return kek, base64.b64encode(wrapped).decode("ascii")


def _unwrap_aes_key_v1(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    cid: str,
    encrypted_aes_key_b64: str,
) -> bytes:
    """Recover a per-CID (gate mode 1) KEK via one ``requestDecryptionKey``.

    No cache: each CID is its own VetKD bucket, so a release cannot be
    shared across files (unlike the per-epoch v3 cache).
    """
    from haven_cli.services.haven_aol_icp import request_decryption_key

    derivation_input = compute_derivation_input_v1(
        chain=chain, token_address=token_address, threshold=threshold, cid=cid
    )
    response = request_decryption_key(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        cid=cid,
    )
    verification_key_b64 = base64.b64encode(
        bytes(response.verification_key)
    ).decode("ascii")
    return _vetkd_unwrap_aes_key(
        encrypted_canister_key=bytes(response.encrypted_key),
        verification_key_b64=verification_key_b64,
        derivation_input=derivation_input,
        encrypted_aes_key_b64=encrypted_aes_key_b64,
    )


__all__ = [
    "derivation_threshold_from_access_condition",
    "compute_derivation_input_v1",
    "mint_cid_kek",
]
