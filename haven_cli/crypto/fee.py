"""Filecoin Encryption Envelope (FEE, FRC-0120) — Haven's only ciphertext format.

Implements FEE scheme 2 (chunked AES-256-GCM with the STREAM construction,
COSE alg ``-65793``) as specified in ``FRCs/frc-0120.md`` and wire-compatible
with ``filecoin-project/go-fee`` (see ``tests/crypto/fixtures/fee-vectors``).

Wire format: ``blob = COSE envelope (CBOR, tag 96) || STREAM ciphertext``.

Key management is composed at the wrapped-CEK boundary (HavenCTO, FIPs
Discussion #1253): the VetKD epoch key acts as the KEK; every file gets a
fresh random CEK wrapped with A256KW (recipient alg ``-5``) inside the
envelope. One VetKD key release per ``(chain, token, threshold, epoch)``
bucket therefore unwraps any number of files, while no CEK is ever reused
(FRC-0120 CEK requirements).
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
from haven_cli.crypto.gate_key_cache import GateKeyCache, gate_key_cache as _default_cache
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
_LABEL_CTY = 3
_LABEL_KID = 4
_LABEL_IV = 5
_LABEL_TYP = 16
_LABEL_CHUNK_SIZE = -1
_LABEL_PLAINTEXT_LENGTH = -65789
_LABEL_APP_METADATA = -65792
_FEE_CONTENT_LABELS = frozenset(
    {_LABEL_ALG, _LABEL_CTY, _LABEL_KID, _LABEL_IV, _LABEL_TYP,
     _LABEL_CHUNK_SIZE, _LABEL_PLAINTEXT_LENGTH, _LABEL_APP_METADATA, 2, 6}
)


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


def _kid_for_gate(*, chain: str, token_address: str, threshold: int, epoch: int) -> bytes:
    derivation = compute_derivation_input_v3(
        chain=chain, token_address=token_address, threshold=threshold, epoch=epoch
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

    def unwrap_cek(self, kek: bytes) -> bytes:
        """Unwrap the CEK with an A256KW KEK. Tries kid-matched, then all."""
        if len(kek) != 32:
            raise ValueError("KEK must be 32 bytes")
        last_exc: Exception | None = None
        for _kid, wrapped in self.recipients:
            if len(wrapped) != 40:
                raise ValueError("Malformed A256KW wrapped CEK (expected 40 bytes)")
            try:
                cek = aes_key_unwrap(kek, wrapped)
            except Exception as exc:  # wrong KEK for this recipient
                last_exc = exc
                continue
            if len(cek) != 32 or cek == b"\x00" * 32:
                raise ValueError("Unwrapped CEK is invalid")
            return cek
        raise RuntimeError("No A256KW recipient could be unwrapped with this KEK") from last_exc


def parse_envelope(prefix: bytes) -> FeeEnvelope:
    """Parse and validate a FEE envelope from a blob prefix.

    ``prefix`` may contain trailing ciphertext bytes; only the first CBOR
    item is consumed. Raises ``ValueError`` on any FRC-0120 violation.
    """
    fp = io.BytesIO(prefix)
    try:
        tagged = cbor2.CBORDecoder(fp).decode()
    except Exception as exc:
        raise ValueError(f"Invalid FEE envelope CBOR: {exc}") from exc
    envelope_length = fp.tell()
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
    try:
        protected = cbor2.loads(protected_b)
    except Exception as exc:
        raise ValueError(f"Invalid protected header CBOR: {exc}") from exc
    if not isinstance(protected, Mapping):
        raise ValueError("Protected header must be a map")
    if not isinstance(unprotected, Mapping):
        raise ValueError("Unprotected header must be a map")
    leaked = _FEE_CONTENT_LABELS.intersection(unprotected.keys())
    if leaked:
        raise ValueError(f"FEE content parameters in unprotected header: {sorted(leaked)}")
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

    recipients: list[tuple[bytes | None, bytes]] = []
    for raw in recipients_raw:
        r_protected, r_unprotected, r_ciphertext = list(raw)
        alg = None
        kid = None
        if r_protected:
            r_prot_map = cbor2.loads(bytes(r_protected))
            alg = r_prot_map.get(_LABEL_ALG, alg)
            kid = r_prot_map.get(_LABEL_KID, kid)
        if isinstance(r_unprotected, Mapping):
            alg = r_unprotected.get(_LABEL_ALG, alg)
            kid = r_unprotected.get(_LABEL_KID, kid)
        if alg == ALG_A256KW:
            recipients.append(
                (bytes(kid) if isinstance(kid, (bytes, bytearray)) else None,
                 bytes(r_ciphertext))
            )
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


# ── Key management (VetKD epoch KEK) ─────────────────────────────────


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


# ── Encrypt ───────────────────────────────────────────────────────────


def _seal(
    *, kek: bytes, wrapped_kek_b64: str, chain: str, token_address: str,
    threshold: int, epoch: int, cid: str,
) -> tuple[bytes, bytes, dict[str, Any], bytes]:
    cek = _fresh_cek()
    wrapped_cek = aes_key_wrap(kek, cek)
    kid = _kid_for_gate(
        chain=chain, token_address=token_address, threshold=threshold, epoch=epoch
    )
    gate = build_gate_metadata_v3(
        cid=cid, chain=chain, token_address=token_address, threshold=threshold,
        epoch=epoch, encrypted_aes_key_b64=wrapped_kek_b64,
    )
    return cek, wrapped_cek, gate, kid


def encrypt_bytes_fee(
    plaintext: bytes, *, chain: str, token_address: str, threshold: int,
    cid: str, chunk_size: int = DEFAULT_CHUNK_SIZE, epoch: int | None = None,
    kek: bytes | None = None, wrapped_kek_b64: str | None = None,
) -> dict[str, Any]:
    """Encrypt bytes as a FEE blob. Returns blob + v3 gate metadata dict."""
    chunk_size = _validate_chunk_size(chunk_size)
    effective_epoch = _resolve_effective_epoch(threshold, epoch)
    if (kek is None) != (wrapped_kek_b64 is None):
        raise ValueError("kek and wrapped_kek_b64 must be supplied together")
    if kek is None:
        kek, wrapped_kek_b64 = mint_epoch_kek(
            chain=chain, token_address=token_address,
            threshold=threshold, epoch=effective_epoch,
        )
    if len(kek) != 32:
        raise ValueError("KEK must be 32 bytes")
    cek, wrapped_cek, gate, kid = _seal(
        kek=kek, wrapped_kek_b64=wrapped_kek_b64, chain=chain,  # type: ignore[arg-type]
        token_address=token_address, threshold=threshold,
        epoch=effective_epoch, cid=cid,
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
) -> dict[str, Any]:
    """Stream-encrypt a file as a FEE blob (envelope || STREAM ciphertext)."""
    chunk_size = _validate_chunk_size(chunk_size)
    src_path, dst_path = Path(input_path), Path(output_path)
    plaintext_length = src_path.stat().st_size
    effective_epoch = _resolve_effective_epoch(threshold, epoch)
    if (kek is None) != (wrapped_kek_b64 is None):
        raise ValueError("kek and wrapped_kek_b64 must be supplied together")
    if kek is None:
        kek, wrapped_kek_b64 = mint_epoch_kek(
            chain=chain, token_address=token_address,
            threshold=threshold, epoch=effective_epoch,
        )
    if len(kek) != 32:
        raise ValueError("KEK must be 32 bytes")
    cek, wrapped_cek, gate, kid = _seal(
        kek=kek, wrapped_kek_b64=wrapped_kek_b64, chain=chain,  # type: ignore[arg-type]
        token_address=token_address, threshold=threshold,
        epoch=effective_epoch, cid=cid,
    )
    base_nonce = os.urandom(7)
    envelope, aad = _encode_envelope(
        base_nonce=base_nonce, chunk_size=chunk_size,
        plaintext_length=plaintext_length, wrapped_cek=wrapped_cek, kid=kid,
    )
    aesgcm = AESGCM(cek)
    count = _chunk_count(plaintext_length, chunk_size)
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
    logger.info(
        "FEE encrypt done chunks=%d chain=%s threshold=%d epoch=%d cid=%s",
        count, chain, threshold, effective_epoch, cid,
    )
    return {
        "data_to_encrypt_hash": compute_derivation_input_v3(
            chain=chain, token_address=token_address,
            threshold=threshold, epoch=effective_epoch,
        ).hex(),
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


def _read_envelope(source: RangeSource) -> FeeEnvelope:
    """Fetch and parse the envelope, doubling the prefix until it parses."""
    size = source.size()
    want = min(4096, size)
    while True:
        prefix = source.read_at(0, want)
        try:
            return parse_envelope(prefix)
        except ValueError:
            # Only an incomplete envelope benefits from a larger prefix.
            if want >= size or want >= 1024 * 1024:
                raise
            want = min(want * 2, size, 1024 * 1024)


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
    kek = unwrap_epoch_kek(metadata=metadata, cache=cache)
    return env.unwrap_cek(kek)


def decrypt_range(
    source: RangeSource, offset: int, length: int, *,
    metadata: dict[str, Any], cache: GateKeyCache | None = None,
) -> bytes:
    """Range-decrypt from a seekable source using v3 gate metadata."""
    env = _read_envelope(source)
    cek = _resolve_cek(metadata=metadata, env=env, cache=cache)
    return decrypt_range_with_cek(source, offset, length, cek=cek)


def decrypt_bytes_fee(
    blob: bytes, *, metadata: dict[str, Any], cache: GateKeyCache | None = None
) -> bytes:
    """Decrypt a whole FEE blob using v3 gate metadata."""
    env = parse_envelope(blob)
    cek = _resolve_cek(metadata=metadata, env=env, cache=cache)
    return _decrypt_all(env, blob[env.envelope_length:], cek)


def decrypt_file_fee(
    input_path: str | Path, output_path: str | Path, *,
    metadata: dict[str, Any], cache: GateKeyCache | None = None,
    chunk_buffer: int = 4 * 1024 * 1024,
) -> None:
    """Stream-decrypt a FEE file to ``output_path`` (bounded memory)."""
    src_path, dst_path = Path(input_path), Path(output_path)
    source = FileRangeSource(src_path)
    env = _read_envelope(source)
    cek = _resolve_cek(metadata=metadata, env=env, cache=cache)
    ciphertext_length = source.size() - env.envelope_length
    _check_plaintext_length(env, ciphertext_length)
    chunk_count, last_len = _layout(ciphertext_length, env.chunk_size)
    stride = env.chunk_size + TAG_LEN
    aesgcm = AESGCM(cek)
    with src_path.open("rb") as src, dst_path.open("wb") as dst:
        src.seek(env.envelope_length)
        for i in range(chunk_count):
            is_last = i == chunk_count - 1
            ct = src.read(last_len if is_last else stride)
            expected = last_len if is_last else stride
            if len(ct) != expected:
                raise RuntimeError(f"Truncated FEE ciphertext at chunk {i}")
            dst.write(_decrypt_chunk(aesgcm, env, i, last=is_last, chunk_ct=ct))


__all__ = [
    "ALG_STREAM", "ALG_A256KW", "TYP_FEE", "DEFAULT_CHUNK_SIZE",
    "FeeEnvelope", "RangeSource", "FileRangeSource", "BytesRangeSource",
    "parse_envelope", "is_fee_blob", "mint_epoch_kek", "unwrap_epoch_kek",
    "encrypt_bytes_fee", "encrypt_file_fee", "decrypt_bytes_fee",
    "decrypt_file_fee", "decrypt_range", "decrypt_range_with_cek",
    "decrypt_blob_with_cek",
]
