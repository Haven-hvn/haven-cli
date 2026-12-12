"""Arkiv blockchain synchronization service for Haven CLI.

This module provides functionality to sync video metadata to the Arkiv blockchain,
creating permanent, queryable records of archived content.

Adapted from backend/app/services/arkiv_sync.py for CLI usage.
"""

from __future__ import annotations

import hashlib
import re
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol

from haven_cli.crypto.gate_metadata import (
    GATE_METADATA_VERSION_V3,
    GATE_METADATA_VERSION_V4,
    gate_metadata_any_to_json,
    is_gate_metadata_any,
)

from haven_cli.pipeline.context import PipelineContext
from haven_cli.services.piece_cid import require_piece_cid
from haven_cli.services.evm_utils import (
    InsufficientGasError,
    handle_evm_gas_error,
    is_non_golem_base_transaction_error,
    is_sunset_arkiv_rpc_url,
    validate_evm_config,
)

# Minimum arkiv-sdk for Braga (RLP storage transactions via eth_sendTransaction).
MIN_ARKIV_SDK_VERSION = "1.0.0b2"

# ── ARKIV_FORMAT 2.0.0 wire tables ──────────────────────────────────────
#
# The Python SDK (arkiv-sdk 1.0.0b2) only expresses two annotation types:
# ``str`` and ``int`` (``Attributes = dict[str, str | int]``). The spec's
# ``addr``/``bytes32``/``i32`` tags are therefore realized as:
#   * gate_token / sha256_ct → lowercase hex ``str`` (≤128 B: 42 / 64 chars)
#   * gate_type / gate_chain / gate_threshold / gate_epoch / mime / dur_s → ``int``
# The chain stores one numeric annotation kind, so Python-written ints match
# JS ``i32(…)`` queries on the same attribute. Revisit if the SDK gains
# tagged constructors.

#: Usenet-style group taxonomy (replaces project/type/category/tags).
ARKIV_GROUP_VIDEO_FULL = "haven.video.full"
#: Groups for files admitted by IngestStep's generic-file path. Audio/video
#: keep ``haven.video.full`` exactly as before.
ARKIV_GROUP_IMAGE_FULL = "haven.image.full"
ARKIV_GROUP_TEXT_FULL = "haven.text.full"
ARKIV_GROUP_FILE_FULL = "haven.file.full"

#: Generic media kind → group. Kinds not listed fall back to FILE_FULL.
MEDIA_KIND_TO_GROUP: dict[str, str] = {
    "image": ARKIV_GROUP_IMAGE_FULL,
    "document": ARKIV_GROUP_TEXT_FULL,
    "text": ARKIV_GROUP_TEXT_FULL,
}

#: Valid ``grp`` override: lowercase dot hierarchy, ≥2 labels.
_GROUP_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)+$")

#: Upper bound on the serialized ``x`` (extra provenance) payload object.
#: Sized for FeetOnFire ``stepmania-pack`` manifests (advisory song lists),
#: which can run to tens of KiB for large packs. The Arkiv per-record limit
#: (``RABDI_MAX_PAYLOAD_BYTES``) is 128 KiB, so this stays well within it.
PAYLOAD_EXTRA_MAX_BYTES = 32 * 1024

#: Haven-AOL chain variant → EIP-155 id (replaces "EthMainnet"-style strings).
CHAIN_VARIANT_TO_EIP155: dict[str, int] = {
    "EthMainnet": 1,
    "EthSepolia": 11155111,
    "ArbitrumOne": 42161,
    "BaseMainnet": 8453,
    "OptimismMainnet": 10,
}

#: Shared MIME enum (spec §MIME enum). Extend by appending, never renumber.
MIME_TO_ENUM: dict[str, int] = {
    "video/mp4": 1,
    "video/webm": 2,
    "video/quicktime": 3,
    "audio/mpeg": 4,
    "audio/wav": 5,
    "audio/ogg": 6,
    "image/png": 7,
    "image/jpeg": 8,
    "image/webp": 9,
    "image/gif": 10,
    "image/svg+xml": 11,
    "text/plain": 12,
    "text/markdown": 13,
    "application/pdf": 14,
}

#: Arkiv ``str`` slots are 128 bytes — truncate titles at a UTF-8 boundary.
TITLE_MAX_BYTES = 128


def _truncate_title(title: str) -> str:
    """Truncate *title* to ``TITLE_MAX_BYTES`` UTF-8 bytes (never split a char)."""
    raw = title.encode("utf-8")[:TITLE_MAX_BYTES]
    # Drop a trailing partial sequence (decode back-off).
    while raw:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raw = raw[:-1]
    return ""


def arkiv_group_for(context: PipelineContext) -> str:
    """``grp`` for a context: explicit override, else by generic media kind.

    Records from the audio/video path always map to ``haven.video.full``
    (unchanged behavior). ``options["arkiv_grp"]`` overrides when it is a
    valid dot hierarchy of at most 128 bytes; invalid overrides are ignored
    with a warning.
    """
    override = context.options.get("arkiv_grp")
    if isinstance(override, str) and override:
        if len(override.encode("utf-8")) <= TITLE_MAX_BYTES and _GROUP_PATTERN.match(override):
            return override
        logger.warning("Ignoring invalid arkiv_grp override %r", override)
    kind = getattr(context, "media_kind", None)
    if kind is None:
        return ARKIV_GROUP_VIDEO_FULL
    return MEDIA_KIND_TO_GROUP.get(kind, ARKIV_GROUP_FILE_FULL)


def expires_in_for(context: PipelineContext, default: int) -> int:
    """Per-context BTL: ``arkiv_expires_in`` (seconds) or ``arkiv_expiration_weeks``.

    Falls back to *default* when neither is set or the value is invalid.
    """
    seconds = context.options.get("arkiv_expires_in")
    weeks = context.options.get("arkiv_expiration_weeks")
    try:
        if seconds is not None and int(seconds) > 0:
            return int(seconds)
        if weeks is not None and int(weeks) > 0:
            return int(weeks) * 7 * 24 * 60 * 60
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid Arkiv expiry override: seconds=%r weeks=%r", seconds, weeks)
    return default


def _payload_extra(context: PipelineContext) -> dict[str, Any] | None:
    """Caller-supplied provenance (``options["arkiv_payload_extra"]``), size-capped."""
    extra = context.options.get("arkiv_payload_extra")
    if not isinstance(extra, dict) or not extra:
        return None
    try:
        encoded = json.dumps(extra, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        logger.warning("Dropping non-serializable arkiv_payload_extra")
        return None
    if len(encoded.encode("utf-8")) > PAYLOAD_EXTRA_MAX_BYTES:
        logger.warning(
            "Dropping arkiv_payload_extra: %d bytes exceeds %d",
            len(encoded.encode("utf-8")),
            PAYLOAD_EXTRA_MAX_BYTES,
        )
        return None
    return json.loads(encoded)


def _mime_to_enum(mime_type: str | None) -> int | None:
    """Map a MIME string to the shared enum; ``None`` when unmapped/empty."""
    if not mime_type:
        return None
    return MIME_TO_ENUM.get(mime_type.split(";")[0].strip().lower())


def sniff_mime(head: bytes) -> str | None:
    """Sniff a plaintext head buffer (todo.md magic-byte table).

    Writer-side complement to the reader fallback: called on the source
    file's leading bytes BEFORE sealing so new records carry the correct
    ``mime`` attribute. Never run on ciphertext.
    """
    if not head:
        return None
    if head[:3] == b"ID3":
        return "audio/mpeg"
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        version = (head[1] >> 3) & 0x03
        layer = (head[1] >> 1) & 0x03
        if version != 1 and layer != 0:
            return "audio/mpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[:4] == b"fLaC":
        return "audio/flac"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B ", b"M4P ", b"mp41", b"mp42"):
            return "audio/mp4"
        if brand == b"qt  ":
            return "video/quicktime"
        return "video/mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:4] == b"GIF8":
        return "image/gif"
    if head[:4] == b"%PDF":
        return "application/pdf"
    if head[:4] == b"PK\x03\x04":
        return "application/zip"
    return None


def _sniff_source_mime(context: PipelineContext) -> str | None:
    """Sniff the source file head, if the plaintext file is still on disk."""
    path = getattr(context, "source_path", None)
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            return sniff_mime(fh.read(16))
    except OSError:
        return None


def _effective_mime_enum(context: PipelineContext, video_metadata: Any) -> int | None:
    """Record mime enum; sniff the plaintext source only when unmapped.

    Metadata first, magic bytes second — a known mime_type always wins,
    even if the magic disagrees.
    """
    declared = video_metadata.mime_type if video_metadata else None
    enum = _mime_to_enum(declared)
    if enum is not None:
        return enum
    return _mime_to_enum(_sniff_source_mime(context))


logger = logging.getLogger(__name__)


@dataclass
class ArkivSyncConfig:
    """Configuration for Arkiv blockchain sync."""
    enabled: bool
    private_key: str | None
    rpc_url: str
    expires_in: int = 4 * 7 * 24 * 60 * 60  # Default: 4 weeks in seconds


class ArkivEntityClient(Protocol):
    """Protocol for Arkiv entity client operations."""
    
    def create_entity(
        self,
        payload: bytes,
        content_type: str,
        attributes: Any,  # Attributes type from arkiv
        expires_in: int,
    ) -> tuple[Any, object]:  # EntityKey, receipt
        ...

    def update_entity(
        self,
        key: Any,  # EntityKey type from arkiv
        payload: bytes,
        content_type: str,
        attributes: Any,  # Attributes type from arkiv
        expires_in: int,
    ) -> object:  # Returns TransactionReceipt
        ...
    
    def query_entities(
        self,
        query: str,
        options: Any | None = None,
    ) -> Any:  # Returns iterator of entities
        ...


class ArkivClientProtocol(Protocol):
    """Protocol for Arkiv client."""
    arkiv: ArkivEntityClient


def build_arkiv_config(
    private_key: str | None = None,
    rpc_url: str | None = None,
    enabled: bool | None = None,
    expires_in: int | None = None,
    network_mode: str = "testnet",
) -> ArkivSyncConfig:
    """
    Build Arkiv sync config from environment variables or explicit parameters.
    
    Args:
        private_key: Optional private key (defaults to HAVEN_PRIVATE_KEY env var)
        rpc_url: Optional RPC URL (defaults to ARKIV_RPC_URL env var or network_mode default)
        enabled: Optional enabled flag (defaults to ARKIV_SYNC_ENABLED env var)
        expires_in: Optional expiration in seconds (defaults to ARKIV_EXPIRATION_WEEKS env var)
        network_mode: Network mode ('mainnet' or 'testnet') for default RPC selection
        
    Returns:
        ArkivSyncConfig instance
    """
    # Import here to avoid circular imports
    from haven_cli.services.blockchain_network import get_network_config
    
    # Get network configuration for defaults
    network_config = get_network_config(network_mode)
    
    # Get private key from HAVEN_PRIVATE_KEY env var
    final_private_key = private_key or os.getenv("HAVEN_PRIVATE_KEY")
    
    # RPC URL priority: explicit > env var > network_mode default
    final_rpc_url = rpc_url or os.getenv("ARKIV_RPC_URL") or network_config.arkiv_rpc_url
    
    # Check if sync is enabled
    if enabled is not None:
        sync_enabled = enabled
    else:
        sync_enabled_str = os.getenv("ARKIV_SYNC_ENABLED", "false").lower()
        sync_enabled = sync_enabled_str in ("true", "1", "yes")
    
    # Read expiration weeks from environment variable
    if expires_in is not None:
        final_expires_in = expires_in
    else:
        expiration_weeks_str = os.getenv("ARKIV_EXPIRATION_WEEKS", "4")
        try:
            expiration_weeks = int(expiration_weeks_str)
            if expiration_weeks < 1:
                logger.warning("ARKIV_EXPIRATION_WEEKS must be at least 1, using default of 4 weeks")
                expiration_weeks = 4
        except ValueError:
            logger.warning("Invalid ARKIV_EXPIRATION_WEEKS value '%s', using default of 4 weeks", expiration_weeks_str)
            expiration_weeks = 4
        
        # Convert weeks to seconds
        final_expires_in = expiration_weeks * 7 * 24 * 60 * 60
    
    # Arkiv is enabled only if both: user toggle is on AND private key exists
    final_enabled = bool(final_private_key) and sync_enabled
    
    # Validate EVM config and log wallet info when enabled
    if is_sunset_arkiv_rpc_url(final_rpc_url):
        logger.warning(
            "⚠️  Arkiv RPC URL targets a sunset testnet (%s). "
            "Kaolin, Braga and Rabdi were sunset; use Rabdi: "
            "https://rpc.rabdi.db-chain.testnet.arkiv.network",
            final_rpc_url,
        )

    if final_enabled and final_private_key:
        try:
            wallet_address, chain_name, token_symbol = validate_evm_config(final_private_key, final_rpc_url)
            network_indicator = "🟢 MAINNET" if network_mode == "mainnet" else "🟡 TESTNET"
            logger.info(
                "✅ Arkiv sync enabled | "
                "%s | "
                "RPC: %s | "
                "Chain: %s | "
                "Wallet Address: %s | "
                "Ensure you have %s for gas fees | "
                "Requires arkiv-sdk>=%s",
                network_indicator,
                final_rpc_url,
                chain_name,
                wallet_address,
                token_symbol,
                MIN_ARKIV_SDK_VERSION,
            )
            if network_mode == "mainnet":
                logger.warning("⚠️  Arkiv is configured for MAINNET - real tokens will be used!")
        except Exception as e:
            logger.warning("Failed to validate Arkiv EVM config: %s", e)
    
    if final_private_key and not sync_enabled:
        logger.info("🔒 Arkiv sync is disabled by user setting (ARKIV_SYNC_ENABLED=false)")
    elif not final_private_key:
        logger.info("🔑 Arkiv sync is disabled: no private key configured")
    
    if final_enabled:
        expiration_weeks = final_expires_in // (7 * 24 * 60 * 60)
        logger.info(
            "⏰ Arkiv expiration configured | "
            "Expiration: %d weeks (%d seconds)",
            expiration_weeks,
            final_expires_in
        )
    
    return ArkivSyncConfig(
        enabled=final_enabled,
        private_key=final_private_key,
        rpc_url=final_rpc_url,
        expires_in=final_expires_in
    )


def _extract_transaction_hash(receipt: Any) -> str | None:
    """
    Extract transaction hash from Arkiv SDK receipt object.
    
    The receipt object structure may vary, but typically contains:
    - receipt.transactionHash
    - receipt.hash
    - receipt.txHash
    - receipt.tx_hash (TransactionReceipt from web3)
    - receipt.transaction_hash
    - Or nested in receipt.receipt.transactionHash
    
    Returns the transaction hash as a string, or None if not found.
    """
    if not receipt:
        return None
    
    def _clean(value: Any) -> str | None:
        if isinstance(value, (bytes, bytearray)):
            return "0x" + bytes(value).hex()
        if value:
            return str(value)
        return None

    # Try common attribute names (arkiv-sdk uses tx_hash)
    for attr_name in ['tx_hash', 'transactionHash', 'hash', 'txHash', 'transaction_hash']:
        if hasattr(receipt, attr_name):
            try:
                cleaned = _clean(getattr(receipt, attr_name))
                if cleaned:
                    return cleaned
            except Exception:
                continue

    # Try dictionary access if receipt is dict-like
    if isinstance(receipt, dict):
        for key in ['transactionHash', 'hash', 'txHash', 'tx_hash', 'transaction_hash']:
            if key in receipt and receipt[key]:
                cleaned = _clean(receipt[key])
                if cleaned:
                    return cleaned
    
    # Try nested receipt object
    if hasattr(receipt, 'receipt'):
        try:
            nested_receipt = receipt.receipt
            for attr_name in ['transactionHash', 'hash', 'txHash', 'tx_hash', 'transaction_hash']:
                if hasattr(nested_receipt, attr_name):
                    value = getattr(nested_receipt, attr_name)
                    if value:
                        return str(value)
        except Exception:
            pass
    
    return None


def _log_transaction_info(
    receipt: Any,
    rpc_url: str,
    operation: str,
    entity_key: str | None = None
) -> None:
    """
    Log transaction information for developers to check on block explorer.
    
    Args:
        receipt: The transaction receipt from Arkiv SDK
        rpc_url: The RPC URL used for the transaction (helps identify the network)
        operation: Either "create" or "update"
        entity_key: The Arkiv entity key if available
    """
    transaction_hash = _extract_transaction_hash(receipt)
    
    # If extraction failed, try to extract from string representation
    if not transaction_hash and receipt:
        import re
        receipt_str = str(receipt)
        # Look for transaction hash pattern in string (0x followed by 64 hex chars)
        tx_hash_match = re.search(r'[\'"]?((?:0x)?[0-9a-fA-F]{64})[\'"]?', receipt_str)
        if tx_hash_match:
            transaction_hash = tx_hash_match.group(1)
            if not transaction_hash.startswith('0x'):
                transaction_hash = '0x' + transaction_hash
    
    if transaction_hash:
        # Determine network from RPC URL for helpful logging
        from haven_cli.services.evm_utils import detect_chain_from_rpc_url
        chain_name, _ = detect_chain_from_rpc_url(rpc_url)
        
        logger.info(
            "✅ Arkiv %s transaction confirmed | "
            "Transaction Hash: %s | "
            "Network: %s | "
            "Entity Key: %s",
            operation,
            transaction_hash,
            chain_name,
            entity_key or "N/A"
        )
    else:
        logger.warning(
            "⚠️ Arkiv %s transaction completed but could not extract transaction hash",
            operation
        )


def _build_attributes(context: PipelineContext) -> dict[str, str | int]:
    """
    Build public attributes for Arkiv entity indexing (ARKIV_FORMAT 2.0.0).

    Max 10 attributes for ``haven.video.full``. Attributes are indexed and
    queryable on-chain; every key below carries the query pattern that pays
    for its ~192 bytes. Cross-application contract: shared spec
    ``docs/entities/MEDIA_CONTENT_SPEC.md``.

    Tag mapping (Python SDK expresses str|int only): ``gate_token`` is a
    lowercase hex ``str`` (spec ``addr``), ``sha256_ct`` a 64-hex ``str``
    (spec ``bytes32``); all gate/enum facts are ``int``.

    Args:
        context: Pipeline context with video metadata

    Returns:
        Dictionary of attributes for Arkiv
    """
    attributes: dict[str, str | int] = {}

    # ── Group taxonomy + title (list display + prefix search) ──
    attributes["grp"] = arkiv_group_for(context)
    title = context.title or ""
    if title:
        attributes["title"] = _truncate_title(title)

    # Get video metadata if available
    video_metadata = context.video_metadata

    # ── Gate corpus (enables community feed queries without payload fetch) ──
    #
    # ``is_gate_metadata_any`` accepts both v1 and v3 records. ``gate_type``
    # (int 1|3) replaces ``gate_version`` with no fallback; ``gate_type`` ==
    # gate["version"] numerically. ``gate_chain`` is the EIP-155 id.
    if context.encryption_metadata:
        gate = context.encryption_metadata.gate
        if is_gate_metadata_any(gate):
            attributes["gate_type"] = int(gate.get("version", 1))
            attributes["gate_token"] = str(gate["tokenAddress"]).lower()
            chain_id = CHAIN_VARIANT_TO_EIP155.get(str(gate["chain"]))
            if chain_id is None:
                logger.warning(
                    "Unknown gate chain variant %r — omitting gate_chain "
                    "(known: %s)",
                    gate["chain"],
                    sorted(CHAIN_VARIANT_TO_EIP155),
                )
            else:
                attributes["gate_chain"] = chain_id
            attributes["gate_threshold"] = int(gate.get("threshold", "1"))
            if gate.get("version") in (GATE_METADATA_VERSION_V3, GATE_METADATA_VERSION_V4):
                attributes["gate_epoch"] = int(gate["epoch"])

    # ── Ciphertext locator + dedup key ──
    #
    # ``sha256_ct`` is the hex digest of the record's root locator string
    # (the same computation the old ``cid_hash`` used, renamed — it never
    # hashed raw bytes). Stable, computable at sync time, near-unique:
    # ``find_existing_entity`` queries ``sha256_ct = "<hex>"``.
    if context.upload_result and context.upload_result.root_cid:
        attributes["sha256_ct"] = hashlib.sha256(
            context.upload_result.root_cid.encode()
        ).hexdigest()

    # Retrieval locator lives in the payload (`piece` for gated records,
    # `fcid` for clear ones) — readers merge payload over attributes, so no
    # attributes copy (ARKIV_FORMAT 2.0.0: nothing indexed beyond sha256_ct).

    # ── Viewer dispatch + display/sort without payload fetch ──
    mime_enum = _effective_mime_enum(context, video_metadata)
    if mime_enum is not None:
        attributes["mime"] = mime_enum
    if video_metadata and video_metadata.duration and video_metadata.duration > 0:
        attributes["dur_s"] = int(video_metadata.duration)

    return attributes


def _build_payload(context: PipelineContext) -> dict[str, Any]:
    """
    Build the entity payload for Arkiv (ARKIV_FORMAT 2.0.0).

    Short snake_case keys, zero mirrors of attributes (attrs are always
    readable alongside payload, so mirrors only duplicate bytes).
    One locator per record class: encrypted records carry ``piece``,
    clear records carry ``fcid`` — never both.

    Args:
        context: Pipeline context with video metadata

    Returns:
        Dictionary payload for Arkiv entity
    """
    payload: dict[str, Any] = {}

    video_metadata = context.video_metadata

    if context.encryption_metadata:
        # ── Gated record ──
        # ``is_gate_metadata_any`` / ``gate_metadata_any_to_json`` accept
        # both v1 and v3 records. The frozen gate spellings
        # (chain: "EthMainnet", string threshold) stay inside the blob;
        # compact forms live in attributes.
        if (
            context.cid_encryption_metadata
            and context.encrypted_cid
            and is_gate_metadata_any(context.cid_encryption_metadata.gate)
        ):
            payload["cid_gate"] = gate_metadata_any_to_json(
                context.cid_encryption_metadata.gate
            )

        if is_gate_metadata_any(context.encryption_metadata.gate):
            payload["gate"] = gate_metadata_any_to_json(
                context.encryption_metadata.gate
            )

            if video_metadata and video_metadata.file_size:
                payload["size"] = video_metadata.file_size

            original_hash = context.get_step_data("encrypt", "original_hash")
            if original_hash:
                payload["pt_hash"] = original_hash

        # Encrypted locator (required for haven-dapp Synapse download).
        if context.upload_result and context.upload_result.root_cid:
            payload["piece"] = require_piece_cid(
                context.upload_result.piece_cid,
                context="Arkiv payload",
            )
    else:
        # ── Clear record: Filecoin locator only ──
        if context.upload_result and context.upload_result.root_cid:
            payload["fcid"] = context.upload_result.root_cid
            if video_metadata and video_metadata.file_size:
                payload["size"] = video_metadata.file_size

    # VLM analysis reference (primary VLM archival method).
    if context.upload_result and context.upload_result.vlm_json_cid:
        payload["vlm"] = context.upload_result.vlm_json_cid
    if context.analysis_result and context.analysis_result.analysis_model:
        payload["vlm_model"] = context.analysis_result.analysis_model

    # Provenance (payload-only in 2.0.0 — off the indexed surface).
    if video_metadata and video_metadata.source_uri:
        payload["src"] = video_metadata.source_uri
    if video_metadata and video_metadata.creator_handle:
        payload["creator"] = video_metadata.creator_handle
    if video_metadata and video_metadata.phash:
        payload["phash"] = video_metadata.phash
    if video_metadata and video_metadata.codec:
        payload["codecs"] = [video_metadata.codec]

    # Generic (non-A/V) files: the MIME string when the shared enum has no
    # code for it, and the original file name so readers can restore it.
    if getattr(context, "media_kind", None) is not None:
        mime = video_metadata.mime_type if video_metadata else ""
        if mime and _mime_to_enum(mime) is None:
            payload["ct"] = mime.split(";")[0].strip().lower()
        if context.source_path and context.source_path.name:
            payload["name"] = context.source_path.name
    extra = _payload_extra(context)
    if extra:
        payload["x"] = extra

    # Segment metadata for multi-segment recordings.
    if context.segment_metadata:
        segment_data: dict[str, Any] = {
            "segment_index": context.segment_metadata.segment_index,
        }
        if context.segment_metadata.start_timestamp:
            segment_data["start_timestamp"] = context.segment_metadata.start_timestamp
        if context.segment_metadata.end_timestamp:
            segment_data["end_timestamp"] = context.segment_metadata.end_timestamp
        if context.segment_metadata.mint_id:
            segment_data["mint_id"] = context.segment_metadata.mint_id
        if context.segment_metadata.recording_session_id:
            segment_data["recording_session_id"] = context.segment_metadata.recording_session_id

        payload["seg"] = segment_data

    # ── Attestation (canister-signed holding proof) ──
    #
    # Two payload shapes are emitted, distinguished by presence of "merkleProof":
    #
    #   • Single-CID  (sync_step._request_attestation → attest_holding):
    #         { …shared fields…, cidHash, signature }
    #
    #   • Merkle batch (batch_sync._attest_batch → batch_attest_holding, v2):
    #         { …shared fields…, cidCount, cidHash, merkleProof, merkleRoot,
    #           rootSignature }
    #
    # The dapp distinguishes the two via `isMerkleAttestation` (presence of
    # `merkleProof`); both shapes are accepted. See
    # docs/ipld-batch-attestation-proposal-v2.md §3.
    if context.attestation:
        a = context.attestation
        attestation_payload: dict[str, Any] = {
            "evmAddress":     a["evmAddress"],
            "chain":          a["chain"],
            "tokenAddress":   a["tokenAddress"],
            "threshold":      a["threshold"],
            "balanceAtCheck": a["balanceAtCheck"],
            "cidHash":        a["cidHash"],
            "timestamp":      a["timestamp"],
        }
        if "merkleProof" in a:
            # v2 Merkle batch attestation.
            attestation_payload["cidCount"]      = a["cidCount"]
            attestation_payload["merkleProof"]   = a["merkleProof"]
            attestation_payload["merkleRoot"]    = a["merkleRoot"]
            attestation_payload["rootSignature"] = a["rootSignature"]
        else:
            # Legacy single-CID attestation from attest_holding().
            attestation_payload["signature"] = a["signature"]
        payload["attn"] = attestation_payload

    return payload


def _is_413_error(exc: Exception) -> bool:
    """
    Check if an exception is an HTTP 413 Request Entity Too Large error.
    
    Args:
        exc: Exception to check
        
    Returns:
        True if the error is a 413 error
    """
    # Check the exception itself
    try:
        from requests.exceptions import HTTPError
        if isinstance(exc, HTTPError):
            if hasattr(exc, 'response') and exc.response is not None:
                return exc.response.status_code == 413
    except ImportError:
        pass
    
    # Check the exception chain
    current = exc
    checked = set()
    while current is not None and id(current) not in checked:
        checked.add(id(current))
        try:
            from requests.exceptions import HTTPError
            if isinstance(current, HTTPError):
                if hasattr(current, 'response') and current.response is not None:
                    if current.response.status_code == 413:
                        return True
        except ImportError:
            pass
        
        # Check if the error message contains 413
        error_str = str(current)
        if "413" in error_str and ("Request Entity Too Large" in error_str or "Entity Too Large" in error_str):
            return True
        
        # Move to the next exception in the chain
        current = getattr(current, '__cause__', None) or getattr(current, '__context__', None)

    return False


# ── Rabdi write dialect ──────────────────────────────────────────────
#
# The bundled ``arkiv`` SDK (1.0.0b3.dev0) only speaks the pre-Rabdi
# ``execute`` ABI (full operation tuples), whose selector the live engine
# rejects (``execution reverted: unknown selector``). Rabdi narrowed
# ``execute`` to a tagged union over ABI-encoded per-operation payloads
# (see ``@arkiv-network/sdk`` ``src/entity/operations.ts``):
#
#   execute((uint8 operation, bytes operationData)[])
#   create: (uint128 salt, uint64 expiresAt, uint64 minLifetime,
#            uint8 creationFlags, (bytes32 name, uint8 typeId, bytes value)[])
#   patch:  (bytes32 entityKey, (bytes32 name, uint8 typeId, bytes value)[])
#
# The payload and its content type travel as ordinary ``payload`` (bytes) and
# ``content_type`` (str) attributes. Rabdi reserves ``$``-prefixed names for
# engine system attributes (the engine reverts with ``SystemAttributeNotWritable``),
# so unlike the old ``$payload``/``$contentType`` system cells these are plain
# attributes. Like the query workaround in
# :meth:`ArkivSyncClient.find_existing_entity`, this path talks to the chain
# directly until the Python SDK catches up. Detection: the old dialect needs
# EVM code at the system address; the new engine answers natively
# (``eth_getCode`` is empty).

#: Arkiv system address (unchanged across dialects).
RABDI_SYSTEM_ADDRESS = "0x4400000000000000000000000000000000000044"

#: Rabdi block time; lifetimes must be a whole number of blocks.
RABDI_BLOCK_TIME_S = 2

#: Engine limits (``@arkiv-network/sdk`` ``src/attr/attributes.ts``).
RABDI_MAX_ATTRIBUTES = 32
RABDI_MAX_PAYLOAD_BYTES = 128 * 1024

#: Operation tags of the ``execute`` tagged union.
RABDI_OP_CREATE = 1
RABDI_OP_PATCH = 2

#: Attribute type ids used here (full table in the TS SDK ``attr/types``).
RABDI_TYPE_I32 = 2
RABDI_TYPE_BYTES = 7
RABDI_TYPE_STR = 8

#: Attribute names for the entity body. Rabdi reserves ``$``-prefixed names
#: for engine system attributes (``SystemAttributeNotWritable``), so the
#: payload and its content type travel as ordinary attributes.
RABDI_PAYLOAD_CELL = "payload"
RABDI_CONTENT_TYPE_CELL = "content_type"

#: Bit 7 of the ``typeId`` byte: set when the engine should index the
#: attribute (making it filterable in ``arkiv_query``). ``bytes`` is never
#: indexed. See ``@arkiv-network/sdk`` ``src/schema/types.ts``.
RABDI_INDEXED_FLAG = 0x80

#: ARKIV_FORMAT 2.0.0 indexes every public attribute (they are the query
#: surface: grp/title/gate_*/sha256_ct/...). Only the body cells
#: (payload/content_type) are stored unindexed.

#: ``Ident32`` name grammar: leading letter, then letters/digits/``.``/``-``/``_``.
_RABDI_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")

#: Query-language words the engine rejects as attribute names.
_RABDI_RESERVED_NAMES = frozenset({
    "and", "or", "not", "true", "false", "startswith", "exists", "typeof",
    "bool", "i32", "u64", "u256", "dec", "bytes32", "bytes", "str",
    "addr", "key",
})

_I32_MIN = -(2 ** 31)
_I32_MAX = 2 ** 31 - 1


def _RABDI_execute_selector() -> bytes:
    """First 4 bytes of ``keccak("execute((uint8,bytes)[])")``."""
    from eth_utils import keccak

    return keccak(b"execute((uint8,bytes)[])")[:4]


def _RABDI_entity_created_topic() -> bytes:
    """Topic0 of ``EntityCreated(bytes32,address,uint64,uint8)``."""
    from eth_utils import keccak

    return keccak(b"EntityCreated(bytes32,address,uint64,uint8)")


def _RABDI_ident32(name: str) -> bytes:
    """Validate *name* and encode it as a null-padded 32-byte ``Ident32``."""
    if not name:
        raise ValueError("Arkiv attribute name is empty")
    if name.startswith("$"):
        raise ValueError(
            f"Arkiv attribute {name!r}: '$' is reserved for system attributes"
        )
    raw = name.encode("utf-8")
    if len(raw) > 32 or not _RABDI_NAME_RE.match(name):
        raise ValueError(
            f"Arkiv attribute {name!r}: must match [A-Za-z][A-Za-z0-9._-]* "
            "and fit in 32 bytes"
        )
    if name.lower() in _RABDI_RESERVED_NAMES:
        raise ValueError(
            f"Arkiv attribute {name!r}: reserved by the query language"
        )
    return raw + b"\x00" * (32 - len(raw))


def _RABDI_encode_i32(value: int) -> bytes:
    """Encode *value* as a sign-extended 32-byte ``i32`` word."""
    if not _I32_MIN <= value <= _I32_MAX:
        raise ValueError(f"Arkiv i32 attribute out of range: {value!r}")
    return (value & (2**256 - 1)).to_bytes(32, "big")


def RABDI_encode_cells(
    attributes: dict[str, str | int],
    payload: bytes,
    content_type: str,
) -> list[tuple[bytes, int, bytes]]:
    """Encode user attributes plus the body, sorted by name.

    ``str`` values become ``str`` cells, ``int`` values become ``i32``
    cells (matching what the old SDK's ints read back as). Every public
    attribute gets the indexed flag (the ARKIV_FORMAT 2.0.0 query
    surface). The payload becomes a ``payload`` (bytes) attribute and the
    content type a ``content_type`` (str) attribute — both plain, since
    Rabdi reserves ``$``-prefixed names and ``bytes`` is never indexed.
    """
    if len(payload) > RABDI_MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"Arkiv payload is {len(payload)} bytes, "
            f"over the {RABDI_MAX_PAYLOAD_BYTES}-byte limit"
        )
    if RABDI_PAYLOAD_CELL in attributes or RABDI_CONTENT_TYPE_CELL in attributes:
        raise ValueError(
            f"Arkiv attribute {RABDI_PAYLOAD_CELL!r}/"
            f"{RABDI_CONTENT_TYPE_CELL!r} is reserved for the entity body"
        )
    cells: list[tuple[bytes, int, bytes]] = []

    for name, value in attributes.items():
        ident = _RABDI_ident32(name)
        if isinstance(value, bool):
            raise ValueError(
                f"Arkiv attribute {name!r}: bool is not expressible; "
                "use 0/1"
            )
        if isinstance(value, int):
            cells.append((
                ident,
                RABDI_TYPE_I32 | RABDI_INDEXED_FLAG,
                _RABDI_encode_i32(value),
            ))
        elif isinstance(value, str):
            cells.append((
                ident,
                RABDI_TYPE_STR | RABDI_INDEXED_FLAG,
                value.encode("utf-8"),
            ))
        else:
            raise ValueError(
                f"Arkiv attribute {name!r}: expected str or int, "
                f"got {type(value).__name__}"
            )
    cells.append((
        _RABDI_ident32(RABDI_PAYLOAD_CELL),
        RABDI_TYPE_BYTES,
        bytes(payload),
    ))
    cells.append((
        _RABDI_ident32(RABDI_CONTENT_TYPE_CELL),
        RABDI_TYPE_STR,
        content_type.encode("utf-8"),
    ))
    if len(cells) > RABDI_MAX_ATTRIBUTES:
        raise ValueError(
            f"Arkiv operation carries {len(cells)} attributes, "
            f"over the {RABDI_MAX_ATTRIBUTES} limit"
        )
    cells.sort(key=lambda cell: cell[0])
    return cells


def _RABDI_min_lifetime(expires_in_s: int) -> int:
    """Duration in seconds → whole-block lifetime floor (rounds up)."""
    if expires_in_s <= 0:
        raise ValueError(f"Arkiv expiry must be positive, got {expires_in_s!r}")
    return -(-expires_in_s // RABDI_BLOCK_TIME_S)


def RABDI_encode_create(
    attributes: dict[str, str | int],
    payload: bytes,
    content_type: str,
    expires_in_s: int,
    salt: int | None = None,
) -> bytes:
    """ABI-encode ``execute`` calldata for a single create operation."""
    import secrets

    from eth_abi import encode

    if salt is None:
        salt = secrets.randbits(128)
    if not 0 <= salt < 2**128:
        raise ValueError("Arkiv create salt must fit in uint128")
    cells = RABDI_encode_cells(attributes, payload, content_type)
    operation_data = encode(
        ["(uint128,uint64,uint64,uint8,(bytes32,uint8,bytes)[])"],
        [(salt, 0, _RABDI_min_lifetime(expires_in_s), 0, cells)],
    )
    return _RABDI_execute_selector() + encode(
        ["(uint8,bytes)[]"], [[(RABDI_OP_CREATE, operation_data)]]
    )


def RABDI_encode_patch(
    entity_key: str,
    attributes: dict[str, str | int],
    payload: bytes,
    content_type: str,
) -> bytes:
    """ABI-encode ``execute`` calldata rewriting one entity's cells."""
    from eth_abi import encode

    key = entity_key.lower()
    if key.startswith("0x"):
        key = key[2:]
    try:
        key_bytes = bytes.fromhex(key)
    except ValueError:
        raise ValueError(f"Arkiv entity key is not hex: {entity_key!r}")
    if len(key_bytes) != 32:
        raise ValueError(f"Arkiv entity key must be 32 bytes: {entity_key!r}")
    cells = RABDI_encode_cells(attributes, payload, content_type)
    operation_data = encode(
        ["(bytes32,(bytes32,uint8,bytes)[])"],
        [(key_bytes, cells)],
    )
    return _RABDI_execute_selector() + encode(
        ["(uint8,bytes)[]"], [[(RABDI_OP_PATCH, operation_data)]]
    )


def _chain_uses_RABDI_dialect(rpc_url: str) -> bool:
    """Whether the chain answers the system address natively (no EVM code)."""
    import requests

    resp = requests.post(
        rpc_url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_getCode",
            "params": [RABDI_SYSTEM_ADDRESS, "latest"],
        },
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("result") in ("0x", "", None)


def _RABDI_send_transaction(
    rpc_url: str,
    private_key: str,
    calldata: bytes,
) -> Any:
    """Sign (legacy gas-price tx) and send ``execute`` calldata, await receipt."""
    from eth_account import Account
    from web3 import Web3

    account = Account.from_key(private_key)
    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
    tx = {
        "from": account.address,
        "to": Web3.to_checksum_address(RABDI_SYSTEM_ADDRESS),
        "data": calldata,
        "value": 0,
        "chainId": w3.eth.chain_id,
        "nonce": w3.eth.get_transaction_count(account.address, "pending"),
    }
    gas_estimate = w3.eth.estimate_gas(tx)
    gas_price = w3.eth.gas_price
    if w3.eth.get_balance(account.address) < gas_estimate * gas_price:
        raise InsufficientGasError(
            "Wallet has insufficient funds for the Arkiv transaction",
            account.address,
            RuntimeError("insufficient funds for gas"),
        )
    tx["gas"] = int(gas_estimate * 1.2)
    tx["gasPrice"] = gas_price
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=300)
    if receipt.get("status") != 1:
        raise RuntimeError(
            f"Arkiv execute transaction {tx_hash.hex()} reverted"
        )
    return receipt


def _RABDI_created_key(receipt: Any) -> str | None:
    """Entity key minted by a create batch: first ``EntityCreated`` log."""
    address = RABDI_SYSTEM_ADDRESS.lower()
    topic0 = _RABDI_entity_created_topic()
    logs = receipt.get("logs", []) if hasattr(receipt, "get") else []
    for log in logs:
        log_address = log.get("address", "")
        if isinstance(log_address, str):
            match = log_address.lower() == address
        else:
            match = bytes(log_address).hex().lower() == address[2:]
        if not match:
            continue
        topics = log.get("topics", [])
        if len(topics) >= 2 and bytes(topics[0]) == topic0:
            return "0x" + bytes(topics[1]).hex()
    return None


class ArkivSyncClient:
    """
    Handles pushing video metadata to Arkiv using the Arkiv SDK.
    
    Network calls are skipped when disabled or missing key.
    """

    def __init__(
        self,
        config: ArkivSyncConfig,
    ) -> None:
        """
        Initialize the Arkiv sync client.
        
        Args:
            config: Arkiv sync configuration
        """
        self.config = config
        self._client: ArkivClientProtocol | None = None

    def _get_client(self) -> ArkivClientProtocol:
        """Get or create the Arkiv client."""
        if self._client is None:
            if not self.config.private_key:
                raise ValueError("Arkiv private key missing")
            
            try:
                from arkiv import Arkiv
                from arkiv.account import NamedAccount
                from arkiv.provider import ProviderBuilder
                
                provider = ProviderBuilder().custom(self.config.rpc_url).build()
                account = NamedAccount.from_private_key("haven-cli", self.config.private_key)
                self._client = Arkiv(provider=provider, account=account)
            except ImportError:
                raise ImportError(
                    "arkiv package is required for blockchain sync. "
                    "Install with: pip install arkiv"
                )
        
        return self._client

    def find_existing_entity(
        self,
        sha256_ct: str,
    ) -> dict[str, Any] | None:
        """
        Find an existing entity by content locator hash.

        Args:
            sha256_ct: The ``sha256_ct`` hex digest to search for

        Returns:
            Existing entity dict with 'entity_key' if found, None otherwise
        """
        if not self.config.enabled:
            return None

        # NOTE: the bundled `arkiv` SDK (0.3.0) speaks the pre-Rabdi query
        # dialect (`includeData`), which the live chain rejects. Query
        # `arkiv_query` directly in the current dialect until the SDK catches
        # up: `attr = str('…')`, options `{select, limit}`.
        try:
            import requests

            resp = requests.post(
                self.config.rpc_url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "arkiv_query",
                    "params": [
                        f"sha256_ct = str('{sha256_ct}')",
                        {"select": {"key": True}, "limit": 10},
                    ],
                },
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json().get("result", {}).get("data", [])

            if data:
                logger.info("Found existing Arkiv entity for sha256_ct: %s", sha256_ct)
                return {
                    "entity_key": data[0].get("key"),
                    "entity": data[0],
                }

            return None

        except Exception as exc:
            logger.warning("Failed to find existing Arkiv entity: %s", exc)
            return None

    def sync_context(
        self,
        context: PipelineContext,
        create_only: bool = False,
    ) -> dict[str, Any] | None:
        """
        Sync a pipeline context to Arkiv.

        Creates a new entity or updates an existing one based on locator hash.
        With ``create_only=True`` the dedup lookup is skipped and a fresh
        entity is always created (used by ``haven repin``: the repinner
        must own the new entity; an upsert would patch the original
        owner's entity or fail when they are not the owner).

        Args:
            context: Pipeline context with video metadata
            create_only: Force creation instead of update-if-exists

        Returns:
            Dictionary with entity_key and transaction_hash if successful,
            None if sync is disabled

        Raises:
            InsufficientGasError: If the wallet has insufficient gas funds
            Exception: For other sync errors
        """
        if not self.config.enabled:
            logger.info("Arkiv sync is disabled, skipping")
            return None
        
        # Build payload and attributes
        payload = _build_payload(context)
        attributes = _build_attributes(context)
        
        # Convert payload to bytes
        payload_bytes = json.dumps(payload).encode("utf-8")
        
        # Get sha256_ct for duplicate detection
        sha256_ct = attributes.get("sha256_ct", "")

        # Check for existing entity (skipped for create-only repins).
        existing = None if create_only else self.find_existing_entity(sha256_ct)
        
        try:
            if _chain_uses_RABDI_dialect(self.config.rpc_url):
                return self._sync_rabdi(
                    payload_bytes,
                    attributes,
                    expires_in_for(context, self.config.expires_in),
                    existing,
                )

            from arkiv.types import Attributes, EntityKey

            client = self._get_client()

            if existing and existing.get("entity_key"):
                # Update existing entity
                entity_key = EntityKey(existing["entity_key"])
                
                receipt = client.arkiv.update_entity(
                    entity_key,
                    payload=payload_bytes,
                    content_type="application/json",
                    attributes=Attributes(attributes),
                    expires_in=expires_in_for(context, self.config.expires_in),
                )
                
                _log_transaction_info(receipt, self.config.rpc_url, "update", str(entity_key))
                
                transaction_hash = _extract_transaction_hash(receipt)
                
                logger.info("✅ Updated Arkiv entity: %s", entity_key)
                
                return {
                    "entity_key": str(entity_key),
                    "transaction_hash": transaction_hash or "",
                    "is_update": True,
                }
            
            else:
                # Create new entity
                entity_key, receipt = client.arkiv.create_entity(
                    payload=payload_bytes,
                    content_type="application/json",
                    attributes=Attributes(attributes),
                    expires_in=expires_in_for(context, self.config.expires_in),
                )
                
                _log_transaction_info(receipt, self.config.rpc_url, "create", str(entity_key))
                
                transaction_hash = _extract_transaction_hash(receipt)
                
                logger.info("✅ Created Arkiv entity: %s", entity_key)
                
                return {
                    "entity_key": str(entity_key),
                    "transaction_hash": transaction_hash or "",
                    "is_update": False,
                }
                
        except Exception as exc:
            # Check for insufficient gas error
            if isinstance(exc, Exception) and is_insufficient_funds_error(exc):
                raise handle_evm_gas_error(
                    exc,
                    self.config.private_key,
                    self.config.rpc_url,
                    context="Arkiv sync"
                )
            
            # Check for 413 error (payload too large)
            if _is_413_error(exc):
                logger.error(
                    "❌ Arkiv sync failed: Payload too large (413). "
                    "The video metadata is too large for the Arkiv contract limits. "
                    "Error: %s",
                    exc
                )
            elif is_non_golem_base_transaction_error(exc):
                logger.error(
                    "❌ Arkiv sync failed: RPC rejected transaction (not Golem Base encoded). "
                    "Upgrade arkiv-sdk to >=%s for Braga testnet. "
                    "Current installs must use RLP storage transactions, not legacy "
                    "contract.execute().transact. Error: %s",
                    MIN_ARKIV_SDK_VERSION,
                    exc,
                )

            logger.error("❌ Arkiv sync failed: %s", exc, exc_info=True)
            raise

    def _sync_rabdi(
        self,
        payload_bytes: bytes,
        attributes: dict[str, str | int],
        expires_in_s: int,
        existing: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Create or patch one entity in the Rabdi write dialect."""
        if not self.config.private_key:
            raise ValueError("Arkiv private key missing")
        is_update = bool(existing and existing.get("entity_key"))
        if is_update:
            entity_key = str(existing["entity_key"])  # type: ignore[index]
            calldata = RABDI_encode_patch(
                entity_key, attributes, payload_bytes, "application/json"
            )
            operation = "update"
        else:
            calldata = RABDI_encode_create(
                attributes, payload_bytes, "application/json", expires_in_s
            )
            operation = "create"
        receipt = _RABDI_send_transaction(
            self.config.rpc_url, self.config.private_key, calldata
        )
        if not is_update:
            minted = _RABDI_created_key(receipt)
            if not minted:
                raise RuntimeError(
                    "Arkiv execute succeeded but emitted no EntityCreated event"
                )
            entity_key = minted
        _log_transaction_info(receipt, self.config.rpc_url, operation, entity_key)
        transaction_hash = _extract_transaction_hash(receipt)
        logger.info("✅ %sd Arkiv entity: %s", operation.capitalize(), entity_key)
        result: dict[str, Any] = {
            "entity_key": entity_key,
            "transaction_hash": transaction_hash or "",
            "is_update": is_update,
        }
        try:
            result["block_number"] = int(receipt.get("blockNumber", 0))
            result["gas_used"] = int(receipt.get("gasUsed", 0))
        except (TypeError, ValueError):
            pass
        return result

    def batch_sync_contexts(
        self,
        contexts: list[PipelineContext],
    ) -> list[dict[str, Any]]:
        """Create multiple Arkiv entities in a single execute() transaction.

        Args:
            contexts: List of PipelineContexts with upload_result populated.

        Returns:
            List of dicts with entity_key + transaction_hash, one per context.
            All share the same transaction_hash (single tx).

        Raises:
            InsufficientGasError: If wallet has insufficient gas
            Exception: For other sync errors
        """
        if not self.config.enabled:
            logger.info("Arkiv sync is disabled, skipping batch")
            return []

        if not contexts:
            return []

        # Phase 3 (BATCH_SYNC_REMEDIATION_PLAN.md): singleton short-circuit.
        # ``BatchBuilder`` only amortizes when there are ≥2 entities to
        # commit — a single ``create_entity`` call inside a batch costs the
        # same one transaction as calling it directly, but the batch path
        # historically skipped the ``find_existing_entity()`` dedup that
        # ``sync_context()`` performs. So a daemon flushing a singleton
        # for an already-archived CID would create a duplicate Arkiv
        # entity. Delegating to ``sync_context()`` for ``len == 1``
        # restores dedup parity at zero cost.
        #
        # Note: ``BatchSyncProcessor.__call__`` reads only ``entity_key``
        # from each result dict, so the extra ``is_update`` key on the
        # singleton path is harmless (no contract break).
        if len(contexts) == 1:
            logger.debug(
                "batch_sync_contexts: singleton — delegating to sync_context() "
                "for find_existing_entity() dedup parity"
            )
            result = self.sync_context(contexts[0])
            return [result] if result is not None else []

        try:
            from arkiv.types import Attributes

            client = self._get_client()

            # Build and execute batch via BatchBuilder (arkiv-sdk >= 1.0.0b3)
            with client.arkiv.batch() as batch:
                for ctx in contexts:
                    payload = _build_payload(ctx)
                    attributes = _build_attributes(ctx)
                    payload_bytes = json.dumps(payload).encode("utf-8")
                    batch.create_entity(
                        payload=payload_bytes,
                        content_type="application/json",
                        attributes=Attributes(attributes),
                        expires_in=expires_in_for(ctx, self.config.expires_in),
                    )

            # Receipt contains .creates list of CreateEvent(key, owner, expiration)
            receipt = batch.receipt
            if receipt is None:
                raise RuntimeError("Batch execute returned no receipt")

            transaction_hash = _extract_transaction_hash(receipt) or ""

            results: list[dict[str, Any]] = []
            for create_event in receipt.creates:
                results.append({
                    "entity_key": str(create_event.key),
                    "transaction_hash": transaction_hash,
                })

            logger.info(
                "✅ Batch created %d Arkiv entities in 1 transaction (tx=%s)",
                len(results),
                transaction_hash or "unknown",
            )
            return results

        except Exception as exc:
            if isinstance(exc, Exception) and is_insufficient_funds_error(exc):
                raise handle_evm_gas_error(
                    exc,
                    self.config.private_key,
                    self.config.rpc_url,
                    context="Arkiv batch sync"
                )
            elif is_non_golem_base_transaction_error(exc):
                logger.error(
                    "❌ Arkiv batch sync failed: RPC rejected transaction (not Golem Base encoded). "
                    "Upgrade arkiv-sdk to >=%s for Braga testnet. "
                    "Current installs must use RLP storage transactions, not legacy "
                    "contract.execute().transact. Error: %s",
                    MIN_ARKIV_SDK_VERSION,
                    exc,
                )
            logger.error("❌ Arkiv batch sync failed: %s", exc, exc_info=True)
            raise


def is_insufficient_funds_error(error: Exception) -> bool:
    """
    Check if an error indicates insufficient funds for gas.
    
    Args:
        error: The exception to check
        
    Returns:
        True if the error indicates insufficient funds
    """
    from haven_cli.services.evm_utils import is_insufficient_funds_error as _check
    return _check(error)
