"""Tests for the daemon provider/dataset health loop (plan item 9, 2nd half)."""

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from haven_cli.daemon.provider_health import (
    STATUS_DEGRADED,
    STATUS_ERROR,
    STATUS_LIVE,
    STATUS_UNKNOWN,
    HealthDeps,
    LatestPiece,
    ProviderHealthStatus,
    format_health_line,
    provider_health_loop,
    run_provider_health_check,
)
from haven_cli.pipeline.context import PipelineContext
from haven_cli.pipeline.manager import PipelineManager
from haven_cli.pipeline.results import StepResult
from haven_cli.pipeline.step import PipelineStep
from haven_cli.services.retrievability_sink import Dish


def _piece(**overrides):
    fields = dict(
        piece_cid="bafk-piece",
        root_cid="bafy-root",
        dataset_id="52242",
    )
    fields.update(overrides)
    return LatestPiece(**fields)


class _RecordingSinkStep(PipelineStep):
    """Step double owning a fake sink drain; records pipeline runs.

    It stands in for the pipeline a requeued dish runs through to
    Arkiv sync: the dish path appearing in ``seen`` is the requeue
    assertion. The fake drain mimics the real sink: a flipped dish
    is consumed by the first drain that returns it (the real sink
    deletes it), later drains return [].
    """

    def __init__(self, flipped: list[Dish], *, drain_delay: float = 0.0) -> None:
        super().__init__()
        self.seen: list[str] = []
        self._flipped = list(flipped)
        self.drain_delay = drain_delay
        self.drains = 0
        self.in_flight = 0
        self.max_in_flight = 0

    @property
    def name(self) -> str:
        return "sync"

    async def drain_retrievability_sink(self) -> list[Dish]:
        self.drains += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.drain_delay:
                await asyncio.sleep(self.drain_delay)
            if self._flipped:
                return [self._flipped.pop(0)]
            return []
        finally:
            self.in_flight -= 1

    async def process(self, context: PipelineContext) -> StepResult:
        self.seen.append(context.video_path)
        return StepResult.ok(self.name)


class TestRunCheck:
    @pytest.mark.asyncio
    async def test_live_when_retrievable(self):
        seen = {}

        async def probe(params):
            seen.update(params)
            return {"retrievable": True, "status": "active"}

        status = await run_provider_health_check(HealthDeps(
            lookup_latest=lambda: _piece(), probe=probe, provider_ids=(9,),
        ))
        assert status.status == STATUS_LIVE
        assert status.dataset_id == "52242"
        assert status.provider_ids == (9,)
        assert status.retrievable is True
        assert seen["pieceCid"] == "bafk-piece"

    @pytest.mark.asyncio
    async def test_degraded_when_not_retrievable(self):
        async def probe(params):
            return {"retrievable": False, "status": "pending"}

        status = await run_provider_health_check(HealthDeps(
            lookup_latest=lambda: _piece(), probe=probe, provider_ids=(9,),
        ))
        assert status.status == STATUS_DEGRADED
        assert status.retrievable is False

    @pytest.mark.asyncio
    async def test_unknown_when_no_piece(self):
        def probe(params):
            raise AssertionError("must not probe without a piece")

        status = await run_provider_health_check(HealthDeps(
            lookup_latest=lambda: None, probe=probe, provider_ids=(9,),
        ))
        assert status.status == STATUS_UNKNOWN

    @pytest.mark.asyncio
    async def test_error_when_db_lookup_fails(self):
        def lookup():
            raise RuntimeError("db down")

        status = await run_provider_health_check(HealthDeps(
            lookup_latest=lookup, probe=lambda p: {}, provider_ids=(9,),
        ))
        assert status.status == STATUS_ERROR
        assert "db down" in status.detail

    @pytest.mark.asyncio
    async def test_error_when_probe_fails(self):
        async def probe(params):
            raise RuntimeError("bridge down")

        status = await run_provider_health_check(HealthDeps(
            lookup_latest=lambda: _piece(), probe=probe, provider_ids=(9,),
        ))
        assert status.status == STATUS_ERROR
        assert status.piece_cid == "bafk-piece"

    @pytest.mark.asyncio
    async def test_never_raises(self):
        def lookup():
            raise RuntimeError("boom")

        try:
            await run_provider_health_check(HealthDeps(lookup_latest=lookup))
        except Exception as exc:  # pragma: no cover
            pytest.fail(f"health check raised: {exc}")


class TestFormat:
    def test_line_names_dataset_and_provider(self):
        status = ProviderHealthStatus(
            status=STATUS_LIVE, dataset_id="52242", provider_ids=(9,),
            piece_cid="bafk-x", retrievable=True, detail="ok",
            checked_at=datetime(2026, 11, 10, tzinfo=UTC),
        )
        line = format_health_line(status)
        assert line.startswith("Provider health:")
        assert "dataset=52242" in line
        assert "providers=[9]" in line
        assert "status=live" in line
        assert "piece=bafk-x" in line


class TestLoop:
    @pytest.mark.asyncio
    async def test_loop_logs_and_stops(self, caplog):
        caplog.set_level(logging.INFO, logger="haven_cli.daemon.provider_health")
        async def probe(params):
            return {"retrievable": True, "status": "active"}

        deps = HealthDeps(
            lookup_latest=lambda: _piece(), probe=probe, provider_ids=(9,),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(provider_health_loop(
            deps, interval_seconds=0.05, stop_event=stop, initial_delay=0.01,
        ))
        await asyncio.sleep(0.12)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert "Provider health: dataset=52242" in caplog.text
        assert "status=live" in caplog.text

    @pytest.mark.asyncio
    async def test_loop_disabled_when_interval_zero(self, caplog):
        caplog.set_level(logging.INFO, logger="haven_cli.daemon.provider_health")
        deps = HealthDeps(lookup_latest=lambda: None)
        await provider_health_loop(deps, interval_seconds=0)
        assert "disabled" in caplog.text


class TestReverifyCopies:
    @pytest.mark.asyncio
    async def test_dead_copy_marked_and_rereplicated(self, tmp_path):
        from haven_cli.daemon.provider_health import reverify_copies
        from haven_cli.services.reputation import ReputationStore

        store = ReputationStore(tmp_path / "reputation.db")
        store.record_copy("bafkzcibx", 1, data_set_id="10", range_capable=True)
        store.record_copy("bafkzcibx", 2, data_set_id="11", range_capable=True)

        async def probe_copy(pid):
            return pid == 1

        async def replicate_one():
            return {"providerId": "3", "dataSetId": "12", "rangeCapable": True}

        summary = await reverify_copies(
            store, "bafkzcibx", probe_copy=probe_copy, target=2,
            replicate_one=replicate_one)
        assert summary["dead_providers"] == [2]
        assert summary["replicated_providers"] == [3]
        assert summary["live_range_capable"] == 2
        assert store.is_quarantined(2)
        store.close()

    @pytest.mark.asyncio
    async def test_all_live_no_replication(self, tmp_path):
        from haven_cli.daemon.provider_health import reverify_copies
        from haven_cli.services.reputation import ReputationStore

        store = ReputationStore(tmp_path / "reputation.db")
        store.record_copy("bafkzcibx", 1, data_set_id="10", range_capable=True)
        calls = []

        async def replicate_one():
            calls.append(1)
            return None

        summary = await reverify_copies(
            store, "bafkzcibx", probe_copy=lambda pid: True, target=1,
            replicate_one=replicate_one)
        assert summary["dead_providers"] == []
        assert calls == []
        store.close()


class TestTickSinkDrain:
    @pytest.mark.asyncio
    async def test_tick_drain_requeues_flipped_dish_to_sync(
        self, tmp_path: Path,
    ) -> None:
        dish_file = tmp_path / "dish.mp4"
        dish_file.write_bytes(b"x")
        dish = Dish(video_id=1, job_id=2, video_path=str(dish_file),
                    root_cid="bafyroot", piece_cid="bafkpiece")
        step = _RecordingSinkStep([dish])
        manager = PipelineManager(max_concurrent=1)
        manager.register_step(step)

        async def probe(params: dict[str, str]) -> dict[str, object]:
            return {"retrievable": True, "status": "active"}

        deps = HealthDeps(
            lookup_latest=lambda: _piece(), probe=probe, provider_ids=(9,),
            drain_retrievability_sink=manager.drain_retrievability_sink_and_requeue,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(provider_health_loop(
            deps, interval_seconds=0.05, stop_event=stop, initial_delay=0.01,
        ))
        try:
            for _ in range(200):
                if str(dish_file) in step.seen:
                    break
                await asyncio.sleep(0.01)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=2)
        # The tick drain consumed the flipped dish and requeued its
        # pipeline (which runs the sync step), exactly once.
        assert step.seen.count(str(dish_file)) == 1
        assert step.drains >= 1

    @pytest.mark.asyncio
    async def test_concurrent_tick_and_kickoff_drains_single_flight(
        self, tmp_path: Path,
    ) -> None:
        dish_file = tmp_path / "dish.mp4"
        dish_file.write_bytes(b"x")
        current_file = tmp_path / "current.mp4"
        current_file.write_bytes(b"y")
        dish = Dish(video_id=1, job_id=2, video_path=str(dish_file),
                    root_cid="bafyroot", piece_cid="bafkpiece")
        step = _RecordingSinkStep([dish], drain_delay=0.05)
        manager = PipelineManager(max_concurrent=1)
        manager.register_step(step)

        await asyncio.gather(
            manager.drain_retrievability_sink_and_requeue(),
            manager.process(PipelineContext(source_path=current_file)),
        )

        # Both paths drained, but never concurrently, and the flipped
        # dish was consumed/requeued exactly once.
        assert step.drains == 2
        assert step.max_in_flight == 1
        assert step.seen.count(str(dish_file)) == 1
        assert step.seen.count(str(current_file)) == 1

    @pytest.mark.asyncio
    async def test_tick_drain_failure_does_not_kill_loop(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger="haven_cli.daemon.provider_health")

        def exploding_drain() -> None:
            raise RuntimeError("sink boom")

        async def probe(params: dict[str, str]) -> dict[str, object]:
            return {"retrievable": True, "status": "active"}

        deps = HealthDeps(
            lookup_latest=lambda: _piece(), probe=probe, provider_ids=(9,),
            drain_retrievability_sink=exploding_drain,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(provider_health_loop(
            deps, interval_seconds=0.05, stop_event=stop, initial_delay=0.01,
        ))
        await asyncio.sleep(0.12)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert "Retrievability sink drain failed" in caplog.text
        assert "Provider health: dataset=52242" in caplog.text
