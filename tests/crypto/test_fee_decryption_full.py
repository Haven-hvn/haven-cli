"""Comprehensive FRC-0120 FEE decryption, CARv1 extraction, and Gate Mode 4 tests."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.keywrap import aes_key_wrap

import haven_cli.crypto.fee as fee
from haven_cli.crypto.car_extract import (
    CarExtractionError,
    extract_car_bytes,
    extract_car_file,
    is_car_v1_prefix,
)
from haven_cli.crypto.fee import (
    ALG_A256GCM,
    ALG_A256KW,
    ALG_ECDH_ES_A256KW,
    ALG_STREAM,
    TYP_FEE,
    BytesRangeSource,
    FileRangeSource,
    decrypt_blob_with_cek,
    decrypt_blob_with_x25519,
    decrypt_bytes_fee,
    decrypt_cid_fee,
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
ORACLE = "0x" + "cd" * 20
CID = "bafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm"
FIXTURES = Path(__file__).parent / "fixtures" / "fee-vectors"
CHUNK = 4096


# ── Helpers for CARv1 archive construction (matching single-block-car.ts & UnixFS) ──


def _encode_uvarint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _raw_cidv1_bytes(payload: bytes, codec: int = 0x55) -> bytes:
    digest = hashlib.sha256(payload).digest()
    return bytes([0x01, codec, 0x12, 0x20]) + digest


def _build_single_block_car(payload: bytes) -> bytes:
    """Build a single-block raw CARv1 identical to ``js-services/single-block-car.ts``."""
    cid_bytes = _raw_cidv1_bytes(payload, codec=0x55)
    header = cbor2.dumps({"version": 1, "roots": [cbor2.CBORTag(42, b"\x00" + cid_bytes)]})
    section_len = len(cid_bytes) + len(payload)
    return _encode_uvarint(len(header)) + header + _encode_uvarint(section_len) + cid_bytes + payload


def _pb_field_varint(field_num: int, val: int) -> bytes:
    return _encode_uvarint((field_num << 3) | 0) + _encode_uvarint(val)


def _pb_field_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_uvarint((field_num << 3) | 2) + _encode_uvarint(len(data)) + data


def _build_unixfs_multiblock_car(chunks: list[bytes]) -> bytes:
    """Build a multi-block UnixFS DAG-PB (0x70) + raw leaf (0x55) CARv1 archive."""
    leaf_blocks: list[tuple[bytes, bytes]] = []
    pb_links = bytearray()
    for ch in chunks:
        leaf_cid = _raw_cidv1_bytes(ch, codec=0x55)
        leaf_blocks.append((leaf_cid, ch))
        # PBLink: Hash=1 (bytes), Name=2 (str), Tsize=3 (varint)
        link_msg = _pb_field_bytes(1, leaf_cid) + _pb_field_bytes(2, b"") + _pb_field_varint(3, len(ch))
        pb_links += _pb_field_bytes(2, link_msg)

    # UnixFS Data: Type=1 (varint, 2=File), filesize=3 (varint)
    total_size = sum(len(c) for c in chunks)
    unixfs_data = _pb_field_varint(1, 2) + _pb_field_varint(3, total_size)
    root_pb_node = bytes(pb_links) + _pb_field_bytes(1, unixfs_data)
    root_cid = _raw_cidv1_bytes(root_pb_node, codec=0x70)

    header = cbor2.dumps({"version": 1, "roots": [cbor2.CBORTag(42, b"\x00" + root_cid)]})
    out = bytearray(_encode_uvarint(len(header)) + header)
    # Write leaves in reverse order + root at the end to prove out-of-order DAG-PB reassembly works!
    for leaf_cid, leaf_data in reversed(leaf_blocks):
        sec = leaf_cid + leaf_data
        out += _encode_uvarint(len(sec)) + sec
    root_sec = root_cid + root_pb_node
    out += _encode_uvarint(len(root_sec)) + root_sec
    return bytes(out)


@pytest.fixture
def stub_all_modes(monkeypatch):
    """Stub v1, v3, and v4 VetKD IBE/unwrap primitives for offline round-trips."""
    state = {"v1_calls": 0, "v3_calls": 0, "v4_calls": 0}

    def fake_mint_cid(*, chain, token_address, threshold, cid):
        raw = os.urandom(32)
        return raw, base64.b64encode(b"FAKEIBE1|" + raw).decode("ascii")

    def fake_unwrap_cid(*, metadata) -> bytes:
        state["v1_calls"] += 1
        raw = base64.b64decode(metadata["encryptedAesKey"])
        assert raw.startswith(b"FAKEIBE1|")
        return raw[len(b"FAKEIBE1|") :]

    def fake_ibe_v3(aes_key: bytes, derivation_input: bytes) -> bytes:
        return b"FAKEIBE3|" + aes_key

    def fake_unwrap_v3(*, chain, token_address, threshold, epoch, encrypted_aes_key_b64, cache) -> bytes:
        state["v3_calls"] += 1
        raw = base64.b64decode(encrypted_aes_key_b64)
        assert raw.startswith(b"FAKEIBE3|")
        return raw[len(b"FAKEIBE3|") :]

    def fake_ibe_v4(aes_key: bytes, derivation_input: bytes) -> bytes:
        return b"FAKEIBE4|" + aes_key

    def fake_unwrap_v4(
        *,
        chain,
        token_address,
        threshold,
        epoch,
        market_cap_target,
        oracle_address,
        encrypted_aes_key_b64,
        cache,
    ) -> bytes:
        state["v4_calls"] += 1
        raw = base64.b64decode(encrypted_aes_key_b64)
        assert raw.startswith(b"FAKEIBE4|")
        return raw[len(b"FAKEIBE4|") :]

    monkeypatch.setattr(fee, "mint_cid_kek", fake_mint_cid)
    monkeypatch.setattr(fee, "unwrap_cid_kek", fake_unwrap_cid)
    monkeypatch.setattr(fee, "_ibe_encrypt_aes_key_v3", fake_ibe_v3)
    monkeypatch.setattr(fee, "_unwrap_aes_key_v3", fake_unwrap_v3)
    monkeypatch.setattr(fee, "_ibe_encrypt_aes_key_v4", fake_ibe_v4)
    monkeypatch.setattr(fee, "_unwrap_aes_key_v4", fake_unwrap_v4)
    return state


# ── X25519 ECDH-ES + A256KW (alg = -31) Interop & Round-Trip ─────────


def test_go_fee_multi_recipient_x25519_unwrap_and_decrypt() -> None:
    """Verify real Go FEE vector ``multi-recipient-go`` unwraps and decrypts via X25519 (alg -31)."""
    d = FIXTURES / "multi-recipient-go"
    meta = json.loads((d / "meta.json").read_text())
    blob = (d / "blob.bin").read_bytes()
    expected_pt = (d / "plaintext.bin").read_bytes()

    ecdh_meta = next(r for r in meta["recipients"] if r["kind"] == "ecdh-es-a256kw")
    priv_bytes = bytes.fromhex(ecdh_meta["tenant_x25519_priv_hex"])
    kid_bytes = bytes.fromhex(ecdh_meta["kid_hex"])

    env = parse_envelope(blob)
    assert len(env.ecdh_recipients) == 1
    assert env.ecdh_recipients[0].kid == kid_bytes

    cek = env.unwrap_cek_x25519(priv_bytes, kid=kid_bytes)
    assert cek.hex() == meta["cek_hex"]

    pt = decrypt_blob_with_x25519(blob, private_key_bytes=priv_bytes, kid=kid_bytes)
    assert pt == expected_pt

    # Wrong X25519 private key fails cleanly
    wrong_priv = X25519PrivateKey.generate().private_bytes_raw()
    with pytest.raises(RuntimeError, match="No ECDH-ES\\+A256KW recipient"):
        decrypt_blob_with_x25519(blob, private_key_bytes=wrong_priv)


def test_x25519_synthesized_recipient_round_trip() -> None:
    """Construct a fresh RFC 9053 / FRC-0120 ECDH-ES+A256KW envelope and decrypt it."""
    recipient_priv = X25519PrivateKey.generate()
    recipient_pub = recipient_priv.public_key()
    ephemeral_priv = X25519PrivateKey.generate()
    ephemeral_pub_bytes = ephemeral_priv.public_key().public_bytes_raw()

    cek = os.urandom(32)
    r_protected = cbor2.dumps({1: ALG_ECDH_ES_A256KW})
    shared = ephemeral_priv.exchange(recipient_pub)
    kdf_info = cbor2.dumps([ALG_A256KW, [None, None, None], [None, None, None], [256, r_protected]])
    kek = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"", info=kdf_info).derive(shared)
    wrapped_cek = aes_key_wrap(kek, cek)

    iv = os.urandom(12)
    prot_b = cbor2.dumps({1: ALG_A256GCM, 16: TYP_FEE, 5: iv, 3: "text/plain"})
    aad = cbor2.dumps(["Encrypt", prot_b, b""])
    plaintext = b"FRC-0120 Scheme 1 + X25519 ECDH-ES+A256KW test payload"
    ciphertext = AESGCM(cek).encrypt(iv, plaintext, aad)

    recip = [
        r_protected,
        {-1: {1: 1, -1: 4, -2: ephemeral_pub_bytes}, 4: b"x25519-kid"},
        wrapped_cek,
    ]
    envelope = cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, [recip]]))
    blob = envelope + ciphertext

    out = decrypt_blob_with_x25519(
        blob,
        private_key_bytes=recipient_priv.private_bytes_raw(),
        kid=b"x25519-kid",
    )
    assert out == plaintext


# ── Scheme 1 (alg = 3, single-shot AES-256-GCM) Full, Streaming & Range ──


def _build_scheme1_blob(plaintext: bytes, *, tag: int = 96, kek: bytes | None = None) -> tuple[bytes, bytes]:
    cek = os.urandom(32)
    iv = os.urandom(12)
    prot_b = cbor2.dumps({1: ALG_A256GCM, 16: TYP_FEE, 5: iv})
    if tag == 96:
        assert kek is not None
        wrapped = aes_key_wrap(kek, cek)
        recip = [b"", {1: ALG_A256KW, 4: b"s1-kid"}, wrapped]
        env_bytes = cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, [recip]]))
        aad = cbor2.dumps(["Encrypt", prot_b, b""])
    else:
        env_bytes = cbor2.dumps(cbor2.CBORTag(16, [prot_b, {}, None]))
        aad = cbor2.dumps(["Encrypt0", prot_b, b""])
    ct = AESGCM(cek).encrypt(iv, plaintext, aad)
    return env_bytes + ct, cek


def test_scheme1_tag16_and_tag96_full_and_range_decrypt(stub_all_modes, tmp_path: Path) -> None:
    plaintext = b"Scheme 1 single-shot AES-256-GCM interoperability payload!" * 20

    # Tag 16 (COSE_Encrypt0)
    blob16, cek16 = _build_scheme1_blob(plaintext, tag=16)
    assert decrypt_blob_with_cek(blob16, cek=cek16) == plaintext
    assert decrypt_range_with_cek(BytesRangeSource(blob16), 10, 55, cek=cek16) == plaintext[10:65]

    # Tag 96 (COSE_Encrypt) with VetKD KEK + streaming decrypt_file_fee
    kek = os.urandom(32)
    blob96, _ = _build_scheme1_blob(plaintext, tag=96, kek=kek)
    gate = {
        "version": 3,
        "cid": CID,
        "chain": CHAIN,
        "tokenAddress": TOKEN,
        "threshold": 1,
        "epoch": 5,
        "encryptedAesKey": base64.b64encode(b"FAKEIBE3|" + kek).decode("ascii"),
    }
    enc_file = tmp_path / "scheme1.fee"
    dec_file = tmp_path / "scheme1.out"
    enc_file.write_bytes(blob96)

    decrypt_file_fee(enc_file, dec_file, metadata=gate, cache=GateKeyCache(persist_path=None))
    assert dec_file.read_bytes() == plaintext
    assert decrypt_bytes_fee(blob96, metadata=gate, cache=GateKeyCache(persist_path=None)) == plaintext


def test_scheme1_forbids_scheme2_headers() -> None:
    iv12 = os.urandom(12)
    recip = [b"", {1: ALG_A256KW}, b"W" * 40]
    # chunk_size (-1) forbidden in Scheme 1
    prot_chunk = cbor2.dumps({1: ALG_A256GCM, 16: TYP_FEE, 5: iv12, -1: 4096})
    with pytest.raises(ValueError, match="forbids chunk_size"):
        parse_envelope(cbor2.dumps(cbor2.CBORTag(96, [prot_chunk, {}, None, [recip]])))

    # plaintext_length (-65789) forbidden in Scheme 1
    prot_plen = cbor2.dumps({1: ALG_A256GCM, 16: TYP_FEE, 5: iv12, -65789: 100})
    with pytest.raises(ValueError, match="forbids plaintext_length"):
        parse_envelope(cbor2.dumps(cbor2.CBORTag(96, [prot_plen, {}, None, [recip]])))

    # 7-byte IV rejected in Scheme 1
    prot_iv7 = cbor2.dumps({1: ALG_A256GCM, 16: TYP_FEE, 5: os.urandom(7)})
    with pytest.raises(ValueError, match="12-byte iv"):
        parse_envelope(cbor2.dumps(cbor2.CBORTag(96, [prot_iv7, {}, None, [recip]])))


# ── Strict FRC-0120 CBOR Parser Validation ───────────────────────────


def test_strict_cbor_rejects_indefinite_length_encoding() -> None:
    # 0xd8 0x60 (Tag 96) + 0x9f (indefinite-length array) ... 0xff
    indef_array = bytes([0xD8, 0x60, 0x9F, 0x40, 0xA0, 0xF6, 0x80, 0xFF])
    with pytest.raises(ValueError, match="Indefinite-length CBOR"):
        parse_envelope(indef_array)


def test_strict_cbor_rejects_non_minimal_integer_encoding() -> None:
    # Tag 96 encoded non-minimally with 2-byte argument (0xd9 0x00 0x60 instead of 0xd8 0x60)
    non_min_tag = bytes([0xD9, 0x00, 0x60, 0x83, 0x40, 0xA0, 0xF6])
    with pytest.raises(ValueError, match="Non-minimal CBOR"):
        parse_envelope(non_min_tag)


def test_strict_cbor_rejects_floats_in_envelope() -> None:
    base = os.urandom(7)
    prot_b = cbor2.dumps(
        {
            1: ALG_STREAM,
            16: TYP_FEE,
            5: base,
            -1: 4096,
            -65792: {"score": 1.5},  # float inside app_metadata!
        }
    )
    recip = [b"", {1: ALG_A256KW}, b"X" * 40]
    blob = cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, [recip]]))
    with pytest.raises(ValueError, match="floating-point"):
        parse_envelope(blob)


def test_strict_cbor_rejects_duplicate_across_protected_and_unprotected() -> None:
    base = os.urandom(7)
    # kid (4) in BOTH protected and unprotected at content layer must be rejected
    prot_b = cbor2.dumps({1: ALG_STREAM, 16: TYP_FEE, 5: base, -1: 4096, 4: b"kid1"})
    recip = [b"", {1: ALG_A256KW}, b"X" * 40]
    blob = cbor2.dumps(cbor2.CBORTag(96, [prot_b, {4: b"kid1"}, None, [recip]]))
    with pytest.raises(ValueError, match="Duplicate header labels across protected/unprotected"):
        parse_envelope(blob)


def test_strict_cbor_rejects_nested_recipients_and_forbidden_ecdh_params() -> None:
    base = os.urandom(7)
    prot_b = cbor2.dumps({1: ALG_STREAM, 16: TYP_FEE, 5: base, -1: 4096})

    # 4-element nested recipient array
    nested_recip = [b"", {1: ALG_A256KW}, b"X" * 40, []]
    with pytest.raises(ValueError, match="Nested COSE_recipient"):
        parse_envelope(cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, [nested_recip]])))

    # ECDH-ES recipient with forbidden salt (-20)
    epk = {1: 1, -1: 4, -2: os.urandom(32)}
    bad_ecdh = [cbor2.dumps({1: ALG_ECDH_ES_A256KW}), {-1: epk, -20: b"salt"}, b"X" * 40]
    with pytest.raises(ValueError, match="Salt \\(-20\\) and PartyU/V"):
        parse_envelope(cbor2.dumps(cbor2.CBORTag(96, [prot_b, {}, None, [bad_ecdh]])))


def test_all_zero_cek_rejected() -> None:
    blob, _ = _build_scheme1_blob(b"hello", tag=16)
    with pytest.raises(ValueError, match="non-zero"):
        decrypt_blob_with_cek(blob, cek=b"\x00" * 32)


# ── Gate Mode 4 (Market-Cap Drip) & CID Decryption ───────────────────


def test_gate_mode_4_encrypt_decrypt_round_trip(stub_all_modes, tmp_path: Path) -> None:
    payload = b"Haven-AOL Protocol v4 market-cap gated FEE content!" * 150
    res = encrypt_bytes_fee(
        payload,
        chain=CHAIN,
        token_address=TOKEN,
        threshold=100,
        cid=CID,
        chunk_size=CHUNK,
        epoch=12,
        gate_mode=4,
        market_cap_target=50_000_000,
        oracle_address=ORACLE,
    )
    gate = res["gate"]
    assert gate["version"] == 4
    assert gate["epoch"] == 12
    assert gate["marketCapTarget"] == 50_000_000
    assert gate["oracleAddress"] == ORACLE

    cache = GateKeyCache(persist_path=None)
    assert decrypt_bytes_fee(res["ciphertext_bytes"], metadata=gate, cache=cache) == payload
    assert stub_all_modes["v4_calls"] == 1

    # File streaming + range decrypt for Mode 4
    src = tmp_path / "v4.in"
    enc = tmp_path / "v4.fee"
    dec = tmp_path / "v4.out"
    src.write_bytes(payload)
    file_res = encrypt_file_fee(
        src,
        enc,
        chain=CHAIN,
        token_address=TOKEN,
        threshold=100,
        cid=CID,
        chunk_size=CHUNK,
        epoch=12,
        gate_mode=4,
        market_cap_target=50_000_000,
        oracle_address=ORACLE,
    )
    decrypt_file_fee(enc, dec, metadata=file_res["gate"], cache=cache)
    assert dec.read_bytes() == payload

    sliced = decrypt_range(FileRangeSource(enc), 50, 5000, metadata=file_res["gate"], cache=cache)
    assert sliced == payload[50:5050]


def test_decrypt_cid_fee_round_trip(stub_all_modes) -> None:
    cid_res = encrypt_bytes_fee(
        CID.encode("utf-8"),
        chain=CHAIN,
        token_address=TOKEN,
        threshold=1,
        cid=f"cid:{CID}",
        epoch=3,
        gate_mode=3,
    )
    enc_cid_b64 = base64.b64encode(cid_res["ciphertext_bytes"]).decode("ascii")
    recovered = decrypt_cid_fee(
        enc_cid_b64,
        cid_gate=cid_res["gate"],
        cache=GateKeyCache(persist_path=None),
    )
    assert recovered == CID


# ── CARv1 Extraction + Transparent FEE Decryption ────────────────────


def test_single_block_car_wrapped_fee_decrypts_transparently(stub_all_modes, tmp_path: Path) -> None:
    plaintext = os.urandom(CHUNK * 2 + 321)
    res = encrypt_bytes_fee(
        plaintext,
        chain=CHAIN,
        token_address=TOKEN,
        threshold=1,
        cid=CID,
        chunk_size=CHUNK,
        epoch=7,
    )
    car_bytes = _build_single_block_car(res["ciphertext_bytes"])
    assert is_car_v1_prefix(car_bytes[:512]) is True
    assert is_car_v1_prefix(res["ciphertext_bytes"][:512]) is False
    assert extract_car_bytes(car_bytes) == res["ciphertext_bytes"]

    # In-memory decrypt_bytes_fee unwraps CARv1 automatically
    assert (
        decrypt_bytes_fee(car_bytes, metadata=res["gate"], cache=GateKeyCache(persist_path=None))
        == plaintext
    )

    # Disk streaming decrypt_file_fee (including in-place input == output!) unwraps CARv1
    car_path = tmp_path / "downloaded_piece.car"
    car_path.write_bytes(car_bytes)
    decrypt_file_fee(
        car_path,
        car_path,
        metadata=res["gate"],
        cache=GateKeyCache(persist_path=None),
    )
    assert car_path.read_bytes() == plaintext


def test_multiblock_unixfs_car_wrapped_fee_decrypts_transparently(
    stub_all_modes, tmp_path: Path
) -> None:
    plaintext = os.urandom(CHUNK * 4 + 777)
    res = encrypt_bytes_fee(
        plaintext,
        chain=CHAIN,
        token_address=TOKEN,
        threshold=1,
        cid=CID,
        chunk_size=CHUNK,
        epoch=9,
    )
    fee_blob = res["ciphertext_bytes"]
    # Split FEE blob across 4 uneven UnixFS raw leaf blocks in reverse block order
    splits = [fee_blob[:3000], fee_blob[3000:8500], fee_blob[8500:14000], fee_blob[14000:]]
    car_bytes = _build_unixfs_multiblock_car(splits)
    assert is_car_v1_prefix(car_bytes[:512]) is True

    car_file = tmp_path / "multiblock_piece.car"
    out_file = tmp_path / "reassembled.bin"
    car_file.write_bytes(car_bytes)

    decrypt_file_fee(
        car_file,
        out_file,
        metadata=res["gate"],
        cache=GateKeyCache(persist_path=None),
    )
    assert out_file.read_bytes() == plaintext


def test_malformed_car_raises_clean_error(tmp_path: Path) -> None:
    cid_bytes = _raw_cidv1_bytes(b"abc", codec=0x55)
    header = cbor2.dumps({"version": 1, "roots": [cbor2.CBORTag(42, b"\x00" + cid_bytes)]})
    # Header claims root CID, but CAR contains 0 blocks!
    empty_blocks_car = _encode_uvarint(len(header)) + header
    bad_path = tmp_path / "missing_root.car"
    bad_path.write_bytes(empty_blocks_car)
    with pytest.raises(CarExtractionError, match="missing its root block"):
        extract_car_file(bad_path, tmp_path / "out.bin")
