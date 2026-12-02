"""Cryptographic utilities for Haven CLI.

FEE (FRC-0120) is Haven's only encryption format: the envelope + STREAM
codec and the VetKD KEK / per-file-CEK composition live in
:mod:`haven_cli.crypto.fee`. Gate metadata (v1/v3/v4 key-management records)
and the key caches are exported here for one-stop consumption by
upload/download/pipeline code.
"""

from haven_cli.pipeline.context import EncryptionMetadata

from .car_extract import (
    CarExtractionError,
    extract_car_bytes,
    extract_car_file,
    is_car_v1_prefix,
)
from .epoch_key_cache import EpochAesKey, EpochAesKeyCache, epoch_aes_key_cache
from .fee import (
    ALG_A256GCM,
    ALG_A256KW,
    ALG_ECDH_ES_A256KW,
    ALG_STREAM,
    DEFAULT_CHUNK_SIZE,
    GATE_MODE_MARKET_CAP,
    GATE_MODE_PER_CID,
    GATE_MODE_PER_EPOCH,
    TYP_FEE,
    BytesRangeSource,
    EcdhRecipient,
    FeeEnvelope,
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
    is_fee_blob,
    mint_cid_kek_fee,
    mint_epoch_kek,
    mint_market_cap_kek,
    parse_envelope,
    unwrap_cid_kek,
    unwrap_epoch_kek,
    unwrap_kek,
    unwrap_market_cap_kek,
)
from .gate_key_cache import CachedVetKey, GateKeyCache, gate_key_cache
from .haven_aol_local import derivation_threshold_from_access_condition
from .metadata import (
    load_encryption_metadata,
    load_encryption_metadata_by_cid,
    load_encryption_metadata_from_arkiv_entity,
    load_encryption_metadata_from_arkiv_piece,
    load_encryption_metadata_from_arkiv_query,
    save_encryption_metadata,
    verify_cid_format,
)

__all__ = [
    "EncryptionMetadata",
    "load_encryption_metadata",
    "save_encryption_metadata",
    "load_encryption_metadata_by_cid",
    "load_encryption_metadata_from_arkiv_entity",
    "load_encryption_metadata_from_arkiv_piece",
    "load_encryption_metadata_from_arkiv_query",
    "verify_cid_format",
    "derivation_threshold_from_access_condition",
    # CAR extraction
    "CarExtractionError",
    "is_car_v1_prefix",
    "extract_car_file",
    "extract_car_bytes",
    # FEE (FRC-0120) — the only ciphertext format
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
    "parse_envelope",
    "is_fee_blob",
    "encrypt_bytes_fee",
    "encrypt_file_fee",
    "decrypt_bytes_fee",
    "decrypt_cid_fee",
    "decrypt_file_fee",
    "decrypt_range",
    "decrypt_range_with_cek",
    "decrypt_blob_with_cek",
    "decrypt_blob_with_x25519",
    "mint_epoch_kek",
    "mint_cid_kek_fee",
    "mint_market_cap_kek",
    "unwrap_epoch_kek",
    "unwrap_cid_kek",
    "unwrap_market_cap_kek",
    "unwrap_kek",
    "FileRangeSource",
    "BytesRangeSource",
    # Key caches
    "CachedVetKey",
    "GateKeyCache",
    "gate_key_cache",
    "EpochAesKey",
    "EpochAesKeyCache",
    "epoch_aes_key_cache",
]
