"""Filecoin Encryption Envelope (FEE, FRC-0120) — Haven's only ciphertext format.

Implements FEE scheme 2 (chunked AES-256-GCM with the STREAM construction,
COSE alg ``-65793``) as specified in ``FRCs/frc-0120.md`` and wire-compatible
with ``filecoin-project/go-fee`` (see ``tests/crypto/fixtures/fee-vectors``).

Wire format: ``blob = COSE envelope (CBOR, tag 96) || STREAM ciphertext``.

Key management is composed at the wrapped-CEK boundary (HavenCTO, FIPs
Discussion #1253): the VetKD KEK wraps every file's fresh random CEK with
A256KW (recipient alg ``-5``) inside the envelope (FRC-0120 CEK requirements).

Two gating modes share the identical FEE wire format and differ only in
the KEK derivation and gate metadata:

  * Gate mode ``1`` (1:1 per-CID): KEK bound to a single CID
    (``accessol:{chain}:{token}:{threshold}:{cid}``, context ``accessol_v1``);
    the gate carries no ``epoch``.
  * Gate mode ``3`` (per-epoch): KEK bound to ``(chain, token, threshold,
    epoch)``; one VetKD key release per epoch bucket unwraps any number of
    files in that epoch.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import cbor2
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.keywrap import aes_key_unwrap, aes_key_wrap

from haven_aol.v3 import (
    GATE_METADATA_VERSION_V3,
    build_gate_metadata_v3,
    compute_derivation_input_v3,
)
from haven_cli.crypto.gate_metadata import GATE_METADATA_VERSION
from haven_cli.crypto.gate_key_cache import GateKeyCache, gate_key_cache as _default_cache
from haven_cli.crypto.haven_aol_local import (
    _unwrap_aes_key_v1,
    compute_derivation_input_v1,
    mint_cid_kek,
)
from haven_cli.crypto.haven_aol_v3 import (
    _ibe_encrypt_aes_key_v3,
    _resolve_effective_epoch,
    _unwrap_aes_key_v3,
)

logger = logging.getLogger(__name__)

ALG_STREAM = -65793
ALG_A256KW = -5
TYP_FEE = "application/vnd.filecoin-encryption+cose"
DEFAULT_CHUNK_SIZE = 262_144
MIN_CHUNK_SIZE = 4_096
MAX_CHUNK_SIZE = 16_777_216
TAG_LEN = 16
_LABEL_ALG = 1
_LABEL_CRIT = 2
_LABEL_CTY = 3
_LABEL_KID = 4
_LABEL_IV = 5
_LABEL_PARTIAL_IV = 6
_LABEL_TYP = 16
_LABEL_CHUNK_SIZE = -1
_LABEL_PLAINTEXT_LENGTH = -65789
_LABEL_APP_METADATA = -65792
# FEE content parameters that MUST NOT appear in the unprotected header.
# NOTE: ``kid`` (4) and ``cty`` (3) are NOT FEE content parameters per
# FRC-0120: recipients carry ``kid`` and producers may carry content-level
# ``cty``/``kid``. Rejecting them here breaks interop with other producers.
_FEE_CONTENT_LABELS = frozenset(
    {_LABEL_ALG, _LABEL_IV, _LABEL_TYP,
     _LABEL_CHUNK_SIZE, _LABEL_PLAINTEXT_LENGTH, _LABEL_APP_METADATA,
     _LABEL_CRIT, _LABEL_PARTIAL_IV}
)
#: Labels understood by this implementation (for ``crit`` validation).
_UNDERSTOOD_LABELS = frozenset(
    {_LABEL_ALG, _LABEL_TYP, _LABEL_IV, _LABEL_CHUNK_SIZE,
     _LABEL_PLAINTEXT_LENGTH, _LABEL_APP_METADATA,
     _LABEL_CRIT, _LABEL_PARTIAL_IV}
)
#: Bounds to avoid unbounded allocation on hostile input.
_MAX_ENVELOPE_BYTES = 1024 * 1024
_MAX_RECIPIENTS = 16
#: Gate modes (``gate_type`` on Arkiv; ``gate["version"]`` numerically).
GATE_MODE_PER_CID = 1
GATE_MODE_PER_EPOCH = 3


def _normalize_gate_mode(gate_mode: int | None, epoch: int | None = None) -> int:
    """Normalize a gate mode to ``1`` or ``3``."""
    if gate_mode is None:
        return GATE_MODE_PER_EPOCH
    if isinstance(gate_mode, bool) or int(gate_mode) not in (1, 3):
        raise ValueError(f"Unsupported gate mode {gate_mode!r}: expected 1 or 3")
    return int(gate_mode)


def _validate_chunk_size(chunk_size: int) -> int:
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int):
        raise ValueError("chunk_size must be an int")
    if not MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE:
        raise ValueError(
            f"chunk_size must be {MIN_CHUNK_SIZE}..{MAX_CHUNK_SIZE}, got {chunk_size}"
        )
    return chunk_size


def _fresh_cek() -> bytes:
    while True:
        cek = os.urandom(32)
        if cek != b"\x00" * 32:
            return cek


def _kid_for_gate(
    *, chain: str, token_address: str, threshold: int,
    epoch: int | None = None, cid: str | None = None,
    gate_mode: int = GATE_MODE_PER_EPOCH,
) -> bytes:
    """Derive the recipient ``kid`` for a gate mode.

    Mode ``3`` hashes the per-epoch derivation input; mode ``1`` hashes the
    per-CID derivation input. The envelope stays identical either way.
    """
    gate_mode = _normalize_gate_mode(gate_mode)
    if gate_mode == GATE_MODE_PER_CID:
        if not cid:
            raise ValueError("kid for gate mode 1 requires cid")
        derivation = compute_derivation_input_v1(
            chain=chain, token_address=token_address,
            threshold=threshold, cid=cid,
        )
    else:
        if epoch is None:
            raise ValueError("kid for gate mode 3 requires epoch")
        derivation = compute_derivation_input_v3(
            chain=chain, token_address=token_address,
            threshold=threshold, epoch=epoch,
        )
    return hashlib.sha256(b"haven-fee-kid:" + derivation).digest()[:16]


def _encode_envelope(
    *, base_nonce: bytes, chunk_size: int, plaintext_length: int,
    wrapped_cek: bytes, kid: bytes,
) -> tuple[bytes, bytes]:
    """Return ``(envelope_bytes, aad)`` for a tag-96 FEE envelope."""
    protected_map = {
        _LABEL_ALG: ALG_STREAM,
        _LABEL_TYP: TYP_FEE,
        _LABEL_IV: base_nonce,
        _LABEL_CHUNK_SIZE: chunk_size,
        _LABEL_PLAINTEXT_LENGTH: plaintext_length,
    }
    protected_bytes = cbor2.dumps(protected_map)
    recipient = [b"", {_LABEL_ALG: ALG_A256KW, _LABEL_KID: kid}, wrapped_cek]
    envelope = cbor2.dumps(cbor2.CBORTag(96, [protected_bytes, {}, None, [recipient]]))
    aad = cbor2.dumps(["Encrypt", protected_bytes, b""])
    return envelope, aad


@dataclass(frozen=True)
class FeeEnvelope:
    envelope_length: int
    chunk_size: int
    base_nonce: bytes
    plaintext_length: int | None
    aad: bytes
    recipients: tuple[tuple[bytes | None, bytes], ...]  # (kid, wrapped_cek)

    def unwrap_cek(self, kek: bytes, kid: bytes | None = None) -> bytes:
        """Unwrap the CEK with an A256KW KEK.

        Tries the ``kid``-matched recipient first (when ``kid`` is given),
        then every other recipient. Malformed recipients are skipped so one
        bad entry cannot block a later valid one.
        """
        if len(kek) != 32:
            raise ValueError("KEK must be 32 bytes")
        ordered = sorted(
            self.recipients,
            key=lambda item: (item[0] != kid) if kid is not None else False,
        )
        last_exc: Exception | None = None
        for _kid, wrapped in ordered:
            if not isinstance(wrapped, (bytes, bytearray)) or len(wrapped) != 40:
                continue
            try:
                cek = aes_key_unwrap(kek, bytes(wrapped))
            except Exception as exc:  # wrong KEK for this recipient
                last_exc = exc
                continue
            if len(cek) != 32 or cek == b"\x00" * 32:
                last_exc = ValueError("Unwrapped CEK is invalid")
                continue
            return cek
        raise RuntimeError("No A256KW recipient could be unwrapped with this KEK") from last_exc


def _parse_protected_strict(protected_b: bytes) -> dict[Any, Any]:
    """Decode the protected header with FRC-0120 MUST checks.

    Enforces: exactly one map, no trailing bytes, no duplicate keys.
    """
    fp = io.BytesIO(protected_b)
    first = fp.read(1)
    if not first:
        raise ValueError("Invalid protected header CBOR: empty")
    major = first[0] >> 5
    if major != 5:
        raise ValueError("Protected header must be a map")
    # Map length (definite or indefinite).
    ai = first[0] & 0x1F
    indefinite = ai == 31
    if not indefinite:
        if ai < 24:
            map_len: int | None = ai
        elif ai == 24:
            data = fp.read(1)
            if len(data) != 1:
                raise ValueError("Invalid protected header CBOR: truncated")
            map_len = data[0]
        elif ai == 25:
            data = fp.read(2)
            if len(data) != 2:
                raise ValueError("Invalid protected header CBOR: truncated")
            map_len = struct.unpack(">H", data)[0]
        elif ai == 26:
            data = fp.read(4)
            if len(data) != 4:
                raise ValueError("Invalid protected header CBOR: truncated")
            map_len = struct.unpack(">I", data)[0]
        else:
            raise ValueError("Invalid protected header map length")
    else:
        map_len = None
    seen: set[Any] = set()
    result: dict[Any, Any] = {}
    count = 0
    decoder = cbor2.CBORDecoder(fp)
    while True:
        if indefinite:
            pos0 = fp.tell()
            nxt = fp.read(1)
            if nxt == b"\xff":
                break
            fp.seek(pos0)
        if map_len is not None and count >= map_len:
            break
        pos = fp.tell()
        try:
            key = decoder.decode()
        except Exception as exc:
            raise ValueError(f"Invalid protected header CBOR: {exc}") from exc
        try:
            value = decoder.decode()
        except Exception as exc:
            raise ValueError(f"Invalid protected header CBOR: {exc}") from exc
        # Hashability guard: unhashable keys cannot be COSE ints anyway.
        try:
            duplicate = key in seen
        except TypeError:
            raise ValueError("Protected header map key must be hashable")
        if duplicate:
            raise ValueError(f"Duplicate protected header key: {key!r}")
        try:
            seen.add(key)
        except TypeError:
            raise ValueError("Protected header map key must be hashable")
        result[key] = value
        count += 1
        # Safety bound before allocating more.
        if len(result) > 32:
            raise ValueError("Protected header has too many entries")
        _ = pos
    if fp.tell() != len(protected_b):
        raise ValueError("Protected header has trailing bytes")
    return result


def parse_envelope(prefix: bytes) -> FeeEnvelope:
    """Parse and validate a FEE envelope from a blob prefix.

    ``prefix`` may contain trailing ciphertext bytes; only the first CBOR
    item is consumed. Raises ``ValueError`` on any FRC-0120 violation.
    """
    if len(prefix) > _MAX_ENVELOPE_BYTES + MAX_CHUNK_SIZE + TAG_LEN:
        # Fast bound: a prefix larger than envelope cap + one chunk cannot
        # be a minimal envelope probe; the caller should pass a bounded
        # prefix (see :func:`_read_envelope`). Full blobs are still
        # accepted — only the first CBOR item is decoded.
        pass
    fp = io.BytesIO(prefix)
    try:
        tagged = cbor2.CBORDecoder(fp).decode()
    except Exception as exc:
        raise ValueError(f"Invalid FEE envelope CBOR: {exc}") from exc
    envelope_length = fp.tell()
    if envelope_length > _MAX_ENVELOPE_BYTES:
        raise ValueError("FEE envelope exceeds 1 MiB")
    if not isinstance(tagged, cbor2.CBORTag) or tagged.tag not in (16, 96):
        raise ValueError("Not a FEE envelope (expected CBOR tag 16 or 96)")
    value = list(tagged.value)
    if tagged.tag == 96:
        if len(value) != 4:
            raise ValueError("COSE_Encrypt must have 4 elements")
        protected_b, unprotected, ciphertext_field, recipients_raw = value
        context = "Encrypt"
    else:
        if len(value) != 3:
            raise ValueError("COSE_Encrypt0 must have 3 elements")
        protected_b, unprotected, ciphertext_field = value
        recipients_raw = []
        context = "Encrypt0"
    if ciphertext_field is not None:
        raise ValueError("FEE requires detached payload (ciphertext must be nil)")
    if not isinstance(protected_b, (bytes, bytearray)) or not protected_b:
        raise ValueError("Missing protected header")
    protected_b = bytes(protected_b)
    if len(protected_b) > _MAX_ENVELOPE_BYTES:
        raise ValueError("Protected header exceeds 1 MiB")
    try:
        protected = _parse_protected_strict(protected_b)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Invalid protected header CBOR: {exc}") from exc
    if not isinstance(unprotected, Mapping):
        raise ValueError("Unprotected header must be a map")
    if _LABEL_PARTIAL_IV in protected or _LABEL_PARTIAL_IV in unprotected:
        raise ValueError("Partial IV (label 6) is forbidden in FEE headers")
    leaked = _FEE_CONTENT_LABELS.intersection(unprotected.keys())
    if leaked:
        raise ValueError(f"FEE content parameters in unprotected header: {sorted(leaked)}")
    # ``crit`` (label 2) MUST list only understood labels.
    crit = protected.get(_LABEL_CRIT)
    if crit is not None:
        if not isinstance(crit, (list, tuple)) or not all(
            isinstance(label, int) and not isinstance(label, bool) for label in crit
        ):
            raise ValueError("Invalid crit header: must be a list of int labels")
        for label in crit:
            if label not in _UNDERSTOOD_LABELS:
                raise ValueError(f"Unrecognized crit label: {label!r}")
    if protected.get(_LABEL_ALG) != ALG_STREAM:
        raise ValueError(f"Unsupported FEE alg: {protected.get(_LABEL_ALG)!r}")
    if protected.get(_LABEL_TYP) != TYP_FEE:
        raise ValueError(f"Unsupported FEE typ: {protected.get(_LABEL_TYP)!r}")
    base_nonce = protected.get(_LABEL_IV)
    if not isinstance(base_nonce, (bytes, bytearray)) or len(base_nonce) != 7:
        raise ValueError("Scheme 2 requires a 7-byte base nonce in protected iv")
    if _LABEL_CHUNK_SIZE not in protected:
        raise ValueError("Scheme 2 requires chunk_size in protected header")
    chunk_size = _validate_chunk_size(protected[_LABEL_CHUNK_SIZE])
    plaintext_length = protected.get(_LABEL_PLAINTEXT_LENGTH)
    if plaintext_length is not None:
        if isinstance(plaintext_length, bool) or not isinstance(plaintext_length, int) \
                or plaintext_length < 0:
            raise ValueError("Invalid plaintext_length in protected header")
    app_metadata = protected.get(_LABEL_APP_METADATA)
    if app_metadata is not None:
        if not isinstance(app_metadata, Mapping) or not all(
            isinstance(k, str) for k in app_metadata
        ):
            raise ValueError("app_metadata must be a string-keyed map")

    if tagged.tag == 96:
        if not isinstance(recipients_raw, (list, tuple)) or len(recipients_raw) == 0:
            raise ValueError("Tag 96 requires a non-empty recipients array")
        if len(recipients_raw) > _MAX_RECIPIENTS:
            raise ValueError("Too many recipients")
    recipients: list[tuple[bytes | None, bytes]] = []
    for raw in recipients_raw:
        try:
            r_protected, r_unprotected, r_ciphertext = list(raw)
        except Exception as exc:
            raise ValueError(f"Invalid recipient structure: {exc}") from exc
        alg = None
        kid = None
        if r_protected not in (None, b""):
            # Non-empty recipient protected header: only A256KW recipients
            # are understood. If the protected header carries A256KW
            # (e.g. ``{1: -5}``) it violates FRC-0120 (MUST be h'').
            # Other algs (e.g. ECDH-ES) are skipped, not rejected, so
            # multi-recipient envelopes from other producers still parse.
            if not isinstance(r_protected, (bytes, bytearray)):
                raise ValueError("Invalid recipient protected header")
            try:
                r_prot_map = cbor2.loads(bytes(r_protected))
            except Exception as exc:
                raise ValueError(f"Invalid recipient protected header CBOR: {exc}") from exc
            if isinstance(r_prot_map, Mapping) and r_prot_map.get(_LABEL_ALG) == ALG_A256KW:
                raise ValueError("Recipient protected header must be h''")
            continue
        if isinstance(r_unprotected, Mapping):
            try:
                alg = r_unprotected.get(_LABEL_ALG, alg)
            except Exception as exc:
                raise ValueError(f"Invalid recipient unprotected header: {exc}") from exc
            try:
                kid = r_unprotected.get(_LABEL_KID, kid)
            except Exception as exc:
                raise ValueError(f"Invalid recipient unprotected header: {exc}") from exc
            if _LABEL_PARTIAL_IV in r_unprotected:
                raise ValueError("Partial IV (label 6) is forbidden in recipients")
        elif r_unprotected not in (None, {}, []):
            raise ValueError("Invalid recipient unprotected header")
        if alg != ALG_A256KW:
            continue
        if r_ciphertext is None:
            raise ValueError("Malformed recipient: missing ciphertext")
        try:
            wrapped = bytes(r_ciphertext)
        except Exception as exc:
            raise ValueError(f"Malformed recipient ciphertext: {exc}") from exc
        recipients.append(
            (bytes(kid) if isinstance(kid, (bytes, bytearray)) else None, wrapped)
        )
    if tagged.tag == 96 and not recipients:
        raise ValueError("No A256KW recipient found")
    aad = cbor2.dumps([context, protected_b, b""])
    return FeeEnvelope(
        envelope_length=envelope_length,
        chunk_size=chunk_size,
        base_nonce=bytes(base_nonce),
        plaintext_length=plaintext_length,
        aad=aad,
        recipients=tuple(recipients),
    )


def is_fee_blob(prefix: bytes) -> bool:
    """True if ``prefix`` starts with a parseable FEE envelope."""
    try:
        parse_envelope(prefix)
        return True
    except Exception:
        return False


def _chunk_nonce(base_nonce: bytes, index: int, *, last: bool) -> bytes:
    return base_nonce + struct.pack(">I", index) + (b"\x01" if last else b"\x00")


def _chunk_count(plaintext_size: int, chunk_size: int) -> int:
    return max(1, -(-plaintext_size // chunk_size))


def _layout(ciphertext_length: int, chunk_size: int) -> tuple[int, int]:
    """Return ``(chunk_count, last_chunk_ciphertext_length)`` per FRC-0120."""
    if ciphertext_length < TAG_LEN:
        raise ValueError("Ciphertext too short (minimum one 16-byte tag)")
    stride = chunk_size + TAG_LEN
    chunk_count = -(-ciphertext_length // stride)
    if not 1 <= chunk_count <= 2**32 - 1:
        raise ValueError("Chunk count out of range")
    last_len = ciphertext_length - (chunk_count - 1) * stride
    if last_len < TAG_LEN:
        raise ValueError("Final chunk shorter than its authentication tag")
    if last_len == TAG_LEN and chunk_count != 1:
        raise ValueError("Trailing empty chunk after full chunks is not a valid encoding")
    return chunk_count, last_len


def _check_plaintext_length(env: FeeEnvelope, ciphertext_length: int) -> int:
    chunk_count, _ = _layout(ciphertext_length, env.chunk_size)
    plaintext_size = ciphertext_length - TAG_LEN * chunk_count
    if env.plaintext_length is not None:
        expected_chunks = _chunk_count(env.plaintext_length, env.chunk_size)
        expected_ct = env.plaintext_length + TAG_LEN * expected_chunks
        if expected_ct != ciphertext_length or plaintext_size != env.plaintext_length:
            raise ValueError("Ciphertext length does not match protected plaintext_length")
    return plaintext_size


# ── Key management (VetKD KEK, modes 1 + 3) ───────────────────────────


def mint_epoch_kek(
    *, chain: str, token_address: str, threshold: int, epoch: int
) -> tuple[bytes, str]:
    """Mint a fresh epoch KEK and IBE-wrap it under the v3 derivation input."""
    kek = os.urandom(32)
    derivation_input = compute_derivation_input_v3(
        chain=chain, token_address=token_address, threshold=threshold, epoch=epoch
    )
    wrapped = _ibe_encrypt_aes_key_v3(kek, derivation_input)
    return kek, base64.b64encode(wrapped).decode("ascii")


def mint_cid_kek_fee(
    *, chain: str, token_address: str, threshold: int, cid: str
) -> tuple[bytes, str]:
    """Mint a fresh per-CID (mode 1) KEK. Thin alias over v1 mint."""
    return mint_cid_kek(
        chain=chain, token_address=token_address, threshold=threshold, cid=cid
    )


def unwrap_epoch_kek(
    *, metadata: dict[str, Any], cache: GateKeyCache | None = None
) -> bytes:
    """Recover the epoch KEK from v3 gate metadata via one VetKD release."""
    if metadata.get("version") != GATE_METADATA_VERSION_V3:
        raise ValueError(
            f"Expected v3 gate metadata, got version {metadata.get('version')!r}"
        )
    cache = cache if cache is not None else _default_cache
    return _unwrap_aes_key_v3(
        chain=str(metadata["chain"]),
        token_address=str(metadata["tokenAddress"]),
        threshold=int(metadata["threshold"]),
        epoch=int(metadata["epoch"]),
        encrypted_aes_key_b64=str(metadata["encryptedAesKey"]),
        cache=cache,
    )


def unwrap_cid_kek(*, metadata: dict[str, Any]) -> bytes:
    """Recover a per-CID (mode 1) KEK via one ``requestDecryptionKey``."""
    if metadata.get("version") != GATE_METADATA_VERSION:
        raise ValueError(
            f"Expected v1 gate metadata, got version {metadata.get('version')!r}"
        )
    cid = str(metadata.get("cid", ""))
    if not cid:
        raise ValueError("v1 gate metadata missing cid")
    return _unwrap_aes_key_v1(
        chain=str(metadata["chain"]),
        token_address=str(metadata["tokenAddress"]),
        threshold=int(str(metadata["threshold"])),
        cid=cid,
        encrypted_aes_key_b64=str(metadata["encryptedAesKey"]),
    )


def unwrap_kek(*, metadata: dict[str, Any], cache: GateKeyCache | None = None) -> bytes:
    """Recover the file KEK, dispatching on gate mode (``1`` vs ``3``)."""
    version = metadata.get("version")
    if version == GATE_METADATA_VERSION:
        return unwrap_cid_kek(metadata=metadata)
    if version == GATE_METADATA_VERSION_V3:
        return unwrap_epoch_kek(metadata=metadata, cache=cache)
    raise ValueError(f"Unsupported gate metadata version: {version!r}")


# ── Encrypt ───────────────────────────────────────────────────────────


def _seal(
    *, kek: bytes, wrapped_kek_b64: str, chain: str, token_address: str,
    threshold: int, epoch: int | None, cid: str,
    gate_mode: int = GATE_MODE_PER_EPOCH,
) -> tuple[bytes, bytes, dict[str, Any], bytes]:
    from haven_cli.crypto.gate_metadata import build_gate_metadata

    gate_mode = _normalize_gate_mode(gate_mode)
    cek = _fresh_cek()
    wrapped_cek = aes_key_wrap(kek, cek)
    kid = _kid_for_gate(
        chain=chain, token_address=token_address, threshold=threshold,
        epoch=epoch, cid=cid, gate_mode=gate_mode,
    )
    if gate_mode == GATE_MODE_PER_CID:
        gate = build_gate_metadata(
            cid=cid, chain=chain, token_address=token_address,
            threshold=threshold, encrypted_aes_key_b64=wrapped_kek_b64,
        )
    else:
        if epoch is None:
            raise ValueError("gate mode 3 requires an epoch")
        gate = build_gate_metadata_v3(
            cid=cid, chain=chain, token_address=token_address, threshold=threshold,
            epoch=epoch, encrypted_aes_key_b64=wrapped_kek_b64,
        )
    return cek, wrapped_cek, gate, kid


def _resolve_gate_mode(
    gate_mode: int | None, encryption_version: int | None
) -> int:
    """Resolve the gate mode from ``gate_mode`` / legacy ``encryption_version``."""
    raw = gate_mode if gate_mode is not None else encryption_version
    if raw is None:
        return GATE_MODE_PER_EPOCH
    return _normalize_gate_mode(int(raw))


def encrypt_bytes_fee(
    plaintext: bytes, *, chain: str, token_address: str, threshold: int,
    cid: str, chunk_size: int = DEFAULT_CHUNK_SIZE, epoch: int | None = None,
    kek: bytes | None = None, wrapped_kek_b64: str | None = None,
    gate_mode: int | None = None, encryption_version: int | None = None,
) -> dict[str, Any]:
    """Encrypt bytes as a FEE blob. Returns blob + gate metadata dict.

    ``gate_mode`` (preferred) or legacy ``encryption_version`` selects the
    gating mode: ``1`` = 1:1 per-CID (no epoch), ``3`` = per-epoch rotation.
    The FEE envelope and STREAM payload are identical either way.
    """
    chunk_size = _validate_chunk_size(chunk_size)
    mode = _resolve_gate_mode(gate_mode, encryption_version)
    if mode == GATE_MODE_PER_CID:
        if epoch is not None:
            raise ValueError("gate mode 1 takes no epoch")
        effective_epoch: int | None = None
    else:
        effective_epoch = _resolve_effective_epoch(threshold, epoch)
    if (kek is None) != (wrapped_kek_b64 is None):
        raise ValueError("kek and wrapped_kek_b64 must be supplied together")
    if kek is None:
        if mode == GATE_MODE_PER_CID:
            kek, wrapped_kek_b64 = mint_cid_kek(
                chain=chain, token_address=token_address,
                threshold=threshold, cid=cid,
            )
        else:
            kek, wrapped_kek_b64 = mint_epoch_kek(
                chain=chain, token_address=token_address,
                threshold=threshold, epoch=effective_epoch,  # type: ignore[arg-type]
            )
    if len(kek) != 32:
        raise ValueError("KEK must be 32 bytes")
    cek, wrapped_cek, gate, kid = _seal(
        kek=kek, wrapped_kek_b64=wrapped_kek_b64, chain=chain,  # type: ignore[arg-type]
        token_address=token_address, threshold=threshold,
        epoch=effective_epoch, cid=cid, gate_mode=mode,
    )
    base_nonce = os.urandom(7)
    envelope, aad = _encode_envelope(
        base_nonce=base_nonce, chunk_size=chunk_size,
        plaintext_length=len(plaintext), wrapped_cek=wrapped_cek, kid=kid,
    )
    aesgcm = AESGCM(cek)
    count = _chunk_count(len(plaintext), chunk_size)
    body = bytearray()
    for i in range(count):
        chunk = plaintext[i * chunk_size:(i + 1) * chunk_size]
        nonce = _chunk_nonce(base_nonce, i, last=i == count - 1)
        body += aesgcm.encrypt(nonce, chunk, aad)
    return {
        "ciphertext_bytes": envelope + bytes(body),
        "encrypted_key_b64": wrapped_kek_b64,
        "key_hash": hashlib.sha256(cek).hexdigest(),
        "iv_b64": base64.b64encode(base_nonce).decode("ascii"),
        "gate": gate,
    }


def encrypt_file_fee(
    input_path: str | Path, output_path: str | Path, *, chain: str,
    token_address: str, threshold: int, cid: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE, epoch: int | None = None,
    kek: bytes | None = None, wrapped_kek_b64: str | None = None,
    progress_callback: Any | None = None,
    gate_mode: int | None = None, encryption_version: int | None = None,
) -> dict[str, Any]:
    """Stream-encrypt a file as a FEE blob (envelope || STREAM ciphertext).

    ``gate_mode`` (preferred) or legacy ``encryption_version`` selects the
    gating mode: ``1`` = 1:1 per-CID (no epoch), ``3`` = per-epoch rotation.
    """
    chunk_size = _validate_chunk_size(chunk_size)
    mode = _resolve_gate_mode(gate_mode, encryption_version)
    src_path, dst_path = Path(input_path), Path(output_path)
    plaintext_length = src_path.stat().st_size
    if mode == GATE_MODE_PER_CID:
        if epoch is not None:
            raise ValueError("gate mode 1 takes no epoch")
        effective_epoch: int | None = None
    else:
        effective_epoch = _resolve_effective_epoch(threshold, epoch)
    if (kek is None) != (wrapped_kek_b64 is None):
        raise ValueError("kek and wrapped_kek_b64 must be supplied together")
    if kek is None:
        if mode == GATE_MODE_PER_CID:
            kek, wrapped_kek_b64 = mint_cid_kek(
                chain=chain, token_address=token_address,
                threshold=threshold, cid=cid,
            )
        else:
            kek, wrapped_kek_b64 = mint_epoch_kek(
                chain=chain, token_address=token_address,
                threshold=threshold, epoch=effective_epoch,  # type: ignore[arg-type]
            )
    if len(kek) != 32:
        raise ValueError("KEK must be 32 bytes")
    cek, wrapped_cek, gate, kid = _seal(
        kek=kek, wrapped_kek_b64=wrapped_kek_b64, chain=chain,  # type: ignore[arg-type]
        token_address=token_address, threshold=threshold,
        epoch=effective_epoch, cid=cid, gate_mode=mode,
    )
    base_nonce = os.urandom(7)
    envelope, aad = _encode_envelope(
        base_nonce=base_nonce, chunk_size=chunk_size,
        plaintext_length=plaintext_length, wrapped_cek=wrapped_cek, kid=kid,
    )
    aesgcm = AESGCM(cek)
    count = _chunk_count(plaintext_length, chunk_size)
    try:
        with src_path.open("rb") as src, dst_path.open("wb") as dst:
            dst.write(envelope)
            for i in range(count):
                chunk = src.read(chunk_size)
                if len(chunk) != min(chunk_size, plaintext_length - i * chunk_size):
                    raise RuntimeError("Source file changed size during FEE encryption")
                nonce = _chunk_nonce(base_nonce, i, last=i == count - 1)
                dst.write(aesgcm.encrypt(nonce, chunk, aad))
                if progress_callback is not None:
                    progress_callback(i, (i + 1) * chunk_size if i < count - 1
                                      else plaintext_length)
            # A source still growing (e.g. a recording) truncates silently if
            # we stop at st_size: require EOF here.
            if src.read(1) != b"":
                raise RuntimeError("Source file grew during FEE encryption")
    except Exception:
        try:
            if dst_path.exists():
                dst_path.unlink()
        except OSError:
            pass
        raise
    if mode == GATE_MODE_PER_CID:
        derivation_hex = compute_derivation_input_v1(
            chain=chain, token_address=token_address,
            threshold=threshold, cid=cid,
        ).hex()
    else:
        derivation_hex = compute_derivation_input_v3(
            chain=chain, token_address=token_address,
            threshold=threshold, epoch=effective_epoch,  # type: ignore[arg-type]
        ).hex()
    logger.info(
        "FEE encrypt done chunks=%d chain=%s threshold=%d mode=%d epoch=%s cid=%s",
        count, chain, threshold, mode,
        str(effective_epoch) if effective_epoch is not None else "-",
        cid,
    )
    return {
        "data_to_encrypt_hash": derivation_hex,
        "encrypted_key_b64": wrapped_kek_b64,
        "key_hash": hashlib.sha256(cek).hexdigest(),
        "iv_b64": base64.b64encode(base_nonce).decode("ascii"),
        "gate": gate,
    }


# ── Decrypt (full + range) ────────────────────────────────────────────


class RangeSource(Protocol):
    """Seekable byte source for range decryption."""

    def size(self) -> int: ...
    def read_at(self, offset: int, length: int) -> bytes: ...


class FileRangeSource:
    """RangeSource over a local file (seek + read)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._size = self._path.stat().st_size

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        with self._path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read(length)
        if len(data) != length:
            raise RuntimeError(f"Short read at {offset}: wanted {length}, got {len(data)}")
        return data


class BytesRangeSource:
    """RangeSource over an in-memory blob."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def size(self) -> int:
        return len(self._data)

    def read_at(self, offset: int, length: int) -> bytes:
        chunk = self._data[offset:offset + length]
        if len(chunk) != length:
            raise RuntimeError(f"Short read at {offset}: wanted {length}, got {len(chunk)}")
        return chunk


def _is_truncation_error(exc: ValueError) -> bool:
    """Heuristic: does *exc* look like a truncated-envelope CBOR failure?"""
    msg = str(exc).lower()
    return any(
        s in msg
        for s in (
            "premature", "truncat", "unexpected end", "unexpected eof",
            "not enough", "exceeds", "short",
        )
    )


def _read_envelope(source: RangeSource) -> FeeEnvelope:
    """Fetch and parse the envelope, doubling the prefix until it parses.

    Only truncation-like failures grow the prefix; any other FRC-0120
    violation is raised immediately so non-FEE input is not re-read to 1 MiB.
    """
    size = source.size()
    want = min(4096, size)
    while True:
        prefix = source.read_at(0, want)
        try:
            return parse_envelope(prefix)
        except ValueError as exc:
            # Only an incomplete envelope benefits from a larger prefix.
            if want >= size or want >= _MAX_ENVELOPE_BYTES:
                raise
            if not _is_truncation_error(exc):
                raise
            want = min(want * 2, size, _MAX_ENVELOPE_BYTES)


def _decrypt_chunk(
    aesgcm: AESGCM, env: FeeEnvelope, index: int, *, last: bool, chunk_ct: bytes
) -> bytes:
    nonce = _chunk_nonce(env.base_nonce, index, last=last)
    try:
        return aesgcm.decrypt(nonce, chunk_ct, env.aad)
    except InvalidTag as exc:
        raise RuntimeError(f"FEE AES-GCM verification failed on chunk {index}") from exc


def decrypt_range_with_cek(
    source: RangeSource, offset: int, length: int, *, cek: bytes
) -> bytes:
    """Decrypt plaintext range ``[offset, offset+length)`` with a known CEK.

    Fetches only the envelope prefix and the affected chunks: O(chunk_size)
    for a fixed-size range (FRC-0120 Range Decryption).
    """
    if len(cek) != 32 or cek == b"\x00" * 32:
        raise ValueError("Invalid CEK")
    if offset < 0 or length <= 0:
        raise ValueError("Range must be non-empty with offset >= 0")
    env = _read_envelope(source)
    blob_length = source.size()
    ciphertext_length = blob_length - env.envelope_length
    plaintext_size = _check_plaintext_length(env, ciphertext_length)
    if offset + length > plaintext_size:
        raise ValueError(
            f"Range [{offset}, {offset + length}) exceeds plaintext size {plaintext_size}"
        )
    chunk_count, last_len = _layout(ciphertext_length, env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    first = offset // env.chunk_size
    last = (offset + length - 1) // env.chunk_size
    aesgcm = AESGCM(cek)
    out = bytearray()
    for i in range(first, last + 1):
        is_last = i == chunk_count - 1
        ct_len = last_len if is_last else stride
        chunk_ct = source.read_at(env.envelope_length + i * stride, ct_len)
        out += _decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=chunk_ct)
    start = offset - first * env.chunk_size
    return bytes(out[start:start + length])


def decrypt_blob_with_cek(blob: bytes, *, cek: bytes) -> bytes:
    """Decrypt a whole FEE blob with a known CEK."""
    env = parse_envelope(blob)
    ciphertext = blob[env.envelope_length:]
    _check_plaintext_length(env, len(ciphertext))
    return _decrypt_all(env, ciphertext, cek)


def _decrypt_all(env: FeeEnvelope, ciphertext: bytes, cek: bytes) -> bytes:
    chunk_count, last_len = _layout(len(ciphertext), env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    aesgcm = AESGCM(cek)
    out = bytearray()
    for i in range(chunk_count):
        is_last = i == chunk_count - 1
        ct = ciphertext[i * stride:i * stride + (last_len if is_last else stride)]
        out += _decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=ct)
    return bytes(out)


def _resolve_cek(*, metadata: dict[str, Any], env: FeeEnvelope,
                 cache: GateKeyCache | None) -> bytes:
    kek = unwrap_kek(metadata=metadata, cache=cache)
    return env.unwrap_cek(kek)


def _decrypt_range_with_env(
    source: RangeSource, env: FeeEnvelope, offset: int, length: int, *, cek: bytes
) -> bytes:
    """Range-decrypt given an already-parsed envelope (single parse)."""
    blob_length = source.size()
    ciphertext_length = blob_length - env.envelope_length
    plaintext_size = _check_plaintext_length(env, ciphertext_length)
    if offset + length > plaintext_size:
        raise ValueError(
            f"Range [{offset}, {offset + length}) exceeds plaintext size {plaintext_size}"
        )
    chunk_count, last_len = _layout(ciphertext_length, env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    first = offset // env.chunk_size
    last = (offset + length - 1) // env.chunk_size
    aesgcm = AESGCM(cek)
    out = bytearray()
    for i in range(first, last + 1):
        is_last = i == chunk_count - 1
        ct_len = last_len if is_last else stride
        chunk_ct = source.read_at(env.envelope_length + i * stride, ct_len)
        out += _decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=chunk_ct)
    start = offset - first * env.chunk_size
    return bytes(out[start:start + length])


def decrypt_range(
    source: RangeSource, offset: int, length: int, *,
    metadata: dict[str, Any], cache: GateKeyCache | None = None,
) -> bytes:
    """Range-decrypt from a seekable source using gate metadata (modes 1 + 3)."""
    if offset < 0 or length <= 0:
        raise ValueError("Range must be non-empty with offset >= 0")
    env = _read_envelope(source)
    cek = _resolve_cek(metadata=metadata, env=env, cache=cache)
    return _decrypt_range_with_env(source, env, offset, length, cek=cek)


def decrypt_bytes_fee(
    blob: bytes, *, metadata: dict[str, Any], cache: GateKeyCache | None = None
) -> bytes:
    """Decrypt a whole FEE blob using gate metadata (modes 1 + 3)."""
    env = parse_envelope(blob)
    cek = _resolve_cek(metadata=metadata, env=env, cache=cache)
    ciphertext = blob[env.envelope_length:]
    _check_plaintext_length(env, len(ciphertext))
    return _decrypt_all(env, ciphertext, cek)


def decrypt_file_fee(
    input_path: str | Path, output_path: str | Path, *,
    metadata: dict[str, Any], cache: GateKeyCache | None = None,
    chunk_buffer: int = 4 * 1024 * 1024,
) -> None:
    """Stream-decrypt a FEE file to ``output_path`` (bounded memory).

    Writes to a temp file in the destination directory and atomically
    replaces the output on success, so a failed stream never leaves
    partial plaintext behind (callers MUST discard failed plaintext).
    """
    import tempfile

    _ = chunk_buffer
    src_path, dst_path = Path(input_path), Path(output_path)
    source = FileRangeSource(src_path)
    env = _read_envelope(source)
    cek = _resolve_cek(metadata=metadata, env=env, cache=cache)
    ciphertext_length = source.size() - env.envelope_length
    _check_plaintext_length(env, ciphertext_length)
    chunk_count, last_len = _layout(ciphertext_length, env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    aesgcm = AESGCM(cek)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst_path.parent), prefix=dst_path.name + ".", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with src_path.open("rb") as src, os.fdopen(fd, "wb") as dst:
            src.seek(env.envelope_length)
            for i in range(chunk_count):
                is_last = i == chunk_count - 1
                ct = src.read(last_len if is_last else stride)
                expected = last_len if is_last else stride
                if len(ct) != expected:
                    raise RuntimeError(f"Truncated FEE ciphertext at chunk {i}")
                dst.write(_decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=ct))
        os.replace(tmp_path, dst_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        # Never leave a partial plaintext at the destination.
        try:
            if dst_path.exists() and dst_path != src_path:
                # Only remove if we created it in this call: a pre-existing
                # file at dst_path would have been replaced only on success,
                # so any file present after failure predates us — leave it.
                pass
        except OSError:
            pass
        raise


__all__ = [
    "ALG_STREAM", "ALG_A256KW", "TYP_FEE", "DEFAULT_CHUNK_SIZE",
    "GATE_MODE_PER_CID", "GATE_MODE_PER_EPOCH",
    "FeeEnvelope", "RangeSource", "FileRangeSource", "BytesRangeSource",
    "parse_envelope", "is_fee_blob", "mint_epoch_kek", "mint_cid_kek_fee",
    "unwrap_epoch_kek", "unwrap_cid_kek", "unwrap_kek",
    "encrypt_bytes_fee", "encrypt_file_fee", "decrypt_bytes_fee",
    "decrypt_file_fee", "decrypt_range", "decrypt_range_with_cek",
    "decrypt_blob_with_cek",
]
