"""Tests for the daemon provider/dataset health loop (plan item 9, 2nd half)."""

import asyncio
import logging
from datetime import UTC, datetime
from functools import partial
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
from haven_cli.services.retrievability_sink import Dish, RetrievabilitySink


def _piece(**overrides):
    fields = dict(
        piece_cid="bafk-piece",
        root_cid="bafy-root",
        dataset_id="52242",
    )
    fields.update(overrides)
    return LatestPiece(**fields)


class _StubStore:
    """Reputation-store stub recording provider-credit calls."""

    def __init__(self) -> None:
        self.outcomes: list[tuple[int, bool]] = []
        self.ranges: list[tuple[int, bool]] = []
        self.copies: list[tuple[str, int, bool]] = []

    def record_outcome(self, provider_id: int, *, success: bool) -> None:
        self.outcomes.append((provider_id, success))

    def record_range(self, provider_id: int, *, capable: bool) -> None:
        self.ranges.append((provider_id, capable))

    def record_copy(
        self, piece_cid: str, provider_id: int, *, range_capable: bool,
    ) -> None:
        self.copies.append((piece_cid, provider_id, range_capable))


class _RecordingSinkStep(PipelineStep):
    """Step double delegating drain to a real RetrievabilitySink.

    Records pipeline runs (``seen`` gaining the dish path is the
    requeue assertion), the ``consume_failure_budget`` flags it
    receives, and the persisted/permanent callbacks, while the sink
    itself is the real implementation driven by stubbed probes.
    """

    def __init__(
        self, dishes: list[Dish], *, verdict: bool = True,
        drain_delay: float = 0.0,
    ) -> None:
        super().__init__()
        self.seen: list[str] = []
        self.verdict = verdict
        self.drain_delay = drain_delay
        self.drains = 0
        self.flags: list[bool] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.persisted: list[Dish] = []
        self.permanent: list[Dish] = []
        self.store = _StubStore()
        self._sink = RetrievabilitySink()
        for dish in dishes:
            self._sink.add(dish)

    @property
    def name(self) -> str:
        return "sync"

    async def drain_retrievability_sink(
        self, *, consume_failure_budget: bool = True,
    ) -> list[Dish]:
        self.drains += 1
        self.flags.append(consume_failure_budget)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.drain_delay:
                await asyncio.sleep(self.drain_delay)

            async def probe_status(piece_cid: str) -> bool:
                return self.verdict

            async def probe_providers(piece_cid: str) -> dict[int, bool]:
                return {9: True}

            flipped: list[Dish] = []

            def on_retrievable(dish: Dish) -> None:
                self.persisted.append(dish)
                flipped.append(dish)

            def on_permanent(dish: Dish) -> None:
                self.permanent.append(dish)

            await self._sink.drain_once(
                probe_status=probe_status,
                probe_providers=probe_providers,
                store=self.store,
                on_retrievable=on_retrievable,
                on_permanent=on_permanent,
                consume_failure_budget=consume_failure_budget,
            )
            return flipped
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
            drain_retrievability_sink=partial(
                manager.drain_retrievability_sink_and_requeue,
                consume_failure_budget=False,
            ),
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
        # The tick drain (bound probe-only, as service.py binds it)
        # consumed the flipped dish: providers credited, persist
        # callback fired, and its pipeline requeued to sync once.
        assert step.seen.count(str(dish_file)) == 1
        assert step.drains >= 1
        assert step.flags and all(flag is False for flag in step.flags)
        assert step.persisted == [dish]
        assert step.store.outcomes == [(9, True)]
        assert step.store.ranges == [(9, True)]
        assert step.store.copies == [(dish.piece_cid, 9, True)]
        assert step.permanent == []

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
        tick_drain = partial(
            manager.drain_retrievability_sink_and_requeue,
            consume_failure_budget=False,
        )

        await asyncio.gather(
            tick_drain(),
            manager.process(PipelineContext(source_path=current_file)),
        )

        # Both paths drained (tick probe-only, kickoff consuming),
        # but never concurrently, and the flipped dish was
        # consumed/requeued exactly once.
        assert step.drains == 2
        assert step.max_in_flight == 1
        assert set(step.flags) == {False, True}
        assert step.persisted == [dish]
        assert step.seen.count(str(dish_file)) == 1
        assert step.seen.count(str(current_file)) == 1

    @pytest.mark.asyncio
    async def test_tick_probe_only_drains_leave_failure_budget_intact(
        self, tmp_path: Path,
    ) -> None:
        dish_file = tmp_path / "dish.mp4"
        dish_file.write_bytes(b"x")
        dish = Dish(video_id=1, job_id=2, video_path=str(dish_file),
                    root_cid="bafyroot", piece_cid="bafkpiece")
        step = _RecordingSinkStep([dish], verdict=False)
        manager = PipelineManager(max_concurrent=1)
        manager.register_step(step)
        tick_drain = partial(
            manager.drain_retrievability_sink_and_requeue,
            consume_failure_budget=False,
        )

        for _ in range(3):
            await tick_drain()

        # Three definitive misses on probe-only ticks: the dish is
        # still pending with its failure budget fully intact.
        assert step._sink.pending() == [dish]
        assert dish.attempts == 0
        assert step.permanent == []
        assert step.persisted == []
        assert step.flags == [False, False, False]
        assert step.seen == []

    @pytest.mark.asyncio
    async def test_kickoff_drains_consume_budget_after_probe_only_ticks(
        self, tmp_path: Path,
    ) -> None:
        dish_file = tmp_path / "dish.mp4"
        dish_file.write_bytes(b"x")
        current_file = tmp_path / "current.mp4"
        current_file.write_bytes(b"y")
        dish = Dish(video_id=1, job_id=2, video_path=str(dish_file),
                    root_cid="bafyroot", piece_cid="bafkpiece")
        step = _RecordingSinkStep([dish], verdict=False)
        manager = PipelineManager(max_concurrent=1)
        manager.register_step(step)
        tick_drain = partial(
            manager.drain_retrievability_sink_and_requeue,
            consume_failure_budget=False,
        )

        for _ in range(3):
            await tick_drain()
        assert dish.attempts == 0

        # Kickoff drains are the sole budget consumers: attempts go
        # 1, 2, then the dish drops with exactly one on_permanent.
        for expected_attempts in (1, 2):
            await manager.process(PipelineContext(source_path=current_file))
            assert dish.attempts == expected_attempts
            assert step._sink.pending() == [dish]
            assert step.permanent == []
        await manager.process(PipelineContext(source_path=current_file))

        assert dish.attempts == 3
        assert step._sink.pending() == []
        assert step.permanent == [dish]
        assert step.flags == [False, False, False, True, True, True]
        assert step.seen == [str(current_file)] * 3
        assert step.persisted == []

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
