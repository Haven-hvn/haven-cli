"""FEE (FRC-0120) tests — Haven's only encryption format.

Covers: go-fee cross-implementation vectors, self round-trips, range
decryption boundaries, tamper rejection, and the VetKD epoch-KEK /
per-file-CEK composition with stubbed IBE primitives (no vetkd_py needed).
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

import haven_cli.crypto.fee as fee
from haven_cli.crypto.fee import (
    BytesRangeSource,
    FileRangeSource,
    decrypt_blob_with_cek,
    decrypt_bytes_fee,
    decrypt_file_fee,
    decrypt_range,
    decrypt_range_with_cek,
    encrypt_bytes_fee,
    encrypt_file_fee,
    parse_envelope,
)
from haven_cli.crypto.gate_key_cache import GateKeyCache

CHAIN = "EthMainnet"
TOKEN = "0x" + "ab" * 20
CID = "bafyFeeTest"
FIXTURES = Path(__file__).parent / "fixtures" / "fee-vectors"
CHUNK = 4096


# ── VetKD stubs ──────────────────────────────────────────────────────


@pytest.fixture
def stub_kek_flow(monkeypatch):
    """Fake IBE wrap/unwrap so encrypt→decrypt round-trips without vetkd_py.

    Wrap: ``b"FAKEIBE|" + kek`` (test-only; unwrap reverses by stripping).
    Returns a state dict counting unwrap calls.
    """
    state = {"unwrap_calls": 0, "ibe_inputs": []}

    def fake_ibe(aes_key: bytes, derivation_input: bytes) -> bytes:
        state["ibe_inputs"].append((aes_key, bytes(derivation_input)))
        return b"FAKEIBE|" + aes_key

    def fake_unwrap(*, chain, token_address, threshold, epoch,
                    encrypted_aes_key_b64, cache) -> bytes:
        state["unwrap_calls"] += 1
        raw = base64.b64decode(encrypted_aes_key_b64)
        assert raw.startswith(b"FAKEIBE|")
        return raw[len(b"FAKEIBE|"):]

    monkeypatch.setattr(fee, "_ibe_encrypt_aes_key_v3", fake_ibe)
    monkeypatch.setattr(fee, "_unwrap_aes_key_v3", fake_unwrap)
    return state


def _encrypt(tmp_path: Path, data: bytes, name: str = "in.bin", **kw):
    src = tmp_path / name
    src.write_bytes(data)
    out = tmp_path / (name + ".fee")
    result = encrypt_file_fee(
        src, out, chain=CHAIN, token_address=TOKEN, threshold=1, cid=CID,
        chunk_size=CHUNK, epoch=7, **kw,
    )
    return out, result


# ── go-fee cross-implementation vectors ──────────────────────────────


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.iterdir()))
def test_go_fee_vectors_full_decrypt(name: str) -> None:
    d = FIXTURES / name
    meta = json.loads((d / "meta.json").read_text())
    blob = (d / "blob.bin").read_bytes()
    plaintext = (d / "plaintext.bin").read_bytes()
    assert decrypt_blob_with_cek(blob, cek=bytes.fromhex(meta["cek_hex"])) == plaintext


@pytest.mark.parametrize("name", ["multi-chunk-go", "multi-chunk-ts", "exact-multiple-go"])
def test_go_fee_vectors_range_decrypt(name: str) -> None:
    d = FIXTURES / name
    meta = json.loads((d / "meta.json").read_text())
    blob = (d / "blob.bin").read_bytes()
    plaintext = (d / "plaintext.bin").read_bytes()
    src = BytesRangeSource(blob)
    cek = bytes.fromhex(meta["cek_hex"])
    assert decrypt_range_with_cek(src, 100, 5000, cek=cek) == plaintext[100:5100]
    assert decrypt_range_with_cek(src, 0, 1, cek=cek) == plaintext[:1]
    tail = len(plaintext) - 37
    assert decrypt_range_with_cek(src, tail, 37, cek=cek) == plaintext[tail:]


@pytest.mark.parametrize("name", ["multi-recipient-go", "kidless-recipient-go"])
def test_go_fee_vectors_a256kw_unwrap(name: str) -> None:
    d = FIXTURES / name
    meta = json.loads((d / "meta.json").read_text())
    env = parse_envelope((d / "blob.bin").read_bytes())
    recipient = next(r for r in meta["recipients"] if r["kind"] == "a256kw")
    cek = env.unwrap_cek(bytes.fromhex(recipient["a256kw_kek_hex"]))
    assert cek.hex() == meta["cek_hex"]


# ── Self round-trips ─────────────────────────────────────────────────


def test_bytes_round_trip(stub_kek_flow, tmp_path: Path) -> None:
    result = encrypt_bytes_fee(
        b"hello fee world" * 500, chain=CHAIN, token_address=TOKEN,
        threshold=1, cid=CID, chunk_size=CHUNK, epoch=7,
    )
    cache = GateKeyCache(persist_path=None)
    out = decrypt_bytes_fee(result["ciphertext_bytes"], metadata=result["gate"], cache=cache)
    assert out == b"hello fee world" * 500
    assert result["gate"]["version"] == 3


@pytest.mark.parametrize("size", [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK, 3 * CHUNK + 123])
def test_file_round_trip_sizes(stub_kek_flow, tmp_path: Path, size: int) -> None:
    data = bytes((i * 31 + 7) % 256 for i in range(size))
    enc_path, result = _encrypt(tmp_path, data)
    dec_path = tmp_path / "out.bin"
    decrypt_file_fee(enc_path, dec_path, metadata=result["gate"],
                     cache=GateKeyCache(persist_path=None))
    assert dec_path.read_bytes() == data


def test_threshold_zero_collapses_epoch(stub_kek_flow, tmp_path: Path) -> None:
    _, result = _encrypt(tmp_path, b"x" * 10)
    result0 = encrypt_bytes_fee(
        b"abc", chain=CHAIN, token_address=TOKEN, threshold=0, cid=CID,
        chunk_size=CHUNK, epoch=99,
    )
    assert result0["gate"]["epoch"] == 0
    assert result["gate"]["epoch"] == 7


# ── Range decryption ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "offset,length",
    [(0, 1), (0, CHUNK), (CHUNK - 1, 2), (CHUNK, CHUNK), (100, 5000),
     (3 * CHUNK - 5, 10), (12345, 678)],
)
def test_range_matches_full_decrypt(stub_kek_flow, tmp_path: Path, offset: int, length: int) -> None:
    data = bytes((i * 17 + 3) % 256 for i in range(3 * CHUNK + 1000))
    enc_path, result = _encrypt(tmp_path, data)
    cache = GateKeyCache(persist_path=None)
    got = decrypt_range(
        FileRangeSource(enc_path), offset, length, metadata=result["gate"], cache=cache,
    )
    assert got == data[offset:offset + length]


def test_range_rejects_out_of_bounds(stub_kek_flow, tmp_path: Path) -> None:
    enc_path, result = _encrypt(tmp_path, b"a" * 100)
    cache = GateKeyCache(persist_path=None)
    with pytest.raises(ValueError):
        decrypt_range(FileRangeSource(enc_path), 50, 51, metadata=result["gate"], cache=cache)
    with pytest.raises(ValueError):
        decrypt_range(FileRangeSource(enc_path), 0, 0, metadata=result["gate"], cache=cache)


def test_range_fetches_only_affected_chunks(stub_kek_flow, tmp_path: Path) -> None:
    data = bytes((i * 13 + 1) % 256 for i in range(6 * CHUNK))
    enc_path, result = _encrypt(tmp_path, data)
    blob = enc_path.read_bytes()
    env = parse_envelope(blob)
    fetched: list[tuple[int, int]] = []

    class CountingSource:
        def size(self) -> int:
            return len(blob)

        def read_at(self, offset: int, length: int) -> bytes:
            fetched.append((offset, length))
            return blob[offset:offset + length]

    cache = GateKeyCache(persist_path=None)
    got = decrypt_range(CountingSource(), CHUNK + 10, 100, metadata=result["gate"], cache=cache)
    assert got == data[CHUNK + 10:CHUNK + 110]
    body_reads = [(o, n) for o, n in fetched if o >= env.envelope_length]
    assert body_reads == [(env.envelope_length + (CHUNK + 16), CHUNK + 16)]


# ── Tamper rejection ─────────────────────────────────────────────────


def test_tampered_chunk_fails(stub_kek_flow, tmp_path: Path) -> None:
    data = bytes((i * 7) % 256 for i in range(2 * CHUNK))
    enc_path, result = _encrypt(tmp_path, data)
    blob = bytearray(enc_path.read_bytes())
    env = parse_envelope(bytes(blob))
    blob[env.envelope_length + CHUNK + 16 + 5] ^= 0xFF  # inside chunk 1
    cache = GateKeyCache(persist_path=None)
    with pytest.raises(RuntimeError):
        decrypt_range(
            BytesRangeSource(bytes(blob)), CHUNK, 10, metadata=result["gate"], cache=cache,
        )


def test_truncated_blob_fails(stub_kek_flow, tmp_path: Path) -> None:
    enc_path, result = _encrypt(tmp_path, b"z" * (2 * CHUNK))
    blob = enc_path.read_bytes()[:-10]
    with pytest.raises((ValueError, RuntimeError)):
        decrypt_bytes_fee(blob, metadata=result["gate"], cache=GateKeyCache(persist_path=None))


def test_reordered_chunks_fail(stub_kek_flow, tmp_path: Path) -> None:
    data = bytes((i * 5) % 256 for i in range(2 * CHUNK))
    enc_path, result = _encrypt(tmp_path, data)
    blob = enc_path.read_bytes()
    env = parse_envelope(blob)
    stride = CHUNK + 16
    c0 = blob[env.envelope_length:env.envelope_length + stride]
    c1 = blob[env.envelope_length + stride:env.envelope_length + 2 * stride]
    swapped = blob[:env.envelope_length] + c1 + c0
    with pytest.raises(RuntimeError):
        decrypt_bytes_fee(swapped, metadata=result["gate"], cache=GateKeyCache(persist_path=None))


def test_wrong_kek_cannot_unwrap(stub_kek_flow, tmp_path: Path) -> None:
    enc_path, _ = _encrypt(tmp_path, b"secret" * 100)
    env = parse_envelope(enc_path.read_bytes())
    with pytest.raises(RuntimeError):
        env.unwrap_cek(b"\x01" * 32)


# ── KEK/CEK composition ──────────────────────────────────────────────


def test_unique_cek_per_file_under_one_kek(stub_kek_flow, tmp_path: Path) -> None:
    kek = b"\x42" * 32
    wrapped = base64.b64encode(b"FAKEIBE|" + kek).decode("ascii")
    _, r1 = _encrypt(tmp_path, b"same plaintext", "a.bin", kek=kek, wrapped_kek_b64=wrapped)
    _, r2 = _encrypt(tmp_path, b"same plaintext", "b.bin", kek=kek, wrapped_kek_b64=wrapped)
    assert r1["key_hash"] != r2["key_hash"]  # fresh CEK per file
    assert r1["iv_b64"] != r2["iv_b64"]  # fresh base nonce per file
    cache = GateKeyCache(persist_path=None)
    p1 = decrypt_bytes_fee(
        (tmp_path / "a.bin.fee").read_bytes(), metadata=r1["gate"], cache=cache)
    p2 = decrypt_bytes_fee(
        (tmp_path / "b.bin.fee").read_bytes(), metadata=r2["gate"], cache=cache)
    assert p1 == p2 == b"same plaintext"


def test_chunk_size_bounds(stub_kek_flow) -> None:
    with pytest.raises(ValueError):
        encrypt_bytes_fee(b"x", chain=CHAIN, token_address=TOKEN, threshold=1,
                          cid=CID, chunk_size=1024, epoch=7)
    with pytest.raises(ValueError):
        encrypt_bytes_fee(b"x", chain=CHAIN, token_address=TOKEN, threshold=1,
                          cid=CID, chunk_size=32 * 1024 * 1024, epoch=7)
