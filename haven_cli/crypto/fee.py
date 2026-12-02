"""Filecoin Encryption Envelope (FEE, FRC-0120) — Haven's only ciphertext format.

Implements the complete FEE (FRC-0120) specification:
  * Encoder: Scheme 2 (chunked AES-256-GCM with the STREAM construction,
    COSE alg ``-65793``), COSE_Encrypt Tag 96 with A256KW (alg ``-5``)
    recipient wrapping a fresh per-file 32-byte CEK.
  * Decoder: Full FRC-0120 profile compliance —
    - Scheme 2 (``-65793``, chunked AES-256-GCM STREAM) for full, streaming,
      and O(chunk_size) byte-range decryption.
    - Scheme 1 (``3``, single-shot AES-256-GCM) for full and sliced range
      decryption (interoperability with ``filecoin-encryption-envelope`` TS).
    - COSE Tag 96 (``COSE_Encrypt``) and Tag 16 (``COSE_Encrypt0``).
    - A256KW (alg ``-5``) and ECDH-ES + A256KW over X25519 (alg ``-31``)
      recipient key unwrapping (interoperability with ``filecoin-project/go-fee``).
    - Strict RFC 8949 / FRC-0120 CBOR envelope validation: definite-length
      items only, shortest-form integer/length encodings, no floats, no
      trailing bytes, no duplicate keys within or across header buckets.

Wire format: ``blob = COSE envelope (CBOR, tag 96 or 16) || detached ciphertext``.

Key management is composed at the wrapped-CEK boundary (HavenCTO, FIPs
Discussion #1253): the VetKD KEK wraps every file's fresh random CEK with
A256KW (recipient alg ``-5``) inside the envelope (FRC-0120 CEK requirements).

Supported Haven-AOL gating modes share the identical FEE wire format and
differ only in the KEK derivation and gate metadata:
  * Gate mode ``1`` (1:1 per-CID): KEK bound to a single CID
    (``accessol:{chain}:{token}:{threshold}:{cid}``, context ``accessol_v1``);
    the gate carries no ``epoch``.
  * Gate mode ``3`` (per-epoch): KEK bound to ``(chain, token, threshold,
    epoch)``; one VetKD key release per epoch bucket unwraps any number of
    files in that epoch.
  * Gate mode ``4`` (market-cap drip): KEK bound to ``(chain, token,
    threshold, epoch, marketCapTarget)`` under context ``accessol_v4``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import struct
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import cbor2
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.keywrap import aes_key_unwrap, aes_key_wrap

from haven_aol.v3 import (
    GATE_METADATA_VERSION_V3,
    build_gate_metadata_v3,
    compute_derivation_input_v3,
)
from haven_aol.v4 import (
    GATE_METADATA_VERSION_V4,
    build_gate_metadata_v4,
    compute_derivation_input_v4,
)
from haven_cli.crypto.gate_key_cache import (
    GateKeyCache,
    gate_key_cache as _default_cache,
)
from haven_cli.crypto.gate_metadata import GATE_METADATA_VERSION
from haven_cli.crypto.haven_aol_local import (
    _unwrap_aes_key_v1,
    compute_derivation_input_v1,
    mint_cid_kek,
)
from haven_cli.crypto.haven_aol_v3 import (
    _ibe_encrypt_aes_key_v3,
    _ibe_encrypt_aes_key_v4,
    _resolve_effective_epoch,
    _unwrap_aes_key_v3,
    _unwrap_aes_key_v4,
)

logger = logging.getLogger(__name__)

ALG_A256GCM = 3
ALG_STREAM = -65793
ALG_A256KW = -5
ALG_ECDH_ES_A256KW = -31
TYP_FEE = "application/vnd.filecoin-encryption+cose"
# 260,080: 4 STREAM chunks per foc fr32 block (stride 260,096 * 4 = 1,040,384).
# FRC-0120 allows any chunk size within [MIN, MAX]; Haven aligns to the
# retrieval layer so extent fetches cover whole chunks (tag overhead ~0.006%).
DEFAULT_CHUNK_SIZE = 260_080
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

# ECDH-ES COSE_Key & forbidden recipient header labels (FRC-0120 / RFC 9053)
_COSE_KEY_KTY = 1
_COSE_KEY_OKP = 1
_COSE_KEY_CRV = -1
_COSE_KEY_X25519 = 4
_COSE_KEY_X = -2
_FORBIDDEN_ECDH_LABELS = frozenset({-20, -21, -22, -23, -24, -25, -26})

# FEE content parameters that MUST NOT appear in the unprotected header.
# NOTE: ``kid`` (4) and ``cty`` (3) are NOT forbidden in unprotected unless
# duplicated across protected/unprotected (checked separately).
_FEE_CONTENT_LABELS = frozenset(
    {
        _LABEL_ALG,
        _LABEL_IV,
        _LABEL_TYP,
        _LABEL_CHUNK_SIZE,
        _LABEL_PLAINTEXT_LENGTH,
        _LABEL_APP_METADATA,
        _LABEL_CRIT,
        _LABEL_PARTIAL_IV,
    }
)
#: Labels understood by this implementation (for ``crit`` validation).
_UNDERSTOOD_LABELS = frozenset(
    {
        _LABEL_ALG,
        _LABEL_CTY,
        _LABEL_KID,
        _LABEL_TYP,
        _LABEL_IV,
        _LABEL_CHUNK_SIZE,
        _LABEL_PLAINTEXT_LENGTH,
        _LABEL_APP_METADATA,
        _LABEL_CRIT,
    }
)
#: Bounds to avoid unbounded allocation on hostile input.
_MAX_ENVELOPE_BYTES = 1024 * 1024
_MAX_RECIPIENTS = 16
_MAX_CBOR_DEPTH = 16
_MAX_CBOR_COLLECTION_LEN = 256

#: Gate modes (``gate_type`` on Arkiv; ``gate["version"]`` numerically).
GATE_MODE_PER_CID = 1
GATE_MODE_PER_EPOCH = 3
GATE_MODE_MARKET_CAP = 4


def _zeroize(buf: bytearray) -> None:
    """Best-effort in-place zeroization of sensitive key material."""
    for i in range(len(buf)):
        buf[i] = 0


def _normalize_gate_mode(gate_mode: int | None, epoch: int | None = None) -> int:
    """Normalize a gate mode to ``1``, ``3``, or ``4``."""
    _ = epoch
    if gate_mode is None:
        return GATE_MODE_PER_EPOCH
    if isinstance(gate_mode, bool) or int(gate_mode) not in (
        GATE_MODE_PER_CID,
        GATE_MODE_PER_EPOCH,
        GATE_MODE_MARKET_CAP,
    ):
        raise ValueError(f"Unsupported gate mode {gate_mode!r}: expected 1, 3, or 4")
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
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int | None = None,
    cid: str | None = None,
    market_cap_target: int | None = None,
    gate_mode: int = GATE_MODE_PER_EPOCH,
) -> bytes:
    """Derive the 16-byte recipient ``kid`` for a Haven-AOL gate mode."""
    gate_mode = _normalize_gate_mode(gate_mode)
    if gate_mode == GATE_MODE_PER_CID:
        if not cid:
            raise ValueError("kid for gate mode 1 requires cid")
        derivation = compute_derivation_input_v1(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            cid=cid,
        )
    elif gate_mode == GATE_MODE_MARKET_CAP:
        if epoch is None or market_cap_target is None:
            raise ValueError("kid for gate mode 4 requires epoch and market_cap_target")
        derivation = compute_derivation_input_v4(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=0 if threshold == 0 else epoch,
            market_cap_target=market_cap_target,
        )
    else:
        if epoch is None:
            raise ValueError("kid for gate mode 3 requires epoch")
        derivation = compute_derivation_input_v3(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=0 if threshold == 0 else epoch,
        )
    return hashlib.sha256(b"haven-fee-kid:" + derivation).digest()[:16]


def _kid_from_metadata(metadata: Mapping[str, Any]) -> bytes | None:
    """Best-effort computation of expected ``kid`` from parsed gate metadata."""
    try:
        version = metadata.get("version")
        chain = str(metadata["chain"])
        token = str(metadata["tokenAddress"])
        threshold = int(str(metadata["threshold"]))
        if version == GATE_METADATA_VERSION:
            cid = str(metadata.get("cid", ""))
            if not cid:
                return None
            return _kid_for_gate(
                chain=chain,
                token_address=token,
                threshold=threshold,
                cid=cid,
                gate_mode=GATE_MODE_PER_CID,
            )
        if version == GATE_METADATA_VERSION_V3:
            return _kid_for_gate(
                chain=chain,
                token_address=token,
                threshold=threshold,
                epoch=int(str(metadata["epoch"])),
                gate_mode=GATE_MODE_PER_EPOCH,
            )
        if version == GATE_METADATA_VERSION_V4:
            return _kid_for_gate(
                chain=chain,
                token_address=token,
                threshold=threshold,
                epoch=int(str(metadata["epoch"])),
                market_cap_target=int(str(metadata["marketCapTarget"])),
                gate_mode=GATE_MODE_MARKET_CAP,
            )
    except Exception:
        return None
    return None


def _encode_envelope(
    *,
    base_nonce: bytes,
    chunk_size: int,
    plaintext_length: int,
    wrapped_cek: bytes,
    kid: bytes,
) -> tuple[bytes, bytes]:
    """Return ``(envelope_bytes, aad)`` for a tag-96 Scheme 2 FEE envelope."""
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


# ── Strict FRC-0120 CBOR parser ──────────────────────────────────────


def _read_cbor_argument(fp: io.BytesIO, ai: int, *, context: str) -> int:
    """Decode a definite-length CBOR argument enforcing shortest-form encoding."""
    if ai == 31:
        raise ValueError(f"Indefinite-length CBOR items are forbidden in FEE ({context})")
    if ai < 24:
        return ai
    if ai == 24:
        raw = fp.read(1)
        if len(raw) != 1:
            raise ValueError(f"Truncated CBOR 1-byte argument ({context}): premature end")
        val = raw[0]
        if val < 24:
            raise ValueError(f"Non-minimal CBOR integer/length encoding ({context})")
        return val
    if ai == 25:
        raw = fp.read(2)
        if len(raw) != 2:
            raise ValueError(f"Truncated CBOR 2-byte argument ({context}): premature end")
        val = struct.unpack(">H", raw)[0]
        if val <= 0xFF:
            raise ValueError(f"Non-minimal CBOR integer/length encoding ({context})")
        return val
    if ai == 26:
        raw = fp.read(4)
        if len(raw) != 4:
            raise ValueError(f"Truncated CBOR 4-byte argument ({context}): premature end")
        val = struct.unpack(">I", raw)[0]
        if val <= 0xFFFF:
            raise ValueError(f"Non-minimal CBOR integer/length encoding ({context})")
        return val
    if ai == 27:
        raw = fp.read(8)
        if len(raw) != 8:
            raise ValueError(f"Truncated CBOR 8-byte argument ({context}): premature end")
        val = struct.unpack(">Q", raw)[0]
        if val <= 0xFFFFFFFF:
            raise ValueError(f"Non-minimal CBOR integer/length encoding ({context})")
        return val
    raise ValueError(f"Invalid CBOR additional info {ai} ({context})")


def _decode_cbor_item_strict(
    fp: io.BytesIO,
    *,
    depth: int = 0,
    max_bstr_bytes: int = _MAX_ENVELOPE_BYTES,
) -> Any:
    """Decode one CBOR item enforcing FRC-0120 parser requirements:

    * Definite-length arrays, maps, byte strings, and text strings only.
    * Shortest-form integer and length encodings.
    * No floating-point values anywhere in the envelope.
    * No duplicate map keys (compared by decoded Python value).
    * Bounded nesting depth, collection sizes, and string allocations.
    """
    if depth > _MAX_CBOR_DEPTH:
        raise ValueError("FEE CBOR exceeds maximum nesting depth")
    head = fp.read(1)
    if not head:
        raise ValueError("Invalid FEE CBOR: premature end of stream")
    major = head[0] >> 5
    ai = head[0] & 0x1F

    if major == 0:  # unsigned int
        return _read_cbor_argument(fp, ai, context="uint")

    if major == 1:  # negative int
        return -1 - _read_cbor_argument(fp, ai, context="nint")

    if major == 2:  # byte string
        length = _read_cbor_argument(fp, ai, context="bstr")
        if length > max_bstr_bytes:
            raise ValueError(f"CBOR byte string length {length} exceeds bound {max_bstr_bytes}")
        data = fp.read(length)
        if len(data) != length:
            raise ValueError("Invalid FEE CBOR: premature end of byte string")
        return data

    if major == 3:  # text string
        length = _read_cbor_argument(fp, ai, context="tstr")
        if length > max_bstr_bytes:
            raise ValueError(f"CBOR text string length {length} exceeds bound {max_bstr_bytes}")
        data = fp.read(length)
        if len(data) != length:
            raise ValueError("Invalid FEE CBOR: premature end of text string")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Invalid UTF-8 in CBOR text string: {exc}") from exc

    if major == 4:  # array
        length = _read_cbor_argument(fp, ai, context="array")
        if length > _MAX_CBOR_COLLECTION_LEN:
            raise ValueError(f"CBOR array length {length} exceeds limit {_MAX_CBOR_COLLECTION_LEN}")
        return [
            _decode_cbor_item_strict(fp, depth=depth + 1, max_bstr_bytes=max_bstr_bytes)
            for _ in range(length)
        ]

    if major == 5:  # map
        length = _read_cbor_argument(fp, ai, context="map")
        if length > _MAX_CBOR_COLLECTION_LEN:
            raise ValueError(f"CBOR map length {length} exceeds limit {_MAX_CBOR_COLLECTION_LEN}")
        result: dict[Any, Any] = {}
        # Track (type_group, key) so True (bool) and 1 (int) don't collide as
        # distinct CBOR types while duplicate int/str keys are rejected.
        seen_keys: set[tuple[type, Any]] = set()
        for _ in range(length):
            key = _decode_cbor_item_strict(fp, depth=depth + 1, max_bstr_bytes=max_bstr_bytes)
            val = _decode_cbor_item_strict(fp, depth=depth + 1, max_bstr_bytes=max_bstr_bytes)
            key_type = bool if isinstance(key, bool) else type(key)
            try:
                marker = (key_type, key)
                is_dup = marker in seen_keys
            except TypeError as exc:
                raise ValueError("CBOR map key must be hashable") from exc
            if is_dup or key in result:
                raise ValueError(f"Duplicate CBOR map key: {key!r}")
            seen_keys.add(marker)
            result[key] = val
        return result

    if major == 6:  # tag
        tag_num = _read_cbor_argument(fp, ai, context="tag")
        tagged_val = _decode_cbor_item_strict(
            fp, depth=depth + 1, max_bstr_bytes=max_bstr_bytes
        )
        return cbor2.CBORTag(tag_num, tagged_val)

    # major == 7: simple values and floats
    if ai == 20:
        return False
    if ai == 21:
        return True
    if ai == 22:
        return None
    if ai in (25, 26, 27):
        raise ValueError("CBOR floating-point values are forbidden in FEE envelopes")
    if ai == 31:
        raise ValueError("Unexpected CBOR break stop code in FEE envelope")
    raise ValueError(f"Unsupported CBOR simple value (ai={ai}) in FEE envelope")


def _parse_map_bytes_strict(raw_b: bytes, *, label: str) -> dict[Any, Any]:
    """Decode *raw_b* as exactly one strict CBOR map with no trailing bytes."""
    if not raw_b:
        raise ValueError(f"Invalid {label} CBOR: empty")
    fp = io.BytesIO(raw_b)
    decoded = _decode_cbor_item_strict(fp, depth=1)
    if not isinstance(decoded, dict):
        raise ValueError(f"{label} must be a CBOR map")
    if fp.tell() != len(raw_b):
        raise ValueError(f"{label} has trailing bytes")
    return decoded


@dataclass(frozen=True)
class EcdhRecipient:
    """Parsed ECDH-ES + A256KW over X25519 recipient (alg ``-31``)."""

    kid: bytes | None
    ephemeral_public_key: bytes  # 32-byte X25519 public key
    protected_bytes: bytes       # exact received recipient protected bytes
    wrapped_cek: bytes           # 40-byte A256KW-wrapped CEK


@dataclass(frozen=True)
class FeeEnvelope:
    envelope_length: int
    chunk_size: int
    base_nonce: bytes
    plaintext_length: int | None
    aad: bytes
    recipients: tuple[tuple[bytes | None, bytes], ...]  # A256KW: (kid, wrapped_cek)
    alg: int = ALG_STREAM
    tag: int = 96
    content_type: str | int | None = None
    app_metadata: Mapping[str, Any] | None = None
    ecdh_recipients: tuple[EcdhRecipient, ...] = ()

    def unwrap_cek(self, kek: bytes, kid: bytes | None = None) -> bytes:
        """Unwrap the 32-byte CEK using an A256KW KEK.

        Tries ``kid``-matched recipients first when ``kid`` is supplied,
        then falls back to remaining A256KW recipients. Malformed entries
        are skipped so one bad recipient cannot block a valid one.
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

    def unwrap_cek_x25519(
        self, private_key_bytes: bytes, kid: bytes | None = None
    ) -> bytes:
        """Unwrap the 32-byte CEK from an ECDH-ES + A256KW (X25519, alg ``-31``) recipient.

        Implements FRC-0120 / RFC 9053 §§5.1, 5.2, 6.3.1:
          * X25519 shared secret with recipient's static private key
          * HKDF-SHA-256 with empty salt and ``COSE_KDF_Context``:
            ``[-5, [nil, nil, nil], [nil, nil, nil], [256, recipient_protected]]``
          * A256KW unwrap of the 40-byte wrapped CEK.
        """
        if len(private_key_bytes) != 32:
            raise ValueError("X25519 private key must be 32 bytes")
        priv = X25519PrivateKey.from_private_bytes(bytes(private_key_bytes))
        ordered = sorted(
            self.ecdh_recipients,
            key=lambda r: (r.kid != kid) if kid is not None else False,
        )
        last_exc: Exception | None = None
        for recip in ordered:
            if len(recip.wrapped_cek) != 40 or len(recip.ephemeral_public_key) != 32:
                continue
            shared_buf: bytearray | None = None
            kek_buf: bytearray | None = None
            try:
                pub = X25519PublicKey.from_public_bytes(recip.ephemeral_public_key)
                shared = priv.exchange(pub)
                shared_buf = bytearray(shared)
                info = cbor2.dumps(
                    [
                        ALG_A256KW,
                        [None, None, None],
                        [None, None, None],
                        [256, recip.protected_bytes],
                    ]
                )
                kek = HKDF(
                    algorithm=hashes.SHA256(),
                    length=32,
                    salt=b"",
                    info=info,
                ).derive(bytes(shared_buf))
                kek_buf = bytearray(kek)
                cek = aes_key_unwrap(bytes(kek_buf), recip.wrapped_cek)
            except Exception as exc:
                last_exc = exc
                continue
            finally:
                if shared_buf is not None:
                    _zeroize(shared_buf)
                if kek_buf is not None:
                    _zeroize(kek_buf)
            if len(cek) != 32 or cek == b"\x00" * 32:
                last_exc = ValueError("Unwrapped CEK is invalid")
                continue
            return cek
        raise RuntimeError(
            "No ECDH-ES+A256KW recipient could be unwrapped with this X25519 key"
        ) from last_exc


def _parse_ecdh_ephemeral_key(epk: Any) -> bytes:
    """Validate an X25519 COSE_Key ``{1: 1, -1: 4, -2: x}`` and return 32-byte ``x``."""
    if not isinstance(epk, Mapping):
        raise ValueError("ECDH-ES ephemeral public key (-1) must be a COSE_Key map")
    if epk.get(_COSE_KEY_KTY) != _COSE_KEY_OKP or isinstance(epk.get(_COSE_KEY_KTY), bool):
        raise ValueError("ECDH-ES ephemeral COSE_Key must have kty=1 (OKP)")
    if epk.get(_COSE_KEY_CRV) != _COSE_KEY_X25519 or isinstance(epk.get(_COSE_KEY_CRV), bool):
        raise ValueError("ECDH-ES ephemeral COSE_Key must have crv=4 (X25519)")
    x = epk.get(_COSE_KEY_X)
    if not isinstance(x, (bytes, bytearray)) or len(x) != 32:
        raise ValueError("ECDH-ES ephemeral X25519 public key (-2) must be 32 bytes")
    return bytes(x)


def parse_envelope(prefix: bytes) -> FeeEnvelope:
    """Parse and validate a FEE envelope from a blob prefix (FRC-0120).

    ``prefix`` may contain trailing ciphertext bytes; only the first CBOR
    item is consumed. Raises ``ValueError`` on any FRC-0120 violation.
    """
    fp = io.BytesIO(prefix)
    tagged = _decode_cbor_item_strict(fp, depth=0)
    envelope_length = fp.tell()
    if envelope_length > _MAX_ENVELOPE_BYTES:
        raise ValueError("FEE envelope exceeds 1 MiB")
    if not isinstance(tagged, cbor2.CBORTag) or tagged.tag not in (16, 96):
        raise ValueError("Not a FEE envelope (expected CBOR tag 16 or 96)")
    if not isinstance(tagged.value, list):
        raise ValueError("COSE_Encrypt / COSE_Encrypt0 value must be an array")
    value = tagged.value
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

    protected = _parse_map_bytes_strict(protected_b, label="Protected header")
    if not isinstance(unprotected, Mapping):
        raise ValueError("Unprotected header must be a map")

    # FRC-0120 Header Validation: a header label appearing in BOTH protected and
    # unprotected maps at the same layer MUST be rejected.
    duplicated_across = set(protected.keys()).intersection(unprotected.keys())
    if duplicated_across:
        raise ValueError(
            f"Duplicate header labels across protected/unprotected: {duplicated_across!r}"
        )

    if _LABEL_PARTIAL_IV in protected or _LABEL_PARTIAL_IV in unprotected:
        raise ValueError("Partial IV (label 6) is forbidden in FEE headers")

    leaked = _FEE_CONTENT_LABELS.intersection(unprotected.keys())
    if leaked:
        raise ValueError(f"FEE content parameters in unprotected header: {sorted(leaked)}")

    # ``crit`` (label 2) MUST be non-empty, protected, and list only protected understood labels.
    if _LABEL_CRIT in protected:
        crit = protected[_LABEL_CRIT]
        if (
            not isinstance(crit, list)
            or len(crit) == 0
            or not all(
                (isinstance(lbl, int) and not isinstance(lbl, bool)) or isinstance(lbl, str)
                for lbl in crit
            )
        ):
            raise ValueError("Invalid crit header: must be a non-empty list of labels")
        for lbl in crit:
            if lbl not in _UNDERSTOOD_LABELS or lbl not in protected:
                raise ValueError(f"Unrecognized or unprotected crit label: {lbl!r}")

    alg = protected.get(_LABEL_ALG)
    if isinstance(alg, bool) or alg not in (ALG_STREAM, ALG_A256GCM):
        raise ValueError(f"Unsupported FEE alg: {alg!r}")
    if protected.get(_LABEL_TYP) != TYP_FEE:
        raise ValueError(f"Unsupported FEE typ: {protected.get(_LABEL_TYP)!r}")

    content_type = protected.get(_LABEL_CTY)
    if content_type is not None:
        if isinstance(content_type, bool) or not (
            isinstance(content_type, str)
            or (isinstance(content_type, int) and content_type >= 0)
        ):
            raise ValueError("Invalid content_type (label 3) in protected header")

    if _LABEL_KID in protected and not isinstance(protected[_LABEL_KID], (bytes, bytearray)):
        raise ValueError("Protected kid (label 4) must be a byte string")
    if _LABEL_KID in unprotected and not isinstance(unprotected[_LABEL_KID], (bytes, bytearray)):
        raise ValueError("Unprotected kid (label 4) must be a byte string")

    iv = protected.get(_LABEL_IV)
    if alg == ALG_STREAM:
        if not isinstance(iv, (bytes, bytearray)) or len(iv) != 7:
            raise ValueError("Scheme 2 requires a 7-byte base nonce in protected iv")
        if _LABEL_CHUNK_SIZE not in protected:
            raise ValueError("Scheme 2 requires chunk_size in protected header")
        chunk_size = _validate_chunk_size(protected[_LABEL_CHUNK_SIZE])
        plaintext_length = protected.get(_LABEL_PLAINTEXT_LENGTH)
        if plaintext_length is not None:
            if (
                isinstance(plaintext_length, bool)
                or not isinstance(plaintext_length, int)
                or plaintext_length < 0
            ):
                raise ValueError("Invalid plaintext_length in protected header")
    else:
        # Scheme 1: AES-256-GCM (alg 3)
        if not isinstance(iv, (bytes, bytearray)) or len(iv) != 12:
            raise ValueError("Scheme 1 (alg 3) requires a 12-byte iv in protected header")
        if _LABEL_CHUNK_SIZE in protected:
            raise ValueError("Scheme 1 (alg 3) forbids chunk_size (-1) in protected header")
        if _LABEL_PLAINTEXT_LENGTH in protected:
            raise ValueError(
                "Scheme 1 (alg 3) forbids plaintext_length (-65789) in protected header"
            )
        chunk_size = DEFAULT_CHUNK_SIZE
        plaintext_length = None

    app_metadata = protected.get(_LABEL_APP_METADATA)
    if app_metadata is not None:
        if not isinstance(app_metadata, Mapping) or not all(
            isinstance(k, str) for k in app_metadata
        ):
            raise ValueError("app_metadata must be a string-keyed map")

    if tagged.tag == 96:
        if not isinstance(recipients_raw, list) or len(recipients_raw) == 0:
            raise ValueError("Tag 96 requires a non-empty recipients array")
        if len(recipients_raw) > _MAX_RECIPIENTS:
            raise ValueError("Too many recipients")

    recipients: list[tuple[bytes | None, bytes]] = []
    ecdh_recipients: list[EcdhRecipient] = []

    for raw in recipients_raw:
        if not isinstance(raw, list):
            raise ValueError("COSE_recipient must be a CBOR array")
        if len(raw) == 4:
            raise ValueError("Nested COSE_recipient layers are forbidden in FEE")
        if len(raw) != 3:
            raise ValueError("COSE_recipient must have 3 elements")
        r_protected, r_unprotected, r_ciphertext = raw

        if not isinstance(r_protected, (bytes, bytearray)):
            raise ValueError("Recipient protected field must be a byte string")
        r_protected_b = bytes(r_protected)
        if not isinstance(r_unprotected, Mapping):
            raise ValueError("Recipient unprotected header must be a map")
        if _LABEL_PARTIAL_IV in r_unprotected:
            raise ValueError("Partial IV (label 6) is forbidden in recipients")
        if not isinstance(r_ciphertext, (bytes, bytearray)):
            raise ValueError("Malformed recipient: ciphertext must be a byte string")
        wrapped = bytes(r_ciphertext)

        if r_protected_b == b"":
            r_prot_map: dict[Any, Any] = {}
        else:
            r_prot_map = _parse_map_bytes_strict(r_protected_b, label="Recipient protected header")
            if _LABEL_PARTIAL_IV in r_prot_map:
                raise ValueError("Partial IV (label 6) is forbidden in recipients")

        dup_recip = set(r_prot_map.keys()).intersection(r_unprotected.keys())
        if dup_recip:
            raise ValueError(
                f"Duplicate recipient header labels across protected/unprotected: {dup_recip!r}"
            )

        # FRC-0120: Each recipient MUST identify its key-distribution algorithm
        # using `alg` in exactly one of its two header maps.
        has_prot_alg = _LABEL_ALG in r_prot_map
        has_unprot_alg = _LABEL_ALG in r_unprotected
        if has_prot_alg == has_unprot_alg:
            raise ValueError(
                "Recipient must carry alg (label 1) in exactly one header map"
            )
        r_alg = r_prot_map[_LABEL_ALG] if has_prot_alg else r_unprotected[_LABEL_ALG]

        r_kid_raw = r_unprotected.get(_LABEL_KID, r_prot_map.get(_LABEL_KID))
        if r_kid_raw is not None and not isinstance(r_kid_raw, (bytes, bytearray)):
            raise ValueError("Recipient kid (label 4) must be a byte string")
        r_kid = bytes(r_kid_raw) if r_kid_raw is not None else None

        if r_alg == ALG_A256KW and not isinstance(r_alg, bool):
            # FRC-0120: A256KW protected field MUST be zero-length h'' (not even h'a0'),
            # alg = -5 MUST be in unprotected, wrapped CEK is 40 bytes.
            if r_protected_b != b"" or not has_unprot_alg:
                raise ValueError("A256KW recipient protected header must be h''")
            recipients.append((r_kid, wrapped))
        elif r_alg == ALG_ECDH_ES_A256KW and not isinstance(r_alg, bool):
            # FRC-0120: ECDH-ES+A256KW alg = -31 MUST be in protected map ({1: -31}),
            # salt (-20) and PartyU/V (-21..-26) MUST NOT appear.
            if not has_prot_alg or r_prot_map != {_LABEL_ALG: ALG_ECDH_ES_A256KW}:
                raise ValueError(
                    "ECDH-ES+A256KW recipient protected header must be {1: -31}"
                )
            if _FORBIDDEN_ECDH_LABELS.intersection(r_unprotected.keys()):
                raise ValueError(
                    "Salt (-20) and PartyU/V (-21..-26) are forbidden in FEE ECDH-ES recipients"
                )
            if _COSE_KEY_CRV not in r_unprotected:
                raise ValueError("ECDH-ES+A256KW recipient missing ephemeral key (-1)")
            epk_bytes = _parse_ecdh_ephemeral_key(r_unprotected[_COSE_KEY_CRV])
            ecdh_recipients.append(
                EcdhRecipient(
                    kid=r_kid,
                    ephemeral_public_key=epk_bytes,
                    protected_bytes=r_protected_b,
                    wrapped_cek=wrapped,
                )
            )
        else:
            # Other recipient algorithms MAY be used in heterogeneous envelopes;
            # skip unknown recipient algorithms without failing parse.
            continue

    if tagged.tag == 96 and not recipients and not ecdh_recipients:
        raise ValueError("No supported FEE recipient (A256KW or ECDH-ES+A256KW) found")

    aad = cbor2.dumps([context, protected_b, b""])
    return FeeEnvelope(
        envelope_length=envelope_length,
        chunk_size=chunk_size,
        base_nonce=bytes(iv),
        plaintext_length=plaintext_length,
        aad=aad,
        recipients=tuple(recipients),
        alg=alg,
        tag=tagged.tag,
        content_type=content_type,
        app_metadata=app_metadata,
        ecdh_recipients=tuple(ecdh_recipients),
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
    if env.alg == ALG_A256GCM:
        if ciphertext_length < TAG_LEN:
            raise ValueError("Ciphertext too short (minimum one 16-byte tag)")
        return ciphertext_length - TAG_LEN
    chunk_count, _ = _layout(ciphertext_length, env.chunk_size)
    plaintext_size = ciphertext_length - TAG_LEN * chunk_count
    if env.plaintext_length is not None:
        expected_chunks = _chunk_count(env.plaintext_length, env.chunk_size)
        expected_ct = env.plaintext_length + TAG_LEN * expected_chunks
        if expected_ct != ciphertext_length or plaintext_size != env.plaintext_length:
            raise ValueError("Ciphertext length does not match protected plaintext_length")
    return plaintext_size


# ── Key management (VetKD KEK, modes 1, 3, and 4) ────────────────────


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


def mint_market_cap_kek(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
    market_cap_target: int,
) -> tuple[bytes, str]:
    """Mint a fresh market-cap-gated (mode 4) KEK and IBE-wrap it under v4."""
    kek = os.urandom(32)
    effective_epoch = 0 if threshold == 0 else epoch
    derivation_input = compute_derivation_input_v4(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=effective_epoch,
        market_cap_target=market_cap_target,
    )
    wrapped = _ibe_encrypt_aes_key_v4(kek, derivation_input)
    return kek, base64.b64encode(wrapped).decode("ascii")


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
        threshold=int(str(metadata["threshold"])),
        epoch=int(str(metadata["epoch"])),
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


def unwrap_market_cap_kek(
    *, metadata: dict[str, Any], cache: GateKeyCache | None = None
) -> bytes:
    """Recover a market-cap-gated (mode 4) KEK via ``requestDecryptionKeyV4``."""
    if metadata.get("version") != GATE_METADATA_VERSION_V4:
        raise ValueError(
            f"Expected v4 gate metadata, got version {metadata.get('version')!r}"
        )
    cache = cache if cache is not None else _default_cache
    return _unwrap_aes_key_v4(
        chain=str(metadata["chain"]),
        token_address=str(metadata["tokenAddress"]),
        threshold=int(str(metadata["threshold"])),
        epoch=int(str(metadata["epoch"])),
        market_cap_target=int(str(metadata["marketCapTarget"])),
        oracle_address=str(metadata["oracleAddress"]),
        encrypted_aes_key_b64=str(metadata["encryptedAesKey"]),
        cache=cache,
    )


def unwrap_kek(*, metadata: dict[str, Any], cache: GateKeyCache | None = None) -> bytes:
    """Recover the file KEK, dispatching on gate mode (``1``, ``3``, or ``4``)."""
    version = metadata.get("version")
    if isinstance(version, bool):
        raise ValueError(f"Unsupported gate metadata version: {version!r}")
    if version == GATE_METADATA_VERSION:
        return unwrap_cid_kek(metadata=metadata)
    if version == GATE_METADATA_VERSION_V3:
        return unwrap_epoch_kek(metadata=metadata, cache=cache)
    if version == GATE_METADATA_VERSION_V4:
        return unwrap_market_cap_kek(metadata=metadata, cache=cache)
    raise ValueError(f"Unsupported gate metadata version: {version!r}")


# ── Encrypt ───────────────────────────────────────────────────────────


def _seal(
    *,
    kek: bytes,
    wrapped_kek_b64: str,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int | None,
    cid: str,
    gate_mode: int = GATE_MODE_PER_EPOCH,
    market_cap_target: int | None = None,
    oracle_address: str | None = None,
) -> tuple[bytes, bytes, dict[str, Any], bytes]:
    from haven_cli.crypto.gate_metadata import build_gate_metadata

    gate_mode = _normalize_gate_mode(gate_mode)
    cek = _fresh_cek()
    wrapped_cek = aes_key_wrap(kek, cek)
    kid = _kid_for_gate(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
        cid=cid,
        market_cap_target=market_cap_target,
        gate_mode=gate_mode,
    )
    if gate_mode == GATE_MODE_PER_CID:
        gate = build_gate_metadata(
            cid=cid,
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            encrypted_aes_key_b64=wrapped_kek_b64,
        )
    elif gate_mode == GATE_MODE_MARKET_CAP:
        if epoch is None or market_cap_target is None or not oracle_address:
            raise ValueError(
                "gate mode 4 requires epoch, market_cap_target, and oracle_address"
            )
        gate = build_gate_metadata_v4(
            cid=cid,
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=epoch,
            market_cap_target=market_cap_target,
            oracle_address=oracle_address,
            encrypted_aes_key_b64=wrapped_kek_b64,
        )
    else:
        if epoch is None:
            raise ValueError("gate mode 3 requires an epoch")
        gate = build_gate_metadata_v3(
            cid=cid,
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=epoch,
            encrypted_aes_key_b64=wrapped_kek_b64,
        )
    return cek, wrapped_cek, gate, kid


def _resolve_gate_mode(
    gate_mode: int | None, encryption_version: int | None
) -> int:
    """Resolve the gate mode from ``gate_mode`` / legacy ``encryption_version``."""
    raw = gate_mode if gate_mode is not None else encryption_version
    if raw is None:
        return GATE_MODE_PER_EPOCH
    if isinstance(raw, bool):
        raise ValueError(f"Unsupported gate mode {raw!r}: expected 1, 3, or 4")
    return _normalize_gate_mode(int(raw))


def encrypt_bytes_fee(
    plaintext: bytes,
    *,
    chain: str,
    token_address: str,
    threshold: int,
    cid: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    epoch: int | None = None,
    kek: bytes | None = None,
    wrapped_kek_b64: str | None = None,
    gate_mode: int | None = None,
    encryption_version: int | None = None,
    market_cap_target: int | None = None,
    oracle_address: str | None = None,
) -> dict[str, Any]:
    """Encrypt bytes as a FEE blob. Returns blob + gate metadata dict."""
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
                chain=chain,
                token_address=token_address,
                threshold=threshold,
                cid=cid,
            )
        elif mode == GATE_MODE_MARKET_CAP:
            if market_cap_target is None or not oracle_address:
                raise ValueError(
                    "gate mode 4 requires market_cap_target and oracle_address"
                )
            kek, wrapped_kek_b64 = mint_market_cap_kek(
                chain=chain,
                token_address=token_address,
                threshold=threshold,
                epoch=effective_epoch,  # type: ignore[arg-type]
                market_cap_target=market_cap_target,
            )
        else:
            kek, wrapped_kek_b64 = mint_epoch_kek(
                chain=chain,
                token_address=token_address,
                threshold=threshold,
                epoch=effective_epoch,  # type: ignore[arg-type]
            )
    if len(kek) != 32:
        raise ValueError("KEK must be 32 bytes")
    cek, wrapped_cek, gate, kid = _seal(
        kek=kek,
        wrapped_kek_b64=wrapped_kek_b64,  # type: ignore[arg-type]
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=effective_epoch,
        cid=cid,
        gate_mode=mode,
        market_cap_target=market_cap_target,
        oracle_address=oracle_address,
    )
    cek_buf = bytearray(cek)
    try:
        base_nonce = os.urandom(7)
        envelope, aad = _encode_envelope(
            base_nonce=base_nonce,
            chunk_size=chunk_size,
            plaintext_length=len(plaintext),
            wrapped_cek=wrapped_cek,
            kid=kid,
        )
        aesgcm = AESGCM(bytes(cek_buf))
        count = _chunk_count(len(plaintext), chunk_size)
        body = bytearray()
        for i in range(count):
            chunk = plaintext[i * chunk_size : (i + 1) * chunk_size]
            nonce = _chunk_nonce(base_nonce, i, last=i == count - 1)
            body += aesgcm.encrypt(nonce, chunk, aad)
        key_hash = hashlib.sha256(bytes(cek_buf)).hexdigest()
    finally:
        _zeroize(cek_buf)
    return {
        "ciphertext_bytes": envelope + bytes(body),
        "encrypted_key_b64": wrapped_kek_b64,
        "key_hash": key_hash,
        "iv_b64": base64.b64encode(base_nonce).decode("ascii"),
        "gate": gate,
    }


def encrypt_file_fee(
    input_path: str | Path,
    output_path: str | Path,
    *,
    chain: str,
    token_address: str,
    threshold: int,
    cid: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    epoch: int | None = None,
    kek: bytes | None = None,
    wrapped_kek_b64: str | None = None,
    progress_callback: Any | None = None,
    gate_mode: int | None = None,
    encryption_version: int | None = None,
    market_cap_target: int | None = None,
    oracle_address: str | None = None,
) -> dict[str, Any]:
    """Stream-encrypt a file as a FEE blob (envelope || STREAM ciphertext)."""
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
                chain=chain,
                token_address=token_address,
                threshold=threshold,
                cid=cid,
            )
        elif mode == GATE_MODE_MARKET_CAP:
            if market_cap_target is None or not oracle_address:
                raise ValueError(
                    "gate mode 4 requires market_cap_target and oracle_address"
                )
            kek, wrapped_kek_b64 = mint_market_cap_kek(
                chain=chain,
                token_address=token_address,
                threshold=threshold,
                epoch=effective_epoch,  # type: ignore[arg-type]
                market_cap_target=market_cap_target,
            )
        else:
            kek, wrapped_kek_b64 = mint_epoch_kek(
                chain=chain,
                token_address=token_address,
                threshold=threshold,
                epoch=effective_epoch,  # type: ignore[arg-type]
            )
    if len(kek) != 32:
        raise ValueError("KEK must be 32 bytes")
    cek, wrapped_cek, gate, kid = _seal(
        kek=kek,
        wrapped_kek_b64=wrapped_kek_b64,  # type: ignore[arg-type]
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=effective_epoch,
        cid=cid,
        gate_mode=mode,
        market_cap_target=market_cap_target,
        oracle_address=oracle_address,
    )
    cek_buf = bytearray(cek)
    try:
        base_nonce = os.urandom(7)
        envelope, aad = _encode_envelope(
            base_nonce=base_nonce,
            chunk_size=chunk_size,
            plaintext_length=plaintext_length,
            wrapped_cek=wrapped_cek,
            kid=kid,
        )
        aesgcm = AESGCM(bytes(cek_buf))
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
                        progress_callback(
                            i,
                            (i + 1) * chunk_size if i < count - 1 else plaintext_length,
                        )
                if src.read(1) != b"":
                    raise RuntimeError("Source file grew during FEE encryption")
        except Exception:
            try:
                if dst_path.exists():
                    dst_path.unlink()
            except OSError:
                pass
            raise
        key_hash = hashlib.sha256(bytes(cek_buf)).hexdigest()
    finally:
        _zeroize(cek_buf)

    if mode == GATE_MODE_PER_CID:
        derivation_hex = compute_derivation_input_v1(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            cid=cid,
        ).hex()
    elif mode == GATE_MODE_MARKET_CAP:
        derivation_hex = compute_derivation_input_v4(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=effective_epoch,  # type: ignore[arg-type]
            market_cap_target=market_cap_target,  # type: ignore[arg-type]
        ).hex()
    else:
        derivation_hex = compute_derivation_input_v3(
            chain=chain,
            token_address=token_address,
            threshold=threshold,
            epoch=effective_epoch,  # type: ignore[arg-type]
        ).hex()
    logger.info(
        "FEE encrypt done chunks=%d chain=%s threshold=%d mode=%d epoch=%s cid=%s",
        count,
        chain,
        threshold,
        mode,
        str(effective_epoch) if effective_epoch is not None else "-",
        cid,
    )
    return {
        "data_to_encrypt_hash": derivation_hex,
        "encrypted_key_b64": wrapped_kek_b64,
        "key_hash": key_hash,
        "iv_b64": base64.b64encode(base_nonce).decode("ascii"),
        "gate": gate,
    }


# ── Decrypt (full, streaming, + range) ────────────────────────────────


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
        chunk = self._data[offset : offset + length]
        if len(chunk) != length:
            raise RuntimeError(f"Short read at {offset}: wanted {length}, got {len(chunk)}")
        return chunk


def _is_truncation_error(exc: ValueError) -> bool:
    """Heuristic: does *exc* look like a truncated-envelope CBOR failure?"""
    msg = str(exc).lower()
    return any(
        s in msg
        for s in (
            "premature",
            "truncat",
            "unexpected end",
            "unexpected eof",
            "not enough",
            "short",
        )
    )


def _read_envelope(source: RangeSource) -> FeeEnvelope:
    """Fetch and parse the envelope, doubling the prefix until it parses.

    Only truncation-like failures grow the prefix; any other FRC-0120
    violation is raised immediately so non-FEE input is not re-read to 1 MiB.
    """
    size = source.size()
    if size <= 0:
        raise ValueError("Empty input: not a FEE envelope")
    want = min(4096, size)
    while True:
        prefix = source.read_at(0, want)
        try:
            return parse_envelope(prefix)
        except ValueError as exc:
            if want >= size or want >= _MAX_ENVELOPE_BYTES:
                raise
            if not _is_truncation_error(exc):
                raise
            want = min(want * 2, size, _MAX_ENVELOPE_BYTES)


def _validate_cek(cek: bytes) -> None:
    if not isinstance(cek, (bytes, bytearray)) or len(cek) != 32 or bytes(cek) == b"\x00" * 32:
        raise ValueError("Invalid CEK: must be 32 non-zero bytes")


def _decrypt_chunk(
    aesgcm: AESGCM, env: FeeEnvelope, index: int, *, last: bool, chunk_ct: bytes
) -> bytes:
    nonce = _chunk_nonce(env.base_nonce, index, last=last)
    try:
        return aesgcm.decrypt(nonce, chunk_ct, env.aad)
    except InvalidTag as exc:
        raise RuntimeError(f"FEE AES-GCM verification failed on chunk {index}") from exc


def _decrypt_scheme1_body(env: FeeEnvelope, ciphertext: bytes, cek: bytes) -> bytes:
    _validate_cek(cek)
    _check_plaintext_length(env, len(ciphertext))
    aesgcm = AESGCM(bytes(cek))
    try:
        return aesgcm.decrypt(env.base_nonce, ciphertext, env.aad)
    except InvalidTag as exc:
        raise RuntimeError("FEE Scheme 1 AES-GCM verification failed") from exc


def _decrypt_all(env: FeeEnvelope, ciphertext: bytes, cek: bytes) -> bytes:
    _validate_cek(cek)
    if env.alg == ALG_A256GCM:
        return _decrypt_scheme1_body(env, ciphertext, cek)
    chunk_count, last_len = _layout(len(ciphertext), env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    aesgcm = AESGCM(bytes(cek))
    out = bytearray()
    for i in range(chunk_count):
        is_last = i == chunk_count - 1
        ct = ciphertext[i * stride : i * stride + (last_len if is_last else stride)]
        out += _decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=ct)
    return bytes(out)


def _decrypt_range_with_env(
    source: RangeSource, env: FeeEnvelope, offset: int, length: int, *, cek: bytes
) -> bytes:
    """Range-decrypt given an already-parsed envelope (single parse)."""
    _validate_cek(cek)
    blob_length = source.size()
    ciphertext_length = blob_length - env.envelope_length
    plaintext_size = _check_plaintext_length(env, ciphertext_length)
    if offset < 0 or length <= 0:
        raise ValueError("Range must be non-empty with offset >= 0")
    if offset + length > plaintext_size:
        raise ValueError(
            f"Range [{offset}, {offset + length}) exceeds plaintext size {plaintext_size}"
        )
    if env.alg == ALG_A256GCM:
        # Scheme 1 is not seekable; verify full AEAD tag before releasing slice.
        full_ct = source.read_at(env.envelope_length, ciphertext_length)
        full_pt = _decrypt_scheme1_body(env, full_ct, cek)
        return full_pt[offset : offset + length]

    chunk_count, last_len = _layout(ciphertext_length, env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    first = offset // env.chunk_size
    last = (offset + length - 1) // env.chunk_size
    aesgcm = AESGCM(bytes(cek))
    out = bytearray()
    for i in range(first, last + 1):
        is_last = i == chunk_count - 1
        ct_len = last_len if is_last else stride
        chunk_ct = source.read_at(env.envelope_length + i * stride, ct_len)
        out += _decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=chunk_ct)
    start = offset - first * env.chunk_size
    return bytes(out[start : start + length])


def decrypt_range_with_cek(
    source: RangeSource, offset: int, length: int, *, cek: bytes
) -> bytes:
    """Decrypt plaintext range ``[offset, offset+length)`` with a known CEK.

    Fetches only the envelope prefix and the affected chunks: O(chunk_size)
    for a fixed-size range in Scheme 2 (FRC-0120 Range Decryption).
    """
    _validate_cek(cek)
    if offset < 0 or length <= 0:
        raise ValueError("Range must be non-empty with offset >= 0")
    env = _read_envelope(source)
    return _decrypt_range_with_env(source, env, offset, length, cek=cek)


def decrypt_blob_with_cek(blob: bytes, *, cek: bytes) -> bytes:
    """Decrypt a whole FEE blob with a known CEK (supports Tag 16 and Tag 96, Scheme 1 & 2)."""
    _validate_cek(cek)
    env = parse_envelope(blob)
    ciphertext = blob[env.envelope_length :]
    _check_plaintext_length(env, len(ciphertext))
    return _decrypt_all(env, ciphertext, cek)


def decrypt_blob_with_x25519(
    blob: bytes, *, private_key_bytes: bytes, kid: bytes | None = None
) -> bytes:
    """Decrypt a whole FEE blob using an X25519 recipient private key (alg ``-31``)."""
    env = parse_envelope(blob)
    cek_buf = bytearray(env.unwrap_cek_x25519(private_key_bytes, kid=kid))
    try:
        ciphertext = blob[env.envelope_length :]
        _check_plaintext_length(env, len(ciphertext))
        return _decrypt_all(env, ciphertext, bytes(cek_buf))
    finally:
        _zeroize(cek_buf)


def _resolve_cek(
    *,
    metadata: dict[str, Any],
    env: FeeEnvelope,
    cache: GateKeyCache | None,
) -> bytearray:
    """Recover the VetKD KEK from gate metadata and unwrap the per-file CEK.

    Zeroizes the intermediate KEK buffer immediately after ``unwrap_cek``
    and returns the CEK as a mutable ``bytearray`` so callers zeroize it too.
    """
    kek_buf = bytearray(unwrap_kek(metadata=metadata, cache=cache))
    try:
        expected_kid = _kid_from_metadata(metadata)
        cek = env.unwrap_cek(bytes(kek_buf), kid=expected_kid)
        return bytearray(cek)
    finally:
        _zeroize(kek_buf)


def decrypt_range(
    source: RangeSource,
    offset: int,
    length: int,
    *,
    metadata: dict[str, Any],
    cache: GateKeyCache | None = None,
) -> bytes:
    """Range-decrypt from a seekable source using gate metadata (modes 1, 3, and 4)."""
    if offset < 0 or length <= 0:
        raise ValueError("Range must be non-empty with offset >= 0")
    env = _read_envelope(source)
    cek_buf = _resolve_cek(metadata=metadata, env=env, cache=cache)
    try:
        return _decrypt_range_with_env(source, env, offset, length, cek=bytes(cek_buf))
    finally:
        _zeroize(cek_buf)


def decrypt_bytes_fee(
    blob: bytes, *, metadata: dict[str, Any], cache: GateKeyCache | None = None
) -> bytes:
    """Decrypt a whole FEE blob using gate metadata (modes 1, 3, and 4)."""
    from haven_cli.crypto.car_extract import extract_car_bytes

    raw_blob = extract_car_bytes(blob)
    env = parse_envelope(raw_blob)
    cek_buf = _resolve_cek(metadata=metadata, env=env, cache=cache)
    try:
        ciphertext = raw_blob[env.envelope_length :]
        _check_plaintext_length(env, len(ciphertext))
        return _decrypt_all(env, ciphertext, bytes(cek_buf))
    finally:
        _zeroize(cek_buf)


def decrypt_cid_fee(
    encrypted_cid_b64: str,
    *,
    cid_gate: dict[str, Any],
    cache: GateKeyCache | None = None,
) -> str:
    """Decrypt a base64-encoded FEE-encrypted CID string using ``cid_gate`` metadata."""
    if not encrypted_cid_b64 or not isinstance(encrypted_cid_b64, str):
        raise ValueError("encrypted_cid_b64 must be a non-empty base64 string")
    try:
        blob = base64.b64decode(encrypted_cid_b64.strip(), validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid base64 encrypted CID: {exc}") from exc
    plaintext = decrypt_bytes_fee(blob, metadata=cid_gate, cache=cache)
    return plaintext.decode("utf-8")


def decrypt_file_fee(
    input_path: str | Path,
    output_path: str | Path,
    *,
    metadata: dict[str, Any],
    cache: GateKeyCache | None = None,
    chunk_buffer: int = 4 * 1024 * 1024,
    progress_callback: Any | None = None,
) -> None:
    """Stream-decrypt a FEE file (or CARv1-wrapped FEE piece) to ``output_path``.

    * Automatically detects and extracts CARv1 containers (single-block or
      multi-block UnixFS) downloaded from Filecoin Onchain Cloud before
      parsing the FEE envelope.
    * Writes to a temporary file in the destination directory and atomically
      replaces ``output_path`` only after every chunk's AEAD tag verifies,
      ensuring partial/unauthenticated plaintext is never exposed on failure
      (FRC-0120 Streaming Decryption requirement).
    """
    from haven_cli.crypto.car_extract import extract_car_file, is_car_v1_prefix

    _ = chunk_buffer
    orig_src_path, dst_path = Path(input_path), Path(output_path)

    extracted_tmp: Path | None = None
    src_path = orig_src_path
    with orig_src_path.open("rb") as probe:
        head = probe.read(4096)
    if is_car_v1_prefix(head):
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        car_fd, car_tmp_name = tempfile.mkstemp(
            dir=str(dst_path.parent), prefix=dst_path.name + ".fee-payload.", suffix=".tmp"
        )
        os.close(car_fd)
        extracted_tmp = Path(car_tmp_name)
        try:
            extract_car_file(orig_src_path, extracted_tmp)
            src_path = extracted_tmp
        except Exception:
            try:
                if extracted_tmp.exists():
                    extracted_tmp.unlink()
            except OSError:
                pass
            raise

    cek_buf: bytearray | None = None
    tmp_path: Path | None = None
    try:
        source = FileRangeSource(src_path)
        env = _read_envelope(source)
        ciphertext_length = source.size() - env.envelope_length
        plaintext_size = _check_plaintext_length(env, ciphertext_length)
        cek_buf = _resolve_cek(metadata=metadata, env=env, cache=cache)

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dst_path.parent), prefix=dst_path.name + ".", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)

        if env.alg == ALG_A256GCM:
            with src_path.open("rb") as src, os.fdopen(fd, "wb") as dst:
                src.seek(env.envelope_length)
                ct = src.read(ciphertext_length)
                if len(ct) != ciphertext_length:
                    raise RuntimeError("Truncated FEE Scheme 1 ciphertext")
                pt = _decrypt_scheme1_body(env, ct, bytes(cek_buf))
                dst.write(pt)
                if progress_callback is not None:
                    progress_callback(0, len(pt), plaintext_size)
        else:
            chunk_count, last_len = _layout(ciphertext_length, env.chunk_size)
            stride = env.chunk_size + TAG_LEN
            aesgcm = AESGCM(bytes(cek_buf))
            bytes_written = 0
            with src_path.open("rb") as src, os.fdopen(fd, "wb") as dst:
                src.seek(env.envelope_length)
                for i in range(chunk_count):
                    is_last = i == chunk_count - 1
                    expected = last_len if is_last else stride
                    ct = src.read(expected)
                    if len(ct) != expected:
                        raise RuntimeError(f"Truncated FEE ciphertext at chunk {i}")
                    pt_chunk = _decrypt_chunk(
                        aesgcm, env, i, last=is_last, chunk_ct=ct
                    )
                    dst.write(pt_chunk)
                    bytes_written += len(pt_chunk)
                    if progress_callback is not None:
                        progress_callback(i, bytes_written, plaintext_size)
                if src.read(1) != b"":
                    raise RuntimeError("Trailing bytes after final FEE chunk")

        os.replace(tmp_path, dst_path)
    except Exception:
        if tmp_path is not None:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
        raise
    finally:
        if cek_buf is not None:
            _zeroize(cek_buf)
        if extracted_tmp is not None:
            try:
                if extracted_tmp.exists():
                    extracted_tmp.unlink()
            except OSError:
                pass


__all__ = [
    "ALG_A256GCM",
    "ALG_STREAM",
    "ALG_A256KW",
    "ALG_ECDH_ES_A256KW",
    "TYP_FEE",
    "DEFAULT_CHUNK_SIZE",
    "GATE_MODE_PER_CID",
    "GATE_MODE_PER_EPOCH",
    "GATE_MODE_MARKET_CAP",
    "EcdhRecipient",
    "FeeEnvelope",
    "RangeSource",
    "FileRangeSource",
    "BytesRangeSource",
    "parse_envelope",
    "is_fee_blob",
    "mint_epoch_kek",
    "mint_cid_kek_fee",
    "mint_market_cap_kek",
    "unwrap_epoch_kek",
    "unwrap_cid_kek",
    "unwrap_market_cap_kek",
    "unwrap_kek",
    "encrypt_bytes_fee",
    "encrypt_file_fee",
    "decrypt_bytes_fee",
    "decrypt_cid_fee",
    "decrypt_file_fee",
    "decrypt_range",
    "decrypt_range_with_cek",
    "decrypt_blob_with_cek",
    "decrypt_blob_with_x25519",
]
