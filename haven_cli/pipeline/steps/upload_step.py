"""Upload step - Filecoin upload via Synapse SDK.

This step uploads video content to the Filecoin network using
the Synapse SDK. It:
1. Creates a CAR file from the video
2. Uploads to Filecoin via Synapse
3. Records the CID and transaction details

The step uses the JS Runtime Bridge to communicate with the
Synapse SDK running in a Node.js subprocess.

The step is conditional and can be skipped via the upload_enabled option.

Task 12: Writes progress to UploadJob and PipelineSnapshot tables.
"""

import asyncio
import base64
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from haven_cli.config import get_config
from haven_cli.crypto.gate_metadata import merge_encrypt_result_gate
from haven_cli.database.connection import get_db_session
from haven_cli.database.repositories import VideoRepository
from haven_cli.js_runtime.bridge import JSRuntimeBridge
from haven_cli.js_runtime.manager import JSBridgeManager
from haven_cli.js_runtime.protocol import JSONRPCError, JSONRPCErrorCode
from haven_cli.pipeline.context import (
    CidEncryptionMetadata,
    EncryptionMetadata,
    PipelineContext,
    UploadResult,
)
from haven_cli.pipeline.events import EventType
from haven_cli.pipeline.results import ErrorCategory, StepError, StepResult
from haven_cli.pipeline.step import ConditionalStep
from haven_cli.pipeline.waste import disposal_enabled, waste_paths
from haven_cli.services.blockchain_network import get_network_config
from haven_cli.services.evm_utils import normalize_haven_aol_chain
from haven_cli.services.foc_upload import FocUploadError, verify_foc_upload_js_result

logger = logging.getLogger(__name__)


def _is_non_public_url(url: str) -> bool:
    """Staging/test service URLs are registered but not public SPs."""
    host = url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    return host.startswith("staging.") or ".staging." in host



# ============================================================================
# Progress Stage Constants
# ============================================================================
# These constants define the upload progress stages and their percentage ranges.
# The Synapse SDK reports progress from 0-100, but not all percentages
# represent actual network upload activity.
#
# Progress mapping from synapse-wrapper.ts:
#   0-10%   = Connecting to Synapse SDK
#   20%     = CAR file created (local preparation, no network activity)
#   25-35%  = Payment/validation checks
#   80-100% = Actual network upload to Filecoin
#
# Therefore:
#   - bytes_uploaded = 0 during preparation phase (< 80%)
#   - upload_speed = 0 during preparation phase (< 80%)
#   - Real bytes/speed only calculated during network phase (>= 80%)

# Stage names for UploadJob.stage and PipelineSnapshot tracking
STAGE_CONNECTING = "connecting"   # 0-10%: Initial connection
STAGE_PREPARING = "preparing"     # 20%: CAR file creation
STAGE_UPLOADING = "uploading"     # 80-89%: Actual network upload
STAGE_CONFIRMING = "confirming"   # 90%: Transaction confirmation
# STAGE_FINALIZING covers the post-network-upload work that previously
# happened invisibly between the synapse-sdk returning and the
# ``UPLOAD_COMPLETE`` event firing:
#   * verifyPieceRetrieval JS RPC (can take up to 300s)
#   * optional getStatus polling loop (when wait_for_deal=True)
#   * VLM AI.json secondary upload
#   * encrypt_cid for Arkiv sync
#   * database persistence (root_cid + piece_cid)
# We surface a 95% checkpoint so the TUI no longer shows a frozen-looking
# "upload 100%" for 5-30+ seconds while these run.
STAGE_FINALIZING = "finalizing"   # 95%: Post-network finalization (CID encryption, DB writes)
STAGE_COMPLETE = "complete"       # 100%: Upload truly finished (CID persisted to DB)

# Progress thresholds
NETWORK_UPLOAD_START_PERCENT = 80  # Actual network upload starts at 80%
CAR_CREATION_PERCENT = 20          # CAR file created at 20%
CONNECTION_PERCENT = 10            # Connected at 10%
CONFIRMATION_PERCENT = 90          # Confirming at 90%
FINALIZING_PERCENT = 95            # Post-network finalization at 95%
COMPLETION_PERCENT = 100           # Complete at 100%


class _RetrievabilityNotConfirmed(RuntimeError):
    """Raised when a Filecoin piece never becomes retrievable (item 9).

    Carries the committed upload ``result`` so the caller can park the
    upload in the retrievability sink instead of losing the CID/piece
    that were never persisted on this failure path.
    """

    def __init__(self, message: str, result: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.result = result


def sweep_stale_upload_jobs(daemon_started_at: datetime) -> int:
    """Mark orphaned ``uploading`` rows as ``failed`` at daemon boot (B6).

    A ``kill -9`` / cancelled run can leave an ``upload_jobs`` row stuck at
    ``status='uploading'`` forever (nothing else touches it until a new
    attempt for the *same* video). Rows created before this daemon's start
    cannot belong to a live upload, so they are swept to a terminal
    ``failed`` state with an explanatory message.

    Returns the number of rows swept. Never raises (defensive startup hook).
    """
    from haven_cli.database.models import UploadJob

    swept = 0
    try:
        with get_db_session() as session:
            stale = (
                session.query(UploadJob)
                .filter(UploadJob.status == "uploading")
                .filter(UploadJob.created_at < daemon_started_at)
                .all()
            )
            for job in stale:
                job.status = "failed"
                job.error_message = (
                    "Abandoned at daemon startup: orphaned 'uploading' row "
                    "from a previous (killed/cancelled) run"
                )
                job.completed_at = datetime.now(timezone.utc)
                swept += 1
            # get_db_session commits on successful exit.
        if swept:
            logger.info(
                "B6 startup sweep: marked %d orphaned 'uploading' job(s) "
                "as failed (older than daemon start %s).",
                swept,
                daemon_started_at.isoformat(),
            )
    except Exception as e:  # pragma: no cover - defensive startup hook
        logger.warning("B6 startup sweep failed (non-fatal): %s", e)
    return swept


class UploadStep(ConditionalStep):
    """Pipeline step for Filecoin upload.
    
    This step uploads video content to the Filecoin network using
    the Synapse SDK. It handles CAR file creation, upload, and
    transaction confirmation.
    
    The upload is performed via the JS Runtime Bridge, which
    communicates with the Synapse SDK running in a Node.js subprocess.
    
    Emits:
        - UPLOAD_REQUESTED event when starting
        - UPLOAD_PROGRESS events during upload
        - UPLOAD_COMPLETE event on success
        - UPLOAD_FAILED event on failure
    
    Output data:
        - root_cid: Content ID of the uploaded file
        - piece_cid: Piece CID for Filecoin deals
        - transaction_hash: Blockchain transaction hash
    
    Task 12: Creates/updates UploadJob and PipelineSnapshot records.
    """
    
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """Initialize the upload step.
        
        Args:
            config: Step configuration (passed to base class)
        """
        super().__init__(config=config)
        self._job_id: Optional[int] = None
        self._start_time: Optional[float] = None
        from haven_cli.services.retrievability_sink import RetrievabilitySink

        self._sink = RetrievabilitySink(
            max_iterations=int((config or {}).get("sink_max_iterations", 3) or 3),
            store_path=self._retrievability_sink_store_path(config or {}),
        )
    
    @property
    def name(self) -> str:
        """Step identifier."""
        return "upload"
    
    @property
    def enabled_option(self) -> str:
        """Context option that enables this step."""
        return "upload_enabled"
    
    @property
    def default_enabled(self) -> bool:
        """Upload is enabled by default."""
        return True
    
    @property
    def max_retries(self) -> int:
        """Upload can retry on transient network errors."""
        return 3
    
    @property
    def retry_delay_seconds(self) -> float:
        """Longer delay for upload retries."""
        return 5.0
    
    async def should_skip(self, context: PipelineContext) -> bool:
        """Skip if the step is not enabled in context options.
        
        Also skips if encryption was requested but failed (security measure).
        This prevents uploading unencrypted files when encryption fails.
        """
        # Tier 1 pre-upload dedup short-circuit. ``IngestStep`` sets
        # ``context.skip_upload`` when ``original_hash`` matches an
        # existing catalog row — the file is already on Filecoin from a
        # previous run of this node, so re-uploading it would be a
        # 2-15-minute waste on the slow-hardware target. See
        # docs/BATCH_SYNC_TIER1_PREUPLOAD_DEDUP.md.
        if getattr(context, "skip_upload", False):
            self._skip_reason = (
                "Tier 1 dedup: file already uploaded to Filecoin "
                "(matched by original_hash)"
            )
            return True

        # Check if upload is disabled
        enabled = context.options.get(self.enabled_option, self.default_enabled)
        if not enabled:
            self._skip_reason = "upload_enabled is disabled"
            return True
        
        # SECURITY CHECK: If encryption was requested but failed, skip upload
        # This prevents "fail open" behavior where unencrypted files could be uploaded
        if context.options.get("encrypt", False):
            # Encryption was requested - check if it succeeded
            if context.encryption_metadata is None:
                # No encryption metadata means encryption failed or did not complete
                logger.warning(
                    "Skipping upload: encryption was requested but failed or did not complete. "
                    "This is a security measure to prevent uploading unencrypted content."
                )
                self._skip_reason = "encryption was requested but failed or did not complete"
                return True
            
            # Verify encrypted file exists
            if context.encrypted_video_path:
                if not os.path.exists(context.encrypted_video_path):
                    logger.error(
                        f"Skipping upload: encrypted file not found at {context.encrypted_video_path}"
                    )
                    self._skip_reason = f"encrypted file not found at {context.encrypted_video_path}"
                    return True
        
        return False
    
    async def _get_skip_reason(self, context: PipelineContext) -> str:
        """Get the reason for skipping this step."""
        return getattr(self, '_skip_reason', f"{self.enabled_option} is disabled")
    
    async def process(self, context: PipelineContext) -> StepResult:
        """Process Filecoin upload with retry logic.
        
        Args:
            context: Pipeline context with video path
            
        Returns:
            StepResult with upload details
        """
        last_error = None
        
        for attempt in range(self.max_retries + 1):
            try:
                return await self._do_upload(context)
            except Exception as e:
                last_error = e
                category = self._categorize_error(e)
                
                if category == ErrorCategory.PERMANENT:
                    break  # Don't retry permanent errors
                
                if attempt < self.max_retries:
                    delay = self.retry_delay_seconds * (attempt + 1)
                    logger.warning(f"Upload attempt {attempt + 1} failed, retrying in {delay}s: {e}")
                    await asyncio.sleep(delay)
        
        # All retries exhausted or permanent error
        # Format user-friendly error message for insufficient balance
        error_message = str(last_error)
        error_details: Dict[str, Any] = {}
        error_code = "UPLOAD_ERROR"
        
        # Check if this is an insufficient balance error
        if self._is_insufficient_balance_error(last_error):
            error_code = "INSUFFICIENT_BALANCE"
            # Try to extract balance details from JSON-RPC error data
            available, required = self._extract_balance_details(last_error)
            if available and required:
                error_message = (
                    f"Insufficient funds for transaction. "
                    f"Required: {required} FIL, "
                    f"Available: {available} FIL. "
                    f"Please fund your wallet to proceed."
                )
                error_details = {
                    "available_fil": available,
                    "required_fil": required,
                    "shortfall_fil": str(float(required) - float(available)),
                }
            else:
                error_message = (
                    f"Insufficient funds for transaction. "
                    f"Please fund your wallet to proceed. "
                    f"Original error: {error_message}"
                )
        
        await self._emit_event(EventType.UPLOAD_FAILED, context, {
            "video_path": context.video_path,
            "error": error_message,
            "error_code": error_code,
            **error_details,
        })
        
        step_error = StepError.from_exception(
            last_error, 
            code=error_code,
            category=ErrorCategory.PERMANENT if error_code == "INSUFFICIENT_BALANCE" else ErrorCategory.UNKNOWN,
        )
        step_error.message = error_message  # Use formatted message
        step_error.details.update(error_details)

        # Chemistry rule: terminal upload failure makes .encrypted/.meta
        # waste — encrypt cannot reuse them, a rerun re-encrypts from the
        # original (which is deliberately kept for exactly that rerun).
        if disposal_enabled(context, self._config):
            waste_paths(
                [
                    context.encrypted_video_path,
                    context.get_step_data("encrypt", "metadata_path", None),
                    f"{context.encrypted_video_path}.meta"
                    if context.encrypted_video_path
                    else None,
                ],
                reason="upload terminally failed: ciphertext superseded by re-encrypt",
            )

        return StepResult.fail(self.name, step_error)
    
    def _is_insufficient_balance_error(self, error: Exception) -> bool:
        """Check if the error is an insufficient balance error.
        
        Args:
            error: The exception to check
            
        Returns:
            True if this is an insufficient balance error
        """
        error_str = str(error).lower()
        error_type = type(error).__name__.lower()
        
        # Check for JSON-RPC error with specific code
        if isinstance(error, JSONRPCError):
            if error.code == JSONRPCErrorCode.INSUFFICIENT_BALANCE:
                return True
        
        # Check for balance error patterns in message
        balance_patterns = [
            "insufficient balance",
            "insufficient funds",
            "actor balance less than needed",
            "syserrsenderstateinvalid",
            "retcode=2",
            "not enough funds",
            "sender has insufficient funds",
            "insufficient usdfc",
        ]
        for pattern in balance_patterns:
            if pattern in error_str:
                return True
        
        return False
    
    def _extract_balance_details(self, error: Exception) -> tuple[str | None, str | None]:
        """Extract available and required balance from error.
        
        Args:
            error: The exception to extract from
            
        Returns:
            Tuple of (available, required) as strings, or (None, None) if not found
        """
        # Try to extract from JSON-RPC error data
        if isinstance(error, JSONRPCError) and error.data:
            data = error.data
            if isinstance(data, dict):
                available = data.get("available")
                required = data.get("required")
                if available and required:
                    # Convert from wei/attoFIL to FIL if they look like big integers
                    try:
                        available_fil = float(available) / 1e18
                        required_fil = float(required) / 1e18
                        return f"{available_fil:.6f}", f"{required_fil:.6f}"
                    except (ValueError, TypeError):
                        return str(available), str(required)
        
        # Try to parse from error message
        import re
        error_message = str(error)
        
        # Pattern: "Actor balance less than needed 0.002286105823689615 < 0.069999999883052615"
        match = re.search(
            r"(?:balance|needed)[\s:=]*([\d.]+)\s*[<:+-]?\s*(?:need|required|than)?[\s:=]*([\d.]+)",
            error_message,
            re.IGNORECASE
        )
        if match:
            return match.group(1), match.group(2)
        
        return None, None
    
    async def _do_upload(self, context: PipelineContext) -> StepResult:
        """Perform the actual upload.
        
        Task 12: Creates UploadJob and updates PipelineSnapshot.
        
        Args:
            context: Pipeline context with video path
            
        Returns:
            StepResult with upload details
        """
        video_path = context.video_path
        self._start_time = time.time()
        
        # Create UploadJob record for tracking
        if context.video_id:
            file_size = context.video_metadata.file_size if context.video_metadata else 0
            self._job_id = await self._create_upload_job(context.video_id, file_size)
            await self._update_pipeline_snapshot(context.video_id, "upload", 0)
        
        # Emit upload requested event
        await self._emit_event(EventType.UPLOAD_REQUESTED, context, {
            "video_path": video_path,
            "encrypted": context.encryption_metadata is not None,
        })
        
        # Get Filecoin configuration
        filecoin_config = self._get_filecoin_config(context)
        
        # Get JS Runtime Bridge for progress notifications
        # Note: Actual JS calls use _js_call_with_retry for resilience
        bridge = await self._get_js_bridge()
        
        # Track actual network upload start time and bytes
        self._network_upload_started = False
        self._network_upload_start_time: Optional[float] = None
        self._actual_bytes_uploaded = 0
        
        # Create progress callback
        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            # The JS wrapper emits `uploading_retry` at the start of every
            # retry attempt so we reset the speed/byte window — without this,
            # a previously-completed attempt's bytes inflate the apparent
            # throughput of the retry.
            if stage == "uploading_retry":
                self._network_upload_started = False
                self._network_upload_start_time = None
                self._actual_bytes_uploaded = 0

            # BUG HISTORY: ``upload_speed`` is used in the UPLOAD_PROGRESS
            # event payload below regardless of whether ``_job_id`` is set,
            # but its assignment was nested inside the ``if self._job_id
            # and context.video_id:`` block — so when no job row exists
            # (which happens in unit tests and any code path that doesn't
            # set ``context.video_id``) the event handler raised
            # ``UnboundLocalError: cannot access local variable
            # 'upload_speed' where it is not associated with a value``
            # and the whole upload attempt failed. We seed the variable
            # here so the event path always has a definite value.
            upload_speed = 0

            # Update job progress with accurate data
            if self._job_id and context.video_id:
                file_size = context.video_metadata.file_size if context.video_metadata else 0

                # Determine if we're in preparation or actual network upload phase
                # Based on synapse-wrapper.ts stages:
                # 0-35% = Preparation (CAR creation, payment check)
                # 80%+ = Actual network upload
                is_preparation = percent < NETWORK_UPLOAD_START_PERCENT

                if is_preparation:
                    # During preparation, no actual network bytes have been transferred
                    display_bytes_uploaded = 0
                    upload_speed = 0
                else:
                    # Track network upload start
                    if not self._network_upload_started:
                        self._network_upload_started = True
                        self._network_upload_start_time = time.time()
                        self._actual_bytes_uploaded = bytes_uploaded if bytes_uploaded > 0 else 0

                    # Prefer the real byte counter from synapse-sdk's TransformStream
                    # (forwarded by js-services/synapse-wrapper.ts via the
                    # `uploadProgress` event). Fall back to a percentage estimate
                    # only when the wrapper has not provided a byte count yet.
                    if bytes_uploaded > 0:
                        display_bytes_uploaded = bytes_uploaded
                    else:
                        display_bytes_uploaded = int(
                            file_size * (percent - NETWORK_UPLOAD_START_PERCENT)
                            / max(1, COMPLETION_PERCENT - NETWORK_UPLOAD_START_PERCENT)
                        )
                    self._actual_bytes_uploaded = display_bytes_uploaded

                    # Calculate speed only during actual network upload
                    if self._network_upload_start_time:
                        network_elapsed = time.time() - self._network_upload_start_time
                        upload_speed = int(display_bytes_uploaded / network_elapsed) if network_elapsed > 0 else 0
                    else:
                        upload_speed = 0

                await self._update_job_progress(
                    context.video_id,
                    display_bytes_uploaded,
                    percent,
                    upload_speed,
                    stage=stage  # Pass actual stage to database
                )

            await self._emit_event(EventType.UPLOAD_PROGRESS, context, {
                "video_path": video_path,
                "video_id": context.video_id,
                "job_id": self._job_id,
                "stage": stage,
                "progress_percent": percent,
                "bytes_uploaded": bytes_uploaded if bytes_uploaded > 0 else None,
                "total_bytes": total_bytes if total_bytes > 0 else None,
                # ``upload_speed`` is only non-zero during the network-upload
                # phase (see ``_network_upload_start_time`` above). It's
                # consumed by ``haven_cli/services/speed_history.py`` to fill
                # the historical upload graph. The TUI's live ``upload_speed``
                # is still derived from byte-deltas in ``StateManager`` so
                # the in-memory ring graph keeps working if this field is 0.
                "upload_speed": upload_speed,
            })


        # Set up progress notification handler
        unregister_progress = None

        def handle_progress(params: dict) -> None:
            """Handle progress notifications from JS runtime.

            The Node-side `synapse.upload` RPC forwards every SynapseUploadProgress
            object verbatim. We funnel it through the same ``on_progress``
            coroutine used by the in-process callback so the UploadJob row
            (and therefore the TUI speed graph) sees byte-level updates,
            including the per-chunk events emitted by synapse-sdk's
            TransformStream byte counter.
            """
            try:
                percentage = int(params.get("percentage", 0) or 0)
            except (TypeError, ValueError):
                percentage = 0
            stage = params.get("stage", "uploading") or "uploading"
            try:
                bytes_uploaded = int(params.get("bytesUploaded", 0) or 0)
            except (TypeError, ValueError):
                bytes_uploaded = 0
            try:
                total_bytes = int(params.get("totalBytes", 0) or 0)
            except (TypeError, ValueError):
                total_bytes = 0

            if percentage < COMPLETION_PERCENT:
                asyncio.create_task(
                    on_progress(stage, percentage, bytes_uploaded, total_bytes)
                )
        
        try:
            # Register for progress notifications
            unregister_progress = bridge.on_notification(
                "synapse.uploadProgress", handle_progress
            )
            
            # Upload to Filecoin (uses _js_call_with_retry internally)
            try:
                upload_result = await self._upload_to_filecoin(
                    video_path,
                    filecoin_config,
                    context.encryption_metadata,
                    on_progress,
                )
            except _RetrievabilityNotConfirmed as exc:
                # Committed but not (yet) retrievable: park it in the
                # sink instead of losing it. The job is still marked
                # failed below; the sink re-probes on later kickoffs and
                # either flips it (persist + requeue) or permanently
                # fails it after max_iterations definitive misses.
                if exc.result and exc.result.get("piece_cid"):
                    from haven_cli.services.retrievability_sink import Dish

                    self._sink.add(Dish(
                        video_id=context.video_id,
                        job_id=self._job_id,
                        video_path=video_path,
                        root_cid=exc.result.get("root_cid", ""),
                        piece_cid=exc.result["piece_cid"],
                        filecoin_data_set_id=exc.result.get(
                            "filecoin_data_set_id"),
                        filecoin_uploaded_at=exc.result.get(
                            "filecoin_uploaded_at"),
                    ))
                raise

            # Item 12: record which dataset this epoch used, so the next
            # upload in this epoch reuses it and a future epoch rolls over.
            try:
                epoch_used = filecoin_config.get("epoch_dataset_epoch")
                if epoch_used is not None:
                    from haven_cli.services.datasets import record_epoch_dataset

                    record_epoch_dataset(
                        self._config.get("data_dir"),
                        epoch_used,
                        upload_result.get("filecoin_data_set_id"),
                    )
            except Exception as exc:  # bookkeeping must not fail the upload
                logger.warning("Could not record epoch dataset mapping: %s", exc)

            # Item 9: persist the provider-health verdict per video so the
            # result is observable (step data + log) rather than assumed.
            context.set_step_data("upload", "upload_outcome",
                                  upload_result.get("upload_outcome"))
            foc_retrievable = upload_result.get("foc_retrievable")
            context.set_step_data("upload", "foc_retrievable", foc_retrievable)
            if foc_retrievable is False:
                logger.error(
                    "Storage provider health: upload of %s completed without "
                    "confirmed retrievability (foc_retrievable=False)",
                    video_path,
                )

            # Surface degraded replication the same way as foc_retrievable.
            replication_degraded = upload_result.get("replication_degraded")
            context.set_step_data(
                "upload", "replication_degraded", replication_degraded)
            if replication_degraded:
                logger.warning(
                    "Replication degraded for %s: %s/%s range-capable copies",
                    video_path,
                    upload_result.get("range_capable_copy_count"),
                    upload_result.get("target_copies"),
                )

            # Persist the CID now, before any Arkiv work: root_cid is the
            # upload-completed signal, so the record must be durable the
            # moment we have it. Reputation was already recorded during
            # the upload/top-up itself, not here.
            result = UploadResult(
                video_path=video_path,
                root_cid=upload_result.get("root_cid", ""),
                piece_cid=upload_result.get("piece_cid", ""),
                transaction_hash=upload_result.get("transaction_hash", ""),
                filecoin_data_set_id=upload_result.get("filecoin_data_set_id"),
                filecoin_uploaded_at=upload_result.get("filecoin_uploaded_at"),
                filecoin_service_provider=upload_result.get("filecoin_service_provider"),
                encryption_metadata=context.encryption_metadata,
                vlm_json_cid=None,
            )
            context.upload_result = result
            await self._update_database(video_path, result)

            # Upload VLM AI.json file if available
            vlm_json_cid = None
            ai_json_path = None
            if context.analysis_result and context.analysis_result.ai_json_path:
                ai_json_path = context.analysis_result.ai_json_path
                if os.path.exists(ai_json_path):
                    try:
                        logger.info(f"Uploading VLM AI.json file: {ai_json_path}")
                        vlm_json_result = await self._upload_vlm_json(
                            ai_json_path,
                            filecoin_config,
                            upload_result.get("root_cid", ""),  # Parent CID
                        )
                        vlm_json_cid = vlm_json_result.get("root_cid")
                        logger.info(f"VLM AI.json uploaded with CID: {vlm_json_cid}")
                        result.vlm_json_cid = vlm_json_cid
                        await self._update_database(video_path, result)
                    except Exception as e:
                        # Log but don't fail - video upload succeeded
                        logger.warning(f"Failed to upload VLM AI.json file: {e}")
            
            # Encrypt CID for Arkiv sync — opt-in only
            # (`pipeline.encrypt_cid_for_arkiv`, default off). When off,
            # sync records the piece CID in cleartext (see arkiv_sync
            # gated payload) and no vetKD CID encryption is attempted.
            cid_encryption_metadata = None
            cid_encryption_result = None
            # The flattened config nests this under "pipeline" (see
            # config.get_config_dict); the scheduler path may omit it from
            # context.options entirely. Check all three spellings so the
            # daemon path doesn't silently skip an opted-in encryption.
            _pipeline_cfg = self._config.get("pipeline") or {}
            if not isinstance(_pipeline_cfg, dict):
                _pipeline_cfg = {}
            _encrypt_cid_opted_in = (
                context.options.get("encrypt_cid_for_arkiv")
                if "encrypt_cid_for_arkiv" in (context.options or {})
                else self._config.get(
                    "encrypt_cid_for_arkiv",
                    _pipeline_cfg.get("encrypt_cid_for_arkiv", False),
                )
            )
            if (
                _encrypt_cid_opted_in
                and context.encryption_metadata
                and upload_result.get("root_cid")
            ):
                try:
                    cid_encryption_result = await self._encrypt_cid(
                        upload_result.get("root_cid"),
                        context.encryption_metadata.gate,
                        context,
                    )
                    # Create CidEncryptionMetadata from result (excluding encrypted_cid)
                    cid_gate = merge_encrypt_result_gate(
                        cid_encryption_result["gate"],
                        cid_encryption_result["encryptedKey"],
                    )
                    cid_encryption_metadata = CidEncryptionMetadata(gate=cid_gate)
                    logger.info(f"CID encrypted for Arkiv sync")
                except Exception as e:
                    # Don't fail the pipeline: the CID is already persisted
                    # above, and Arkiv sync proceeds without an encrypted
                    # CID rather than stranding a completed upload. But
                    # the operator explicitly opted in, so be LOUD — a
                    # quiet warning here previously hid a permanently
                    # broken vetkd_py binding on every upload.
                    logger.error(
                        f"Failed to encrypt CID for Arkiv sync (opted in): {e}",
                        exc_info=True,
                    )

            # Store CID encryption metadata for Arkiv sync
            if cid_encryption_metadata:
                context.cid_encryption_metadata = cid_encryption_metadata
            if cid_encryption_result:
                context.encrypted_cid = cid_encryption_result.get("encryptedCid")

            # Chemistry rule: upload-verified is the terminal point for
            # every local byte — sync reads no file content, so the
            # ciphertext (or the plaintext, when encryption was off),
            # its .meta and the uploaded .AI.json are waste now, not at
            # pipeline end. The cleanup step stays as backstop.
            wasted: list[str] = []
            if disposal_enabled(context, self._config):
                uploaded_file = context.encrypted_video_path or video_path
                wasted = waste_paths(
                    [
                        uploaded_file,
                        context.get_step_data("encrypt", "metadata_path", None),
                        f"{uploaded_file}.meta" if context.encrypted_video_path else None,
                        ai_json_path
                        if context.analysis_result and context.analysis_result.ai_json_path
                        else None,
                    ],
                    reason="upload-verified: local bytes superseded by Filecoin copies",
                )

            # BUG HISTORY: ``STAGE_COMPLETE`` (100%) used to be emitted inside
            # ``_upload_to_filecoin`` before this DB write, which meant the TUI
            # showed "upload 100%" for 5-30+ seconds with a still-empty CID
            # column. We now emit the real 100% only here, after
            # ``_update_database`` has persisted root_cid + piece_cid. The
            # 95% "finalizing" emit at the end of ``_upload_to_filecoin``
            # tells the user the network upload is done and post-processing
            # is in flight.
            await on_progress(STAGE_COMPLETE, COMPLETION_PERCENT, 0, 0)

            # Mark job as completed
            if self._job_id and context.video_id:
                await self._complete_upload_job(
                    self._job_id, result.root_cid, result.piece_cid
                )
                await self._update_pipeline_snapshot(context.video_id, "upload", 100, status="completed")

            # Emit upload complete event
            # ``video_id`` is REQUIRED by event consumers (see
            # tests/pipeline/test_event_payload_contract.py).
            await self._emit_event(EventType.UPLOAD_COMPLETE, context, {
                "video_id": context.video_id,
                "video_path": video_path,
                "root_cid": result.root_cid,
                "piece_cid": result.piece_cid,
                "transaction_hash": result.transaction_hash,
                "vlm_json_cid": result.vlm_json_cid,
            })
            
            return StepResult.ok(
                self.name,
                root_cid=result.root_cid,
                piece_cid=result.piece_cid,
                transaction_hash=result.transaction_hash,
                vlm_json_cid=result.vlm_json_cid,
                cid=result.root_cid,  # Alias for convenience
                wasted=wasted,
            )
            
        except Exception as e:
            # Mark job as failed
            error_msg = str(e)
            if self._job_id and context.video_id:
                await self._fail_upload_job(self._job_id, error_msg)
                await self._update_pipeline_snapshot(
                    context.video_id, "upload", 0, status="failed", error=error_msg
                )
            raise
            
        finally:
            # Unregister progress handler
            if unregister_progress:
                unregister_progress()
    
    def _get_filecoin_config(self, context: PipelineContext) -> Dict[str, Any]:
        """Get Filecoin configuration from context and config.
        
        Returns:
            Dictionary with Filecoin configuration
        """
        filecoin_mode = self._config.get(
            "filecoin_network_mode",
            self._config.get("network_mode", "testnet"),
        )
        rpc_url = self._config.get("filecoin_rpc_url")
        if not rpc_url:
            rpc_url = get_network_config(filecoin_mode).filecoin_rpc_url

        # Item 12: dataset-per-epoch grouping.  When enabled, the
        # video's own gate_epoch picks its dataset: a known epoch
        # reuses its recorded dataset, the first upload of a new
        # epoch gets a fresh one, and the choice is recorded after
        # the upload completes (see ``_do_upload``).
        epoch_dataset_id: Optional[str] = None
        epoch_fresh_dataset = False
        epoch_dataset_epoch: Optional[int] = None
        pipeline_cfg = self._config.get("pipeline")
        per_epoch = (
            getattr(pipeline_cfg, "dataset_per_epoch_enabled", False)
            if pipeline_cfg is not None
            else False
        )
        if per_epoch and context.encryption_metadata:
            try:
                from haven_cli.services.datasets import choose_epoch_dataset, epoch_from_gate

                epoch = epoch_from_gate(context.encryption_metadata.gate)
                if epoch is not None:
                    choice = choose_epoch_dataset(self._config.get("data_dir"), epoch)
                    epoch_dataset_epoch = choice.epoch
                    epoch_fresh_dataset = choice.fresh
                    if not choice.fresh and choice.dataset_id is not None:
                        epoch_dataset_id = choice.dataset_id
                    logger.info(
                        "Dataset-per-epoch: epoch=%s dataset=%s fresh=%s",
                        choice.epoch,
                        epoch_dataset_id,
                        epoch_fresh_dataset,
                    )
            except Exception as exc:  # never block the upload on grouping
                logger.warning("Dataset-per-epoch selection failed (%s); using default reuse", exc)

        # The daemon passes HavenConfig.__dict__, where synapse_* lives
        # on the nested ``pipeline`` object, not at top level. Fall back
        # to it so the configured replication target is not silently 1.
        def synapse_value(name: str, default: Any) -> Any:
            value = self._config.get(name)
            if value is not None:
                return value
            if pipeline_cfg is not None:
                if isinstance(pipeline_cfg, dict):
                    return pipeline_cfg.get(name, default)
                return getattr(pipeline_cfg, name, default)
            return default

        return {
            "data_set_id": context.options.get("dataset_id") or epoch_dataset_id or self._config.get("data_set_id", 1),
            "epoch_dataset_id": epoch_dataset_id,
            "epoch_fresh_dataset": epoch_fresh_dataset,
            "epoch_dataset_epoch": epoch_dataset_epoch,
            "wait_for_deal": self._config.get("wait_for_deal", False),
            "synapse_copies": int(synapse_value("synapse_copies", 1) or 1),
            "synapse_min_copies": int(synapse_value("synapse_min_copies", 1) or 1),
            "synapse_provider_ids": list(synapse_value("synapse_provider_ids", []) or []),
            "synapse_exclude_provider_ids": list(
                synapse_value("synapse_exclude_provider_ids", []) or []),
            "synapse_upload_batches": int(
                synapse_value("synapse_upload_batches", 3) or 3),
            "data_dir": self._config.get("data_dir"),
            "reputation_db_path": self._config.get("reputation_db_path"),
            "rpc_url": rpc_url,
            "network_mode": filecoin_mode,
        }
    
    async def _get_js_bridge(self) -> JSRuntimeBridge:
        """Get the JS Runtime Bridge for Synapse SDK communication.
        
        Uses the JSBridgeManager singleton for connection reuse and
        automatic reconnection handling.
        
        Returns:
            JSRuntimeBridge instance ready for Synapse SDK calls.
        """
        return await JSBridgeManager.get_instance().get_bridge()
    
    async def _js_call_with_retry(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        max_retries: int = 3,
    ) -> Any:
        """Call JS runtime method with automatic retry on bridge failure.
        
        This method wraps JSBridgeManager.call_with_retry() to handle
        bridge restart scenarios gracefully. When the bridge is stopped
        (e.g., due to health check failure or concurrent operation timeout),
        this method will automatically retry with a fresh bridge.
        
        Args:
            method: The method name to call
            params: Optional parameters for the method
            timeout: Optional timeout override
            max_retries: Maximum retry attempts (default 3)
            
        Returns:
            The result from the JS runtime
            
        Raises:
            RuntimeError: If all retry attempts fail
        """
        return await JSBridgeManager.get_instance().call_with_retry(
            method, params, max_retries=max_retries, timeout=timeout
        )
    
    def _reputation_store(self, config: Dict[str, Any]):
        """Open the reputation SQLite store (data_dir/reputation.db)."""
        from pathlib import Path

        from haven_cli.services.reputation import ReputationStore

        raw = config.get("reputation_db_path") or self._config.get("reputation_db_path")
        if raw:
            return ReputationStore(Path(str(raw)))
        data_dir = config.get("data_dir") or self._config.get("data_dir")
        base = Path(str(data_dir)) if data_dir else Path.cwd()
        return ReputationStore(base / "reputation.db")

    def _retrievability_sink_store_path(self, config: dict) -> Path:
        """Sink SQLite store path (data_dir/retrievability_sink.db)."""
        raw = config.get("retrievability_sink_db_path") or self._config.get(
            "retrievability_sink_db_path")
        if raw:
            return Path(str(raw))
        data_dir = config.get("data_dir") or self._config.get("data_dir")
        base = Path(str(data_dir)) if data_dir else Path.cwd()
        return base / "retrievability_sink.db"

    async def drain_retrievability_sink(
        self, *, consume_failure_budget: bool = True,
    ) -> List[Any]:
        """One sink iteration; returns dishes that flipped retrievable.

        Called by the pipeline manager when a later job kicks off.
        Flipped dishes are already persisted (dedup proofs written) and
        their providers healed, so the manager only has to requeue
        their pipelines. Never raises: a sink failure must not block
        the job that triggered the drain.
        """
        if len(self._sink) == 0:
            return []
        from haven_cli.services.retrievability_sink import (
            mark_permanently_failed,
            persist_retrievable_dish,
        )

        network_mode = self._config.get(
            "filecoin_network_mode",
            self._config.get("network_mode", "testnet"),
        )

        async def probe_status(piece_cid: str):
            payload = await self._js_call_with_retry(
                "synapse.getStatus", {"pieceCid": piece_cid},
                timeout=120.0, max_retries=1)
            payload = payload or {}
            if payload.get("retrievable") or payload.get("status") in (
                    "active", "confirmed"):
                return True
            return False

        async def probe_providers(piece_cid: str):
            return await self._probe_piece_providers(piece_cid, network_mode)

        try:
            store = self._reputation_store(self._config)
        except Exception:
            store = None

        flipped: List[Any] = []

        def _on_retrievable(dish: Any) -> bool:
            persisted = persist_retrievable_dish(dish)
            if persisted:
                flipped.append(dish)
            return persisted

        try:
            await self._sink.drain_once(
                probe_status=probe_status,
                probe_providers=probe_providers,
                store=store,
                on_retrievable=_on_retrievable,
                on_permanent=mark_permanently_failed,
                consume_failure_budget=consume_failure_budget,
            )
        except Exception as exc:  # never block the triggering job
            logger.warning("Retrievability sink drain failed: %s", exc)
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
        return flipped

    async def _list_provider_candidates(self, config: Dict[str, Any]) -> List[int]:
        """All registered providers passing preflight (reachable != False)."""
        try:
            payload = await self._js_call_with_retry(
                "synapse.listProviders",
                {"networkMode": config.get("network_mode", "testnet")},
                timeout=300.0, max_retries=1)
        except Exception as exc:
            logger.warning("Provider registry lookup failed (%s); top-up degraded", exc)
            return []
        ids: List[int] = []
        non_public: set[int] = set()
        for row in (payload or {}).get("providers") or []:
            if row.get("reachable") is False:
                continue
            try:
                pid = int(row.get("providerId"))
            except (TypeError, ValueError):
                continue
            if _is_non_public_url(str(row.get("serviceUrl") or "")):
                # Auth-gated staging boxes are registered on-chain but
                # not public SPs; never attempt them.
                non_public.add(pid)
                continue
            ids.append(pid)
        self._non_public_provider_ids = non_public
        return ids

    async def _probe_piece_providers(self, piece_cid, network_mode="testnet"):
        """Map providerId -> rangeCapable for a piece, via the JS registry probe.

        ``synapse.listProviders`` with a pieceCid range-probes every
        registered provider's ``/piece/{cid}`` endpoint, independent of
        what any single upload round reported. Returns {} on any bridge
        failure (probe inconclusive for every provider).
        """
        if not piece_cid:
            return {}
        try:
            payload = await self._js_call_with_retry(
                "synapse.listProviders",
                {"pieceCid": piece_cid, "networkMode": network_mode},
                timeout=300.0, max_retries=1)
        except Exception as exc:
            logger.warning("PieceCID provider probe failed (%s)", exc)
            return {}
        out = {}
        for row in (payload or {}).get("providers") or []:
            try:
                pid = int(row.get("providerId"))
            except (TypeError, ValueError):
                continue
            if row.get("rangeCapable") is not None:
                out[pid] = bool(row.get("rangeCapable"))
        return out

    async def _record_failed_providers(self, store, provider_ids, *,
                                       piece_cid="", network_mode="testnet") -> None:
        """Record providers that were tried but did not commit.

        A non-commit inside one round is timing, not proof a provider
        lacks the piece (secondaries may still be pulling), so each
        provider is first re-probed by PieceCID: one that serves the
        piece with 206 ranges is recorded as a successful copy, and
        only the rest earn a failure -- unverified, so a first miss
        does not quarantine (see ReputationStore.record_outcome).

        Best-effort: reputation bookkeeping must never fail the upload.
        """
        probe = await self._probe_piece_providers(piece_cid, network_mode) \
            if piece_cid else {}
        for raw in provider_ids or []:
            try:
                pid = int(raw)
            except (TypeError, ValueError):
                continue
            try:
                if probe.get(pid):
                    store.record_outcome(pid, success=True)
                    store.record_range(pid, capable=True)
                    if piece_cid:
                        store.record_copy(piece_cid, pid, range_capable=True)
                else:
                    store.record_outcome(pid, success=False, verified=False)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "Could not record outcome for provider %s: %s", pid, exc
                )

    async def _initial_upload(self, upload_params, initial_provider_ids,
                              batch_count):
        """Initial upload, batched concurrently inside the wrapper.

        One ``synapse.upload`` RPC: the wrapper splits ``providerIds``
        into ``parallelBatches`` disjoint groups, each with its own SDK
        primary, all streaming from the single CAR built for this call
        (fresh stream per batch, one dispose). One flaky or non-public
        primary fails only its batch; the wrapper merges the rest and
        reports auth-gated primaries as ``nonPublicProviders``.
        """
        params = dict(upload_params)
        if initial_provider_ids and batch_count > 1:
            params["parallelBatches"] = batch_count
        return await self._js_call_with_retry(
            "synapse.upload", params, timeout=6000.0, max_retries=1)

    async def _top_up_to_target(self, *, result, file_to_upload, upload_metadata,
                                target_copies, min_copies, candidates,
                                exclude_ids, store, non_public_ids=frozenset()):
        """Run the top-up loop and merge its copies into ``result``."""
        from haven_cli.services.replication import MinCopiesNotMet, top_up_replication

        piece_cid = str(result.get("pieceCid") or result.get("dealId") or "")
        initial = [dict(c) for c in (result.get("copies") or []) if isinstance(c, dict)]

        # Learn from the initial round before topping up: providers that
        # did not commit are re-probed by PieceCID first (see
        # _record_failed_providers), so a provider still pulling is
        # credited, not quarantined and dropped from the pool.
        network_mode = self._config.get("network_mode", "testnet")
        initial_failed = [p for p in (result.get("failedProviders") or [])
                          if p not in non_public_ids
                          and str(p) not in {str(x) for x in non_public_ids}]
        await self._record_failed_providers(
            store, initial_failed,
            piece_cid=piece_cid, network_mode=network_mode)
        probe_cache: dict = {}

        async def probe_copy(pid: int):
            if not probe_cache:
                probe_cache.update(await self._probe_piece_providers(
                    piece_cid, network_mode))
            return probe_cache.get(pid)

        async def upload_batch(pids: List[int]):
            # One multi-provider call for the whole round: the wrapper's
            # executeUpload streams to a primary and secondaries pull
            # SP-to-SP, so CAR builds/uploads stay O(1) in len(pids).
            payload = await self._js_call_with_retry(
                "synapse.upload",
                {"filePath": file_to_upload, "metadata": upload_metadata,
                 "providerIds": list(pids), "copies": len(pids),
                 "onProgress": False},
                timeout=6000.0, max_retries=1)
            return [c for c in (payload or {}).get("copies") or []
                    if isinstance(c, dict)]

        try:
            replication = await top_up_replication(
                initial_copies=initial, target=target_copies,
                min_copies=min_copies, candidates=candidates, store=store,
                upload_batch=upload_batch, piece_cid=piece_cid, exclude=exclude_ids,
                probe_copy=probe_copy, non_public_providers=set(non_public_ids))
        except MinCopiesNotMet as exc:
            raise RuntimeError(str(exc)) from exc
        merged = dict(result)
        merged["copies"] = replication.copies
        merged["copyCount"] = len(replication.copies)
        merged.update(replication.as_dict())
        # Surface BOTH rounds' failures: as_dict()'s failedProviders
        # carries top-up failures only and would otherwise overwrite
        # (erase) the initial round's. Dedup by str form so a provider
        # reported as "4" initially and 4 in top-up is one entry,
        # keeping the initial element's original representation.
        combined_failed_providers: list[Any] = []
        seen_failed: set[str] = set()
        for pid in [*initial_failed, *replication.failed_providers]:
            key = str(pid)
            if key in seen_failed:
                continue
            seen_failed.add(key)
            combined_failed_providers.append(pid)
        merged["failedProviders"] = combined_failed_providers
        if replication.degraded:
            logger.warning(
                "Replication degraded: %s/%s range-capable copies "
                "(failedProviders=%s)",
                replication.range_capable_copy_count, target_copies,
                combined_failed_providers)
        return merged

    async def _upload_to_filecoin(
        self,
        video_path: str,
        config: Dict[str, Any],
        encryption_metadata: Optional[EncryptionMetadata],
        on_progress: Callable[[str, int, int, int], Awaitable[None]],
    ) -> Dict[str, Any]:
        """Upload content to Filecoin via Synapse SDK.
        
        The process:
        1. Connect to Synapse
        2. Upload file to Filecoin
        3. Wait for transaction confirmation (optional)
        4. Return CIDs and transaction hash
        
        Uses _js_call_with_retry for all JS runtime calls to handle
        bridge restart scenarios gracefully during concurrent uploads.
        
        Args:
            video_path: Path to video file
            config: Filecoin configuration
            encryption_metadata: Encryption metadata if encrypted
            on_progress: Progress callback
            
        Returns:
            Dictionary with upload result
            
        Raises:
            RuntimeError: If upload fails
        """
        # Determine file to upload (encrypted or original)
        file_to_upload = video_path
        if encryption_metadata and encryption_metadata.ciphertext:
            if os.path.exists(encryption_metadata.ciphertext):
                file_to_upload = encryption_metadata.ciphertext
                logger.info(f"Using encrypted file for upload: {file_to_upload}")

        if not os.path.exists(file_to_upload):
            raise FileNotFoundError(f"File to upload not found: {file_to_upload}")

        # Connect to Synapse with network configuration
        logger.info("Connecting to Synapse...")

        filecoin_mode = self._config.get(
            "filecoin_network_mode",
            self._config.get("network_mode", "testnet"),
        )
        rpc_url = self._config.get("filecoin_rpc_url")
        if not rpc_url:
            rpc_url = get_network_config(filecoin_mode).filecoin_rpc_url

        try:
            await self._js_call_with_retry(
                "synapse.connect",
                {
                    "rpcUrl": rpc_url,
                    "networkMode": filecoin_mode,
                },
                timeout=120.0,
            )
        except Exception as e:
            logger.error(f"Failed to connect to Synapse: {e}")
            raise RuntimeError(f"Synapse connection failed: {e}") from e

        await on_progress(STAGE_CONNECTING, CONNECTION_PERCENT, 0, 0)
        
        # Upload to Filecoin
        # Note: Progress 20% from synapse means CAR file created, not actual upload started
        await on_progress(STAGE_PREPARING, CAR_CREATION_PERCENT, 0, 0)
        
        logger.info(f"Starting Filecoin upload for: {file_to_upload}")

        # Reputation-driven high replication: explicit providerIds on
        # every multi-copy upload (no SDK auto-selection). At target=1
        # the legacy single-call shape is kept and no registry call is
        # made. Initial batch over-provisions +20% for expected failures.
        target_copies = max(1, int(config.get("synapse_copies", 1) or 1))
        min_copies = max(1, int(config.get("synapse_min_copies", 1) or 1))
        pinned_ids = [int(p) for p in (config.get("synapse_provider_ids") or [])]
        exclude_ids = {int(p) for p in (config.get("synapse_exclude_provider_ids") or [])}
        candidates: List[int] = list(pinned_ids)
        initial_provider_ids: List[int] = list(pinned_ids)
        store = None
        if target_copies > 1:
            store = self._reputation_store(config)
            if not pinned_ids:
                candidates = await self._list_provider_candidates(config)
                import math

                initial_provider_ids = store.pick_providers(
                    candidates, math.ceil(target_copies * 1.2),
                    exclude=exclude_ids)
            elif len(initial_provider_ids) < target_copies:
                initial_provider_ids = initial_provider_ids[:target_copies]

        upload_metadata = {
            "encrypted": encryption_metadata is not None,
            "dataSetId": config.get("data_set_id"),
            # Item 12: freshDataSet forces a new dataset for
            # the first upload of a new AOL epoch.
            "freshDataSet": "1" if config.get("epoch_fresh_dataset") else "0",
        }
        upload_params: Dict[str, Any] = {
            "filePath": file_to_upload,
            "metadata": upload_metadata,
            "onProgress": True,
        }
        if target_copies > 1:
            upload_params["copies"] = len(initial_provider_ids) or target_copies
            if initial_provider_ids:
                upload_params["providerIds"] = initial_provider_ids
            if exclude_ids:
                upload_params["excludeProviderIds"] = sorted(exclude_ids)

        batch_count = max(1, int(config.get("synapse_upload_batches", 3) or 3))
        try:
            result = await self._initial_upload(
                upload_params, initial_provider_ids, batch_count)
        except Exception as e:
            logger.error(f"Filecoin upload failed: {e}")
            # The initial batch produced no committed copy. Record the
            # providers we tried as failures so a failed run still teaches
            # reputation (unless this is a wallet/balance problem, which is
            # not the providers' fault).
            if store is not None and not self._is_insufficient_balance_error(e):
                await self._record_failed_providers(store, initial_provider_ids)
            raise RuntimeError(f"Upload to Filecoin failed: {e}") from e

        if target_copies > 1 and store is not None:
            non_public_ids = set(getattr(self, "_non_public_provider_ids", set()))
            for raw in result.get("nonPublicProviders") or []:
                try:
                    non_public_ids.add(int(raw))
                except (TypeError, ValueError):
                    continue
            result = await self._top_up_to_target(
                result=result,
                file_to_upload=file_to_upload,
                upload_metadata=upload_metadata,
                target_copies=target_copies,
                min_copies=min_copies,
                candidates=candidates,
                exclude_ids=exclude_ids,
                store=store,
                non_public_ids=non_public_ids,
            )

        await on_progress(STAGE_CONFIRMING, CONFIRMATION_PERCENT, 0, 0)

        from haven_cli.services.piece_cid import require_piece_cid

        piece_cid = require_piece_cid(
            result.get("pieceCid") or result.get("dealId", ""),
            context="Filecoin video upload",
        )

        try:
            foc = verify_foc_upload_js_result(result, context="Filecoin video upload", min_copies=min_copies)
        except FocUploadError as exc:
            raise RuntimeError(str(exc)) from exc

        if foc.degraded:
            logger.warning(
                "FOC upload degraded but retrievable: %s/%s range-capable "
                "copies (complete=%s); accepting as uploaded and "
                "continuing to Arkiv sync with IPFS cid %s "
                "(failedAttempts=%s)",
                foc.range_capable_copy_count, foc.target_copies or foc.copy_count,
                foc.complete, foc.ipfs_cid,
                [dict(a) for a in foc.failed_attempts])
        logger.info(
            "FOC commit verified: piece_cid=%s copies=%s data_set_id=%s provider=%s owner=%s",
            foc.piece_cid,
            foc.copy_count,
            foc.data_set_id,
            foc.service_provider or "(unknown)",
            foc.catalog_owner or "(unknown)",
        )

        # Committed identity, captured before any retrievability wait so
        # a not-yet-retrievable verdict can park it in the sink.
        sink_result: Dict[str, Any] = {
            "root_cid": foc.ipfs_cid,
            "piece_cid": foc.piece_cid,
            "filecoin_data_set_id": foc.data_set_id,
            "filecoin_uploaded_at": datetime.now(timezone.utc).isoformat(),
        }

        verify_params: Dict[str, Any] = {"pieceCid": foc.piece_cid}
        if foc.catalog_owner:
            verify_params["catalogOwner"] = foc.catalog_owner

        try:
            await self._js_call_with_retry(
                "synapse.verifyPieceRetrieval",
                verify_params,
                timeout=600.0,
                max_retries=1,
            )
            logger.info("FOC piece retrievability verified")
        except Exception as e:
            # Verification failure is not fatal - the upload succeeded
            logger.warning(f"FOC retrievability verification failed (non-fatal): {e}")

        # Item 9: persist the provider-health verdict per upload. True means
        # getStatus reached active/confirmed (or wait_for_deal is off, in
        # which case the operator opted out of verification).
        retrievability_confirmed = not config.get("wait_for_deal", False)

        if config.get("wait_for_deal", False):
            logger.info("Waiting for FOC retrievability confirmation...")
            try:
                status_params: Dict[str, Any] = {
                    "cid": result["cid"],
                    "pieceCid": foc.piece_cid,
                }
                if foc.catalog_owner:
                    status_params["catalogOwner"] = foc.catalog_owner

                status = await self._js_call_with_retry("synapse.getStatus", status_params)
                max_wait_attempts = 60
                attempts = 0

                def _is_retrievable(status_payload: Dict[str, Any]) -> bool:
                    if status_payload.get("retrievable"):
                        return True
                    return status_payload.get("status") in ("active", "confirmed")

                while not _is_retrievable(status) and attempts < max_wait_attempts:
                    await asyncio.sleep(5)
                    status = await self._js_call_with_retry("synapse.getStatus", status_params)
                    attempts += 1
                    logger.debug(
                        "FOC retrieval status: %s (attempt %s)",
                        status.get("status"),
                        attempts,
                    )

                if not _is_retrievable(status):
                    # Item 9: a seed that is not retrievable is NOT a seed.
                    # Logging a warning and returning success would persist a
                    # CID for content the provider cannot serve, and the next
                    # run would skip it (Tier-1 dedup) — silently losing the
                    # seed. Fail loudly instead: the outer handler marks the
                    # UploadJob failed and no CID is written, so item 3's
                    # retry-without---force path can pick it up next cycle.
                    msg = (
                        f"FOC piece retrievability NOT confirmed after "
                        f"{attempts} attempts (status={status.get('status')}, "
                        f"retrievable={status.get('retrievable')}); "
                        f"refusing to mark upload completed — dead storage "
                        f"provider or not-yet-active piece"
                    )
                    logger.error("Storage provider health: %s", msg)
                    raise _RetrievabilityNotConfirmed(msg, result=sink_result)
                else:
                    logger.info("FOC piece retrievability confirmed")
                    retrievability_confirmed = True
            except _RetrievabilityNotConfirmed:
                raise  # propagate the explicit dead-provider failure
            except Exception as e:
                # RPC/transport errors while polling are also treated as a
                # failure to prove the seed lives (fail closed, retryable).
                logger.error(
                    "Could not confirm FOC retrieval status: %s; "
                    "failing upload so it is retried next cycle.", e,
                )
                raise _RetrievabilityNotConfirmed(
                    f"Could not confirm FOC retrieval status: {e}",
                    result=sink_result,
                ) from e

        # BUG HISTORY: ``STAGE_COMPLETE`` (100%) used to be emitted here, but at
        # this point the caller in ``_do_upload`` still needs to:
        #   * upload the VLM AI.json (a whole second upload)
        #   * encrypt the CID for Arkiv sync
        #   * persist root_cid + piece_cid to the database
        # The TUI would show "upload 100%" for 5-30+ seconds with no CID
        # visible before the upload row finally flipped to "completed".
        # We now emit ``STAGE_FINALIZING`` (95%) here and let ``_do_upload``
        # emit the real 100% only after the DB write lands.
        await on_progress(STAGE_FINALIZING, FINALIZING_PERCENT, 0, 0)

        logger.info(f"Network upload complete. CID: {result.get('cid', '')}")

        uploaded_at = datetime.now(timezone.utc)

        return {
            "root_cid": foc.ipfs_cid,
            "piece_cid": foc.piece_cid,
            "deal_id": foc.piece_cid,
            "transaction_hash": result.get("txHash", ""),
            "filecoin_data_set_id": foc.data_set_id,
            "filecoin_uploaded_at": uploaded_at.isoformat(),
            "filecoin_service_provider": foc.service_provider or None,
            "foc_copy_count": foc.copy_count,
            "target_copies": foc.target_copies,
            "committed_copies": foc.committed_copies,
            "range_capable_copy_count": foc.range_capable_copy_count,
            "failed_providers": list(foc.failed_providers),
            "replication_degraded": foc.degraded,
            # Item 9: provider-health verdict, persisted per video below.
            "foc_retrievable": retrievability_confirmed,
            # Tri-state: proven | degraded. Both proceed to Arkiv;
            # below-floor raised above and never reaches here.
            "upload_outcome": foc.outcome,
        }
    
    async def _upload_vlm_json(
        self,
        ai_json_path: str,
        config: Dict[str, Any],
        parent_cid: str,
    ) -> Dict[str, Any]:
        """Upload VLM AI.json file to Filecoin via Synapse SDK.
        
        This uploads the AI analysis JSON file separately from the video,
        allowing the backend to reference it by CID for Arkiv sync.
        
        Uses _js_call_with_retry for resilience during concurrent operations.
        
        Args:
            ai_json_path: Path to the AI.json file
            config: Filecoin configuration
            parent_cid: CID of the parent video file (for metadata linking)
            
        Returns:
            Dictionary with upload result
            
        Raises:
            RuntimeError: If upload fails
        """
        logger.info(f"Uploading VLM AI.json to Filecoin: {ai_json_path}")
        
        # Verify file exists
        if not os.path.exists(ai_json_path):
            raise FileNotFoundError(f"AI.json file not found: {ai_json_path}")
        
        try:
            result = await self._js_call_with_retry(
                "synapse.upload",
                {
                    "filePath": ai_json_path,
                    "metadata": {
                        "type": "vlm_analysis",
                        "parentCid": parent_cid,
                        "dataSetId": config.get("data_set_id"),
                    },
                    "onProgress": False,  # Disable progress for secondary upload
                },
                timeout=60.0,  # Shorter timeout for smaller JSON files
            )
        except Exception as e:
            logger.error(f"VLM AI.json upload failed: {e}")
            raise RuntimeError(f"Upload of VLM AI.json to Filecoin failed: {e}") from e
        
        logger.info(f"VLM AI.json upload complete. CID: {result.get('cid', '')}")
        
        return {
            "root_cid": foc.ipfs_cid,
            "piece_cid": result.get("pieceCid") or result.get("dealId", ""),
            "deal_id": result.get("dealId", ""),
            "transaction_hash": result.get("txHash", ""),
        }
    
    async def _encrypt_cid(
        self,
        cid: str,
        content_gate: Dict[str, Any],
        context: PipelineContext,
    ) -> Dict[str, Any]:
        """Encrypt the CID with local Haven-AOL logic for Arkiv sync."""
        logger.info(f"Encrypting CID for Arkiv sync: {cid[:30]}...")

        token_address = str(content_gate.get("tokenAddress", "")).strip()
        if not token_address:
            raise RuntimeError("content gate missing tokenAddress for CID encryption")
        try:
            threshold = int(str(content_gate.get("threshold", "1")))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Invalid gate threshold in content encryption metadata") from exc

        chain_raw = str(content_gate.get("chain", "")).strip()
        if chain_raw:
            chain = normalize_haven_aol_chain(chain_raw)
        else:
            pipeline_cfg = self._config.get("pipeline")
            config_chain = getattr(pipeline_cfg, "evm_chain", None) if pipeline_cfg is not None else self._config.get("evm_chain")
            configured_chain = context.options.get("evm_chain") or config_chain
            if not configured_chain:
                raise RuntimeError(
                    "evm_chain is required for CID encryption "
                    "(set gate.chain, --evm-chain, or pipeline.evm_chain)."
                )
            chain = normalize_haven_aol_chain(str(configured_chain))

        try:
            from haven_cli.crypto.fee import (
                GATE_MODE_PER_CID,
                GATE_MODE_PER_EPOCH,
                encrypt_bytes_fee,
            )
            from haven_cli.crypto.epoch_key_cache import epoch_aes_key_cache

            # Preserve the content gate's mode: mode 1 seals per-CID with
            # no epoch; mode 3 reuses the epoch bucket (content epoch, or
            # the wall-clock epoch when the gate carries none).
            raw_version = content_gate.get("version")
            try:
                content_mode = int(raw_version)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                raise RuntimeError(
                    f"Invalid gate version in content gate: {raw_version!r}"
                )
            if content_mode not in (GATE_MODE_PER_CID, GATE_MODE_PER_EPOCH):
                raise RuntimeError(
                    f"Unsupported content gate version: {raw_version!r}"
                )
            if content_mode == GATE_MODE_PER_CID:
                encrypted = encrypt_bytes_fee(
                    cid.encode("utf-8"),
                    chain=chain,
                    token_address=token_address,
                    threshold=threshold,
                    cid=cid,
                    gate_mode=content_mode,
                )
            else:
                raw_epoch = content_gate.get("epoch")
                if raw_epoch is None:
                    effective_epoch: int | None = None
                else:
                    try:
                        effective_epoch = int(str(raw_epoch))
                    except (TypeError, ValueError) as exc:
                        raise RuntimeError(
                            "Invalid gate epoch in content encryption metadata"
                        ) from exc
                if effective_epoch is None:
                    # No epoch on the gate: mint via the epoch cache so the
                    # CID layer shares the content epoch's KEK bucket.
                    from haven_cli.crypto.fee import mint_epoch_kek
                    from haven_cli.crypto.epoch_key_cache import EpochAesKeyCache
                    from haven_aol.v3 import current_epoch

                    eff = 0 if threshold == 0 else current_epoch()
                    from haven_cli.crypto.epoch_key_cache import EpochAesKey

                    def _mint() -> EpochAesKey:
                        raw, wrapped = mint_epoch_kek(
                            chain=chain, token_address=token_address,
                            threshold=threshold, epoch=eff,
                        )
                        return EpochAesKey(raw_key=raw, encrypted_aes_key_b64=wrapped)

                    key = EpochAesKeyCache.make_key(
                        chain=chain, token_address=token_address,
                        threshold=threshold, epoch=eff,
                    )
                    cached = epoch_aes_key_cache.get_or_create(key, _mint)
                    encrypted = encrypt_bytes_fee(
                        cid.encode("utf-8"),
                        chain=chain,
                        token_address=token_address,
                        threshold=threshold,
                        cid=cid,
                        epoch=eff,
                        kek=cached.raw_key,
                        wrapped_kek_b64=cached.encrypted_aes_key_b64,
                        gate_mode=content_mode,
                    )
                else:
                    encrypted = encrypt_bytes_fee(
                        cid.encode("utf-8"),
                        chain=chain,
                        token_address=token_address,
                        threshold=threshold,
                        cid=cid,
                        epoch=effective_epoch,
                        gate_mode=content_mode,
                    )
            logger.info(f"CID encrypted successfully")
            cid_gate = merge_encrypt_result_gate(encrypted["gate"], encrypted["encrypted_key_b64"])
            return {
                "encryptedCid": base64.b64encode(encrypted["ciphertext_bytes"]).decode("ascii"),
                "encryptedKey": encrypted["encrypted_key_b64"],
                "gate": cid_gate,
            }
        except Exception as e:
            logger.error(f"CID encryption failed: {e}")
            raise RuntimeError(f"CID encryption failed: {e}") from e

    def _categorize_error(self, error: Exception) -> ErrorCategory:
        """Categorize error for retry decisions.
        
        Network errors are transient and can be retried.
        Configuration errors are permanent.
        Insufficient balance errors are permanent (user must fund wallet).
        
        Args:
            error: The exception to categorize
            
        Returns:
            ErrorCategory for the error
        """
        error_str = str(error).lower()
        error_type = type(error).__name__.lower()

        # A committed-but-unretrievable piece must not be re-uploaded
        # in-run: the retrievability sink owns its retries now.
        if isinstance(error, _RetrievabilityNotConfirmed):
            return ErrorCategory.PERMANENT

        # CRITICAL: Insufficient balance errors are PERMANENT - don't retry
        # These require user action (funding wallet) and retrying wastes time
        balance_error_patterns = [
            "insufficient balance",
            "insufficient funds",
            "actor balance less than needed",
            "syserrsenderstateinvalid",
            "retcode=2",
            "not enough funds",
            "sender has insufficient funds",
            "insufficient usdfc",
        ]
        for pattern in balance_error_patterns:
            if pattern in error_str:
                logger.warning(f"Detected insufficient balance error (non-retryable): {error}")
                return ErrorCategory.PERMANENT
        
        # Check for JSON-RPC insufficient balance error code
        if isinstance(error, JSONRPCError):
            if error.code == JSONRPCErrorCode.INSUFFICIENT_BALANCE:
                logger.warning(f"Detected JSON-RPC insufficient balance error (non-retryable): {error}")
                return ErrorCategory.PERMANENT
        
        # Permanent errors (no retry) - check first for wrapped errors
        permanent_patterns = [
            "unauthorized",
            "forbidden",
            "401",
            "403",
            "404",
            "bad request",
            "invalid api key",
            "not configured",
            "not found",
        ]
        
        for pattern in permanent_patterns:
            if pattern in error_str:
                return ErrorCategory.PERMANENT
        
        # Transient errors (retry)
        transient_patterns = [
            "timeout",
            "connection",
            "network",
            "rate limit",
            "503",
            "502",
            "504",
            "temporary",
            "unavailable",
        ]
        
        for pattern in transient_patterns:
            if pattern in error_str:
                return ErrorCategory.TRANSIENT
        
        # ValueError and TypeError are typically permanent (programming errors)
        if error_type in ("valueerror", "typeerror"):
            return ErrorCategory.PERMANENT
        
        return ErrorCategory.UNKNOWN
    
    async def _update_database(
        self,
        video_path: str,
        result: UploadResult,
    ) -> None:
        """Update database with upload result.
        
        Args:
            video_path: Path to the video file
            result: Upload result with CID information
        """
        try:
            with get_db_session() as session:
                repo = VideoRepository(session)
                video = repo.get_by_source_path(video_path)
                
                if video:
                    update_kwargs: Dict[str, Any] = {
                        "cid": result.root_cid,
                        "piece_cid": result.piece_cid,
                    }
                    if result.filecoin_data_set_id:
                        update_kwargs["filecoin_data_set_id"] = result.filecoin_data_set_id
                    if result.filecoin_uploaded_at:
                        try:
                            uploaded_at = datetime.fromisoformat(result.filecoin_uploaded_at)
                            if uploaded_at.tzinfo is None:
                                uploaded_at = uploaded_at.replace(tzinfo=timezone.utc)
                            update_kwargs["filecoin_uploaded_at"] = uploaded_at
                        except ValueError:
                            update_kwargs["filecoin_uploaded_at"] = datetime.now(timezone.utc)
                    # Include vlm_json_cid if available
                    if result.vlm_json_cid:
                        update_kwargs["vlm_json_cid"] = result.vlm_json_cid
                    
                    repo.update(video, **update_kwargs)
                    logger.info(
                        f"Updated database with CID for video: {video_path} "
                        f"(vlm_json_cid: {result.vlm_json_cid or 'N/A'})"
                    )
                else:
                    logger.warning(f"Video not found in database: {video_path}")
                    
        except Exception as e:
            # Log error but don't fail the step - upload succeeded
            logger.error(f"Failed to update database with upload result: {e}")
    
    # =========================================================================
    # Task 12: Job tracking helper methods
    # =========================================================================
    
    async def _create_upload_job(
        self,
        video_id: int,
        bytes_total: int,
    ) -> Optional[int]:
        """Create an UploadJob record for tracking.
        
        Args:
            video_id: Video ID
            bytes_total: Total bytes to upload
            
        Returns:
            Job ID or None if creation failed
        """
        try:
            from haven_cli.database.connection import get_db_session
            from haven_cli.database.repositories import UploadJobRepository
            
            with get_db_session() as session:
                repo = UploadJobRepository(session)

                # Abandon any prior 'uploading' job for this video. A new
                # upload attempt is starting, so a still-'uploading' row is
                # orphaned (e.g. the daemon was restarted/killed mid-upload,
                # or the connection wedged) and would otherwise leave the
                # TUI stuck at 0.0% forever. Mark it failed so the operator
                # sees a terminal state and the next attempt supersedes it.
                for stale in repo.get_by_video_id(video_id):
                    if stale.status == "uploading":
                        stale.status = "failed"
                        stale.error_message = (
                            "Abandoned: superseded by a new upload attempt"
                        )

                job = repo.create(
                    video_id=video_id,
                    target="filecoin",
                    status="uploading",
                    bytes_total=bytes_total,
                )
                logger.debug(f"Created UploadJob {job.id} for video {video_id}")
                return job.id
        except Exception as e:
            logger.warning(f"Failed to create UploadJob: {e}")
            return None
    
    async def _update_job_progress(
        self,
        video_id: int,
        bytes_uploaded: int,
        progress_percent: float,
        upload_speed: int = 0,
        stage: str = "uploading",
    ) -> None:
        """Update UploadJob progress.
        
        Args:
            video_id: Video ID
            bytes_uploaded: Bytes uploaded so far (actual network bytes)
            progress_percent: Progress percentage (0-100)
            upload_speed: Upload speed in bytes/sec (only during network upload)
            stage: Current upload stage (e.g., 'preparing', 'uploading', 'confirming')
        """
        try:
            from haven_cli.database.connection import get_db_session
            from haven_cli.database.repositories import UploadJobRepository, PipelineSnapshotRepository
            
            with get_db_session() as session:
                job_repo = UploadJobRepository(session)
                if self._job_id:
                    job_repo.update_progress(self._job_id, bytes_uploaded, upload_speed, stage)
                
                # Also update pipeline snapshot with accurate stage info
                snapshot_repo = PipelineSnapshotRepository(session)
                
                # Check if this job has already failed - don't overwrite failed status
                existing_snapshot = snapshot_repo.get_by_video_id(video_id)
                if existing_snapshot and existing_snapshot.overall_status == "failed":
                    # Job has already failed, only update progress metrics without changing status
                    snapshot_repo.update_bytes_metrics(
                        video_id=video_id,
                        uploaded_bytes=bytes_uploaded,
                    )
                    return
                
                # Store detailed stage in status field for visibility
                # Format: "upload:stage_name" to indicate upload sub-stage
                stage_detail = f"upload:{stage}" if stage != "uploading" else "upload"
                snapshot_repo.update_stage(
                    video_id=video_id,
                    stage=stage_detail,
                    status="active",
                    progress_percent=progress_percent,
                    stage_speed=upload_speed,
                )
                snapshot_repo.update_bytes_metrics(
                    video_id=video_id,
                    uploaded_bytes=bytes_uploaded,
                )
        except Exception as e:
            logger.debug(f"Failed to update UploadJob progress: {e}")
    
    async def _complete_upload_job(
        self,
        job_id: int,
        remote_cid: str,
        piece_cid: Optional[str] = None,
    ) -> None:
        """Mark UploadJob as completed.
        
        Args:
            job_id: Job ID
            remote_cid: Remote CID
            piece_cid: Piece CID (if available)
        """
        # Don't mark as completed if CID is empty - this indicates failure
        if not remote_cid:
            logger.warning(f"Cannot complete UploadJob {job_id}: empty remote_cid")
            return
            
        try:
            from haven_cli.database.connection import get_db_session
            from haven_cli.database.repositories import UploadJobRepository
            
            with get_db_session() as session:
                repo = UploadJobRepository(session)
                repo.complete_upload(job_id, remote_cid)
                logger.debug(f"Completed UploadJob {job_id}")
        except Exception as e:
            logger.warning(f"Failed to complete UploadJob: {e}")
    
    async def _fail_upload_job(self, job_id: int, error_message: str) -> None:
        """Mark UploadJob as failed.
        
        Args:
            job_id: Job ID
            error_message: Error description
        """
        try:
            from haven_cli.database.connection import get_db_session
            from haven_cli.database.models import UploadJob
            
            with get_db_session() as session:
                job = session.query(UploadJob).filter(UploadJob.id == job_id).first()
                if job:
                    job.status = "failed"
                    job.error_message = error_message
                    session.commit()
                logger.debug(f"Failed UploadJob {job_id}: {error_message}")
        except Exception as e:
            logger.warning(f"Failed to mark UploadJob as failed: {e}")
    
    async def _update_pipeline_snapshot(
        self,
        video_id: int,
        stage: str,
        progress_percent: float,
        status: str = "active",
        error: Optional[str] = None,
    ) -> None:
        """Update PipelineSnapshot for TUI dashboard.
        
        Args:
            video_id: Video ID
            stage: Current stage name
            progress_percent: Stage progress (0-100)
            status: Overall status
            error: Error message if failed
        """
        try:
            from haven_cli.database.connection import get_db_session
            from haven_cli.database.repositories import PipelineSnapshotRepository
            
            with get_db_session() as session:
                repo = PipelineSnapshotRepository(session)
                
                if status == "failed" and error:
                    repo.mark_error(video_id, stage, error)
                elif status == "completed":
                    repo.mark_completed(video_id)
                else:
                    repo.update_stage(
                        video_id=video_id,
                        stage=stage,
                        status=status,
                        progress_percent=progress_percent,
                    )
        except Exception as e:
            logger.debug(f"Failed to update PipelineSnapshot: {e}")
