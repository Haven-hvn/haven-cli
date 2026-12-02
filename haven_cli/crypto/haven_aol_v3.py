"""Haven-AOL v3 key management for FEE (FRC-0120) encryption.

This module owns only the key-management half of the stack:

  * VetKD derived public key fetch/cache and IBE wrapping
    (:func:`_ibe_encrypt_aes_key_v3`).
  * Epoch resolution with the threshold-zero collapse
    (:func:`_resolve_effective_epoch`); the epoch is recomputed per file,
    never snapshotted per session.
  * VetKey release fetch/cache and KEK recovery
    (:func:`_unwrap_aes_key_v3`), keyed by ``metadata.epoch`` — never
    ``current_epoch()`` — via :class:`GateKeyCache`.

Ciphertext (envelope + STREAM chunks, wrapped-CEK composition, range
decryption) lives in :mod:`haven_cli.crypto.fee`, Haven's only encryption
format. The key recovered here is the FEE epoch KEK: the gate's
``encryptedAesKey`` IBE-wraps the KEK, and each file's CEK is A256KW-wrapped
under that KEK inside its envelope.
"""

from __future__ import annotations

import base64
import logging

from haven_aol.v3 import compute_derivation_input_v3, current_epoch
from haven_aol.v4 import compute_derivation_input_v4
from haven_cli.crypto.gate_key_cache import (
    CachedVetKey,
    GateKeyCache,
)
from haven_cli.crypto.haven_aol_local import _vetkd_unwrap_aes_key
from haven_cli.services.haven_aol_icp import (
    DecryptionKeyResponse,
    get_vetkd_public_key_v3_b64,
    get_vetkd_public_key_v4_b64,
    request_decryption_key_v3,
    request_decryption_key_v4,
)

logger = logging.getLogger(__name__)


_cached_derived_public_key_v3: bytes | None = None


def _get_or_cache_derived_public_key_v3() -> bytes:
    """Return the cached v3 VetKD derived public key, fetching on first call."""
    global _cached_derived_public_key_v3
    if _cached_derived_public_key_v3 is not None:
        return _cached_derived_public_key_v3

    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for Haven-AOL v3 IBE encryption. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc

    verification_key_b64 = get_vetkd_public_key_v3_b64()
    verification_key_bytes = base64.b64decode(verification_key_b64)
    derived_public_key = vetkd_py.deserialize_derived_public_key(verification_key_bytes)
    _cached_derived_public_key_v3 = derived_public_key
    logger.debug("VetKD v3 derived public key cached (first fetch)")
    return derived_public_key


def _ibe_encrypt_aes_key_v3(aes_key: bytes, derivation_input: bytes) -> bytes:
    """IBE-wrap an AES key using the v3 derivation input and v3 derived public key."""
    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for Haven-AOL v3 IBE encryption. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc

    derived_public_key = _get_or_cache_derived_public_key_v3()
    return vetkd_py.ibe_encrypt(
        derived_public_key_bytes=derived_public_key,
        identity_bytes=derivation_input,
        plaintext=aes_key,
    )


def _resolve_effective_epoch(threshold: int, epoch: int | None) -> int:
    """v3 threshold-zero collapse + fresh-per-file wall-clock epoch."""
    if threshold < 0:
        raise ValueError("threshold must be >= 0")
    effective_epoch = 0 if threshold == 0 else (
        current_epoch() if epoch is None else int(epoch)
    )
    if effective_epoch < 0:
        raise ValueError("epoch must be >= 0")
    return effective_epoch


def _fetch_vetkey_v3(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
    cache: GateKeyCache,
) -> CachedVetKey:
    """Return a cached VetKey for ``(chain, token, threshold, epoch)``.

    On miss, calls ``request_decryption_key_v3`` and installs the result.
    Cache lookup is keyed by ``epoch`` exactly as passed in — typically
    from parsed metadata. This function MUST NOT call ``current_epoch()``.
    """
    key = GateKeyCache.make_key(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
    )
    cached = cache.get(key)
    if cached is not None:
        return cached

    logger.info(
        "haven-aol v3 cache miss; fetching VetKey chain=%s threshold=%d epoch=%d",
        chain, threshold, epoch,
    )
    response: DecryptionKeyResponse = request_decryption_key_v3(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
    )
    cached = CachedVetKey(
        encrypted_key=bytes(response.encrypted_key),
        verification_key=bytes(response.verification_key),
    )
    cache.put(key, cached)
    return cached


def _unwrap_aes_key_v3(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
    encrypted_aes_key_b64: str,
    cache: GateKeyCache,
) -> bytes:
    """Fetch (or cache-hit) the VetKey release, then IBE-decrypt the wrapped key."""
    derivation_input = compute_derivation_input_v3(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
    )
    bundle = _fetch_vetkey_v3(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
        cache=cache,
    )
    verification_key_b64 = base64.b64encode(bundle.verification_key).decode("ascii")
    return _vetkd_unwrap_aes_key(
        encrypted_canister_key=bundle.encrypted_key,
        verification_key_b64=verification_key_b64,
        derivation_input=derivation_input,
        encrypted_aes_key_b64=encrypted_aes_key_b64,
    )


_cached_derived_public_key_v4: bytes | None = None


def _get_or_cache_derived_public_key_v4() -> bytes:
    """Return the cached v4 VetKD derived public key (context ``accessol_v4``)."""
    global _cached_derived_public_key_v4
    if _cached_derived_public_key_v4 is not None:
        return _cached_derived_public_key_v4

    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for Haven-AOL v4 IBE encryption. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc

    verification_key_b64 = get_vetkd_public_key_v4_b64()
    verification_key_bytes = base64.b64decode(verification_key_b64)
    derived_public_key = vetkd_py.deserialize_derived_public_key(verification_key_bytes)
    _cached_derived_public_key_v4 = derived_public_key
    logger.debug("VetKD v4 derived public key cached (first fetch)")
    return derived_public_key


def _ibe_encrypt_aes_key_v4(aes_key: bytes, derivation_input: bytes) -> bytes:
    """IBE-wrap an AES key under the v4 derived public key."""
    try:
        import vetkd_py
    except ImportError as exc:
        raise RuntimeError(
            "vetkd_py package is required for Haven-AOL v4 IBE encryption. "
            "Install it from the vetkd_py/ directory: pip install ./vetkd_py"
        ) from exc

    derived_public_key = _get_or_cache_derived_public_key_v4()
    return vetkd_py.ibe_encrypt(
        derived_public_key_bytes=derived_public_key,
        identity_bytes=derivation_input,
        plaintext=aes_key,
    )


def _unwrap_aes_key_v4(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
    market_cap_target: int,
    oracle_address: str,
    encrypted_aes_key_b64: str,
    cache: GateKeyCache,
) -> bytes:
    """Fetch (or cache-hit) the v4 VetKey release, then IBE-decrypt the wrapped KEK."""
    effective_epoch = 0 if threshold == 0 else epoch
    derivation_input = compute_derivation_input_v4(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=effective_epoch,
        market_cap_target=market_cap_target,
    )
    key = GateKeyCache.make_key(
        chain=f"v4:{chain}:{market_cap_target}:{oracle_address.lower()}",
        token_address=token_address,
        threshold=threshold,
        epoch=effective_epoch,
    )
    bundle = cache.get(key)
    if bundle is None:
        logger.info(
            "haven-aol v4 cache miss; fetching VetKey chain=%s threshold=%d epoch=%d target=%d",
            chain, threshold, effective_epoch, market_cap_target,
        )
        response: DecryptionKeyResponse = request_decryption_key_v4(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=effective_epoch,
            market_cap_target=market_cap_target,
            oracle_address=oracle_address,
        )
        bundle = CachedVetKey(
            encrypted_key=bytes(response.encrypted_key),
            verification_key=bytes(response.verification_key),
        )
        cache.put(key, bundle)
    verification_key_b64 = base64.b64encode(bundle.verification_key).decode("ascii")
    return _vetkd_unwrap_aes_key(
        encrypted_canister_key=bundle.encrypted_key,
        verification_key_b64=verification_key_b64,
        derivation_input=derivation_input,
        encrypted_aes_key_b64=encrypted_aes_key_b64,
    )
