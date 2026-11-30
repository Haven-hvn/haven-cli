"""Cryptographic utilities for Haven CLI.

FEE (FRC-0120) is Haven's only encryption format: the envelope + STREAM
codec and the VetKD epoch-KEK / per-file-CEK composition live in
:mod:`haven_cli.crypto.fee`. Gate metadata (v3 key-management records)
and the key caches are exported here for one-stop consumption by
upload/download/pipeline code.
"""

from haven_cli.pipeline.context import EncryptionMetadata

from .metadata import (
    load_encryption_metadata,
    save_encryption_metadata,
    load_encryption_metadata_by_cid,
    load_encryption_metadata_from_arkiv_entity,
    load_encryption_metadata_from_arkiv_query,
    verify_cid_format,
)
from .haven_aol_local import derivation_threshold_from_access_condition
from .fee import (
    GATE_MODE_PER_CID,
    GATE_MODE_PER_EPOCH,
    BytesRangeSource,
    FeeEnvelope,
    FileRangeSource,
    decrypt_bytes_fee,
    decrypt_file_fee,
    decrypt_range,
    encrypt_bytes_fee,
    encrypt_file_fee,
    mint_cid_kek_fee,
    mint_epoch_kek,
    parse_envelope,
    unwrap_cid_kek,
    unwrap_epoch_kek,
    unwrap_kek,
)
from .gate_key_cache import CachedVetKey, GateKeyCache, gate_key_cache
from .epoch_key_cache import EpochAesKey, EpochAesKeyCache, epoch_aes_key_cache

__all__ = [
    "EncryptionMetadata",
    "load_encryption_metadata",
    "save_encryption_metadata",
    "load_encryption_metadata_by_cid",
    "load_encryption_metadata_from_arkiv_entity",
    "load_encryption_metadata_from_arkiv_query",
    "verify_cid_format",
    "derivation_threshold_from_access_condition",
    # FEE (FRC-0120) — the only ciphertext format
    "GATE_MODE_PER_CID",
    "GATE_MODE_PER_EPOCH",
    "FeeEnvelope",
    "parse_envelope",
    "encrypt_bytes_fee",
    "encrypt_file_fee",
    "decrypt_bytes_fee",
    "decrypt_file_fee",
    "decrypt_range",
    "mint_epoch_kek",
    "mint_cid_kek_fee",
    "unwrap_epoch_kek",
    "unwrap_cid_kek",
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
