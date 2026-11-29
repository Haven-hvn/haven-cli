"""Chemistry rule: each stage wastes its byproduct at its terminal point."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from haven_cli.pipeline.waste import disposal_enabled, waste_paths


def _ctx(**kw):
    base = {"options": {}, "skip_cleanup": False}
    base.update(kw)
    return SimpleNamespace(**base)


class TestDisposalEnabled:
    def test_context_option_wins(self):
        assert disposal_enabled(_ctx(options={"cleanup_enabled": True})) is True
        assert disposal_enabled(_ctx(options={"cleanup_enabled": False})) is False

    def test_config_fallback(self):
        assert disposal_enabled(_ctx(), {"cleanup_enabled": True}) is True
        assert disposal_enabled(_ctx(), {"pipeline": SimpleNamespace(cleanup_enabled=True)}) is True

    def test_default_off(self):
        assert disposal_enabled(_ctx()) is False
        assert disposal_enabled(_ctx(), {}) is False

    def test_dedup_hit_never_disposes(self):
        ctx = _ctx(options={"cleanup_enabled": True}, skip_cleanup=True)
        assert disposal_enabled(ctx, {"cleanup_enabled": True}) is False


class TestWastePaths:
    def test_removes_existing_dedupes_and_skips_missing(self, tmp_path: Path):
        a = tmp_path / "a.encrypted"
        b = tmp_path / "b.meta"
        a.write_bytes(b"x")
        b.write_bytes(b"y")
        removed = waste_paths([str(a), str(a), str(b), str(tmp_path / "gone"), None, ""], reason="t")
        assert removed == [str(a), str(b)]
        assert not a.exists() and not b.exists()

    def test_ignores_directories(self, tmp_path: Path):
        d = tmp_path / "dir"
        d.mkdir()
        assert waste_paths([str(d)], reason="t") == []
        assert d.exists()


@pytest.mark.asyncio
class TestEncryptWaste:
    async def _run(self, tmp_path: Path, *, cleanup: bool):
        from haven_cli.pipeline.context import PipelineContext
        from haven_cli.pipeline.steps.encrypt_step import EncryptStep

        video = tmp_path / "v.mp4"
        video.write_bytes(b"plain")
        encrypted = Path(f"{video}.encrypted")
        encrypted.write_bytes(b"cipher")

        step = EncryptStep(config={"evm_chain": "ethereum", "cleanup_enabled": cleanup})

        async def fake_encrypt(path, conditions, ctx):
            return {
                "ciphertext_path": str(encrypted),
                "data_to_encrypt_hash": "h",
                "gate": {
                    "version": 3,
                    "chain": "EthMainnet",
                    "cid": "sha256:abc",
                    "tokenAddress": "0x" + "1" * 40,
                    "threshold": 1,
                    "epoch": 1,
                },
                "encrypted_key": "k",
                "iv": "",
                "original_hash": "oh",
                "metadata_path": "",
            }

        step._encrypt_with_haven_aol = fake_encrypt  # type: ignore[method-assign]
        ctx = PipelineContext(
            source_path=video,
            options={
                "evm_chain": "ethereum",
                "access_conditions": [{"contractAddress": "0x" + "1" * 40}],
                "cleanup_enabled": cleanup,
            },
        )
        result = await step.process(ctx)
        return result, video, encrypted

    async def test_original_wasted_at_encrypt_complete(self, tmp_path: Path):
        result, video, encrypted = await self._run(tmp_path, cleanup=True)
        assert result.success
        assert not video.exists()
        assert encrypted.exists()

    async def test_original_kept_when_cleanup_off(self, tmp_path: Path):
        result, video, encrypted = await self._run(tmp_path, cleanup=False)
        assert result.success
        assert video.exists() and encrypted.exists()


@pytest.mark.asyncio
class TestUploadWaste:
    async def test_terminal_failure_wastes_ciphertext_keeps_original(self, tmp_path: Path):
        from haven_cli.pipeline.context import PipelineContext
        from haven_cli.pipeline.steps.upload_step import UploadStep

        video = tmp_path / "v.mp4"
        video.write_bytes(b"plain")
        encrypted = Path(f"{video}.encrypted")
        encrypted.write_bytes(b"cipher")
        meta = Path(f"{encrypted}.meta")
        meta.write_bytes(b"m")

        step = UploadStep(config={"cleanup_enabled": True})

        async def boom(ctx):
            raise RuntimeError("insufficient balance")

        step._do_upload = boom  # type: ignore[method-assign]
        ctx = PipelineContext(
            source_path=video,
            options={"cleanup_enabled": True},
        )
        ctx.encrypted_video_path = str(encrypted)
        result = await step.process(ctx)
        assert result.failed
        assert not encrypted.exists() and not meta.exists()
        assert video.exists()  # kept: a rerun re-encrypts from it


@pytest.mark.asyncio
class TestRepinWaste:
    async def test_downloaded_ciphertext_wasted_on_success(self, tmp_path: Path):
        from haven_cli.services.repin import RepinTarget, repin

        target = RepinTarget(piece_cid="bafk-piece", gate={"epoch": 3})

        def downloader(piece, out):
            Path(out).write_bytes(b"ciphertext")

        async def uploader(path):
            assert Path(path).exists()
            return {"pieceCid": "bafk-new", "cid": "bafy-new", "dataSetId": "7"}

        async def status(piece, root=None):
            return {"retrievable": True}

        def publisher(t, piece, root):
            return {"entity_key": "0xabc", "transaction_hash": "0xtx"}

        result = await repin(
            target.piece_cid,
            output_dir=tmp_path,
            db_lookup=lambda t: target,
            downloader=downloader,
            uploader=uploader,
            status_probe=status,
            publisher=publisher,
        )
        assert result.entity_key == "0xabc"
        assert result.downloaded_path
        assert not Path(result.downloaded_path).exists()

    async def test_downloaded_ciphertext_wasted_on_unretrievable(self, tmp_path: Path):
        from haven_cli.services.repin import RepinTarget, repin

        target = RepinTarget(piece_cid="bafk-piece", gate={"epoch": 3})

        def downloader(piece, out):
            Path(out).write_bytes(b"ciphertext")

        async def uploader(path):
            return {"pieceCid": "bafk-new", "cid": "bafy-new"}

        async def status(piece, root=None):
            return {"retrievable": False, "status": "pending"}

        result = await repin(
            target.piece_cid,
            output_dir=tmp_path,
            db_lookup=lambda t: target,
            downloader=downloader,
            uploader=uploader,
            status_probe=status,
            publisher=lambda *a: {},
        )
        assert result.error
        assert not (tmp_path / "repin-ciphertext.car").exists()
