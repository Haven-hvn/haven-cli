"""Tests for the upload pipeline step.

Tests the Filecoin upload step including:
- JS bridge integration with Synapse SDK
- Progress notification handling
- Error categorization and retry logic
- Database persistence
- Encrypted vs unencrypted file upload
"""

import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from haven_cli.pipeline.context import (
    EncryptionMetadata,
    PipelineContext,
    UploadResult,
)
from haven_cli.pipeline.results import ErrorCategory, StepError, StepResult
from haven_cli.pipeline.steps.upload_step import UploadStep

PIECE = "bafkzcibe2hzbcd4t6clvsb3mfrezyxl75gl3gzcsqi42dd27gktq4nk75rr62ciuaq"

FOC_UPLOAD_RESULT = {
    "cid": "bafybeigtest123",
    "pieceCid": PIECE,
    "complete": True,
    "copies": [{"dataSetId": "42", "providerId": "0x1111111111111111111111111111111111111111"}],
    "catalogOwner": "0xb24ca10fb6907a2d94b0dc5dbea6b5e379d19ffd",
    "txHash": "0xabcdef123456",
}


class TestUploadStepBasics:
    """Basic tests for UploadStep."""
    
    def test_step_name(self):
        """Test step name is correct."""
        step = UploadStep()
        assert step.name == "upload"
    
    def test_max_retries(self):
        """Test max retries is set correctly."""
        step = UploadStep()
        assert step.max_retries == 3
    
    def test_retry_delay(self):
        """Test retry delay is set correctly."""
        step = UploadStep()
        assert step.retry_delay_seconds == 5.0


class TestUploadStepConfig:
    """Tests for configuration loading."""
    
    def test_get_filecoin_config(self):
        """Test Filecoin configuration loading."""
        step = UploadStep(config={"data_set_id": 42})
        context = PipelineContext(
            source_path=Path("/tmp/test.mp4"),
            options={},
        )
        
        config = step._get_filecoin_config(context)
        
        assert config["data_set_id"] == 42
        assert config["wait_for_deal"] is False
    
    def test_get_filecoin_config_with_context_options(self):
        """Test Filecoin config with context options."""
        step = UploadStep(config={"data_set_id": 1})
        context = PipelineContext(
            source_path=Path("/tmp/test.mp4"),
            options={"dataset_id": 99},
        )
        
        config = step._get_filecoin_config(context)
        
        # Context option should override config
        assert config["data_set_id"] == 99
    
    def test_get_filecoin_config_wait_for_deal(self):
        """Test Filecoin config with wait_for_deal enabled."""
        step = UploadStep(config={"wait_for_deal": True})
        context = PipelineContext(
            source_path=Path("/tmp/test.mp4"),
            options={},
        )
        
        config = step._get_filecoin_config(context)

        assert config["wait_for_deal"] is True

    def test_get_filecoin_config_synapse_from_nested_pipeline(self):
        """Daemon passes HavenConfig.__dict__: synapse_* is nested."""
        from types import SimpleNamespace

        pipeline = SimpleNamespace(
            synapse_copies=15,
            synapse_min_copies=5,
            synapse_provider_ids=[],
            synapse_exclude_provider_ids=[7],
        )
        step = UploadStep(config={"pipeline": pipeline, "data_dir": "/tmp/x"})
        context = PipelineContext(source_path=Path("/tmp/test.mp4"), options={})

        config = step._get_filecoin_config(context)

        assert config["synapse_copies"] == 15
        assert config["synapse_min_copies"] == 5
        assert config["synapse_provider_ids"] == []
        assert config["synapse_exclude_provider_ids"] == [7]

    def test_get_filecoin_config_flat_synapse_wins_over_nested(self):
        from types import SimpleNamespace

        pipeline = SimpleNamespace(synapse_copies=15, synapse_min_copies=5)
        step = UploadStep(config={"pipeline": pipeline, "synapse_copies": 3})
        context = PipelineContext(source_path=Path("/tmp/test.mp4"), options={})

        config = step._get_filecoin_config(context)

        assert config["synapse_copies"] == 3


class TestUploadStepJSBridge:
    """Tests for JS bridge integration."""
    
    @pytest.mark.asyncio
    async def test_get_js_bridge(self):
        """Test getting JS bridge from manager."""
        step = UploadStep()
        
        mock_bridge = MagicMock()
        mock_bridge.is_ready = True
        
        with patch("haven_cli.pipeline.steps.upload_step.JSBridgeManager") as mock_mgr:
            mock_instance = MagicMock()
            mock_instance.get_bridge = AsyncMock(return_value=mock_bridge)
            mock_mgr.get_instance.return_value = mock_instance
            
            bridge = await step._get_js_bridge()
            
            assert bridge is mock_bridge
            mock_mgr.get_instance.assert_called_once()


class TestUploadStepUpload:
    """Tests for the upload process."""
    
    @pytest.mark.asyncio
    async def test_upload_to_filecoin_success(self, tmp_path):
        """Test successful upload to Filecoin."""
        step = UploadStep(config={"network_mode": "testnet"})
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")
        
        mock_js = AsyncMock(side_effect=[
            None,
            FOC_UPLOAD_RESULT,
            {"retrievable": True, "retrievalUrl": "https://example.com/piece"},
        ])
        
        config = {
            "data_set_id": 1,
            "wait_for_deal": False,
        }
        
        progress_calls = []
        
        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            progress_calls.append((stage, percent, bytes_uploaded, total_bytes))
        
        with patch.object(step, "_js_call_with_retry", mock_js):
            result = await step._upload_to_filecoin(
                str(video_file),
                config,
                None,
                on_progress,
            )
        
        assert result["root_cid"] == "bafybeigtest123"
        assert result["piece_cid"] == PIECE
        assert result["filecoin_data_set_id"] == "42"
        assert mock_js.call_count == 3
        assert mock_js.call_args_list[2][0][0] == "synapse.verifyPieceRetrieval"
        assert len(progress_calls) > 0
    
    @pytest.mark.asyncio
    async def test_upload_to_filecoin_with_encryption(self, tmp_path):
        """Test upload with encrypted file."""
        step = UploadStep(config={"network_mode": "testnet"})
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"original content")
        encrypted_file = tmp_path / "test.mp4.enc"
        encrypted_file.write_bytes(b"encrypted content")
        
        enc_result = {**FOC_UPLOAD_RESULT, "cid": "bafybeigencrypted", "txHash": "0xencrypthash"}
        mock_js = AsyncMock(side_effect=[None, enc_result, {"retrievable": True}])
        
        encryption_metadata = EncryptionMetadata(
            ciphertext=str(encrypted_file),
            iv="dGVzdGl2MTIzNDU2",
            gate={
                "chain": "BaseMainnet",
                "tokenAddress": "0x3C7d1aDdC0ED70e186a60224ab1c9f8c8969c108",
                "threshold": "1",
                "encryptedAesKey": "encKeyB64",
                "cid": "bafybeigencrypted",
            },
        )
        
        config = {"data_set_id": 1, "wait_for_deal": False}
        
        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            pass
        
        with patch.object(step, "_js_call_with_retry", mock_js):
            await step._upload_to_filecoin(
                str(video_file),
                config,
                encryption_metadata,
                on_progress,
            )
        
        upload_call = mock_js.call_args_list[1]
        assert upload_call[0][1]["filePath"] == str(encrypted_file)
        assert upload_call[0][1]["metadata"]["encrypted"] is True
    
    @pytest.mark.asyncio
    async def test_upload_to_filecoin_connection_failure(self, tmp_path):
        """Test handling of Synapse connection failure."""
        step = UploadStep(config={"network_mode": "testnet"})
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        mock_js = AsyncMock(side_effect=RuntimeError("Connection refused"))
        config = {"data_set_id": 1, "wait_for_deal": False}
        
        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            pass
        
        with patch.object(step, "_js_call_with_retry", mock_js):
            with pytest.raises(RuntimeError, match="Synapse connection failed"):
                await step._upload_to_filecoin(
                    str(video_file),
                    config,
                    None,
                    on_progress,
                )
    
    @pytest.mark.asyncio
    async def test_upload_to_filecoin_upload_failure(self, tmp_path):
        """Test handling of upload failure."""
        step = UploadStep(config={"network_mode": "testnet"})
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        mock_js = AsyncMock(side_effect=[None, RuntimeError("Upload failed")])
        config = {"data_set_id": 1, "wait_for_deal": False}
        
        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            pass
        
        with patch.object(step, "_js_call_with_retry", mock_js):
            with pytest.raises(RuntimeError, match="Upload to Filecoin failed"):
                await step._upload_to_filecoin(
                    str(video_file),
                    config,
                    None,
                    on_progress,
                )
    
    @pytest.mark.asyncio
    async def test_upload_to_filecoin_file_not_found(self, tmp_path):
        """Test handling of missing file."""
        step = UploadStep(config={"network_mode": "testnet"})
        config = {"data_set_id": 1, "wait_for_deal": False}
        
        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            pass
        
        with pytest.raises(FileNotFoundError, match="File to upload not found"):
            await step._upload_to_filecoin(
                "/nonexistent/path/video.mp4",
                config,
                None,
                on_progress,
            )
    
    @pytest.mark.asyncio
    async def test_upload_to_filecoin_wait_for_deal(self, tmp_path):
        """Test upload with wait_for_deal enabled."""
        step = UploadStep(config={"network_mode": "testnet"})
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        mock_js = AsyncMock(side_effect=[
            None,
            FOC_UPLOAD_RESULT,
            {"retrievable": True},
            {"status": "pending", "retrievable": False},
            {"status": "active", "retrievable": True},
        ])

        config = {"data_set_id": 1, "wait_for_deal": True}

        async def on_progress(stage: str, percent: int, bytes_uploaded: int = 0, total_bytes: int = 0) -> None:
            pass

        with patch.object(step, "_js_call_with_retry", mock_js):
            with patch("haven_cli.pipeline.steps.upload_step.asyncio.sleep", new_callable=AsyncMock):
                result = await step._upload_to_filecoin(
                    str(video_file),
                    config,
                    None,
                    on_progress,
                )

        assert result["root_cid"] == "bafybeigtest123"
        status_calls = [c for c in mock_js.call_args_list if c[0][0] == "synapse.getStatus"]
        assert len(status_calls) == 2


class TestUploadStepErrorCategorization:
    """Tests for error categorization."""
    
    def test_categorize_transient_errors(self):
        """Test categorization of transient errors."""
        step = UploadStep()
        
        transient_errors = [
            RuntimeError("Connection timeout"),
            RuntimeError("Network unreachable"),
            RuntimeError("Rate limit exceeded"),
            RuntimeError("Service unavailable: 503"),
            RuntimeError("Bad gateway: 502"),
            RuntimeError("Gateway timeout: 504"),
        ]
        
        for error in transient_errors:
            category = step._categorize_error(error)
            assert category == ErrorCategory.TRANSIENT, f"Expected TRANSIENT for: {error}"
    
    def test_categorize_permanent_errors(self):
        """Test categorization of permanent errors."""
        step = UploadStep()
        
        permanent_errors = [
            RuntimeError("Unauthorized: 401"),
            RuntimeError("Forbidden: 403"),
            RuntimeError("Not found: 404"),
            RuntimeError("Invalid API key"),
            RuntimeError("Bad request"),
            ValueError("Invalid value"),
            TypeError("Invalid type"),
        ]
        
        for error in permanent_errors:
            category = step._categorize_error(error)
            assert category == ErrorCategory.PERMANENT, f"Expected PERMANENT for: {error}"
    
    def test_categorize_unknown_errors(self):
        """Test categorization of unknown errors."""
        step = UploadStep()
        
        unknown_errors = [
            RuntimeError("Something went wrong"),
            Exception("Generic error"),
        ]
        
        for error in unknown_errors:
            category = step._categorize_error(error)
            assert category == ErrorCategory.UNKNOWN, f"Expected UNKNOWN for: {error}"


class TestUploadStepProcess:
    """Tests for the main process method."""
    
    @pytest.mark.asyncio
    async def test_process_success(self, tmp_path):
        """Test successful upload process."""
        step = UploadStep()
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        context = PipelineContext(
            source_path=video_file,
            options={},
        )
        
        mock_bridge = MagicMock()
        mock_bridge.on_notification = MagicMock(return_value=MagicMock())
        mock_js = AsyncMock(side_effect=[None, FOC_UPLOAD_RESULT, {"retrievable": True}])
        mock_config = MagicMock()
        
        with patch.object(step, '_get_js_bridge', return_value=mock_bridge):
            with patch.object(step, '_js_call_with_retry', mock_js):
                with patch("haven_cli.pipeline.steps.upload_step.get_config", return_value=mock_config):
                    with patch.object(step, '_update_database', new_callable=AsyncMock):
                        result = await step.process(context)
        
        assert result.success is True
        assert result.data["root_cid"] == "bafybeigtest123"
        assert result.data["piece_cid"] == "bafkzcibe2hzbcd4t6clvsb3mfrezyxl75gl3gzcsqi42dd27gktq4nk75rr62ciuaq"
        assert result.data["cid"] == "bafybeigtest123"  # Alias
        assert context.upload_result is not None
        assert context.upload_result.root_cid == "bafybeigtest123"
    
    @pytest.mark.asyncio
    async def test_process_encrypt_cid_failure_nonfatal_and_cid_persisted_first(self, tmp_path):
        """CID is persisted before Arkiv CID-encryption; its failure is non-fatal."""
        step = UploadStep()
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        context = PipelineContext(
            source_path=video_file,
            # CID encryption is opt-in; this test exercises the opted-in path
            options={"encrypt_cid_for_arkiv": True},
            encryption_metadata=EncryptionMetadata(gate={"chain": "BaseMainnet"}),
        )
        mock_bridge = MagicMock()
        mock_bridge.on_notification = MagicMock(return_value=MagicMock())
        manager = MagicMock()
        manager.attach_mock(AsyncMock(return_value={
            "root_cid": "bafybeigtest123", "piece_cid": PIECE,
            "replication_degraded": True,
            "range_capable_copy_count": 1, "target_copies": 3,
        }), "_upload_to_filecoin")
        manager.attach_mock(
            AsyncMock(side_effect=RuntimeError("encrypt boom")), "_encrypt_cid")
        manager.attach_mock(AsyncMock(), "_update_database")

        with patch.object(step, "_get_js_bridge", AsyncMock(return_value=mock_bridge)):
            with patch.object(step, "_upload_to_filecoin", manager._upload_to_filecoin):
                with patch.object(step, "_encrypt_cid", manager._encrypt_cid):
                    with patch.object(step, "_update_database", manager._update_database):
                        result = await step.process(context)

        assert result.success is True
        assert context.upload_result.root_cid == "bafybeigtest123"
        assert context.get_step_data("upload", "replication_degraded", None) is True
        calls = [c[0] for c in manager.mock_calls]
        assert calls.index("_update_database") < calls.index("_encrypt_cid")

    @pytest.mark.asyncio
    async def test_process_encrypt_cid_opted_in_via_nested_pipeline_config(self, tmp_path):
        """Flattened config nests the flag under "pipeline"; step must honor it.

        Regression: daemon config is ``{"pipeline": {"encrypt_cid_for_arkiv": True}}``
        and scheduler contexts omit the option, so a top-level-only lookup
        silently skipped CID encryption (no cid_gate on Arkiv).
        """
        step = UploadStep(config={"pipeline": {"encrypt_cid_for_arkiv": True}})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        context = PipelineContext(
            source_path=video_file,
            options={},
            encryption_metadata=EncryptionMetadata(gate={"chain": "BaseMainnet"}),
        )
        mock_bridge = MagicMock()
        mock_bridge.on_notification = MagicMock(return_value=MagicMock())
        manager = MagicMock()
        manager.attach_mock(AsyncMock(return_value={
            "root_cid": "bafybeigtest123", "piece_cid": PIECE,
        }), "_upload_to_filecoin")
        manager.attach_mock(
            AsyncMock(side_effect=RuntimeError("encrypt boom")), "_encrypt_cid")
        manager.attach_mock(AsyncMock(), "_update_database")

        with patch.object(step, "_get_js_bridge", AsyncMock(return_value=mock_bridge)):
            with patch.object(step, "_upload_to_filecoin", manager._upload_to_filecoin):
                with patch.object(step, "_encrypt_cid", manager._encrypt_cid):
                    with patch.object(step, "_update_database", manager._update_database):
                        result = await step.process(context)

        assert result.success is True
        manager._encrypt_cid.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_transient_error_retry(self, tmp_path):
        """Test retry on transient error."""
        step = UploadStep()
        step._retry_delay_seconds = 0.01
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        context = PipelineContext(
            source_path=video_file,
            options={},
        )
        
        mock_bridge = MagicMock()
        mock_bridge.on_notification = MagicMock(return_value=MagicMock())
        call_count = 0

        async def mock_js(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("Connection timeout")
            if call_count == 2:
                return None
            if call_count == 3:
                return FOC_UPLOAD_RESULT
            return {"retrievable": True}

        mock_config = MagicMock()

        with patch.object(step, '_get_js_bridge', return_value=mock_bridge):
            with patch.object(step, '_js_call_with_retry', mock_js):
                with patch("haven_cli.pipeline.steps.upload_step.asyncio.sleep", new_callable=AsyncMock):
                    with patch("haven_cli.pipeline.steps.upload_step.get_config", return_value=mock_config):
                        with patch.object(step, '_update_database', new_callable=AsyncMock):
                            result = await step.process(context)

        assert result.success is True
    
    @pytest.mark.asyncio
    async def test_process_permanent_error_no_retry(self, tmp_path):
        """Test no retry on permanent error."""
        step = UploadStep()
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        context = PipelineContext(
            source_path=video_file,
            options={},
        )
        
        mock_bridge = MagicMock()
        mock_bridge.on_notification = MagicMock(return_value=MagicMock())
        mock_js = AsyncMock(side_effect=RuntimeError("Unauthorized: 401"))
        mock_config = MagicMock()

        with patch.object(step, '_get_js_bridge', return_value=mock_bridge):
            with patch.object(step, '_js_call_with_retry', mock_js):
                with patch("haven_cli.pipeline.steps.upload_step.get_config", return_value=mock_config):
                    result = await step.process(context)

        assert result.success is False
        assert result.failed is True
        assert result.error is not None
        assert result.error.code == "UPLOAD_ERROR"
        assert mock_js.call_count == 1


class TestUploadStepDatabase:
    """Tests for database persistence."""
    
    @pytest.mark.asyncio
    async def test_update_database(self):
        """Test updating database with upload result."""
        step = UploadStep()
        
        result = UploadResult(
            video_path="/tmp/test.mp4",
            root_cid="bafybeigtest123",
            piece_cid="bafkzcibe2hzbcd4t6clvsb3mfrezyxl75gl3gzcsqi42dd27gktq4nk75rr62ciuaq",
            transaction_hash="0xhash",
        )
        
        mock_video = MagicMock()
        mock_video.id = 42
        
        mock_repo = MagicMock()
        mock_repo.get_by_source_path.return_value = mock_video
        
        mock_session_context = MagicMock()
        mock_session_context.__enter__ = MagicMock(return_value=mock_session_context)
        mock_session_context.__exit__ = MagicMock(return_value=None)
        
        with patch("haven_cli.pipeline.steps.upload_step.get_db_session") as mock_get_session:
            mock_get_session.return_value = mock_session_context
            
            with patch("haven_cli.pipeline.steps.upload_step.VideoRepository") as mock_repo_class:
                mock_repo_class.return_value = mock_repo
                
                await step._update_database("/tmp/test.mp4", result)
        
        mock_repo.get_by_source_path.assert_called_once_with("/tmp/test.mp4")
        mock_repo.update.assert_called_once()
        
        # Check the update call
        call_args = mock_repo.update.call_args
        assert call_args[0][0] is mock_video
        assert call_args[1]["cid"] == "bafybeigtest123"
        assert call_args[1]["piece_cid"] == "bafkzcibe2hzbcd4t6clvsb3mfrezyxl75gl3gzcsqi42dd27gktq4nk75rr62ciuaq"
    
    @pytest.mark.asyncio
    async def test_update_database_video_not_found(self):
        """Test updating database when video doesn't exist."""
        step = UploadStep()
        
        result = UploadResult(
            video_path="/tmp/nonexistent.mp4",
            root_cid="bafybeigtest123",
        )
        
        mock_repo = MagicMock()
        mock_repo.get_by_source_path.return_value = None
        
        mock_session_context = MagicMock()
        mock_session_context.__enter__ = MagicMock(return_value=mock_session_context)
        mock_session_context.__exit__ = MagicMock(return_value=None)
        
        with patch("haven_cli.pipeline.steps.upload_step.get_db_session") as mock_get_session:
            mock_get_session.return_value = mock_session_context
            with patch("haven_cli.pipeline.steps.upload_step.VideoRepository") as mock_repo_class:
                mock_repo_class.return_value = mock_repo
                
                # Should not raise, just log warning
                await step._update_database("/tmp/nonexistent.mp4", result)
        
        mock_repo.update.assert_not_called()
    
    @pytest.mark.asyncio
    async def test_update_database_error(self):
        """Test handling of database error during update."""
        step = UploadStep()
        
        result = UploadResult(
            video_path="/tmp/test.mp4",
            root_cid="bafybeigtest123",
        )
        
        with patch("haven_cli.pipeline.steps.upload_step.get_db_session") as mock_get_session:
            mock_session_context = MagicMock()
            mock_session_context.__enter__ = MagicMock(side_effect=Exception("DB connection failed"))
            mock_session_context.__exit__ = MagicMock(return_value=None)
            mock_get_session.return_value = mock_session_context
            
            # Should not raise, just log error
            await step._update_database("/tmp/test.mp4", result)


class TestUploadStepProgress:
    """Tests for progress notification handling."""
    
    @pytest.mark.asyncio
    async def test_progress_notification_handler(self, tmp_path):
        """Test progress notification handler is registered and called."""
        step = UploadStep()
        
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test content")
        
        mock_bridge = MagicMock()
        mock_js = AsyncMock(side_effect=[
            None,
            FOC_UPLOAD_RESULT,
            {"retrievable": True, "retrievalUrl": "https://example.com/piece"},
        ])

        # Track notification handler registration
        notification_handler = None
        unregister_mock = MagicMock()

        def mock_on_notification(method, handler):
            nonlocal notification_handler
            if method == "synapse.uploadProgress":
                notification_handler = handler
            return unregister_mock

        mock_bridge.on_notification = mock_on_notification

        mock_config = MagicMock()

        context = PipelineContext(
            source_path=video_file,
            options={},
        )

        # Mock _emit_event to capture progress events
        emitted_events = []

        async def mock_emit_event(event_type, ctx, data):
            emitted_events.append((event_type, data))

        with patch.object(step, '_get_js_bridge', return_value=mock_bridge):
            with patch.object(step, '_js_call_with_retry', mock_js):
                with patch("haven_cli.pipeline.steps.upload_step.get_config", return_value=mock_config):
                    with patch.object(step, '_update_database', new_callable=AsyncMock):
                        with patch.object(step, '_emit_event', mock_emit_event):
                            result = await step.process(context)
        
        # Simulate a progress notification from the bridge
        if notification_handler:
            notification_handler({"percentage": 50, "stage": "uploading"})
        
        # Verify unregister was called (cleanup)
        unregister_mock.assert_called_once()
        
        assert result.success is True


class TestHighReplicationTopUp:
    @pytest.mark.asyncio
    async def test_top_up_reaches_target_with_explicit_providers(self, tmp_path):
        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")
        upload_provider_calls = []

        async def fake_js(method, params=None, **kwargs):
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [
                    {"providerId": "1", "reachable": True},
                    {"providerId": "2", "reachable": True},
                    {"providerId": "3", "reachable": False},
                    {"providerId": "4", "reachable": True},
                ]}
            if method == "synapse.upload":
                upload_provider_calls.append(list(params.get("providerIds") or []))
                if params.get("onProgress"):
                    return {**FOC_UPLOAD_RESULT, "copies": [
                        {"providerId": "1", "dataSetId": "42", "rangeCapable": True}]}
                pid = params["providerIds"][0]
                return {**FOC_UPLOAD_RESULT, "copies": [
                    {"providerId": str(pid), "dataSetId": str(100 + pid),
                     "rangeCapable": True}]}
            if method == "synapse.verifyPieceRetrieval":
                return {"retrievable": True}
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 2, "synapse_min_copies": 1,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            # Single initial call: this test covers the top-up loop;
            # batched initial calls commit the over-provisioned picks
            # up front and overshoot the exact copy count.
            "synapse_upload_batches": 1,
            "reputation_db_path": str(tmp_path / "reputation.db"),
        }

        async def on_progress(stage, percent, bytes_uploaded=0, total_bytes=0):
            return None

        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            result = await step._upload_to_filecoin(
                str(video_file), config, None, on_progress)

        assert result["target_copies"] == 2
        assert result["range_capable_copy_count"] == 2
        assert result["committed_copies"] == 2
        assert result["replication_degraded"] is False
        # Initial call used explicit providers; unreachable 3 never tried.
        assert upload_provider_calls[0]
        assert all(3 not in call for call in upload_provider_calls)

    @pytest.mark.asyncio
    async def test_jwt_batch_fails_other_batch_commits(self, tmp_path):
        """One batch's primary rejects with a JWT (non-public SP): the
        other disjoint batch still commits and the run succeeds degraded."""
        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")
        initial_calls = []

        async def fake_js(method, params=None, **kwargs):
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [
                    {"providerId": "1", "reachable": True,
                     "serviceUrl": "https://piri-1.staging.example.com"},
                    {"providerId": "2", "reachable": True,
                     "serviceUrl": "https://sp2.example.com"},
                ]}
            if method == "synapse.upload":
                pids = list(params.get("providerIds") or [])
                if params.get("onProgress"):
                    initial_calls.append(params)
                    # Wrapper-side batching: provider 1's batch died on a
                    # JWT (non-public), provider 2's batch committed.
                    return {**FOC_UPLOAD_RESULT, "copies": [
                        {"providerId": "2", "dataSetId": "102",
                         "rangeCapable": True}],
                        "failedProviders": ["1"],
                        "nonPublicProviders": ["1"]}
                pid = pids[0]
                return {**FOC_UPLOAD_RESULT, "copies": [
                    {"providerId": str(pid), "dataSetId": str(100 + pid),
                     "rangeCapable": True}]}
            if method == "synapse.verifyPieceRetrieval":
                return {"retrievable": True}
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 2, "synapse_min_copies": 1,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            "synapse_upload_batches": 2,
            "reputation_db_path": str(tmp_path / "reputation.db"),
        }

        async def on_progress(stage, percent, bytes_uploaded=0, total_bytes=0):
            return None

        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            result = await step._upload_to_filecoin(
                str(video_file), config, None, on_progress)

        assert result["committed_copies"] == 1
        assert result["replication_degraded"] is True
        # One initial RPC; batching is delegated to the wrapper, which
        # splits providerIds into disjoint groups over one CAR.
        assert len(initial_calls) == 1
        assert initial_calls[0].get("parallelBatches") == 2
        # Provider 1's staging URL already filtered it from the picks.
        assert initial_calls[0].get("providerIds") == [2]

    @pytest.mark.asyncio
    async def test_below_min_copies_fails_upload(self, tmp_path):
        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")

        async def fake_js(method, params=None, **kwargs):
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [{"providerId": "1", "reachable": True}]}
            if method == "synapse.upload":
                return {**FOC_UPLOAD_RESULT, "complete": True, "copies": []}
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 3, "synapse_min_copies": 2,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            "reputation_db_path": str(tmp_path / "reputation.db"),
        }

        async def on_progress(stage, percent, bytes_uploaded=0, total_bytes=0):
            return None

        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            with pytest.raises(RuntimeError, match="synapse_min_copies"):
                await step._upload_to_filecoin(
                    str(video_file), config, None, on_progress)

    @pytest.mark.asyncio
    async def test_below_min_copies_with_one_commit_succeeds_degraded(self, tmp_path):
        """1 committed copy below synapse_min_copies=2: degraded, not failed."""
        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")

        async def fake_js(method, params=None, **kwargs):
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [{"providerId": "1", "reachable": True}]}
            if method == "synapse.upload":
                return {**FOC_UPLOAD_RESULT, "complete": True, "copies": [
                    {"providerId": "1", "dataSetId": "42", "rangeCapable": True}]}
            if method == "synapse.verifyPieceRetrieval":
                return {"retrievable": True}
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 3, "synapse_min_copies": 2,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            "reputation_db_path": str(tmp_path / "reputation.db"),
        }

        async def on_progress(stage, percent, bytes_uploaded=0, total_bytes=0):
            return None

        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            result = await step._upload_to_filecoin(
                str(video_file), config, None, on_progress)

        assert result["committed_copies"] == 1
        assert result["replication_degraded"] is True
        assert result["root_cid"] == FOC_UPLOAD_RESULT["cid"]

    @pytest.mark.asyncio
    async def test_initial_failed_providers_recorded_and_quarantined(self, tmp_path):
        """Providers that did not commit in the initial round are recorded.

        Regression: the initial upload's ``failedProviders`` used to be
        dropped, so a run that landed on 401/404 SPs never taught reputation
        anything and every subsequent run re-picked the same dead providers.
        """
        from haven_cli.services.reputation import ReputationStore

        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")
        db = tmp_path / "reputation.db"

        async def fake_js(method, params=None, **kwargs):
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [
                    {"providerId": "1", "reachable": True},
                    {"providerId": "2", "reachable": True},
                    {"providerId": "3", "reachable": True},
                    {"providerId": "4", "reachable": True},
                ]}
            if method == "synapse.upload":
                if params.get("onProgress"):
                    # Initial round: only provider 1 committed; 2 and 3 did not.
                    return {**FOC_UPLOAD_RESULT, "copies": [
                        {"providerId": "1", "dataSetId": "42", "rangeCapable": True}],
                        "failedProviders": ["2", "3"]}
                pid = params["providerIds"][0]
                return {**FOC_UPLOAD_RESULT, "copies": [
                    {"providerId": str(pid), "dataSetId": str(100 + pid),
                     "rangeCapable": True}]}
            if method == "synapse.verifyPieceRetrieval":
                return {"retrievable": True}
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 3, "synapse_min_copies": 1,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            "reputation_db_path": str(db),
        }

        async def on_progress(stage, percent, bytes_uploaded=0, total_bytes=0):
            return None

        config["synapse_upload_batches"] = 1  # single-call shape under test
        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            result = await step._upload_to_filecoin(str(video_file), config, None, on_progress)

        # Surfacing: initial failures surface in the result even though
        # the top-up round itself had no failures (not degraded).
        assert result["failed_providers"] == ["2", "3"]
        assert result["replication_degraded"] is False

        store = ReputationStore(db)
        try:
            # Initial non-committers were recorded (known, with failures);
            # quarantine depends on whether the top-up retry also missed
            # (2 consecutive strikes), so it is not asserted here.
            for pid in (2, 3):
                assert store.score(pid).known
            # Provider 1 committed -> success, not quarantined.
            assert not store.is_quarantined(1)
        finally:
            store.close()

    @pytest.mark.asyncio
    async def test_failed_providers_surface_initial_then_topup(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Distinct initial + top-up failures both surface, initial first.

        The registry holds only providers 1 (initial committer) and 4
        (the sole top-up candidate, which never commits), so the top-up
        failure is deterministic. The degraded warning must carry the
        same combined list (initial "2" then top-up 4).
        """
        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")

        async def fake_js(
            method: str, params: dict | None = None, **kwargs: object,
        ) -> dict | None:
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [
                    {"providerId": "1", "reachable": True},
                    {"providerId": "4", "reachable": True},
                ]}
            if method == "synapse.upload":
                if params.get("onProgress"):
                    return {**FOC_UPLOAD_RESULT, "copies": [
                        {"providerId": "1", "dataSetId": "42", "rangeCapable": True}],
                        "failedProviders": ["2"]}
                return {**FOC_UPLOAD_RESULT, "copies": []}
            if method == "synapse.verifyPieceRetrieval":
                return {"retrievable": True}
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 2, "synapse_min_copies": 1,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            "reputation_db_path": str(tmp_path / "reputation.db"),
        }

        async def on_progress(
            stage: str, percent: float, bytes_uploaded: int = 0,
            total_bytes: int = 0,
        ) -> None:
            return None

        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            result = await step._upload_to_filecoin(
                str(video_file), config, None, on_progress)

        assert result["failed_providers"] == ["2", "4"]
        assert result["replication_degraded"] is True
        assert "Replication degraded:" in caplog.text
        assert "failedProviders=['2', 4]" in caplog.text

    @pytest.mark.asyncio
    async def test_failed_providers_overlap_initial_and_topup_deduped(
        self, tmp_path: Path,
    ) -> None:
        """Same provider in both rounds surfaces once (str/int forms).

        Initial round reports provider 4 as the string "4"; the top-up
        round reports its failures as ints (4). The combined list must
        contain one entry, not ["4", 4].

        _record_failed_providers is stubbed out: recording the initial
        failure would push provider 4 toward quarantine before it could
        collect two top-up strikes, masking the overlap. This test
        isolates surfacing/dedup at the merged site.
        """
        from haven_cli.services.reputation import ReputationStore

        step = UploadStep(config={"network_mode": "testnet"})
        store = ReputationStore(tmp_path / "reputation.db")

        async def fake_js(
            method: str, params: dict | None = None, **kwargs: object,
        ) -> dict | None:
            assert method == "synapse.upload"
            return {"copies": []}

        initial_result = {
            **FOC_UPLOAD_RESULT,
            "copies": [
                {"providerId": "1", "dataSetId": "42", "rangeCapable": True}],
            "failedProviders": ["4"],
        }
        try:
            with patch.object(
                    step, "_record_failed_providers",
                    AsyncMock(return_value=None)), patch.object(
                    step, "_probe_piece_providers",
                    AsyncMock(return_value={})), patch.object(
                    step, "_js_call_with_retry",
                    AsyncMock(side_effect=fake_js)):
                merged = await step._top_up_to_target(
                    result=initial_result, file_to_upload="test.mp4",
                    upload_metadata={}, target_copies=2, min_copies=1,
                    candidates=[1, 4], exclude_ids=set(), store=store)
        finally:
            store.close()

        assert merged["failedProviders"] == ["4"]
        assert isinstance(merged["failedProviders"][0], str)
        assert merged["degraded"] is True

    @pytest.mark.asyncio
    async def test_upload_failure_records_tried_providers(self, tmp_path):
        """A failed initial upload still records the providers it tried.

        When the whole batch fails (e.g. zero copies / IPNI never confirms),
        there is no ``result`` to read ``failedProviders`` from, so the picked
        providers are recorded as failures. Otherwise a permanently failing
        run would loop forever with an empty reputation table.
        """
        from haven_cli.services.reputation import ReputationStore

        step = UploadStep(config={"network_mode": "testnet"})
        video_file = tmp_path / "test.mp4"
        video_file.write_bytes(b"test video content")
        db = tmp_path / "reputation.db"

        async def fake_js(method, params=None, **kwargs):
            if method == "synapse.connect":
                return None
            if method == "synapse.listProviders":
                return {"providers": [
                    {"providerId": "2", "reachable": True},
                    {"providerId": "3", "reachable": True},
                ]}
            if method == "synapse.upload":
                raise RuntimeError("Upload failed: zero copies")
            raise AssertionError(f"unexpected method {method}")

        config = {
            "data_set_id": 1, "wait_for_deal": False,
            "synapse_copies": 15, "synapse_min_copies": 5,
            "synapse_provider_ids": [], "synapse_exclude_provider_ids": [],
            "reputation_db_path": str(db),
        }

        async def on_progress(stage, percent, bytes_uploaded=0, total_bytes=0):
            return None

        with patch.object(step, "_js_call_with_retry", AsyncMock(side_effect=fake_js)):
            with pytest.raises(RuntimeError, match="Upload to Filecoin failed"):
                await step._upload_to_filecoin(str(video_file), config, None, on_progress)

        store = ReputationStore(db)
        try:
            assert not store.is_quarantined(2)  # first unverified miss
            assert not store.is_quarantined(3)
        finally:
            store.close()
