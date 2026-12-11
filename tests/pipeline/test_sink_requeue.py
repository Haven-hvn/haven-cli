"""Sink drain at pipeline kickoff + requeue of flipped dishes."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from haven_cli.pipeline.context import PipelineContext
from haven_cli.pipeline.manager import PipelineManager
from haven_cli.pipeline.results import StepResult
from haven_cli.pipeline.step import PipelineStep
from haven_cli.services.retrievability_sink import Dish


class _RecordingStep(PipelineStep):
    def __init__(self, flipped):
        super().__init__()
        self.seen: list[str] = []
        self._flipped = flipped
        self.drains = 0
        self.flags: list[bool] = []

    @property
    def name(self) -> str:
        return "record"

    async def drain_retrievability_sink(
        self, *, consume_failure_budget: bool = True,
    ):
        self.drains += 1
        self.flags.append(consume_failure_budget)
        return self._flipped

    async def process(self, context: PipelineContext) -> StepResult:
        self.seen.append(context.video_path)
        return StepResult.ok(self.name)


@pytest.mark.asyncio
async def test_kickoff_drains_and_requeues_flipped_dish_first(tmp_path):
    dish_file = tmp_path / "dish.mp4"
    dish_file.write_bytes(b"x")
    current_file = tmp_path / "current.mp4"
    current_file.write_bytes(b"y")
    dish = Dish(video_id=1, job_id=2, video_path=str(dish_file),
                root_cid="bafyroot", piece_cid="bafkpiece")

    step = _RecordingStep([dish])
    manager = PipelineManager(max_concurrent=1)
    manager.register_step(step)

    result = await manager.process(PipelineContext(source_path=current_file))

    assert result.success
    # Exactly one drain (the requeue does not drain again), and the
    # flipped dish's pipeline ran before the triggering job's.
    assert step.drains == 1
    assert step.seen == [str(dish_file), str(current_file)]


@pytest.mark.asyncio
async def test_flipped_dish_for_current_context_is_not_requeued(tmp_path):
    current_file = tmp_path / "current.mp4"
    current_file.write_bytes(b"y")
    dish = Dish(video_id=1, job_id=2, video_path=str(current_file),
                root_cid="bafyroot", piece_cid="bafkpiece")

    step = _RecordingStep([dish])
    manager = PipelineManager(max_concurrent=1)
    manager.register_step(step)

    await manager.process(PipelineContext(source_path=current_file))
    # No duplicate run: this run's ingest finds the dedup proofs itself.
    assert step.seen == [str(current_file)]


@pytest.mark.asyncio
async def test_unretrievable_upload_enters_sink_not_inrun_retry(tmp_path):
    """A wait_for_deal miss parks a dish; process() must not re-upload."""
    from haven_cli.pipeline.steps.upload_step import UploadStep

    video = tmp_path / "v.mp4"
    video.write_bytes(b"data")
    step = UploadStep(config={"network_mode": "testnet",
                              "wait_for_deal": True})

    from tests.pipeline.test_item9_dead_provider import _js_dispatch

    js = AsyncMock(side_effect=_js_dispatch(
        {"status": "pending", "retrievable": False}))
    ctx = PipelineContext(source_path=video)
    ctx.video_id = 7
    with patch.object(step, "_js_call_with_retry", js), \
         patch("haven_cli.pipeline.steps.upload_step.asyncio.sleep",
               new_callable=AsyncMock), \
         patch.object(step, "_get_js_bridge", new_callable=AsyncMock), \
         patch.object(step, "_create_upload_job",
                      new_callable=AsyncMock, return_value=11), \
         patch.object(step, "_update_pipeline_snapshot",
                      new_callable=AsyncMock), \
         patch.object(step, "_fail_upload_job", new_callable=AsyncMock):
        result = await step.process(ctx)

    assert not result.success
    # synapse.upload ran exactly once despite max_retries=3.
    uploads = [c for c in js.call_args_list if c.args[0] == "synapse.upload"]
    assert len(uploads) == 1
    dishes = step._sink.pending()
    assert len(dishes) == 1
    assert dishes[0].piece_cid.startswith("bafkzcib")
    assert dishes[0].root_cid == "bafybeigtest123"
    assert dishes[0].video_id == 7 and dishes[0].job_id == 11
