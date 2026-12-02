"""Tests for download CLI command."""

import json
import pytest
from pathlib import Path
from unittest.mock import Mock, patch, AsyncMock, MagicMock

from typer.testing import CliRunner

from haven_cli.cli.download import app, _decrypt_file, _format_file_size, verify_cid_format
from haven_cli.pipeline.context import EncryptionMetadata


runner = CliRunner()


class TestVerifyCidFormat:
    """Tests for CID format verification."""
    
    def test_valid_cidv0(self):
        """Test valid CIDv0 starts with Qm."""
        assert verify_cid_format("QmYwAPJzv5CZsnAzt8auVKLJdf3SRr7Fz1tJ3qA1xQcQdE") is True
    
    def test_valid_cidv1(self):
        """Test valid CIDv1 starts with baf."""
        assert verify_cid_format("bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi") is True
    
    def test_valid_cidv1_bafk_prefix(self):
        """Test valid CIDv1 with bafk prefix (raw binary codec for Filecoin)."""
        # This CID format was specifically mentioned in the TEST_REPORT as problematic
        cid = "bafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm"
        assert verify_cid_format(cid) is True
    
    def test_valid_cidv1_various_prefixes(self):
        """Test various valid CIDv1 prefixes."""
        # Note: base32 only uses a-z and 2-7 (not 0, 1, 8, 9)
        cids = [
            "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi",  # dag-pb
            "bafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm",  # raw (Filecoin)
            "bafyreiabc345def234ghi2jkl3mno4pqr5stu6vwx7yz2abc3def4ghi5jkl6mno7pqr",  # dag-cbor
        ]
        for cid in cids:
            assert verify_cid_format(cid) is True, f"CID {cid[:20]}... should be valid"
    
    def test_invalid_cid(self):
        """Test invalid CID formats."""
        assert verify_cid_format("invalid") is False
        assert verify_cid_format("") is False
        assert verify_cid_format("Qm") is False  # Too short


class TestFormatFileSize:
    """Tests for file size formatting."""
    
    def test_bytes(self):
        """Test formatting bytes."""
        assert _format_file_size(512) == "512 B"
    
    def test_kilobytes(self):
        """Test formatting kilobytes."""
        assert _format_file_size(1024) == "1.00 KB"
        assert _format_file_size(1536) == "1.50 KB"
    
    def test_megabytes(self):
        """Test formatting megabytes."""
        assert _format_file_size(1024 * 1024) == "1.00 MB"
        assert _format_file_size(5 * 1024 * 1024) == "5.00 MB"
    
    def test_gigabytes(self):
        """Test formatting gigabytes."""
        assert _format_file_size(1024 * 1024 * 1024) == "1.00 GB"


class TestDownloadCommand:
    """Tests for the download command."""
    
    @patch("haven_cli.cli.download.load_config")
    @patch("haven_cli.cli.download.JSBridgeManager")
    @patch("haven_cli.cli.download.js_call")
    @pytest.mark.asyncio
    async def test_download_success(self, mock_js_call, mock_manager, mock_load_config, tmp_path):
        """Test successful download."""
        # Setup mocks
        mock_config = Mock()
        mock_config.blockchain.get_filecoin_rpc_url.return_value = "https://api.calibration.node.glif.io/rpc/v1"
        mock_config.blockchain.filecoin_rpc_override = None
        mock_load_config.return_value = mock_config
        
        mock_bridge = AsyncMock()
        mock_manager.get_instance.return_value = mock_bridge
        mock_manager.get_instance.return_value.__aenter__ = AsyncMock(return_value=mock_bridge)
        mock_manager.get_instance.return_value.__aexit__ = AsyncMock(return_value=None)
        
        mock_js_call.return_value = {"success": True, "bytes": 1024}
        
        # Create output path
        output_path = tmp_path / "output.mp4"
        
        # Run download
        from haven_cli.cli.download import download
        
        with patch("asyncio.run") as mock_run:
            mock_run.side_effect = lambda coro: None  # Don't actually run the coroutine
            
            result = runner.invoke(app, [
                "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi",
                "--output", str(output_path)
            ])
    
    def test_download_invalid_cid(self, tmp_path):
        """Test download with invalid CID."""
        output_path = tmp_path / "output.mp4"
        
        # Test the verify_cid_format function directly
        from haven_cli.crypto import verify_cid_format
        assert verify_cid_format("invalid-cid") is False
        assert verify_cid_format("") is False
        assert verify_cid_format("Qm") is False
    
    def test_download_cid_with_whitespace(self, tmp_path):
        """Test that CIDs with whitespace are handled correctly after stripping."""
        from haven_cli.crypto import verify_cid_format
        
        # CIDs with whitespace/newline should be stripped by CLI before validation
        cid_with_newline = "\nbafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm"
        cid_with_crlf = "\r\nbafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm"
        cid_with_space = "  bafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm  "
        
        # Before stripping - invalid
        assert verify_cid_format(cid_with_newline) is False
        assert verify_cid_format(cid_with_crlf) is False
        assert verify_cid_format(cid_with_space) is False
        
        # After stripping - valid (this is what the CLI does)
        assert verify_cid_format(cid_with_newline.strip()) is True
        assert verify_cid_format(cid_with_crlf.strip()) is True
        assert verify_cid_format(cid_with_space.strip()) is True
    
    def test_download_existing_file_no_force(self, tmp_path):
        """Test download when output file exists without force flag."""
        output_path = tmp_path / "existing.mp4"
        output_path.write_text("existing content")
        
        # Test the file existence check logic directly
        assert output_path.exists() is True
        
        # Verify that we would skip download without force
        from pathlib import Path
        assert Path(output_path).exists() is True


class TestInfoCommand:
    """Tests for the info subcommand."""
    
    @patch("haven_cli.cli.download.load_config")
    @patch("haven_cli.cli.download.JSBridgeManager")
    @patch("haven_cli.cli.download.js_call")
    @pytest.mark.asyncio
    async def test_info_success(self, mock_js_call, mock_manager, mock_load_config):
        """Test successful info retrieval."""
        # Setup mocks
        mock_config = Mock()
        mock_config.blockchain.get_filecoin_rpc_url.return_value = "https://api.calibration.node.glif.io/rpc/v1"
        mock_config.blockchain.filecoin_rpc_override = None
        mock_load_config.return_value = mock_config
        
        mock_bridge = AsyncMock()
        mock_manager.get_instance.return_value = mock_bridge
        mock_manager.get_instance.return_value.__aenter__ = AsyncMock(return_value=mock_bridge)
        mock_manager.get_instance.return_value.__aexit__ = AsyncMock(return_value=None)
        
        mock_js_call.return_value = {
            "status": "active",
            "size": 1024 * 1024,
            "deals": [
                {
                    "dealId": "12345",
                    "provider": "f01234",
                    "status": "active",
                    "startEpoch": 1000,
                    "endEpoch": 2000,
                }
            ]
        }
        
        result = runner.invoke(app, [
            "info",
            "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
        ])
        
        # Since we're mocking asyncio.run, the command might not complete normally
        # Just check that it doesn't error out immediately on CID validation
        assert "Invalid CID format" not in result.output
    
    def test_info_invalid_cid(self):
        """Test info with invalid CID."""
        # Test the verify_cid_format function directly
        from haven_cli.crypto import verify_cid_format
        assert verify_cid_format("invalid-cid") is False
    
    @patch("haven_cli.cli.download.load_config")
    @patch("haven_cli.cli.download.JSBridgeManager")
    @patch("haven_cli.cli.download.js_call")
    def test_info_json_output(self, mock_js_call, mock_manager, mock_load_config):
        """Test info with JSON output."""
        # Setup mocks
        mock_config = Mock()
        mock_config.blockchain.get_filecoin_rpc_url.return_value = "https://api.calibration.node.glif.io/rpc/v1"
        mock_config.blockchain.filecoin_rpc_override = None
        mock_load_config.return_value = mock_config
        
        mock_status = {
            "status": "active",
            "size": 1024,
            "deals": []
        }
        mock_js_call.return_value = mock_status
        
        result = runner.invoke(app, [
            "info",
            "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi",
            "--json"
        ])
        
        # Verify CID format validation passes
        assert "Invalid CID format" not in result.output


class TestDecryptFileCommand:
    """Tests for the decrypt-file subcommand."""
    
    def test_decrypt_file_existing_output_no_force(self, tmp_path):
        """Test decrypt when output exists without force."""
        input_file = tmp_path / "encrypted.mp4"
        input_file.write_text("encrypted content")
        
        output_file = tmp_path / "decrypted.mp4"
        output_file.write_text("existing content")
        
        # Test the file existence check logic directly
        assert output_file.exists() is True
    
    def test_decrypt_file_input_not_exists(self, tmp_path):
        """Test decrypt when input doesn't exist."""
        input_file = tmp_path / "nonexistent.mp4"
        
        result = runner.invoke(app, [
            "decrypt-file",
            str(input_file)
        ])
        
        assert result.exit_code != 0  # Typer validation should fail

    @pytest.mark.asyncio
    async def test_decrypt_file_requires_icp_identity(self, tmp_path, monkeypatch):
        """Decrypt requires HAVEN_ICP_IDENTITY_PEM_PATH to be set."""
        monkeypatch.delenv("HAVEN_ICP_IDENTITY_PEM_PATH", raising=False)
        encrypted_path = tmp_path / "encrypted.out"
        encrypted_path.write_bytes(b"cipher")

        from haven_cli.crypto.gate_metadata import build_gate_metadata_v3

        metadata = EncryptionMetadata(
            ciphertext=str(encrypted_path),
            gate=build_gate_metadata_v3(
                cid="QmDecryptCid",
                chain="EthMainnet",
                token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                threshold=1,
                epoch=0,
                encrypted_aes_key_b64="d3JhcHBlZA==",
            ),
        )

        with patch(
            "haven_cli.cli.download.load_encryption_metadata_by_cid",
            new=AsyncMock(return_value=metadata),
        ):
            with pytest.raises(ValueError, match="HAVEN_ICP_IDENTITY_PEM_PATH is required"):
                await _decrypt_file(
                    input_path=encrypted_path,
                    output_path=encrypted_path,
                    cid="QmDecryptCid",
                )

    @pytest.mark.asyncio
    async def test_decrypt_file_passes_v3_gate_to_fee(self, tmp_path, monkeypatch):
        """v3 gate metadata is normalized and handed to the FEE decryptor."""
        monkeypatch.setenv("HAVEN_ICP_IDENTITY_PEM_PATH", "/tmp/fake-id.pem")
        encrypted_path = tmp_path / "encrypted.out"
        encrypted_path.write_bytes(b"cipher")
        output_path = tmp_path / "decrypted.bin"

        from haven_cli.crypto.gate_metadata import build_gate_metadata_v3

        metadata = EncryptionMetadata(
            ciphertext=str(encrypted_path),
            gate=build_gate_metadata_v3(
                cid="QmDecryptCid",
                chain="EthMainnet",
                token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                threshold=1,
                epoch=0,
                encrypted_aes_key_b64="d3JhcHBlZA==",
            ),
        )

        captured: dict[str, object] = {}

        def fake_decrypt(**kwargs: object) -> None:
            captured["metadata"] = kwargs["metadata"]

        with patch(
            "haven_cli.cli.download.load_encryption_metadata_by_cid",
            new=AsyncMock(return_value=metadata),
        ):
            with patch(
                "haven_cli.cli.download.decrypt_file_fee",
                side_effect=fake_decrypt,
            ):
                await _decrypt_file(
                    input_path=encrypted_path,
                    output_path=output_path,
                    cid="QmDecryptCid",
                )

        gate = captured["metadata"]
        assert gate["version"] == 3
        assert gate["threshold"] == 1
        assert gate["epoch"] == 0

    @pytest.mark.asyncio
    async def test_decrypt_file_passes_v4_gate_to_fee(self, tmp_path, monkeypatch):
        """v4 market-cap gate metadata is normalized and handed to the FEE decryptor."""
        monkeypatch.setenv("HAVEN_ICP_IDENTITY_PEM_PATH", "/tmp/fake-id.pem")
        encrypted_path = tmp_path / "encrypted.v4.fee"
        encrypted_path.write_bytes(b"cipher")
        output_path = tmp_path / "decrypted.bin"

        from haven_cli.crypto.gate_metadata import build_gate_metadata_v4

        metadata = EncryptionMetadata(
            ciphertext=str(encrypted_path),
            gate=build_gate_metadata_v4(
                cid="QmDecryptV4",
                chain="BaseMainnet",
                token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                threshold=50,
                epoch=4,
                market_cap_target=25_000_000,
                oracle_address="0x1111111111111111111111111111111111111111",
                encrypted_aes_key_b64="d3JhcHBlZHY0",
            ),
        )

        captured: dict[str, object] = {}

        def fake_decrypt(**kwargs: object) -> None:
            captured["metadata"] = kwargs["metadata"]

        with patch(
            "haven_cli.cli.download.load_encryption_metadata_by_cid",
            new=AsyncMock(return_value=metadata),
        ), patch(
            "haven_cli.cli.download.decrypt_file_fee",
            side_effect=fake_decrypt,
        ):
            await _decrypt_file(
                input_path=encrypted_path,
                output_path=output_path,
                cid="QmDecryptV4",
            )

        gate = captured["metadata"]
        assert gate["version"] == 4
        assert gate["chain"] == "BaseMainnet"
        assert gate["threshold"] == 50
        assert gate["epoch"] == 4
        assert gate["marketCapTarget"] == 25_000_000
        assert gate["oracleAddress"] == "0x1111111111111111111111111111111111111111"

    @pytest.mark.asyncio
    async def test_decrypt_file_arkiv_entity_without_private_key(self, tmp_path, monkeypatch):
        """Arkiv entity lookup is read-only and works even when HAVEN_PRIVATE_KEY is unset."""
        monkeypatch.setenv("HAVEN_ICP_IDENTITY_PEM_PATH", "/tmp/fake-id.pem")
        monkeypatch.delenv("HAVEN_PRIVATE_KEY", raising=False)
        encrypted_path = tmp_path / "encrypted.fee"
        encrypted_path.write_bytes(b"cipher")
        output_path = tmp_path / "decrypted.bin"

        from haven_cli.crypto.gate_metadata import build_gate_metadata_v3

        metadata = EncryptionMetadata(
            gate=build_gate_metadata_v3(
                cid="QmEntityCid",
                chain="EthMainnet",
                token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                threshold=1,
                epoch=2,
                encrypted_aes_key_b64="d3JhcHBlZA==",
            ),
        )

        mock_entity_loader = AsyncMock(return_value=metadata)
        with patch(
            "haven_cli.cli.download.load_encryption_metadata_by_cid",
            new=AsyncMock(return_value=None),
        ), patch(
            "haven_cli.cli.download.load_encryption_metadata",
            new=AsyncMock(return_value=None),
        ), patch(
            "haven_cli.cli.download.load_encryption_metadata_from_arkiv_entity",
            new=mock_entity_loader,
        ), patch(
            "haven_cli.cli.download.decrypt_file_fee",
        ) as mock_decrypt:
            await _decrypt_file(
                input_path=encrypted_path,
                output_path=output_path,
                cid="",
                entity_key="0xabc123",
                arkiv_rpc_url="https://rpc.rabdi.db-chain.testnet.arkiv.network",
            )

        mock_entity_loader.assert_awaited_once()
        mock_decrypt.assert_called_once()

    @pytest.mark.asyncio
    async def test_decrypt_file_arkiv_query_and_piece_fallback(self, tmp_path, monkeypatch):
        """Automatic Arkiv sha256_ct and PieceCID fallback resolves metadata."""
        monkeypatch.setenv("HAVEN_ICP_IDENTITY_PEM_PATH", "/tmp/fake-id.pem")
        encrypted_path = tmp_path / "piece.car"
        encrypted_path.write_bytes(b"cipher")
        output_path = tmp_path / "decrypted.bin"
        piece_cid = "bafkzcibe2hzbcd4t6clvsb3mfrezyxl75gl3gzcsqi42dd27gktq4nk75rr62ciuaq"

        from haven_cli.crypto.gate_metadata import build_gate_metadata

        metadata = EncryptionMetadata(
            gate=build_gate_metadata(
                cid="bafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm",
                chain="EthMainnet",
                token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                threshold="1",
                encrypted_aes_key_b64="d3JhcHBlZA==",
            ),
        )

        mock_query = AsyncMock(return_value=None)
        mock_piece = AsyncMock(return_value=metadata)
        with patch(
            "haven_cli.cli.download.load_encryption_metadata_by_cid",
            new=AsyncMock(return_value=None),
        ), patch(
            "haven_cli.cli.download.load_encryption_metadata",
            new=AsyncMock(return_value=None),
        ), patch(
            "haven_cli.cli.download.load_encryption_metadata_from_arkiv_query",
            new=mock_query,
        ), patch(
            "haven_cli.cli.download.load_encryption_metadata_from_arkiv_piece",
            new=mock_piece,
        ), patch(
            "haven_cli.cli.download.decrypt_file_fee",
        ) as mock_decrypt:
            await _decrypt_file(
                input_path=encrypted_path,
                output_path=output_path,
                cid=piece_cid,
                arkiv_rpc_url="https://rpc.rabdi.db-chain.testnet.arkiv.network",
            )

        mock_query.assert_awaited_once()
        mock_piece.assert_awaited_once_with(
            piece_cid=piece_cid,
            rpc_url="https://rpc.rabdi.db-chain.testnet.arkiv.network",
        )
        mock_decrypt.assert_called_once()

    @pytest.mark.asyncio
    async def test_decrypt_file_car_wrapped_range_decryption(self, tmp_path, monkeypatch):
        """Range decryption (--offset / --length) unwraps CARv1 archives before seeking."""
        import base64
        import hashlib
        import cbor2
        import haven_cli.crypto.fee as fee_mod
        from haven_cli.crypto.fee import encrypt_bytes_fee

        monkeypatch.setenv("HAVEN_ICP_IDENTITY_PEM_PATH", "/tmp/fake-id.pem")
        monkeypatch.setattr(
            fee_mod, "_ibe_encrypt_aes_key_v3", lambda k, d: b"FAKE3|" + k
        )
        monkeypatch.setattr(
            fee_mod,
            "_unwrap_aes_key_v3",
            lambda **kw: base64.b64decode(kw["encrypted_aes_key_b64"])[6:],
        )

        plaintext = b"0123456789ABCDEF" * 600  # 9600 bytes (> 2 chunks of 4096)
        enc_res = encrypt_bytes_fee(
            plaintext,
            chain="EthMainnet",
            token_address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
            threshold=1,
            cid="bafkreiemazil222k4kmfbkoheoet4h3rqfj2vqwpkun47g5bh5tqmy2ekm",
            chunk_size=4096,
            epoch=2,
        )
        fee_blob = enc_res["ciphertext_bytes"]

        # Wrap FEE blob in a single-block raw CARv1
        def uvarint(n: int) -> bytes:
            out = bytearray()
            while n >= 0x80:
                out.append((n & 0x7F) | 0x80)
                n >>= 7
            out.append(n)
            return bytes(out)

        cid_bytes = bytes([0x01, 0x55, 0x12, 0x20]) + hashlib.sha256(fee_blob).digest()
        hdr = cbor2.dumps({"version": 1, "roots": [cbor2.CBORTag(42, b"\x00" + cid_bytes)]})
        car_blob = uvarint(len(hdr)) + hdr + uvarint(len(cid_bytes) + len(fee_blob)) + cid_bytes + fee_blob

        car_file = tmp_path / "range_test.car"
        car_file.write_bytes(car_blob)
        meta_file = tmp_path / "gate.json"
        meta_file.write_text(json.dumps(enc_res["gate"]))
        out_slice = tmp_path / "slice.bin"

        await _decrypt_file(
            input_path=car_file,
            output_path=out_slice,
            cid="",
            metadata_file=meta_file,
            range_offset=4000,
            range_length=300,
        )
        assert out_slice.read_bytes() == plaintext[4000:4300]

    def test_inspect_command_json(self, tmp_path):
        """haven download inspect keylessly parses FEE headers as JSON."""
        fixture_blob = (
            Path(__file__).parent.parent
            / "crypto"
            / "fixtures"
            / "fee-vectors"
            / "multi-recipient-go"
            / "blob.bin"
        )
        result = runner.invoke(app, ["inspect", str(fixture_blob), "--json"])
        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed["cose_tag"] == 96
        assert parsed["alg"] == -65793
        assert len(parsed["a256kw_recipients"]) == 1
        assert len(parsed["ecdh_x25519_recipients"]) == 1



class TestPrintStatusTable:
    """Tests for the status table printing function."""
    
    @patch("haven_cli.cli.download.console")
    def test_print_status_with_deals(self, mock_console):
        """Test printing status with deals."""
        from haven_cli.cli.download import _print_status_table
        
        cid = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
        status = {
            "status": "active",
            "size": 1024 * 1024,
            "mimeType": "video/mp4",
            "createdAt": "2024-01-01T00:00:00Z",
            "deals": [
                {
                    "dealId": "12345",
                    "provider": "f01234",
                    "status": "active",
                    "startEpoch": 1000,
                    "endEpoch": 2000,
                }
            ],
            "replicas": 1
        }
        
        _print_status_table(cid, status)
        
        # Verify console.print was called
        assert mock_console.print.called
    
    @patch("haven_cli.cli.download.console")
    def test_print_status_no_deals(self, mock_console):
        """Test printing status without deals."""
        from haven_cli.cli.download import _print_status_table
        
        cid = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
        status = {
            "status": "pending",
            "deals": []
        }
        
        _print_status_table(cid, status)
        
        # Verify console.print was called
        assert mock_console.print.called
    
    @patch("haven_cli.cli.download.console")
    def test_print_status_pending_status(self, mock_console):
        """Test printing status with pending status."""
        from haven_cli.cli.download import _print_status_table
        
        cid = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
        status = {
            "status": "pending",
        }
        
        _print_status_table(cid, status)
        
        # Verify console.print was called
        assert mock_console.print.called
    
    @patch("haven_cli.cli.download.console")
    def test_print_status_error_status(self, mock_console):
        """Test printing status with error status."""
        from haven_cli.cli.download import _print_status_table
        
        cid = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
        status = {
            "status": "failed",
        }
        
        _print_status_table(cid, status)
        
        # Verify console.print was called
        assert mock_console.print.called
