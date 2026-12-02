"""Haven-AOL ICP client utilities with fixed canister target.

This module enforces authenticated user identity for ICP calls and does not
allow configurable canister targets.

Error handling strategy for ICP boundary-node HTTP 400:
  - ``icp-py-core`` wraps HTTP errors in ``icp_agent.client.TransportError``.
  - The original ``httpx.HTTPStatusError`` is available as ``.original_error``.
  - We catch ``TransportError``, extract the response body (which contains the
    boundary-node's specific rejection reason), and re-raise with a diagnostic
    message that preserves the root cause.
  - Transient errors (400 with certain rejection texts, 429, 5xx) are retried
    with exponential backoff; permanent errors (bad identity, bad canister ID)
    fail fast.
"""

from __future__ import annotations

import base64
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Protocol, Self, Type

from haven_cli.services.evm_utils import sign_gate_request_typed_data

logger = logging.getLogger(__name__)


class _HavenAolIdentity(Protocol):
    """Structural type for ``icp_identity.identity.Identity`` (no upstream ``py.typed``)."""

    anonymous: bool

    @classmethod
    def from_pem(cls, pem: str) -> Self: ...


HAVEN_AOL_CANISTER_ID = os.getenv("HAVEN_AOL_CANISTER_ID", "3gzy3-kaaaa-aaaan-q6y6q-cai")
HAVEN_AOL_MAX_PER_CALL = 20  # Max cidHashes per batchAttestHolding call (1 page of haven-dapp feed)
# v2: batchAttestHolding now signs ONE Merkle root over all leaves (RFC 6962 domain separation)
# and returns per-leaf proofs in submission order. See docs/ipld-batch-attestation-proposal-v2.md.
# Protocol v3 surface — corpus-scoped, epoch-bound gate requests.
#
# The v3 types below are appended verbatim from the Sprint 0 contract
# fragment ``tasking/sprint-0-foundations/contracts/backend-v3.did.fragment``.
# The existing ``GateError`` variant is extended in-place with
# ``InvalidEpoch`` (Sprint 1 Task 01). v1 types and entries are
# unchanged; v1 callers see no behavioural difference.
#
# The v3 service entries are:
#   * requestDecryptionKeyV3      — single-CID gate request
#   * batchRequestDecryptionKeyV3 — multi-CID gate request
#   * getCurrentEpoch             — operator diagnostic (haven-cli epoch only)
#   * evictExpiredApprovals       — controller-only janitor (Sprint 2 cron)
HAVEN_AOL_DID = """type Chain = variant { EthMainnet; EthSepolia; ArbitrumOne; BaseMainnet; OptimismMainnet; };
type GateRequest = record {
  chain : Chain; tokenAddress : text; threshold : nat; cid : text; evmAddress : text;
  transportPublicKey : blob; nonce : nat; signature : blob; eip712ChainId : nat; eip712VerifyingContract : text;
};
type GateRequestV3 = record {
  chain : Chain; tokenAddress : text; threshold : nat; epoch : nat; evmAddress : text;
  transportPublicKey : blob; nonce : nat; signature : blob; eip712ChainId : nat; eip712VerifyingContract : text;
};
type BatchGateRequestV3 = record {
  chain : Chain; tokenAddress : text; threshold : nat; epoch : nat; cids : vec text;
  evmAddress : text; transportPublicKey : blob; nonce : nat; signature : blob;
  eip712ChainId : nat; eip712VerifyingContract : text;
};
type GateRequestV4 = record {
  chain : Chain; tokenAddress : text; threshold : nat; epoch : nat;
  marketCapTarget : nat; oracleAddress : text; evmAddress : text;
  transportPublicKey : blob; nonce : nat; signature : blob;
  eip712ChainId : nat; eip712VerifyingContract : text;
};
type GateError = variant {
  InsufficientBalance : record { required : nat; actual : nat };
  InvalidAddress : text; InvalidThreshold; EvmRpcError : text; VetKDError : text;
  InvalidSignature : text; NonceAlreadyUsed; BatchTooLarge : nat; InvalidEpoch;
  MarketCapNotReached : record { required : nat; actual : nat };
  InvalidOracle : text;
};
type GateResult = variant { ok : record { encrypted_key : blob; verification_key : blob }; err : GateError; };
type BatchGateResult = variant { ok : record { encrypted_key : blob; verification_key : blob }; err : GateError; };
type AttestRequest = record {
  chain : Chain; tokenAddress : text; threshold : nat; cidHash : text; evmAddress : text;
  nonce : nat; signature : blob; eip712ChainId : nat; eip712VerifyingContract : text;
};
type Attestation = record {
  evmAddress : text; chain : Chain; tokenAddress : text; threshold : nat;
  balanceAtCheck : nat; cidHash : text; timestamp : nat;
};
type AttestResult = variant {
  ok : record { attestation : Attestation; signature : blob };
  err : variant {
    InsufficientBalance : record { required : nat; actual : nat };
    InvalidAddress : text; InvalidThreshold; EvmRpcError : text; VetKDError : text;
    InvalidSignature : text; NonceAlreadyUsed;
  };
};
type MerkleAttestRequest = record {
  chain : Chain; tokenAddress : text; threshold : nat; cidHashes : vec text; evmAddress : text;
  nonce : nat; signature : blob; eip712ChainId : nat; eip712VerifyingContract : text;
};
type MerkleSide = variant { left; right };
type MerkleProofEntry = record { side : MerkleSide; hash : blob };
type MerkleAttestLeaf = record { cidHash : text; merkleProof : vec MerkleProofEntry };
type MerkleAttestation = record {
  evmAddress : text; chain : Chain; tokenAddress : text; threshold : nat;
  balanceAtCheck : nat; timestamp : nat; cidCount : nat;
  merkleRoot : blob;
  leaves : vec MerkleAttestLeaf;
  rootSignature : blob;
};
type MerkleAttestResult = variant { ok : MerkleAttestation; err : GateError };
service : {
  requestDecryptionKey : (GateRequest) -> (GateResult);
  requestDecryptionKeyV3 : (GateRequestV3) -> (GateResult);
  batchRequestDecryptionKeyV3 : (BatchGateRequestV3) -> (BatchGateResult);
  requestDecryptionKeyV4 : (GateRequestV4) -> (GateResult);
  getCurrentEpoch : () -> (nat) query;
  evictExpiredApprovals : (nat) -> (nat);
  getVetKDPublicKey : () -> (blob) query;
  getVetKDPublicKeyV3 : () -> (blob) query;
  getVetKDPublicKeyV4 : () -> (blob) query;
  attestHolding : (AttestRequest) -> (AttestResult);
  batchAttestHolding : (MerkleAttestRequest) -> (MerkleAttestResult);
  getAttestationPublicKey : () -> (blob) query;
}
"""


@dataclass(frozen=True)
class DecryptionKeyResponse:
    """Response from requestDecryptionKey — bundled encrypted key + verification key."""

    encrypted_key: bytes
    verification_key: bytes


@dataclass(frozen=True)
class HavenAolIcpConfig:
    """Runtime config for Haven-AOL ICP calls."""

    host: str
    identity_pem_path: str


def load_haven_aol_icp_config() -> HavenAolIcpConfig:
    """Load ICP identity config for Haven-AOL calls."""
    host = os.environ.get("HAVEN_ICP_HOST", "https://icp-api.io").strip()
    identity_pem_path = os.environ.get("HAVEN_ICP_IDENTITY_PEM_PATH", "").strip()
    if not identity_pem_path:
        raise RuntimeError(
            "HAVEN_ICP_IDENTITY_PEM_PATH is required for Haven-AOL ICP requests"
        )
    return HavenAolIcpConfig(host=host, identity_pem_path=identity_pem_path)


def _import_icp_core() -> tuple[type, type, type, Type[_HavenAolIdentity]]:
    from icp_agent.agent import Agent  # type: ignore[import-untyped]
    from icp_agent.client import Client  # type: ignore[import-untyped]
    from icp_canister.canister import Canister  # type: ignore[import-untyped]
    from icp_identity.identity import Identity  # type: ignore[import-untyped]

    return Agent, Canister, Client, Identity


def _icp_sdk() -> tuple[type, type, type, Type[_HavenAolIdentity]]:
    """Return icp-py-core SDK classes (optional ``haven-cli[icp]`` dependency)."""
    try:
        return _import_icp_core()
    except ImportError as exc:
        raise RuntimeError(
            "icp-py-core is required for authenticated Haven-AOL ICP calls (install haven-cli[icp])"
        ) from exc


def _icp_verify_certificate() -> bool:
    """Whether to verify IC certificates on update calls (requires ``blst``).

    Defaults to false so ``pip install icp-py-core`` works without building blst.
    Set ``HAVEN_ICP_VERIFY_CERTIFICATE`` to ``1`` / ``true`` / ``yes`` when blst is installed.
    """
    flag = os.environ.get("HAVEN_ICP_VERIFY_CERTIFICATE", "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _icp_max_retries() -> int:
    """Maximum retry attempts for transient ICP HTTP errors.

    Set ``HAVEN_ICP_MAX_RETRIES`` to override (default: 3).
    Set to ``0`` to disable retries.
    """
    raw = os.environ.get("HAVEN_ICP_MAX_RETRIES", "3").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 3


def _icp_retry_base_delay() -> float:
    """Base delay in seconds for exponential backoff between retries.

    Set ``HAVEN_ICP_RETRY_BASE_DELAY`` to override (default: 1.0s).
    """
    raw = os.environ.get("HAVEN_ICP_RETRY_BASE_DELAY", "1.0").strip()
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 1.0


def candid_return_item_to_value(item: object) -> object:
    """Normalize one Candid return slot from icp-py-core's decoded reply.

    icp-py-core ``decode()`` wraps each return value as ``{"type": str, "value": ...}``.
    Callers may also pass an already-unwrapped value (e.g. in tests); that is returned
    unchanged.
    """
    if isinstance(item, dict) and "type" in item and "value" in item:
        return item["value"]
    return item


def candid_blob_to_bytes(raw: object, *, context: str) -> bytes:
    """Convert Candid ``blob`` values to ``bytes``.

    The IC Python SDKs may decode Candid blobs as ``list[int]`` (or ``tuple[int, ...]``)
    rather than ``bytes``. VetKD and other crypto paths require ``bytes``.
    """
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, (list, tuple)):
        try:
            return bytes(raw)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"{context}: Candid blob sequence must contain only integers in 0..255"
            ) from exc
    raise RuntimeError(
        f"{context}: unexpected payload type {type(raw).__name__!r}, "
        "expected bytes, bytearray, list[int], or tuple[int, ...]"
    )


def _first_return_slot(response: object, *, context: str) -> object:
    if not isinstance(response, list) or len(response) != 1:
        raise RuntimeError(f"Unexpected {context} response shape")
    return candid_return_item_to_value(response[0])


def _extract_transport_error_detail(exc: object) -> str:
    """Extract the HTTP response body from an icp-py-core TransportError.

    ``icp_agent.client.TransportError`` wraps the original
    ``httpx.HTTPStatusError``, which in turn wraps the ``httpx.Response``.
    The response body often contains the boundary-node's specific rejection
    reason (e.g. "malformed CBOR", "invalid sender", "unknown API version").

    Returns a human-readable diagnostic string, or an empty string if the
    detail cannot be extracted.
    """
    # TransportError -> original_error is httpx.HTTPStatusError
    original = getattr(exc, "original_error", None)
    if original is None:
        return ""

    # httpx.HTTPStatusError -> response is httpx.Response
    response = getattr(original, "response", None)
    if response is None:
        # Fallback: try reading .request from the original
        return ""

    try:
        body = response.text
    except Exception:
        return ""

    if not body:
        return ""

    # Truncate long bodies to avoid flooding logs
    max_len = 512
    if len(body) > max_len:
        body = body[:max_len] + "…[truncated]"
    return body


def _classify_transport_error(exc: object) -> str:
    """Classify a TransportError as 'transient' or 'permanent'.

    Uses the HTTP status code and response body to decide.
    """
    original = getattr(exc, "original_error", None)
    if original is None:
        return "transient"  # network-level failure, retry

    response = getattr(original, "response", None)
    if response is None:
        return "transient"

    status = response.status_code

    # 429 Too Many Requests — always transient
    if status == 429:
        return "transient"

    # 5xx — transient (server-side)
    if 500 <= status < 600:
        return "transient"

    # 400 — inspect the body for clues
    if status == 400:
        try:
            body = (response.text or "").lower()
        except Exception:
            body = ""

        # These rejection reasons are typically transient (boundary-node
        # routing, temporary unavailability, rate limiting).
        transient_signs = [
            "temporarily unavailable",
            "try again",
            "timeout",
            "overloaded",
            "rate limit",
            "throttl",
        ]
        for sign in transient_signs:
            if sign in body:
                return "transient"

        # These rejection reasons are permanent (bad request structure).
        permanent_signs = [
            "malformed",
            "invalid sender",
            "unknown api version",
            "bad encoding",
            "invalid canister",
            "canister_not_found",
            "specified canister does not exist",
            "invalid principal",
            "unauthorized",
            "forbidden",
        ]
        for sign in permanent_signs:
            if sign in body:
                return "permanent"

        # Unknown 400 — treat as transient (could be a temporary gateway issue)
        return "transient"

    # Other 4xx — permanent
    if 400 <= status < 500:
        return "permanent"

    return "transient"


def _retry_on_transport_error(func, *, context: str):
    """Execute *func* with retry logic for transient TransportError failures.

    Extracts the boundary-node response body from each failure and includes it
    in the final error message for diagnostics.

    Args:
        func: Callable that performs the ICP call (may raise TransportError).
        context: Short description of the operation for error messages.

    Returns:
        The return value of *func*.

    Raises:
        RuntimeError: On permanent failures or when retries are exhausted.
    """
    max_retries = _icp_max_retries()
    base_delay = _icp_retry_base_delay()
    last_detail = ""
    last_exc: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            return func()
        except Exception as exc:
            # Save exc to a variable that persists beyond the except block
            # (Python 3 deletes the except-as variable at block end).
            last_exc = exc

            # Only retry TransportError (icp-py-core HTTP failures).
            # Use duck-typing rather than class name to avoid coupling to
            # the exact icp-py-core exception hierarchy.
            if not hasattr(exc, "original_error"):
                raise

            classification = _classify_transport_error(exc)
            last_detail = _extract_transport_error_detail(exc)

            if classification == "permanent" or attempt >= max_retries:
                break

            delay = base_delay * (2 ** attempt)
            logger.warning(
                "ICP %s transient error (attempt %d/%d, retry in %.1fs): %s%s",
                context,
                attempt + 1,
                max_retries + 1,
                delay,
                exc,
                f" — body: {last_detail}" if last_detail else "",
            )
            time.sleep(delay)

    # Retries exhausted or permanent — build a diagnostic error message
    assert last_exc is not None
    url = getattr(getattr(last_exc, "original_error", None), "url", "unknown")
    msg = f"ICP {context} failed (after {max_retries + 1} attempt(s))"
    if url and url != "unknown":
        msg += f" [url={url}]"
    msg += f": {last_exc}"
    if last_detail:
        msg += f"\nBoundary-node response body: {last_detail}"
    msg += _diagnostic_hints(last_exc)
    raise RuntimeError(msg) from last_exc


def _diagnostic_hints(exc: object) -> str:
    """Return actionable diagnostic hints based on the error details."""
    detail = _extract_transport_error_detail(exc).lower()
    hints = []

    if "malformed" in detail or "cbor" in detail:
        hints.append(
            "HINT: The request body was rejected as malformed. "
            "Check icp-py-core version compatibility with the boundary node."
        )
    if "invalid sender" in detail or "unauthorized" in detail:
        hints.append(
            "HINT: The ICP identity was rejected. "
            "Verify HAVEN_ICP_IDENTITY_PEM_PATH points to a valid non-anonymous PEM."
        )
    if "api version" in detail:
        hints.append(
            "HINT: The API version in the URL path may be incompatible. "
            "Check HAVEN_ICP_HOST matches the expected boundary-node format."
        )
    if "canister_not_found" in detail or "specified canister does not exist" in detail:
        hints.append(
            f"HINT: The boundary node reports this canister does not exist on this network. "
            f"Configured ID: {HAVEN_AOL_CANISTER_ID}. "
            "Confirm HAVEN_ICP_HOST (mainnet vs local) matches the deployment in the ICP dashboard."
        )
    elif "canister" in detail and "invalid" in detail:
        hints.append(
            f"HINT: The canister ID may be invalid. "
            f"Current: {HAVEN_AOL_CANISTER_ID}. "
            "Verify the canister is deployed on mainnet."
        )
    if not hints:
        hints.append(
            "HINT: Check HAVEN_ICP_HOST, HAVEN_ICP_IDENTITY_PEM_PATH, "
            "and icp-py-core version. See docs for ICP boundary-node troubleshooting."
        )

    return "\n" + "\n".join(hints)


def get_vetkd_public_key_b64() -> str:
    """Fetch Haven-AOL VetKD public key from fixed canister.

    Requires authenticated user ICP identity. Anonymous access is not allowed.

    Retries on transient HTTP errors (429, 5xx, certain 400s) with exponential
    backoff. Permanent errors (bad identity, malformed requests) fail fast.

    Raises:
        RuntimeError: On failure, with boundary-node response body included
            for diagnostics.
    """
    cfg = load_haven_aol_icp_config()
    Agent, Canister, Client, Identity = _icp_sdk()

    try:
        pem = open(cfg.identity_pem_path, "r", encoding="utf-8").read()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read ICP identity PEM at {cfg.identity_pem_path!r}"
        ) from exc

    identity = Identity.from_pem(pem)
    if getattr(identity, "anonymous", False):
        raise RuntimeError("Anonymous ICP identity is not allowed for Haven-AOL requests")

    client = Client(url=cfg.host)
    agent = Agent(identity, client)
    canister = Canister(agent, HAVEN_AOL_CANISTER_ID, candid_str=HAVEN_AOL_DID)
    verify = _icp_verify_certificate()

    def _call():
        return canister.getVetKDPublicKey(verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="getVetKDPublicKey")
    key_raw = _first_return_slot(response, context="getVetKDPublicKey")
    key_bytes = candid_blob_to_bytes(key_raw, context="getVetKDPublicKey")
    return base64.b64encode(key_bytes).decode("ascii")


def get_vetkd_public_key_v3_b64() -> str:
    """Fetch the Haven-AOL v3 VetKD derived public key (context ``accessol_v3``) as base64.

    v3 uses its own VetKD domain separation context, so v3 IBE seals must wrap
    under ``getVetKDPublicKeyV3`` rather than the v1 ``getVetKDPublicKey``.
    """
    cfg = load_haven_aol_icp_config()
    Agent, Canister, Client, Identity = _icp_sdk()

    try:
        pem = open(cfg.identity_pem_path, "r", encoding="utf-8").read()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read ICP identity PEM at {cfg.identity_pem_path!r}"
        ) from exc

    identity = Identity.from_pem(pem)
    if getattr(identity, "anonymous", False):
        raise RuntimeError("Anonymous ICP identity is not allowed for Haven-AOL requests")

    client = Client(url=cfg.host)
    agent = Agent(identity, client)
    canister = Canister(agent, HAVEN_AOL_CANISTER_ID, candid_str=HAVEN_AOL_DID)
    verify = _icp_verify_certificate()

    def _call():
        return canister.getVetKDPublicKeyV3(verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="getVetKDPublicKeyV3")
    key_raw = _first_return_slot(response, context="getVetKDPublicKeyV3")
    key_bytes = candid_blob_to_bytes(key_raw, context="getVetKDPublicKeyV3")
    return base64.b64encode(key_bytes).decode("ascii")


def request_decryption_key(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    cid: str,
) -> DecryptionKeyResponse:
    """Request an encrypted derived key from Haven-AOL canister.

    Returns a ``DecryptionKeyResponse`` containing both the encrypted derived
    key and the verification key (bundled in the canister response).

    This performs an authenticated user call and EIP-712 signature proof.

    Retries on transient HTTP errors with exponential backoff.
    """
    if threshold < 0:
        raise ValueError(
            "Gate threshold must be >= 0 (Haven-AOL canister rejects negative values)"
        )
    cfg = load_haven_aol_icp_config()
    evm_private_key = os.environ.get("HAVEN_PRIVATE_KEY", "").strip()
    if not evm_private_key:
        raise RuntimeError("HAVEN_PRIVATE_KEY is required for GateRequest signing")
    eip712_chain_id = int(os.environ.get("HAVEN_AOL_EIP712_CHAIN_ID", "1"))
    eip712_verifying_contract = os.environ.get("HAVEN_AOL_EIP712_VERIFYING_CONTRACT", "").strip()
    if not eip712_verifying_contract:
        raise RuntimeError("HAVEN_AOL_EIP712_VERIFYING_CONTRACT is required")
    transport_public_key_b64 = os.environ.get("HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64", "").strip()
    if not transport_public_key_b64:
        raise RuntimeError("HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64 is required")
    transport_public_key = base64.b64decode(transport_public_key_b64)
    # Combine time_ns with 8 random bytes to avoid collisions on clock
    # skew, low-resolution clocks, or rapid successive calls.
    nonce = (int(time.time_ns()) << 64) | int.from_bytes(secrets.token_bytes(8), "big")
    proof = sign_gate_request_typed_data(
        private_key=evm_private_key,
        transport_public_key=transport_public_key,
        nonce=nonce,
        chain_id=eip712_chain_id,
        verifying_contract=eip712_verifying_contract,
    )

    Agent, Canister, Client, Identity = _icp_sdk()

    try:
        pem = open(cfg.identity_pem_path, "r", encoding="utf-8").read()
    except OSError as exc:
        raise RuntimeError(f"Failed to read ICP identity PEM at {cfg.identity_pem_path!r}") from exc

    identity = Identity.from_pem(pem)
    if getattr(identity, "anonymous", False):
        raise RuntimeError("Anonymous ICP identity is not allowed for Haven-AOL requests")
    client = Client(url=cfg.host)
    agent = Agent(identity, client)
    canister = Canister(agent, HAVEN_AOL_CANISTER_ID, candid_str=HAVEN_AOL_DID)
    chain_variant = {chain: None}
    # Pass a single dict matching the Candid GateRequest record type.
    gate_request = {
        "chain": chain_variant,
        "tokenAddress": token_address,
        "threshold": threshold,
        "cid": cid,
        "evmAddress": proof.evm_address,
        "transportPublicKey": transport_public_key,
        "nonce": nonce,
        "signature": bytes.fromhex(proof.signature_hex.removeprefix("0x")),
        "eip712ChainId": proof.eip712_chain_id,
        "eip712VerifyingContract": proof.eip712_verifying_contract,
    }
    verify = _icp_verify_certificate()

    def _call():
        return canister.requestDecryptionKey(gate_request, verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="requestDecryptionKey")
    gate_result = _first_return_slot(response, context="requestDecryptionKey")
    if isinstance(gate_result, dict) and "ok" in gate_result:
        ok_record = gate_result["ok"]
        if not isinstance(ok_record, dict) or "encrypted_key" not in ok_record or "verification_key" not in ok_record:
            raise RuntimeError(
                f"Unexpected GateResult ok shape: expected record with "
                f"encrypted_key and verification_key, got {type(ok_record).__name__}"
            )
        return DecryptionKeyResponse(
            encrypted_key=candid_blob_to_bytes(
                ok_record["encrypted_key"], context="requestDecryptionKey encrypted_key"
            ),
            verification_key=candid_blob_to_bytes(
                ok_record["verification_key"], context="requestDecryptionKey verification_key"
            ),
        )
    if isinstance(gate_result, dict) and "err" in gate_result:
        raise RuntimeError(f"Haven-AOL requestDecryptionKey failed: {gate_result['err']}")
    raise RuntimeError("Unexpected GateResult payload")


# ─────────────────────────────────────────────────────────────────────
# Protocol v3 — corpus-scoped, epoch-bound gate requests.
#
# Two client entry points + one diagnostic:
#   * :func:`request_decryption_key_v3` — single CID; signs the v3
#     EIP-712 typed data via the shared SDK and dispatches to
#     ``requestDecryptionKeyV3``.
#   * :func:`batch_request_decryption_key_v3` — multi-CID; same
#     signature as the single-CID call (the canister produces one
#     VetKey per ``(chain, token, threshold, epoch)`` bucket
#     regardless of CID count). Dispatches to ``batchRequestDecryptionKeyV3``.
#   * :func:`get_current_epoch` — query-only diagnostic. Per the
#     proposal §1.7 and tasking/README.md (Key Design Decision §4),
#     this is the ONLY allowed caller of ``getCurrentEpoch`` in
#     haven-cli. Upload/decrypt paths derive epochs locally via
#     ``haven_aol.v3.current_epoch()``.
# ─────────────────────────────────────────────────────────────────────


def _sign_gate_request_v3_typed_data(
    *,
    private_key: str,
    transport_public_key: bytes,
    epoch: int,
    nonce: int,
    chain_id: int,
    verifying_contract: str,
) -> tuple[str, bytes]:
    """Sign the v3 EIP-712 typed data and return ``(evm_address, signature_bytes)``.

    The typed-data dict comes from the shared SDK so the EIP-712 layout
    (primary type ``GateRequestV3(address evmAddress,bytes transportPublicKey,
    uint256 epoch,uint256 nonce)``, three-field domain with no ``version``)
    matches the canister's ``eip712DomainSeparator`` byte-for-byte.

    Returns:
        ``(evm_address, signature_bytes)`` — ``signature_bytes`` is the
        raw 65-byte ``r || s || v`` payload the canister expects.
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
    except ImportError as exc:
        raise RuntimeError(
            "eth-account is required for EIP-712 v3 signing. Install haven-cli[blockchain]."
        ) from exc

    # Import lazily so a stripped-down install (only haven-cli[icp] + the
    # shared SDK) can still run the v1 EIP-712 path without dragging the
    # v3 SDK module into scope.
    from haven_aol.v3 import build_eip712_gate_request_v3_typed_data

    normalized_key = private_key.strip()
    if not normalized_key.startswith("0x"):
        normalized_key = f"0x{normalized_key}"
    signer = Account.from_key(normalized_key)

    typed_data = build_eip712_gate_request_v3_typed_data(
        evm_address=signer.address,
        transport_public_key=bytes(transport_public_key),
        epoch=epoch,
        nonce=nonce,
        eip712_chain_id=chain_id,
        eip712_verifying_contract=verifying_contract,
    )
    signable_message = encode_typed_data(full_message=typed_data)
    signed = Account.sign_message(signable_message, normalized_key)
    if len(signed.signature) != 65:
        raise RuntimeError(
            f"EIP-712 v3 signature must be 65 bytes (got {len(signed.signature)})"
        )
    return signer.address, bytes(signed.signature)


def _build_v3_gate_request(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Common scaffolding for v3 gate-request payloads.

    Returns ``(common_fields, signing_inputs)``. The caller adds either a
    ``cid : text`` (single) or a ``cids : vec text`` (batch) field on top
    of ``common_fields`` to produce the final Candid record.

    Threshold-zero collapse: the canister forces ``epoch = 0`` when
    ``threshold == 0``. We do the same here so the EIP-712 signature
    matches what the canister will reconstruct.
    """
    if threshold < 0:
        raise ValueError(
            "Gate threshold must be >= 0 (Haven-AOL canister rejects negative values)"
        )
    if epoch < 0:
        raise ValueError("Gate epoch must be >= 0")
    effective_epoch = 0 if threshold == 0 else epoch

    evm_private_key = os.environ.get("HAVEN_PRIVATE_KEY", "").strip()
    if not evm_private_key:
        raise RuntimeError("HAVEN_PRIVATE_KEY is required for GateRequestV3 signing")
    eip712_chain_id = int(os.environ.get("HAVEN_AOL_EIP712_CHAIN_ID", "1"))
    eip712_verifying_contract = os.environ.get(
        "HAVEN_AOL_EIP712_VERIFYING_CONTRACT", ""
    ).strip()
    if not eip712_verifying_contract:
        raise RuntimeError("HAVEN_AOL_EIP712_VERIFYING_CONTRACT is required")
    transport_public_key_b64 = os.environ.get(
        "HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64", ""
    ).strip()
    if not transport_public_key_b64:
        raise RuntimeError("HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64 is required")
    transport_public_key = base64.b64decode(transport_public_key_b64)

    nonce = (int(time.time_ns()) << 64) | int.from_bytes(secrets.token_bytes(8), "big")
    evm_address, signature_bytes = _sign_gate_request_v3_typed_data(
        private_key=evm_private_key,
        transport_public_key=transport_public_key,
        epoch=effective_epoch,
        nonce=nonce,
        chain_id=eip712_chain_id,
        verifying_contract=eip712_verifying_contract,
    )

    common_fields = {
        "chain": {chain: None},
        "tokenAddress": token_address,
        "threshold": threshold,
        "epoch": effective_epoch,
        "evmAddress": evm_address,
        "transportPublicKey": transport_public_key,
        "nonce": nonce,
        "signature": signature_bytes,
        "eip712ChainId": eip712_chain_id,
        "eip712VerifyingContract": eip712_verifying_contract,
    }
    signing_inputs = {
        "effective_epoch": effective_epoch,
        "nonce": nonce,
    }
    return common_fields, signing_inputs


def _parse_v3_gate_result(
    response: object, *, context: str
) -> DecryptionKeyResponse:
    """Decode the ``GateResult`` / ``BatchGateResult`` reply.

    Both v3 endpoints return the same Candid shape as v1's ``GateResult``:
    ``variant { ok : record { encrypted_key; verification_key }; err : GateError }``.
    """
    gate_result = _first_return_slot(response, context=context)
    if isinstance(gate_result, dict) and "ok" in gate_result:
        ok_record = candid_return_item_to_value(gate_result["ok"])
        if (
            not isinstance(ok_record, dict)
            or "encrypted_key" not in ok_record
            or "verification_key" not in ok_record
        ):
            raise RuntimeError(
                f"Unexpected {context} ok shape: expected record with "
                f"encrypted_key and verification_key, got {type(ok_record).__name__}"
            )
        return DecryptionKeyResponse(
            encrypted_key=candid_blob_to_bytes(
                ok_record["encrypted_key"], context=f"{context} encrypted_key"
            ),
            verification_key=candid_blob_to_bytes(
                ok_record["verification_key"], context=f"{context} verification_key"
            ),
        )
    if isinstance(gate_result, dict) and "err" in gate_result:
        err = candid_return_item_to_value(gate_result["err"])
        if isinstance(err, dict) and err:
            err_variant = next(iter(err))
            err_detail = err[err_variant]
            raise RuntimeError(f"{context} failed: {err_variant}: {err_detail!r}")
        raise RuntimeError(f"{context} failed: {err!r}")
    raise RuntimeError(f"Unexpected {context} payload: {gate_result!r}")


def _new_v3_canister():
    """Construct the v3 canister handle (shared across v3 entry points)."""
    cfg = load_haven_aol_icp_config()
    Agent, Canister, Client, Identity = _icp_sdk()

    try:
        pem = open(cfg.identity_pem_path, "r", encoding="utf-8").read()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read ICP identity PEM at {cfg.identity_pem_path!r}"
        ) from exc

    identity = Identity.from_pem(pem)
    if getattr(identity, "anonymous", False):
        raise RuntimeError("Anonymous ICP identity is not allowed for Haven-AOL requests")

    client = Client(url=cfg.host)
    agent = Agent(identity, client)
    return Canister(agent, HAVEN_AOL_CANISTER_ID, candid_str=HAVEN_AOL_DID)


def request_decryption_key_v3(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
) -> DecryptionKeyResponse:
    """Request a v3 single-CID VetKey from ``requestDecryptionKeyV3``.

    Returns the same :class:`DecryptionKeyResponse` shape as the v1 path
    so the local transport-unwrap + IBE-decrypt chain is identical (see
    ``haven_cli/crypto/haven_aol_local.py::_vetkd_unwrap_aes_key``).

    Behaviour notes:
      * Threshold-zero collapse: when ``threshold == 0`` the effective
        epoch is forced to ``0`` before EIP-712 signing. Matches the
        canister.
      * No CID is sent — v3 derivation is corpus-scoped, not per-CID.
        The single-CID endpoint exists to keep the canister's per-call
        approval bookkeeping clean; the returned VetKey unlocks every
        CID in the ``(chain, token, threshold, epoch)`` bucket.

    Retries on transient HTTP errors with exponential backoff.
    """
    common_fields, _ = _build_v3_gate_request(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
    )
    canister = _new_v3_canister()
    verify = _icp_verify_certificate()

    def _call():
        return canister.requestDecryptionKeyV3(common_fields, verify_certificate=verify)

    logger.info(
        "requestDecryptionKeyV3: chain=%s token=%s threshold=%d epoch=%d",
        chain,
        token_address,
        threshold,
        common_fields["epoch"],
    )
    response = _retry_on_transport_error(_call, context="requestDecryptionKeyV3")
    return _parse_v3_gate_result(response, context="requestDecryptionKeyV3")


def batch_request_decryption_key_v3(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
    cids: list[str],
) -> DecryptionKeyResponse:
    """Request a v3 multi-CID VetKey from ``batchRequestDecryptionKeyV3``.

    ``cids`` does NOT participate in derivation — see
    ``tasking/sprint-0-foundations/contracts/backend-v3.did.fragment``
    docstring. It is forwarded so the canister can record which CIDs the
    caller is intending to decrypt for approval-bookkeeping purposes.

    The returned VetKey is the same shape as the single-CID call: one
    encrypted derived key + verification key for the whole
    ``(chain, token, threshold, epoch)`` bucket.
    """
    if not cids:
        raise ValueError("cids must not be empty")
    if any(not isinstance(c, str) or not c for c in cids):
        raise ValueError("every CID in cids must be a non-empty string")

    common_fields, _ = _build_v3_gate_request(
        chain=chain,
        token_address=token_address,
        threshold=threshold,
        epoch=epoch,
    )
    request_record = dict(common_fields)
    request_record["cids"] = list(cids)

    canister = _new_v3_canister()
    verify = _icp_verify_certificate()

    def _call():
        return canister.batchRequestDecryptionKeyV3(request_record, verify_certificate=verify)

    logger.info(
        "batchRequestDecryptionKeyV3: chain=%s token=%s threshold=%d epoch=%d cids_count=%d",
        chain,
        token_address,
        threshold,
        common_fields["epoch"],
        len(cids),
    )
    response = _retry_on_transport_error(_call, context="batchRequestDecryptionKeyV3")
    return _parse_v3_gate_result(response, context="batchRequestDecryptionKeyV3")


def get_vetkd_public_key_v4_b64() -> str:
    """Fetch the v4 VetKD derived public key (context ``accessol_v4``) as base64."""
    canister = _new_v3_canister()
    verify = _icp_verify_certificate()

    def _call():
        return canister.getVetKDPublicKeyV4(verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="getVetKDPublicKeyV4")
    key_raw = _first_return_slot(response, context="getVetKDPublicKeyV4")
    key_bytes = candid_blob_to_bytes(key_raw, context="getVetKDPublicKeyV4")
    return base64.b64encode(key_bytes).decode("ascii")


def _sign_gate_request_v4_typed_data(
    *,
    private_key: str,
    transport_public_key: bytes,
    epoch: int,
    market_cap_target: int,
    nonce: int,
    chain_id: int,
    verifying_contract: str,
) -> tuple[str, bytes]:
    """Sign the v4 EIP-712 typed data and return ``(evm_address, signature_bytes)``."""
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
    except ImportError as exc:
        raise RuntimeError(
            "eth-account is required for EIP-712 v4 signing. Install haven-cli[blockchain]."
        ) from exc

    from haven_aol.v4 import build_eip712_gate_request_v4_typed_data

    normalized_key = private_key.strip()
    if not normalized_key.startswith("0x"):
        normalized_key = f"0x{normalized_key}"
    signer = Account.from_key(normalized_key)

    typed_data = build_eip712_gate_request_v4_typed_data(
        evm_address=signer.address,
        transport_public_key=bytes(transport_public_key),
        epoch=epoch,
        market_cap_target=market_cap_target,
        nonce=nonce,
        eip712_chain_id=chain_id,
        eip712_verifying_contract=verifying_contract,
    )
    signable_message = encode_typed_data(full_message=typed_data)
    signed = Account.sign_message(signable_message, normalized_key)
    if len(signed.signature) != 65:
        raise RuntimeError(
            f"EIP-712 v4 signature must be 65 bytes (got {len(signed.signature)})"
        )
    return signer.address, bytes(signed.signature)


def request_decryption_key_v4(
    *,
    chain: str,
    token_address: str,
    threshold: int,
    epoch: int,
    market_cap_target: int,
    oracle_address: str,
) -> DecryptionKeyResponse:
    """Request a v4 market-cap-gated VetKey from ``requestDecryptionKeyV4``."""
    if threshold < 0:
        raise ValueError(
            "Gate threshold must be >= 0 (Haven-AOL canister rejects negative values)"
        )
    if epoch < 0:
        raise ValueError("Gate epoch must be >= 0")
    if market_cap_target < 0:
        raise ValueError("Gate marketCapTarget must be >= 0")
    if not oracle_address or not isinstance(oracle_address, str):
        raise ValueError("Gate oracleAddress is required")

    effective_epoch = 0 if threshold == 0 else epoch

    evm_private_key = os.environ.get("HAVEN_PRIVATE_KEY", "").strip()
    if not evm_private_key:
        raise RuntimeError("HAVEN_PRIVATE_KEY is required for GateRequestV4 signing")
    eip712_chain_id = int(os.environ.get("HAVEN_AOL_EIP712_CHAIN_ID", "1"))
    eip712_verifying_contract = os.environ.get(
        "HAVEN_AOL_EIP712_VERIFYING_CONTRACT", ""
    ).strip()
    if not eip712_verifying_contract:
        raise RuntimeError("HAVEN_AOL_EIP712_VERIFYING_CONTRACT is required")
    transport_public_key_b64 = os.environ.get(
        "HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64", ""
    ).strip()
    if not transport_public_key_b64:
        raise RuntimeError("HAVEN_AOL_TRANSPORT_PUBLIC_KEY_B64 is required")
    transport_public_key = base64.b64decode(transport_public_key_b64)

    nonce = (int(time.time_ns()) << 64) | int.from_bytes(secrets.token_bytes(8), "big")
    evm_address, signature_bytes = _sign_gate_request_v4_typed_data(
        private_key=evm_private_key,
        transport_public_key=transport_public_key,
        epoch=effective_epoch,
        market_cap_target=market_cap_target,
        nonce=nonce,
        chain_id=eip712_chain_id,
        verifying_contract=eip712_verifying_contract,
    )

    request_record = {
        "chain": {chain: None},
        "tokenAddress": token_address,
        "threshold": threshold,
        "epoch": effective_epoch,
        "marketCapTarget": market_cap_target,
        "oracleAddress": oracle_address,
        "evmAddress": evm_address,
        "transportPublicKey": transport_public_key,
        "nonce": nonce,
        "signature": signature_bytes,
        "eip712ChainId": eip712_chain_id,
        "eip712VerifyingContract": eip712_verifying_contract,
    }

    canister = _new_v3_canister()
    verify = _icp_verify_certificate()

    def _call():
        return canister.requestDecryptionKeyV4(request_record, verify_certificate=verify)

    logger.info(
        "requestDecryptionKeyV4: chain=%s token=%s threshold=%d epoch=%d target=%d",
        chain,
        token_address,
        threshold,
        effective_epoch,
        market_cap_target,
    )
    response = _retry_on_transport_error(_call, context="requestDecryptionKeyV4")
    return _parse_v3_gate_result(response, context="requestDecryptionKeyV4")


def get_current_epoch() -> int:
    """Fetch the canister's view of the current epoch via ``getCurrentEpoch``.

    Operator diagnostic only. Per ``tasking/README.md`` Key Design
    Decision §4 and the Sprint 4 brief, **only** the ``haven epoch``
    subcommand is allowed to call this in haven-cli. Upload/decrypt
    paths compute the epoch locally via
    :func:`haven_aol.v3.current_epoch`.
    """
    canister = _new_v3_canister()
    verify = _icp_verify_certificate()

    def _call():
        return canister.getCurrentEpoch(verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="getCurrentEpoch")
    value = _first_return_slot(response, context="getCurrentEpoch")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value)
    raise RuntimeError(
        f"Unexpected getCurrentEpoch response type: {type(value).__name__}"
    )


def _sign_attest_request(
    *,
    private_key: str,
    evm_address: str,
    cid_hash: str,
    nonce: int,
    chain_id: int,
    verifying_contract: str,
) -> bytes:
    """Create EIP-712 signature for attestation request.

    Uses the AttestRequest type hash (separate from GateRequest to prevent
    cross-endpoint replay).

    Args:
        private_key: EVM private key (hex, with or without 0x prefix)
        evm_address: Wallet address being attested
        cid_hash: SHA-256 hash of content CID (hex string, 64 chars)
        nonce: Replay-prevention nonce
        chain_id: EIP-712 domain chain ID
        verifying_contract: EIP-712 domain verifying contract address

    Returns:
        65-byte EIP-712 signature (r || s || v)
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
    except ImportError as exc:
        raise RuntimeError(
            "eth-account is required for EIP-712 signing. Install haven-cli[blockchain]."
        ) from exc

    full_message = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "AttestRequest": [
                {"name": "evmAddress", "type": "address"},
                {"name": "cidHash", "type": "bytes32"},
                {"name": "nonce", "type": "uint256"},
            ],
        },
        "primaryType": "AttestRequest",
        "domain": {
            "name": "HavenAOL",
            "chainId": chain_id,
            "verifyingContract": verifying_contract,
        },
        "message": {
            "evmAddress": evm_address,
            "cidHash": bytes.fromhex(cid_hash),
            "nonce": nonce,
        },
    }

    signable = encode_typed_data(full_message=full_message)
    normalized_key = private_key.strip()
    if not normalized_key.startswith("0x"):
        normalized_key = f"0x{normalized_key}"
    signed = Account.sign_message(signable, normalized_key)
    return signed.signature


@dataclass(frozen=True)
class AttestationResponse:
    """Response from attestHolding — attestation data + canister signature."""

    evm_address: str
    chain: str
    token_address: str
    threshold: int
    balance_at_check: int
    cid_hash: str
    timestamp: int
    signature: str  # hex-encoded Ed25519 signature


def attest_holding(
    *,
    private_key: str,
    chain: str,
    token_address: str,
    threshold: int,
    cid_hash: str,
    evm_address: str,
) -> dict[str, Any]:
    """Request a canister-signed attestation of token holding.

    The canister verifies EVM balance and returns a t-Schnorr/Ed25519 signed
    attestation proving the wallet held the token at call time.

    Args:
        private_key: EVM private key for EIP-712 signing
        chain: EVM chain name ("EthMainnet", "EthSepolia", etc.)
        token_address: Token contract address (0x...)
        threshold: Minimum balance required
        cid_hash: SHA-256 hash of content CID (binds attestation to entity)
        evm_address: Wallet address being attested

    Returns:
        Dict with attestation fields + signature (hex-encoded)

    Raises:
        RuntimeError: On canister error (insufficient balance, invalid sig, etc.)
    """
    if threshold <= 0:
        # The Haven-AOL canister returns #InvalidThreshold for threshold == 0
        # and would reject negative values. Validate at the boundary so we
        # produce a clear error rather than a confusing canister rejection.
        raise ValueError(
            "Gate threshold must be > 0 for attestation (canister returns InvalidThreshold for 0)"
        )

    # Normalize cid_hash: strip optional 0x prefix; canister expects 64-char hex.
    normalized_cid_hash = cid_hash.strip()
    if normalized_cid_hash.startswith("0x") or normalized_cid_hash.startswith("0X"):
        normalized_cid_hash = normalized_cid_hash[2:]
    if len(normalized_cid_hash) != 64:
        raise ValueError(
            f"cid_hash must be 64 hex chars (got {len(normalized_cid_hash)})"
        )
    try:
        bytes.fromhex(normalized_cid_hash)
    except ValueError as exc:
        raise ValueError(f"cid_hash is not valid hex: {exc}") from exc

    cfg = load_haven_aol_icp_config()
    eip712_chain_id = int(os.environ.get("HAVEN_AOL_EIP712_CHAIN_ID", "1"))
    eip712_verifying_contract = os.environ.get("HAVEN_AOL_EIP712_VERIFYING_CONTRACT", "").strip()
    if not eip712_verifying_contract:
        raise RuntimeError("HAVEN_AOL_EIP712_VERIFYING_CONTRACT is required")

    # Generate unique nonce
    nonce = (int(time.time_ns()) << 64) | int.from_bytes(secrets.token_bytes(8), "big")

    # Build EIP-712 signature for attestation request
    eip712_signature = _sign_attest_request(
        private_key=private_key,
        evm_address=evm_address,
        cid_hash=normalized_cid_hash,
        nonce=nonce,
        chain_id=eip712_chain_id,
        verifying_contract=eip712_verifying_contract,
    )
    if len(eip712_signature) != 65:
        # Canister enforces exactly 65 bytes (r || s || v).
        raise RuntimeError(
            f"EIP-712 attestation signature must be 65 bytes (got {len(eip712_signature)})"
        )

    # Set up ICP agent
    Agent, Canister, Client, Identity = _icp_sdk()

    try:
        pem = open(cfg.identity_pem_path, "r", encoding="utf-8").read()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read ICP identity PEM at {cfg.identity_pem_path!r}"
        ) from exc

    identity = Identity.from_pem(pem)
    if getattr(identity, "anonymous", False):
        raise RuntimeError("Anonymous ICP identity is not allowed for Haven-AOL requests")

    client = Client(url=cfg.host)
    agent = Agent(identity, client)
    canister = Canister(agent, HAVEN_AOL_CANISTER_ID, candid_str=HAVEN_AOL_DID)

    # Map chain string to Candid variant
    chain_variant = {chain: None}

    attest_request = {
        "chain": chain_variant,
        "tokenAddress": token_address,
        "threshold": threshold,
        "cidHash": normalized_cid_hash,
        "evmAddress": evm_address,
        "nonce": nonce,
        "signature": bytes(eip712_signature),
        "eip712ChainId": eip712_chain_id,
        "eip712VerifyingContract": eip712_verifying_contract,
    }
    logger.info(
        "attestHolding: chain=%s token=%s threshold=%d nonce=%d evmAddress=%s "
        "cidHash=%s eip712ChainId=%d eip712VerifyingContract=%s sig_len=%d",
        chain,
        token_address,
        threshold,
        nonce,
        evm_address,
        normalized_cid_hash,
        eip712_chain_id,
        eip712_verifying_contract,
        len(eip712_signature),
    )

    verify = _icp_verify_certificate()

    def _call():
        return canister.attestHolding(attest_request, verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="attestHolding")
    attest_result = _first_return_slot(response, context="attestHolding")

    if isinstance(attest_result, dict) and "ok" in attest_result:
        ok_record = attest_result["ok"]
        if not isinstance(ok_record, dict) or "attestation" not in ok_record or "signature" not in ok_record:
            raise RuntimeError(
                f"Unexpected AttestResult ok shape: expected record with "
                f"attestation and signature, got {type(ok_record).__name__}"
            )

        attestation = ok_record["attestation"]
        # icp-py-core may wrap a returned record value as {"type":..., "value":...};
        # unwrap defensively so field access below is uniform.
        attestation = candid_return_item_to_value(attestation)
        if not isinstance(attestation, dict):
            raise RuntimeError(
                f"Unexpected attestation payload type {type(attestation).__name__}"
            )

        signature_bytes = candid_blob_to_bytes(
            ok_record["signature"], context="attestHolding signature"
        )

        # Extract chain name from Candid variant (e.g. {"EthMainnet": None} -> "EthMainnet")
        result_chain = chain
        attestation_chain = attestation.get("chain")
        if isinstance(attestation_chain, dict) and attestation_chain:
            result_chain = next(iter(attestation_chain))

        # Nat fields come back as int from icp-py-core; coerce defensively in case
        # they are returned as strings.
        def _as_int(value: Any, field: str) -> int:
            if isinstance(value, int):
                return value
            if isinstance(value, str):
                return int(value)
            raise RuntimeError(
                f"Unexpected type for attestation.{field}: {type(value).__name__}"
            )

        return {
            "evmAddress": attestation["evmAddress"],
            "chain": result_chain,
            "tokenAddress": attestation["tokenAddress"],
            "threshold": _as_int(attestation["threshold"], "threshold"),
            "balanceAtCheck": _as_int(attestation["balanceAtCheck"], "balanceAtCheck"),
            "cidHash": attestation["cidHash"],
            "timestamp": _as_int(attestation["timestamp"], "timestamp"),
            "signature": signature_bytes.hex(),
        }

    if isinstance(attest_result, dict) and "err" in attest_result:
        err = attest_result["err"]
        # Unwrap icp-py-core's {"type": ..., "value": ...} wrapping if present.
        err = candid_return_item_to_value(err)
        if isinstance(err, dict) and err:
            err_variant = next(iter(err))
            err_detail = err[err_variant]
            raise RuntimeError(f"attestHolding failed: {err_variant}: {err_detail!r}")
        raise RuntimeError(f"attestHolding failed: {err!r}")

    raise RuntimeError(f"Unexpected AttestResult payload: {attest_result!r}")


def _sign_merkle_attest_request(
    *,
    private_key: str,
    evm_address: str,
    cid_hashes: list[str],
    nonce: int,
    chain_id: int,
    verifying_contract: str,
) -> bytes:
    """Create EIP-712 signature for the v2 Merkle batch attestation request.

    Primary type: ``MerkleAttestRequest(address evmAddress,bytes32[] cidHashes,uint256 nonce)``.

    Note: the EIP-712 signature is verified by the canister over the
    **submitted order** of cidHashes. The canister sorts internally before
    building the Merkle tree, but verification of this signature comes first.
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
    except ImportError as exc:
        raise RuntimeError(
            "eth-account is required for EIP-712 signing. Install haven-cli[blockchain]."
        ) from exc

    full_message = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "MerkleAttestRequest": [
                {"name": "evmAddress", "type": "address"},
                {"name": "cidHashes", "type": "bytes32[]"},
                {"name": "nonce", "type": "uint256"},
            ],
        },
        "primaryType": "MerkleAttestRequest",
        "domain": {
            "name": "HavenAOL",
            "chainId": chain_id,
            "verifyingContract": verifying_contract,
        },
        "message": {
            "evmAddress": evm_address,
            "cidHashes": [bytes.fromhex(h) for h in cid_hashes],
            "nonce": nonce,
        },
    }

    signable = encode_typed_data(full_message=full_message)
    normalized_key = private_key.strip()
    if not normalized_key.startswith("0x"):
        normalized_key = f"0x{normalized_key}"
    signed = Account.sign_message(signable, normalized_key)
    return signed.signature


def batch_attest_holding(
    *,
    private_key: str,
    chain: str,
    token_address: str,
    threshold: int,
    cid_hashes: list[str],
    evm_address: str,
) -> list[dict[str, Any]]:
    """Request a single Merkle-root canister attestation for ``cid_hashes``.

    v2 (Merkle root signing): the canister signs **one** Schnorr signature
    over a Merkle root computed from all leaves and returns per-leaf proofs in
    submission order. See ``docs/ipld-batch-attestation-proposal-v2.md`` for
    the full specification.

    Args:
        private_key: EVM private key used to sign the EIP-712 request.
        chain:       EVM chain name ("EthMainnet", etc.).
        token_address: Gate token contract.
        threshold:   Minimum balance the canister must verify.
        cid_hashes:  Submission-order list of 64-hex CID hashes (1..20).
        evm_address: Wallet address being attested.

    Returns:
        List of attestation dicts, one per input ``cid_hashes`` entry, in
        **submission order**. Each dict has the v2 batch-attestation shape:

        ``{evmAddress, chain, tokenAddress, threshold, balanceAtCheck,
        timestamp, cidCount, cidHash, merkleProof, merkleRoot, rootSignature}``

        - ``merkleProof`` is a list of ``{"side": "left"|"right", "hash": <hex>}``.
        - ``merkleRoot`` and ``rootSignature`` are lowercase hex (no ``0x``).
        - ``cidCount`` is the number of real (pre-pad) leaves in the batch.

    Raises:
        ValueError:   If ``cid_hashes`` is empty/>20, or contains invalid hex.
        RuntimeError: On canister error, malformed response, or order mismatch
                      between submitted ``cid_hashes`` and returned leaves.
    """
    if not cid_hashes:
        raise ValueError("cid_hashes must not be empty")
    if len(cid_hashes) > HAVEN_AOL_MAX_PER_CALL:
        raise ValueError(
            f"cid_hashes length {len(cid_hashes)} exceeds max {HAVEN_AOL_MAX_PER_CALL}"
        )
    if threshold <= 0:
        raise ValueError(
            "Gate threshold must be > 0 for attestation (canister returns InvalidThreshold for 0)"
        )

    # Validate and normalize each cidHash (lowercase, no 0x prefix, 64 hex chars).
    normalized_hashes: list[str] = []
    for i, h in enumerate(cid_hashes):
        h = h.strip()
        if h.startswith("0x") or h.startswith("0X"):
            h = h[2:]
        if len(h) != 64:
            raise ValueError(f"cid_hashes[{i}] must be 64 hex chars (got {len(h)})")
        try:
            bytes.fromhex(h)
        except ValueError as exc:
            raise ValueError(f"cid_hashes[{i}] is not valid hex: {exc}") from exc
        normalized_hashes.append(h.lower())

    cfg = load_haven_aol_icp_config()
    eip712_chain_id = int(os.environ.get("HAVEN_AOL_EIP712_CHAIN_ID", "1"))
    eip712_verifying_contract = os.environ.get("HAVEN_AOL_EIP712_VERIFYING_CONTRACT", "").strip()
    if not eip712_verifying_contract:
        raise RuntimeError("HAVEN_AOL_EIP712_VERIFYING_CONTRACT is required")

    # Generate unique nonce.
    nonce = (int(time.time_ns()) << 64) | int.from_bytes(secrets.token_bytes(8), "big")

    eip712_signature = _sign_merkle_attest_request(
        private_key=private_key,
        evm_address=evm_address,
        cid_hashes=normalized_hashes,
        nonce=nonce,
        chain_id=eip712_chain_id,
        verifying_contract=eip712_verifying_contract,
    )
    if len(eip712_signature) != 65:
        raise RuntimeError(
            f"EIP-712 MerkleAttestRequest signature must be 65 bytes (got {len(eip712_signature)})"
        )

    # Set up ICP agent.
    Agent, Canister, Client, Identity = _icp_sdk()

    try:
        pem = open(cfg.identity_pem_path, "r", encoding="utf-8").read()
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read ICP identity PEM at {cfg.identity_pem_path!r}"
        ) from exc

    identity = Identity.from_pem(pem)
    if getattr(identity, "anonymous", False):
        raise RuntimeError("Anonymous ICP identity is not allowed for Haven-AOL requests")

    client = Client(url=cfg.host)
    agent = Agent(identity, client)
    canister = Canister(agent, HAVEN_AOL_CANISTER_ID, candid_str=HAVEN_AOL_DID)

    chain_variant = {chain: None}

    merkle_request = {
        "chain": chain_variant,
        "tokenAddress": token_address,
        "threshold": threshold,
        "cidHashes": normalized_hashes,
        "evmAddress": evm_address,
        "nonce": nonce,
        "signature": bytes(eip712_signature),
        "eip712ChainId": eip712_chain_id,
        "eip712VerifyingContract": eip712_verifying_contract,
    }
    logger.info(
        "batchAttestHolding (Merkle v2): chain=%s token=%s threshold=%d nonce=%d "
        "evmAddress=%s cidHashes_count=%d eip712ChainId=%d",
        chain,
        token_address,
        threshold,
        nonce,
        evm_address,
        len(normalized_hashes),
        eip712_chain_id,
    )

    verify = _icp_verify_certificate()

    def _call():
        return canister.batchAttestHolding(merkle_request, verify_certificate=verify)

    response = _retry_on_transport_error(_call, context="batchAttestHolding")
    merkle_result = _first_return_slot(response, context="batchAttestHolding")

    if isinstance(merkle_result, dict) and "err" in merkle_result:
        err = candid_return_item_to_value(merkle_result["err"])
        if isinstance(err, dict) and err:
            err_variant = next(iter(err))
            err_detail = err[err_variant]
            raise RuntimeError(f"batchAttestHolding failed: {err_variant}: {err_detail!r}")
        raise RuntimeError(f"batchAttestHolding failed: {err!r}")

    if not (isinstance(merkle_result, dict) and "ok" in merkle_result):
        raise RuntimeError(f"Unexpected MerkleAttestResult payload: {merkle_result!r}")

    ok = candid_return_item_to_value(merkle_result["ok"])
    if not isinstance(ok, dict):
        raise RuntimeError(
            f"Unexpected MerkleAttestation payload type {type(ok).__name__}"
        )

    def _as_int(value: Any, field: str) -> int:
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            return int(value)
        raise RuntimeError(
            f"Unexpected type for MerkleAttestation.{field}: {type(value).__name__}"
        )

    # Extract chain string from Candid variant.
    result_chain = chain
    chain_variant_out = ok.get("chain")
    if isinstance(chain_variant_out, dict) and chain_variant_out:
        result_chain = next(iter(chain_variant_out))

    merkle_root_hex = candid_blob_to_bytes(
        ok["merkleRoot"], context="batchAttestHolding merkleRoot"
    ).hex()
    root_signature_hex = candid_blob_to_bytes(
        ok["rootSignature"], context="batchAttestHolding rootSignature"
    ).hex()

    shared = {
        "evmAddress":     ok["evmAddress"],
        "chain":          result_chain,
        "tokenAddress":   ok["tokenAddress"],
        "threshold":      _as_int(ok["threshold"], "threshold"),
        "balanceAtCheck": _as_int(ok["balanceAtCheck"], "balanceAtCheck"),
        "timestamp":      _as_int(ok["timestamp"], "timestamp"),
        "cidCount":       _as_int(ok["cidCount"], "cidCount"),
        "merkleRoot":     merkle_root_hex,
        "rootSignature":  root_signature_hex,
    }

    leaves_raw = ok.get("leaves")
    if not isinstance(leaves_raw, list):
        raise RuntimeError(
            f"Unexpected MerkleAttestation.leaves payload type {type(leaves_raw).__name__}"
        )
    if len(leaves_raw) != len(normalized_hashes):
        raise RuntimeError(
            f"batchAttestHolding returned {len(leaves_raw)} leaves "
            f"for {len(normalized_hashes)} submitted cidHashes"
        )

    results: list[dict[str, Any]] = []
    for i, leaf_raw in enumerate(leaves_raw):
        leaf = candid_return_item_to_value(leaf_raw)
        if not isinstance(leaf, dict) or "cidHash" not in leaf or "merkleProof" not in leaf:
            raise RuntimeError(
                f"Unexpected MerkleAttestLeaf shape at index {i}: {type(leaf).__name__}"
            )
        leaf_cid_hash = leaf["cidHash"]
        if not isinstance(leaf_cid_hash, str):
            raise RuntimeError(
                f"MerkleAttestLeaf[{i}].cidHash must be str, got {type(leaf_cid_hash).__name__}"
            )
        # Canister echoes back submitted order; assert byte-for-byte match.
        if leaf_cid_hash.lower() != normalized_hashes[i]:
            raise RuntimeError(
                f"Attestation cidHash mismatch at index {i}: canister returned "
                f"{leaf_cid_hash!r}, expected {normalized_hashes[i]!r}"
            )

        proof_raw = leaf["merkleProof"]
        if not isinstance(proof_raw, list):
            raise RuntimeError(
                f"MerkleAttestLeaf[{i}].merkleProof must be list, got {type(proof_raw).__name__}"
            )
        proof: list[dict[str, str]] = []
        for j, step_raw in enumerate(proof_raw):
            step = candid_return_item_to_value(step_raw)
            if not isinstance(step, dict) or "side" not in step or "hash" not in step:
                raise RuntimeError(
                    f"MerkleAttestLeaf[{i}].merkleProof[{j}] has unexpected shape"
                )
            side_variant = step["side"]
            if not (isinstance(side_variant, dict) and side_variant):
                raise RuntimeError(
                    f"MerkleAttestLeaf[{i}].merkleProof[{j}].side must be a Candid variant"
                )
            side_label = next(iter(side_variant))
            if side_label not in ("left", "right"):
                raise RuntimeError(
                    f"MerkleAttestLeaf[{i}].merkleProof[{j}].side must be left|right, "
                    f"got {side_label!r}"
                )
            sibling_hex = candid_blob_to_bytes(
                step["hash"], context=f"merkleProof[{i}][{j}].hash"
            ).hex()
            proof.append({"side": side_label, "hash": sibling_hex})

        results.append({
            **shared,
            "cidHash":     leaf_cid_hash,
            "merkleProof": proof,
        })

    return results
