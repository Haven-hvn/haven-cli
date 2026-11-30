"""H1/M1/M2/L1/L2 coverage: dual gate modes, strict parser, atomic output."""

from __future__ import annotations

import base64
from pathlib import Path

import cbor2
import pytest

import haven_cli.crypto.fee as fee
from haven_cli.crypto.fee import (
    BytesRangeSource,
    decrypt_bytes_fee,
    decrypt_file_fee,
    encrypt_bytes_fee,
    parse_envelope,
)
from haven_cli.crypto.gate_key_cache import GateKeyCache

CHAIN = "EthMainnet"
TOKEN = "0x" + "ab" * 20
CID = "bafyFeeTest"
CHUNK = 4096


@pytest.fixture
def stub_both_modes(monkeypatch):
    """Stub v1 + v3 IBE/unwrap so both gate modes round-trip without vetkd_py."""
    state = {"unwrap_calls": 0}

    def fake_ibe_v3(aes_key: bytes, derivation_input: bytes) -> bytes:
        return b"FAKEIBE3|" + aes_key

    def fake_unwrap_v3(*, chain, token_address, threshold, epoch,
                       encrypted_aes_key_b64, cache) -> bytes:
        state["unwrap_calls"] += 1
        raw = base64.b64decode(encrypted_aes_key_b64)
        assert raw.startswith(b"FAKEIBE3|")
        return raw[len(b"FAKEIBE3|"):]

    def fake_mint_cid(*, chain, token_address, threshold, cid):
        import os
        raw = os.urandom(32)
        return raw, base64.b64encode(b"FAKEIBE1|" + raw).decode("ascii")

    def fake_unwrap_cid(*, metadata) -> bytes:
        raw = base64.b64decode(metadata["encryptedAesKey"])
        assert raw.startswith(b"FAKEIBE1|")
        return raw[len(b"FAKEIBE1|"):]

    monkeypatch.setattr(fee, "_ibe_encrypt_aes_key_v3", fake_ibe_v3)
    monkeypatch.setattr(fee, "_unwrap_aes_key_v3", fake_unwrap_v3)
    monkeypatch.setattr(fee, "mint_cid_kek", fake_mint_cid)
    monkeypatch.setattr(fee, "unwrap_cid_kek", fake_unwrap_cid)
    return state


def test_mode1_bytes_round_trip(stub_both_modes) -> None:
    result = encrypt_bytes_fee(
        b"mode1 payload" * 100, chain=CHAIN, token_address=TOKEN,
        threshold=1, cid=CID, chunk_size=CHUNK, gate_mode=1,
    )
    assert result["gate"]["version"] == 1
    assert "epoch" not in result["gate"]
    cache = GateKeyCache(persist_path=None)
    out = decrypt_bytes_fee(result["ciphertext_bytes"], metadata=result["gate"], cache=cache)
    assert out == b"mode1 payload" * 100


def test_mode1_rejects_epoch(stub_both_modes) -> None:
    with pytest.raises(ValueError):
        encrypt_bytes_fee(
            b"x", chain=CHAIN, token_address=TOKEN, threshold=1, cid=CID,
            chunk_size=CHUNK, epoch=7, gate_mode=1,
        )


def test_mode3_gate_has_epoch(stub_both_modes) -> None:
    result = encrypt_bytes_fee(
        b"mode3 payload", chain=CHAIN, token_address=TOKEN,
        threshold=1, cid=CID, chunk_size=CHUNK, epoch=7, gate_mode=3,
    )
    assert result["gate"]["version"] == 3
    assert result["gate"]["epoch"] == 7


def test_decrypt_bytes_rejects_plaintext_length_mismatch(stub_both_modes) -> None:
    result = encrypt_bytes_fee(
        b"hello world", chain=CHAIN, token_address=TOKEN,
        threshold=1, cid=CID, chunk_size=CHUNK, epoch=7,
    )
    env = parse_envelope(result["ciphertext_bytes"])
    # Flip protected plaintext_length to a wrong value, re-encode envelope.
    import io
    fp = io.BytesIO(result["ciphertext_bytes"][:env.envelope_length])
    tagged = cbor2.CBORDecoder(fp).decode()
    prot_b, unprot, ct_field, recips = list(tagged.value)
    prot = cbor2.loads(prot_b)
    prot = dict(prot)
    prot[-65789] = 999  # wrong length over an 11-byte body
    new_prot_b = cbor2.dumps(prot)
    new_env = cbor2.dumps(cbor2.CBORTag(96, [new_prot_b, unprot, ct_field, list(recips)]))
    tampered = new_env + result["ciphertext_bytes"][env.envelope_length:]
    # The envelope parses (declared length is internally consistent as CBOR)
    # but full decryption must fail the plaintext_length check or AEAD check.
    with pytest.raises((ValueError, RuntimeError)):
        decrypt_bytes_fee(tampered, metadata=result["gate"], cache=GateKeyCache(persist_path=None))


def test_decrypt_file_atomic_on_failure(stub_both_modes, tmp_path: Path) -> None:
    src = tmp_path / "in.bin"
    src.write_bytes(b"A" * (CHUNK * 2))
    enc = tmp_path / "in.bin.fee"
    result = fee.encrypt_file_fee(
        src, enc, chain=CHAIN, token_address=TOKEN, threshold=1, cid=CID,
        chunk_size=CHUNK, epoch=7,
    )
    # Tamper the last chunk.
    blob = bytearray(enc.read_bytes())
    env = parse_envelope(bytes(blob))
    blob[len(blob) - 5] ^= 0xFF
    enc.write_bytes(bytes(blob))
    out = tmp_path / "out.bin"
    with pytest.raises((RuntimeError, ValueError)):
        decrypt_file_fee(enc, out, metadata=result["gate"], cache=GateKeyCache(persist_path=None))
    # No partial plaintext: either absent or empty (temp+replace never lands).
    assert (not out.exists()) or out.stat().st_size == 0
    # Underlying good plaintext length for reference.
    assert env.plaintext_length == CHUNK * 2


def _envelope_with_protected(prot: dict, recips: list) -> bytes:
    prot_b = cbor2.dumps(prot)
    return cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, recips]))


def _good_recip() -> list:
    return [b"", {1: -5, 4: b"K" * 16}, b"X" * 40]


def test_parser_rejects_trailing_protected_bytes() -> None:
    import os
    base = os.urandom(7)
    prot_b = cbor2.dumps({1: -65793, 16: "application/vnd.filecoin-encryption+cose",
                          5: base, -1: 262144, -65789: 11}) + b"\x00"
    blob = cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, [_good_recip()]]))
    with pytest.raises(ValueError):
        parse_envelope(blob)


def test_parser_rejects_duplicate_keys() -> None:
    dup = bytes([0xA2, 0x01, 0x01, 0x01, 0x02])
    blob = cbor2.dumps(cbor2.CBORTag(96, [dup, {}, None, [_good_recip()]]))
    with pytest.raises(ValueError):
        parse_envelope(blob)


def test_parser_rejects_unknown_crit() -> None:
    import os
    base = os.urandom(7)
    prot = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
            5: base, -1: 262144, -65789: 11, 2: [999]}
    with pytest.raises(ValueError):
        parse_envelope(_envelope_with_protected(prot, [_good_recip()]))


def test_parser_rejects_partial_iv() -> None:
    import os
    base = os.urandom(7)
    prot = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
            5: base, -1: 262144, -65789: 11, 6: b"xx"}
    with pytest.raises(ValueError):
        parse_envelope(_envelope_with_protected(prot, [_good_recip()]))
    # Unprotected partial IV also rejected.
    prot_ok = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
               5: base, -1: 262144, -65789: 11}
    blob = cbor2.dumps(cbor2.CBORTag(96, [cbor2.dumps(prot_ok), {6: b"xx"}, None, [_good_recip()]]))
    with pytest.raises(ValueError):
        parse_envelope(blob)


def test_parser_rejects_empty_recipients() -> None:
    import os
    base = os.urandom(7)
    prot = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
            5: base, -1: 262144, -65789: 11}
    with pytest.raises(ValueError):
        parse_envelope(_envelope_with_protected(prot, []))


def test_parser_rejects_a256kw_protected_alg() -> None:
    import os
    base = os.urandom(7)
    prot = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
            5: base, -1: 262144, -65789: 11}
    bad = [cbor2.dumps({1: -5}), {4: b"K" * 16}, b"X" * 40]
    with pytest.raises(ValueError):
        parse_envelope(_envelope_with_protected(prot, [bad]))


def test_parser_rejects_nil_recipient_ciphertext() -> None:
    import os
    base = os.urandom(7)
    prot = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
            5: base, -1: 262144, -65789: 11}
    nil_recip = [b"", {1: -5}, None]
    with pytest.raises(ValueError):
        parse_envelope(_envelope_with_protected(prot, [nil_recip]))


def test_parser_accepts_content_kid_cty() -> None:
    """kid(4)/cty(3) in protected are NOT forbidden (interop)."""
    import os
    base = os.urandom(7)
    prot = {1: -65793, 16: "application/vnd.filecoin-encryption+cose",
            5: base, -1: 262144, -65789: 11, 4: b"content-kid", 3: "text/plain"}
    env = parse_envelope(_envelope_with_protected(prot, [_good_recip()]))
    assert env.chunk_size == 262144


def test_unwrap_skips_malformed_recipient() -> None:
    from cryptography.hazmat.primitives.keywrap import aes_key_wrap
    kek = b"\x11" * 32
    cek = b"\x22" * 32
    good = aes_key_wrap(kek, cek)
    env = fee.FeeEnvelope(
        envelope_length=10, chunk_size=262144, base_nonce=b"1234567",
        plaintext_length=None, aad=b"aad",
        recipients=((None, b"short"), (None, good)),
    )
    assert env.unwrap_cek(kek) == cek


def test_vetkey_cache_one_release_per_epoch(monkeypatch) -> None:
    """8 decrypts across 2 epochs cost 2 canister requests (GateKeyCache)."""
    import haven_cli.crypto.haven_aol_v3 as v3_mod
    from haven_cli.crypto.gate_key_cache import CachedVetKey, GateKeyCache

    calls: list[int] = []

    def fake_request(*, chain, token_address, threshold, epoch):
        calls.append(epoch)
        return type("R", (), {
            "encrypted_key": b"E" * 48,
            "verification_key": b"V" * 96,
        })()

    def fake_unwrap(*, encrypted_canister_key, verification_key_b64,
                    derivation_input, encrypted_aes_key_b64) -> bytes:
        return b"K" * 32

    monkeypatch.setattr(v3_mod, "request_decryption_key_v3", fake_request)
    monkeypatch.setattr(
        "haven_cli.crypto.haven_aol_local._vetkd_unwrap_aes_key", fake_unwrap
    )
    # haven_aol_v3 imports the symbol directly; patch there too.
    monkeypatch.setattr(v3_mod, "_vetkd_unwrap_aes_key", fake_unwrap)
    import haven_cli.crypto.haven_aol_local as local_mod
    monkeypatch.setattr(local_mod, "_vetkd_unwrap_aes_key", fake_unwrap)

    cache = GateKeyCache(persist_path=None)
    for _ in range(4):
        v3_mod._unwrap_aes_key_v3(
            chain=CHAIN, token_address=TOKEN, threshold=1, epoch=7,
            encrypted_aes_key_b64="QUJDRA==", cache=cache,
        )
    for _ in range(4):
        v3_mod._unwrap_aes_key_v3(
            chain=CHAIN, token_address=TOKEN, threshold=1, epoch=8,
            encrypted_aes_key_b64="QUJDRA==", cache=cache,
        )
    assert sorted(calls) == [7, 8]


def test_arkiv_sync_mode1_has_no_epoch() -> None:
    from haven_cli.crypto.gate_metadata import build_gate_metadata
    from haven_cli.services.arkiv_sync import _build_attributes
    from haven_cli.pipeline.context import PipelineContext
    gate = build_gate_metadata(
        cid="bafyMode1", chain=CHAIN, token_address=TOKEN, threshold=5,
        encrypted_aes_key_b64="QUJDRA==",
    )
    ctx = PipelineContext(source_path="x.mp4", options={})
    from haven_cli.pipeline.context import EncryptionMetadata
    ctx.encryption_metadata = EncryptionMetadata(gate=gate)
    attrs = _build_attributes(ctx)
    assert attrs["gate_type"] == 1
    assert "gate_epoch" not in attrs
    assert attrs["gate_threshold"] == 5
