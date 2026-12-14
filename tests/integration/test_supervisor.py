"""Integration tests for ``engine/supervisor``: the worker's state machine and horde actions.

Everything runs against the two contract fakes and stub engine/horde-facts ports: the state
transitions, the pop loop and its rate, the job deadlines, the pop error ladder (maintenance,
flagged, key, rate limit, unreachable, refused), the advertisement rebuilds, the horde record
actions (maintenance, info, rename, delete), the settings reload, the coordinated engine
restart, the exit path, the idle alert, the skip counters and the fault guard.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient
from basalt_worker.adapters.horde_client import HordeClient, HordeError
from basalt_worker.config.settings import (
    AdapterSettings,
    CardOverrideSettings,
    Settings,
    UiSettings,
    WorkerSettings,
)
from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.core.model_card import EngineFacts, HordeFacts
from basalt_worker.engine import capabilities
from basalt_worker.engine import supervisor as supervisor_module
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import (
    AlertEvent,
    CardEvent,
    EngineEvent,
    Event,
    HordeEvent,
    JobEvent,
    LogEvent,
    StatsEvent,
    WorkerEvent,
)
from basalt_worker.engine.jobs_types import JobContext, Outcome
from basalt_worker.engine.ports import EnginePort, HordeFactsSource, SupervisorPort, WorkerRefused
from basalt_worker.engine.supervisor import WorkerSupervisor
from tests.contract.fake_basalt import FakeBasalt, RawScript
from tests.contract.fake_horde import FakeHorde

NAME = "bridge-alpha"
KEY = "fake-key-0000"
WRONG_KEY = "not-the-key"
PROMPT = "Write a haiku about rain."


async def wait_until(predicate: Callable[[], bool], spins: int = 400) -> None:
    """Yield to the scheduler until ``predicate`` holds; fail after ``spins`` turns instead of hanging."""
    for _ in range(spins):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached within the scheduled turns")


class FakeClock:
    """Deterministic clock anchored at real monotonic time: the supervisor's deadlines stay
    comparable with the ones the real job runners compute from ``time.monotonic``."""

    def __init__(self) -> None:
        self.now = time.monotonic()
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        await asyncio.sleep(0)


class StubEngine:
    """A mutable ``EnginePort`` stub: the tests set ``state``/``facts``/``vision_probe``/``managed``."""

    def __init__(self, **fact_changes: Any) -> None:
        facts: dict[str, Any] = {
            "reachable": True,
            "is_basalt": True,
            "model_id": "qwen-test",
            "n_ctx": 65536,
            "loaded": True,
            "concurrency": 4,
            "version": "1.122.1-basalt-raw",
        }
        facts.update(fact_changes)
        self.facts = EngineFacts(**facts)
        self.state = "ready"
        self.vision_probe: bool | None = None
        self.managed = False
        self.actions: list[tuple[str, Any]] = []

    async def action(self, action: str, payload: Any = None) -> dict[str, Any]:
        self.actions.append((action, payload))
        return {"status": "ok", "action": action}


class StubHordeFacts:
    """A mutable ``HordeFactsSource`` stub."""

    def __init__(self) -> None:
        self.facts = HordeFacts()


class StubLock:
    """The single-instance lock handle as the supervisor sees it: only ``release`` is called."""

    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


class PopTiming:
    """Delegates everything to the real client and records the clock time of every pop."""

    def __init__(self, client: HordeClient, clock: FakeClock) -> None:
        self._client = client
        self._clock = clock
        self.pop_times: list[float] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def pop(self, body: dict[str, Any]) -> Any:
        self.pop_times.append(self._clock.time())
        return await self._client.pop(body)


@dataclass
class RecordedJob:
    """One runner invocation: the context the supervisor built and the clock time at entry."""

    ctx: JobContext
    at: float


def recording_runner(
    clock: FakeClock, records: list[RecordedJob], gate: asyncio.Event | None = None
) -> Callable[[JobContext], Any]:
    """A stub job runner: records the context, optionally holds a gate, publishes and returns."""

    async def runner(ctx: JobContext) -> Outcome:
        records.append(RecordedJob(ctx=ctx, at=clock.time()))
        if gate is not None:
            await gate.wait()
        outcome = Outcome(state="submitted", detail="stub", reward=1.0)
        await ctx.bus.publish(
            JobEvent(
                kind="submitted",
                job_id=ctx.job_id,
                job_kind=ctx.kind,
                model=ctx.model,
                detail="stub",
                outcome=outcome,
            )
        )
        return outcome

    return runner


def gated_basalt(entered: asyncio.Event, gate: asyncio.Event) -> BasaltClient:
    """A BasaltClient whose raw stream records ``entered`` and then stalls until ``gate`` is set."""

    async def hold(request: httpx.Request) -> httpx.Response:
        entered.set()
        await gate.wait()
        return httpx.Response(200, content=b"data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    return BasaltClient("http://fakebasalt.test", transport=httpx.MockTransport(hold))


@dataclass
class Harness:
    """One test's harness: the supervisor, the fakes and the recorded events."""

    sup: WorkerSupervisor
    bus: EventBus
    horde: FakeHorde
    basalt: FakeBasalt
    engine: StubEngine
    horde_facts: StubHordeFacts
    clock: FakeClock
    timing: PopTiming
    events: list[Event]
    lock: StubLock
    save_calls: list[Settings]
    horde_client: HordeClient
    basalt_client: BasaltClient

    def of(self, kind: type[Event]) -> list[Any]:
        return [event for event in self.events if type(event) is kind]

    def alerts(self, key: str) -> list[AlertEvent]:
        return [event for event in self.of(AlertEvent) if event.key == key]

    def worker_states(self) -> list[str]:
        return [event.state for event in self.of(WorkerEvent)]

    async def wait_idle(self) -> None:
        await self.bus.wait_idle()


@contextlib.asynccontextmanager
async def harness(
    *,
    name: str = NAME,
    key: str | None = KEY,
    settings: Settings | None = None,
    fact_changes: dict[str, Any] | None = None,
    lock: bool = True,
    basalt_client: BasaltClient | None = None,
    clock: FakeClock | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> AsyncIterator[Harness]:
    """Build one supervisor harness: the fake horde, a stub engine, a fake clock, a recording bus."""
    horde = FakeHorde(api_key=KEY)
    fake_basalt = FakeBasalt()
    bus = EventBus()
    events: list[Event] = []
    bus.subscribe(events.append)
    engine = StubEngine(**(fact_changes or {}))
    horde_facts = StubHordeFacts()
    clock = clock if clock is not None else FakeClock()
    horde_client = (
        horde.client()
        if key == KEY
        else HordeClient("https://fakehorde.test", key or "unused", transport=horde.transport)
    )
    real_basalt = basalt_client if basalt_client is not None else fake_basalt.client()
    if settings is None:
        settings = Settings(worker=WorkerSettings(name=name))
    timing = PopTiming(horde_client, clock)
    lock_stub = StubLock() if lock else None
    save_calls: list[Settings] = []
    sup = WorkerSupervisor(
        settings=settings,
        bus=bus,
        engine=engine,
        horde_facts=horde_facts,
        horde=timing,  # type: ignore[arg-type]
        basalt=real_basalt,
        horde_key=key,
        clock=clock.time,
        sleep=sleep if sleep is not None else clock.sleep,
        lock=lock_stub,  # type: ignore[arg-type]
        save_settings=save_calls.append,
    )
    try:
        yield Harness(
            sup=sup,
            bus=bus,
            horde=horde,
            basalt=fake_basalt,
            engine=engine,
            horde_facts=horde_facts,
            clock=clock,
            timing=timing,
            events=events,
            lock=lock_stub,  # type: ignore[arg-type]
            save_calls=save_calls,
            horde_client=horde_client,
            basalt_client=real_basalt,
        )
    finally:
        await horde_client.aclose()
        await real_basalt.aclose()


# -- The seam and the initial surface -------------------------------------------------------------


async def test_the_supervisor_satisfies_the_port_and_starts_unconfigured() -> None:
    async with harness() as h:
        assert isinstance(h.sup, SupervisorPort)
        assert isinstance(h.engine, EnginePort)
        assert isinstance(h.horde_facts, HordeFactsSource)
        assert h.sup.state == "stopped"
        assert h.sup.card is None and h.sup.pop_body == {}
        assert h.sup.ready is False
        assert h.sup.not_ready_reason == "worker is stopped"
        assert h.sup.skipped == {} and h.sup.running_jobs == 0 and h.sup.worker_id is None
        assert isinstance(h.sup.stats.started_at, float)


async def test_without_a_key_the_worker_stays_unconfigured_and_never_calls_the_horde() -> None:
    async with harness(key=None) as h:
        assert h.sup.state == "unconfigured"
        with pytest.raises(WorkerRefused, match="no horde API key"):
            await h.sup.start_worker()
        await h.sup.stop_worker()  # safe in every state
        assert h.sup.state == "unconfigured"
        assert h.horde.calls == [] and h.horde.pops == []
        assert h.sup.not_ready_reason == "worker is unconfigured"


async def test_start_refuses_when_another_instance_owns_the_lock() -> None:
    async with harness(lock=False) as h:
        h.horde.add_worker(NAME)
        with pytest.raises(WorkerRefused, match="another instance owns this worker"):
            await h.sup.start_worker()
        assert h.sup.state == "stopped"
        assert h.horde.calls == []  # refused before any horde call


async def test_start_refuses_with_the_engine_reason_and_never_pops() -> None:
    async with harness(fact_changes={"reachable": False}) as h:
        with pytest.raises(WorkerRefused) as excinfo:
            await h.sup.start_worker()
        assert excinfo.value.reason == "cannot start: engine unreachable"
        assert h.sup.state == "stopped"
        assert h.horde.pops == []
        assert h.sup.card is not None  # the card was still rebuilt for the panes
        assert h.sup.pop_body == {}  # and never a preview body


# -- A happy start (rule A) -----------------------------------------------------------------------


async def test_a_happy_start_goes_online_and_pops_the_exact_body() -> None:
    async with harness() as h:
        record = h.horde.add_worker(NAME)
        t0 = h.clock.time()
        await h.sup.start_worker()
        await h.bus.wait_idle()
        assert h.worker_states() == ["starting", "online"]
        assert h.sup.state == "online" and h.sup.ready is True and h.sup.not_ready_reason == ""
        assert h.sup.worker_id == record["id"]
        assert h.sup.stats.started_at == t0
        card_events = h.of(CardEvent)
        assert card_events and card_events[-1].ready is True and card_events[-1].reason == ""
        await wait_until(lambda: len(h.horde.pops) >= 1)
        body = h.horde.pops[0]
        assert body["name"] == NAME
        assert body["bridge_agent"] == BRIDGE_AGENT
        assert body["models"] == ["qwen-test"]
        assert body["amount"] == 1
        assert body["threads"] == 4  # the engine's reported concurrency
        assert record["online"] is True  # the fake shows the worker online
        await h.sup.start_worker()  # a no-op while online
        assert h.sup.state == "online"
        assert h.worker_states() == ["starting", "online"]


async def test_exactly_one_pop_per_interval_regardless_of_thread_count() -> None:
    async with harness() as h:  # the engine reports four serving slots
        await h.sup.start_worker()
        await wait_until(lambda: len(h.timing.pop_times) >= 4)
        times = h.timing.pop_times[:4]
        assert [t - times[0] for t in times] == [0.0, 1.0, 2.0, 3.0]  # one pop per poll interval
        assert h.sup.running_jobs == 0


async def test_no_pop_while_every_runner_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(worker=WorkerSettings(name=NAME), card=CardOverrideSettings(threads=1))
    async with harness(settings=settings, fact_changes={"concurrency": 1}) as h:
        gate = asyncio.Event()
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_prompt_job", recording_runner(h.clock, records, gate=gate))
        h.horde.jobs.append({"id": "j1", "model": "test-model", "payload": {"prompt": "hi"}})
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.running_jobs == 1)
        assert len(h.timing.pop_times) == 1
        for _ in range(30):
            await asyncio.sleep(0)
        assert len(h.timing.pop_times) == 1  # capacity 1: the busy runner holds the only slot
        gate.set()
        await wait_until(lambda: len(h.timing.pop_times) >= 2)


async def test_start_clears_a_stale_horde_maintenance_flag_first() -> None:
    async with harness() as h:
        record = h.horde.add_worker(NAME, maintenance_mode=True)
        await h.sup.start_worker()
        await h.bus.wait_idle()
        assert record["maintenance_mode"] is False
        assert h.sup.state == "online"
        await wait_until(lambda: len(h.horde.pops) >= 1)
        assert any("maintenance" in event.message for event in h.of(LogEvent))


async def test_start_moves_to_blocked_when_the_horde_flagged_the_worker() -> None:
    async with harness() as h:
        record = h.horde.add_worker(NAME, flagged=True, maintenance_msg="under review")
        await h.sup.start_worker()
        await h.bus.wait_idle()
        assert h.sup.state == "blocked"
        assert h.sup.worker_id == record["id"]
        alerts = h.alerts("worker-flagged")
        assert len(alerts) == 1
        assert alerts[0].level == "warning"
        assert alerts[0].title == "Put into maintenance by the horde moderators"
        assert alerts[0].body == "under review"
        assert h.horde.pops == []  # blocked before the first pop


# -- Job deadlines (rule E) -----------------------------------------------------------------------


async def test_prompt_job_deadline_is_ttl_minus_fifteen(monkeypatch: pytest.MonkeyPatch) -> None:
    async with harness() as h:
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_prompt_job", recording_runner(h.clock, records))
        await h.sup.start_worker()
        await h.sup._run_job({"id": "p1", "model": "test-model", "ttl": 150, "payload": {"prompt": "x"}})
        assert records[0].ctx.kind == "prompt" and records[0].ctx.model == "test-model"
        assert records[0].ctx.engine_model == "qwen-test"  # the card's engine model id
        assert records[0].ctx.trusted_owner is False
        assert records[0].ctx.deadline == records[0].at + 135.0
        await h.sup._run_job({"id": "p2", "model": "test-model", "ttl": 200, "payload": {"prompt": "x"}})
        assert records[1].ctx.deadline == records[1].at + 185.0
        await h.sup._run_job({"id": "p3", "model": "test-model", "ttl": 0, "payload": {"prompt": "x"}})
        assert records[2].ctx.deadline == records[2].at + 135.0  # a non-positive ttl means the default 150


async def test_streaming_chat_deadline_is_the_owner_cap_minus_ten(monkeypatch: pytest.MonkeyPatch) -> None:
    chat_job = {"id": "c1", "model": "test-model", "ttl": 150, "payload": {"stream_progress": True}, "chat": True}
    async with harness() as h:
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_chat_job", recording_runner(h.clock, records))
        await h.sup.start_worker()
        await h.sup._run_job(dict(chat_job))
        assert records[0].ctx.kind == "chat" and records[0].ctx.trusted_owner is False
        assert records[0].ctx.deadline == records[0].at + 190.0  # untrusted owner: 200 - 10
        h.horde_facts.facts.owner_trusted = True
        await h.sup._run_job(dict(chat_job, id="c2"))
        assert records[1].ctx.trusted_owner is True
        assert records[1].ctx.deadline == records[1].at + 590.0  # trusted owner: 600 - 10
        await h.sup._run_job({"id": "c3", "model": "test-model", "ttl": 150, "payload": {}, "chat": True})
        assert records[2].ctx.kind == "chat"
        assert records[2].ctx.deadline == records[2].at + 135.0  # not streaming: the ttl path


# -- End to end prompt job ------------------------------------------------------------------------


async def test_a_popped_prompt_job_is_submitted_end_to_end_with_a_stats_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with harness() as h:
        h.horde.jobs.append({"id": "j-e2e", "model": "test-model", "payload": {"prompt": PROMPT, "max_length": 32}})
        h.basalt.raw_script.append(RawScript(pieces=["Hello ", "world"]))
        await h.sup.start_worker()
        await wait_until(lambda: bool(h.horde.submitted))
        # a second job whose runner raises: the job faults nothing, the error surfaces through the
        # pool's error handler, and the loop keeps running
        h.horde.jobs.append({"id": "j-boom", "model": "test-model", "payload": {"prompt": "boom", "max_length": 16}})

        async def exploding(ctx: JobContext) -> Outcome:
            raise ValueError("job exploded")

        monkeypatch.setattr(supervisor_module, "run_prompt_job", exploding)
        await wait_until(lambda: any(e.level == "error" and e.message.startswith("ValueError") for e in h.of(LogEvent)))
        await h.bus.wait_idle()
        assert h.sup.state == "online"
        assert len(h.timing.pop_times) >= 3  # the loop survived the failed job
        body = h.horde.submitted[0]
        assert set(body) == {"id", "generation", "seed"}
        assert body["id"] == "j-e2e"
        assert body["generation"] == "Hello world"
        assert 1 <= body["seed"] <= 2**31 - 1
        stats_events = h.of(StatsEvent)
        assert stats_events and stats_events[-1].snapshot["jobs_submitted"] == 1
        assert stats_events[-1].snapshot["jobs_faulted"] == 0
        assert h.sup.stats.jobs_submitted == 1 and h.sup.stats.jobs_faulted == 0
        assert h.sup.stats.kudos_total == pytest.approx(1.5)
        assert all(PROMPT not in event.message for event in h.of(LogEvent))  # G11


# -- Stop, maintenance, info, delete (rule G) -----------------------------------------------------


async def test_stop_by_default_puts_maintenance_and_stops_popping() -> None:
    async with harness() as h:
        record = h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await wait_until(lambda: len(h.horde.pops) >= 1)
        await h.sup.stop_worker()
        assert h.sup.state == "maintenance"
        assert record["maintenance_mode"] is True
        assert record["maintenance_msg"] == "Stopped by its operator (BasaltWorker)"
        await h.sup.stop_worker()  # idempotent
        assert h.sup.state == "maintenance"
        pops_after = len(h.horde.pops)
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(h.horde.pops) == pops_after  # no pop after the stop


async def test_stop_without_maintenance_sends_no_put_and_ends_stopped() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await wait_until(lambda: len(h.horde.pops) >= 1)
        await h.sup.stop_worker(maintenance=False)
        assert h.sup.state == "stopped"
        assert h.sup.ready is False
        assert not any(method == "PUT" for method, _path, _key in h.horde.calls)


async def test_a_drain_timeout_cancels_the_leftover_job_and_faults_it() -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    async with harness(basalt_client=gated_basalt(entered, gate)) as h:
        h.horde.add_worker(NAME)
        h.horde.jobs.append({"id": "j-slow", "model": "test-model", "payload": {"prompt": "hi", "max_length": 16}})
        await h.sup.start_worker()
        assert await asyncio.wait_for(entered.wait(), 5)
        assert h.sup.running_jobs == 1
        stop_task = asyncio.create_task(h.sup.stop_worker(maintenance=False, drain_timeout=0.5))
        await wait_until(lambda: h.sup.state == "draining")
        await asyncio.wait_for(stop_task, 10)
        assert h.sup.state == "stopped"
        assert h.sup.running_jobs == 0
        await h.bus.wait_idle()
        fault = h.horde.submitted[0]
        assert fault["id"] == "j-slow"
        assert fault["fault_reason"] == "generation_error"  # the cancelled runner faulted its own job


async def test_set_maintenance_on_stops_with_the_message_and_off_returns_to_stopped() -> None:
    async with harness() as h:
        record = h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await wait_until(lambda: len(h.timing.pop_times) >= 1)
        await h.sup.set_maintenance(True, "brb")
        assert h.sup.state == "maintenance"
        assert record["maintenance_mode"] is True and record["maintenance_msg"] == "brb"
        await h.sup.set_maintenance(False)
        assert record["maintenance_mode"] is False
        assert h.sup.state == "stopped"


async def test_update_worker_info_edits_the_record_and_a_rename_updates_settings_and_body() -> None:
    async with harness() as h:
        record = h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await h.sup.stop_worker(maintenance=False)
        await h.sup.update_worker_info(info="hello", team="team-x")
        assert record["info"] == "hello" and record["team"] == "team-x"
        with pytest.raises(WorkerRefused, match="nothing to update"):
            await h.sup.update_worker_info()
        await h.sup.update_worker_info(name="renamed-worker")
        assert record["name"] == "renamed-worker"
        assert h.sup._settings.worker.name == "renamed-worker"
        assert h.save_calls and h.save_calls[-1].worker.name == "renamed-worker"
        assert h.sup.pop_body["name"] == "renamed-worker"
        h.horde.add_worker("other-worker")
        before = h.sup._settings.worker.name
        with pytest.raises(HordeError):
            await h.sup.update_worker_info(name="other-worker")  # a taken name propagates untouched
        assert h.sup._settings.worker.name == before
        assert h.sup.pop_body["name"] == before


async def test_delete_worker_requires_the_exact_name_and_removes_the_record() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        await h.sup.start_worker()
        with pytest.raises(WorkerRefused, match="exact name"):
            await h.sup.delete_worker(confirm_name="wrong-name")
        assert h.horde.workers  # a wrong name changes nothing
        await h.sup.delete_worker(confirm_name=NAME)
        assert h.sup.state == "stopped"
        assert h.sup.worker_id is None
        assert NAME not in {worker["name"] for worker in h.horde.workers.values()}


async def test_reload_settings_refuses_unknown_adapters_and_rebuilds_the_card() -> None:
    async with harness() as h:
        await h.sup.start_worker()
        bad = Settings(worker=WorkerSettings(name=NAME), adapters=AdapterSettings(target="Nope"))
        with pytest.raises(WorkerRefused, match="adapters:"):
            await h.sup.reload_settings(bad)
        good = Settings(worker=WorkerSettings(name=NAME), card=CardOverrideSettings(max_length=2048))
        await h.sup.reload_settings(good)
        await h.bus.wait_idle()
        assert h.sup.pop_body["max_length"] == 2048
        assert h.sup.state == "online"
        assert any("next start" in event.message for event in h.of(LogEvent))


async def test_renaming_a_worker_the_horde_does_not_know_yet_just_adopts_the_name() -> None:
    """The first-run case: the name is chosen before the worker ever popped, so there is no record to rename."""
    async with harness() as h:
        renamed = Settings(worker=WorkerSettings(name="bridge-beta"))
        await h.sup.reload_settings(renamed)
        await h.bus.wait_idle()
        assert not any(method == "PUT" for method, _path, _key in h.horde.calls)  # nothing to rename horde-side
        assert any("next start" in event.message for event in h.of(LogEvent))
        # and the first pop happens under the new name
        h.horde.add_worker("bridge-beta")
        await h.sup.start_worker()
        await wait_until(lambda: len(h.timing.pop_times) >= 1)
        assert h.horde.pops[0]["name"] == "bridge-beta"


async def test_renaming_a_known_worker_renames_the_horde_record_too() -> None:
    record = None
    async with harness() as h:
        record = h.horde.add_worker(NAME)
        renamed = Settings(worker=WorkerSettings(name="bridge-beta"))
        await h.sup.reload_settings(renamed)
        await h.bus.wait_idle()
    assert record is not None and record["name"] == "bridge-beta"
    assert any(method == "PUT" for method, _path, _key in h.horde.calls)


# -- The pop error ladder (rule D) ----------------------------------------------------------------


async def test_a_worker_maintenance_pop_answer_stops_the_loop_without_a_retry_storm() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.maintenance = True
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.state == "maintenance")
        assert h.horde.pops[0] is not None
        assert len(h.horde.pops) == 1
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(h.horde.pops) == 1  # no retry storm
        assert h.sup.not_ready_reason == "worker is maintenance"


async def test_a_flagged_maintenance_pop_answer_blocks_the_worker_with_an_alert() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.flagged = True
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.state == "blocked")
        await h.bus.wait_idle()
        alerts = h.alerts("worker-flagged")
        assert len(alerts) == 1 and alerts[0].level == "warning"
        assert len(h.horde.pops) == 1


async def test_a_rejected_key_moves_to_error_and_stops_popping() -> None:
    async with harness(key=WRONG_KEY) as h:
        h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.state == "error")
        await h.bus.wait_idle()
        alerts = h.alerts("horde-key")
        assert alerts and alerts[0].level == "error"
        assert alerts[0].title == "Horde API key rejected"
        assert len(h.horde.pops) == 1
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(h.horde.pops) == 1  # no crash, no further pops


async def test_rate_limit_backoff_grows_and_a_success_resets_it() -> None:
    async with harness() as h:
        await h.sup.start_worker()
        assert h.sup._pool is not None
        h.sup._pool.request_stop()  # stop the loop; the worker stays online for manual pops
        h.horde.rate_limit_after = 0  # every pop now answers 429
        assert await h.sup._pop() is None
        assert h.sup._backoff_delay == 1.0
        assert h.sup.state == "online"
        assert await h.sup._pop() is None  # inside the window: no horde call at all
        assert len(h.timing.pop_times) == 1
        h.clock.now += 1.0
        assert await h.sup._pop() is None
        assert h.sup._backoff_delay == 2.0  # doubled
        h.clock.now += 2.0
        assert await h.sup._pop() is None
        assert h.sup._backoff_delay == 4.0
        await h.bus.wait_idle()
        messages = [event.message for event in h.of(LogEvent)]
        assert any("backing off 1s" in message for message in messages)
        assert any("backing off 2s" in message for message in messages)
        h.horde.rate_limit_after = None  # the limit lifts
        h.clock.now += 4.0
        assert await h.sup._pop() is None  # a success: no job, but the back-off resets
        assert h.sup._backoff_delay == 0.0
        h.horde.rate_limit_after = 0
        assert await h.sup._pop() is None
        assert h.sup._backoff_delay == 1.0  # and the next failure starts from one again


async def test_an_unreachable_horde_backs_off_and_recovers() -> None:
    async with harness() as h:
        await h.sup.start_worker()
        assert h.sup._pool is not None
        h.sup._pool.request_stop()
        h.horde.down = True
        assert await h.sup._pop() is None
        assert h.sup._backoff_delay == 1.0
        assert h.sup.state == "online"  # a transport failure stays online
        h.clock.now += 1.0
        assert await h.sup._pop() is None
        assert h.sup._backoff_delay == 2.0
        h.horde.down = False
        h.clock.now += 2.0
        assert await h.sup._pop() is None  # recovered: a normal "no job" answer
        assert h.sup._backoff_delay == 0.0
        assert h.sup.state == "online"


async def test_a_refused_pop_moves_to_error_with_a_pop_refused_alert() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.next_pop_error = (400, {"rc": "BadActivation", "message": "activation is invalid"})
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.state == "error")
        await h.bus.wait_idle()
        alerts = h.alerts("pop-refused")
        assert alerts and alerts[0].level == "error"
        assert "400" in alerts[0].body and "BadActivation" in alerts[0].body
        assert len(h.horde.pops) == 1


async def test_pop_permission_403_is_not_classified_as_a_rejected_key() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.next_pop_error = (403, {"rc": "NotModerator", "message": "moderator access required"})
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.state == "error")
        await h.bus.wait_idle()
        assert h.alerts("horde-key") == []
        alerts = h.alerts("pop-refused")
        assert len(alerts) == 1
        assert "403" in alerts[0].body and "NotModerator" in alerts[0].body
        assert len(h.horde.pops) == 1


# -- The advertisement (rule C) -------------------------------------------------------------------


async def test_an_engine_model_change_rebuilds_the_card_and_replaces_the_capabilities() -> None:
    async with harness() as h:
        await h.sup.start_worker()
        assert h.sup.pop_body["models"] == ["qwen-test"]
        cards_before = len(h.of(CardEvent))
        old_caps = capabilities.CAPABILITIES
        h.engine.facts = dataclasses.replace(h.engine.facts, model_id="other-model")  # a fresh gather
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await h.bus.wait_idle()
        assert h.sup.card is not None and h.sup.card.get("models") == ["other-model"]
        assert h.sup.pop_body["models"] == ["other-model"]
        assert capabilities.CAPABILITIES is not old_caps  # replaced, never mutated
        assert capabilities.CAPABILITIES.max_length == h.sup.pop_body["max_length"]
        assert len(h.of(CardEvent)) > cards_before
        h.sup._pool.request_stop()  # stop the loop: its per-pop refresh would race the events below
        await h.bus.wait_idle()
        h.engine.facts = dataclasses.replace(h.engine.facts, model_id="third-model")
        await h.bus.publish(HordeEvent(kind="performance", payload={}))  # not a worker/account event
        await h.bus.wait_idle()
        assert h.sup.pop_body["models"] == ["other-model"]
        await h.bus.publish(HordeEvent(kind="worker", payload={}))
        await h.bus.wait_idle()
        assert h.sup.pop_body["models"] == ["third-model"]


async def test_a_runner_samplers_refusal_survives_the_rebuild() -> None:
    async with harness(fact_changes={"more_samplers": True}) as h:
        await h.sup.start_worker()
        assert capabilities.CAPABILITIES.more_samplers is True
        capabilities.CAPABILITIES.more_samplers = False  # what the prompt runner records on a refusal
        await h.sup._refresh_advertisement()
        assert capabilities.CAPABILITIES.more_samplers is False  # the resolved value keeps it False
        h.engine.facts = dataclasses.replace(h.engine.facts, model_id="other-model")  # force a full rebuild
        await h.sup._refresh_advertisement()
        assert capabilities.CAPABILITIES.more_samplers is False  # still False across the rebuild


async def test_a_refused_vision_probe_warns_once_per_episode_and_drops_vision() -> None:
    async with harness(fact_changes={"input_modalities": ("text", "image")}) as h:
        h.engine.vision_probe = False
        await h.sup.start_worker()
        assert h.sup.card is not None
        assert "vision" not in h.sup.card.features()
        assert capabilities.CAPABILITIES.vision is False
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await h.bus.wait_idle()
        assert len(h.alerts("vision-probe")) == 1  # ONE per episode
        h.engine.vision_probe = True  # a later probe passed: the episode is over
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await h.bus.wait_idle()
        h.engine.vision_probe = False
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await h.bus.wait_idle()
        assert len(h.alerts("vision-probe")) == 2  # a new episode may warn again


# -- The bus handler (rule F) ---------------------------------------------------------------------


async def test_a_crashed_pool_loop_moves_to_error_with_a_type_name_and_an_alert() -> None:
    clock = FakeClock()
    real_sleep = clock.sleep
    calls = {"n": 0}

    async def exploding_sleep(delay: float) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("sleep exploded")
        await real_sleep(delay)

    async with harness(clock=clock, sleep=exploding_sleep) as h:
        h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.state == "error")
        await h.bus.wait_idle()
        worker_events = h.of(WorkerEvent)
        assert worker_events[-1].state == "error"
        assert worker_events[-1].detail == "RuntimeError"  # the type name only, never the message (G11)
        alerts = h.alerts("pop-loop")
        assert alerts and alerts[0].level == "error"
        assert h.sup.running_jobs == 0


# -- Engine actions with coordination (rule H) ----------------------------------------------------


async def test_a_managed_restart_drains_then_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.engine.managed = True
        gate = asyncio.Event()
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_prompt_job", recording_runner(h.clock, records, gate=gate))
        h.horde.jobs.append({"id": "j1", "model": "test-model", "payload": {"prompt": "hi"}})
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.running_jobs == 1)
        action_task = asyncio.create_task(h.sup.engine_action("restart", None))
        await wait_until(lambda: h.sup.state == "draining")  # the worker drained first
        gate.set()
        result = await asyncio.wait_for(action_task, 10)
        assert result == {"status": "ok", "action": "restart"}
        assert h.engine.actions == [("restart", None)]
        assert not any(method == "PUT" for method, _path, _key in h.horde.calls)  # the horde was not flagged
        await wait_until(lambda: h.sup.state == "online")  # resumed: the engine already reports ready
        await wait_until(lambda: len(h.timing.pop_times) >= 2)  # and pops again
        # a restart while the engine still reports starting: the resume waits for an EngineEvent
        h.engine.state = "starting"
        await h.sup.engine_action("restart", None)
        assert h.sup.state == "stopped"
        for _ in range(10):
            await asyncio.sleep(0)
        assert h.sup.state == "stopped"  # no resume while the engine is starting
        h.engine.state = "ready"
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await wait_until(lambda: h.sup.state == "online")


# -- Prompt visibility: the interface's privacy toggle --------------------------------------------

PROMPT_TEXT = "the quick brown fox jumps over the lazy dog"
CHAT_TEXT = "Tell me about the aurora, please."


async def test_nothing_of_a_job_is_kept_while_prompts_are_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default: a job runs and nothing of what it was given is kept to show."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_prompt_job", recording_runner(h.clock, records))
        await h.sup.start_worker()
        h.horde.jobs.append({"id": "j-hidden", "model": "test-model", "payload": {"prompt": PROMPT_TEXT}})
        await wait_until(lambda: len(records) == 1)
        assert h.sup._show_prompts is False
        assert await h.sup.job_payload("j-hidden") is None
        assert h.sup._prompts == {}


async def test_a_shown_prompt_is_kept_for_the_interface_and_never_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shown: a job's prompt is kept for ``job_payload`` — and no event ever carries it (G11)."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_prompt_job", recording_runner(h.clock, records))
        await h.sup.set_show_prompts(True)
        await h.sup.start_worker()
        h.horde.jobs.append({"id": "j-shown", "model": "test-model", "payload": {"prompt": PROMPT_TEXT}})
        await wait_until(lambda: len(records) == 1)
        await h.wait_idle()
        assert await h.sup.job_payload("j-shown") == {"kind": "prompt", "prompt": PROMPT_TEXT}
        assert await h.sup.job_payload("no-such-job") is None
        published = " ".join(
            str(getattr(event, "message", "")) + str(getattr(event, "detail", "")) for event in h.events
        )
        assert PROMPT_TEXT not in published, "the prompt reached an event"


async def test_job_payload_answers_nothing_while_hidden_whatever_the_memory_holds() -> None:
    """A second lock on the same door: hidden means None, even for text that is in memory."""
    async with harness() as h:
        h.sup._prompts["j1"] = {"kind": "prompt", "prompt": "left over"}
        assert await h.sup.job_payload("j1") is None


async def test_hiding_prompts_forgets_what_was_kept_at_once() -> None:
    """The toggle turned off: what was kept is gone before the call returns."""
    async with harness() as h:
        await h.sup.set_show_prompts(True)
        h.sup._remember({"id": "j1", "payload": {"prompt": "kept while shown"}})
        assert await h.sup.job_payload("j1") == {"kind": "prompt", "prompt": "kept while shown"}
        await h.sup.set_show_prompts(False)
        assert h.sup._prompts == {}
        assert await h.sup.job_payload("j1") is None


async def test_a_chat_job_keeps_its_messages_and_only_text() -> None:
    """A chat job: role and text per message; content that is not text is named, not kept."""
    async with harness() as h:
        await h.sup.set_show_prompts(True)
        h.sup._remember(
            {
                "id": "c1",
                "chat": True,
                "payload": {
                    "messages": [
                        {"role": "system", "content": "You are terse."},
                        {"role": "user", "content": CHAT_TEXT},
                        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:…"}}]},
                    ],
                    "max_tokens": 16,
                },
            }
        )
        assert await h.sup.job_payload("c1") == {
            "kind": "chat",
            "messages": [
                {"role": "system", "content": "You are terse."},
                {"role": "user", "content": CHAT_TEXT},
                {"role": "user", "content": "(not text)"},
            ],
        }


async def test_the_kept_prompt_text_carries_no_terminal_control_characters() -> None:
    """A request may carry the characters a terminal obeys inside its prompt (an ESC can
    clear the screen, retitle the window); what is kept for the interface holds none of
    them — while emoji, Chinese and brackets survive for the console to render."""
    async with harness() as h:
        await h.sup.set_show_prompts(True)
        h.sup._remember(
            {
                "id": "j-esc",
                "payload": {"prompt": "a\x1b[2Jb\x00c\td\ne\x1b]0;pwned\x07f\U0001f600 你好 [System]"},
            }
        )
        assert await h.sup.job_payload("j-esc") == {
            "kind": "prompt",
            "prompt": "a[2Jbc\td\ne]0;pwnedf\U0001f600 你好 [System]",
        }


async def test_a_chat_job_keeps_its_role_and_content_terminal_safe_too() -> None:
    """The same hygiene on both halves of a chat message."""
    async with harness() as h:
        await h.sup.set_show_prompts(True)
        h.sup._remember(
            {
                "id": "c-esc",
                "chat": True,
                "payload": {"messages": [{"role": "us\x1ber", "content": "hi\x00 \x1b[31m"}]},
            }
        )
        assert await h.sup.job_payload("c-esc") == {
            "kind": "chat",
            "messages": [{"role": "user", "content": "hi [31m"}],
        }


async def test_the_kept_text_is_capped_per_job_and_in_how_many_jobs_are_kept() -> None:
    """A long prompt is cut with a marker; only the newest jobs are remembered."""
    async with harness() as h:
        await h.sup.set_show_prompts(True)
        h.sup._remember({"id": "long", "payload": {"prompt": "x" * (supervisor_module._PROMPT_CHARS * 2)}})
        kept = await h.sup.job_payload("long")
        assert kept is not None and kept["prompt"].endswith("…")
        assert len(kept["prompt"]) == supervisor_module._PROMPT_CHARS + 1
        for index in range(supervisor_module._PROMPT_HISTORY + 5):
            h.sup._remember({"id": f"j{index}", "payload": {"prompt": "p"}})
        assert len(h.sup._prompts) == supervisor_module._PROMPT_HISTORY
        assert await h.sup.job_payload("long") is None  # the oldest were forgotten
        newest = f"j{supervisor_module._PROMPT_HISTORY + 4}"
        assert await h.sup.job_payload(newest) == {"kind": "prompt", "prompt": "p"}


async def test_saving_settings_resyncs_prompt_visibility_with_the_setting() -> None:
    """A save is the moment the session's toggle follows ``ui.show_prompts`` again."""
    async with harness() as h:
        await h.sup.set_show_prompts(True)
        h.sup._remember({"id": "j1", "payload": {"prompt": "kept"}})
        await h.sup.reload_settings(Settings(worker=WorkerSettings(name=NAME)))  # show_prompts is off by default
        assert h.sup._show_prompts is False and h.sup._prompts == {}
        await h.sup.reload_settings(Settings(worker=WorkerSettings(name=NAME), ui=UiSettings(show_prompts=True)))
        assert h.sup._show_prompts is True


# -- Launch-start: the worker starts by itself when the program runs -------------------------------


def loading(h: Harness) -> None:
    """The stub engine reports a model loading — with the facts a loading engine has."""
    h.engine.state = "loading"
    h.engine.facts = dataclasses.replace(h.engine.facts, loaded=False)


def ready(h: Harness) -> None:
    """The stub engine reports ready — with the facts a ready engine has.

    The advertisement is derived again only when its inputs change, so a state change
    without a facts change would leave the stale one in place (as it would in production).
    """
    h.engine.state = "ready"
    h.engine.facts = dataclasses.replace(h.engine.facts, loaded=True)


async def test_start_when_ready_starts_at_once_when_everything_is_ready() -> None:
    """Engine ready, horde answering: the pop loop is up before the call returns."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        assert await h.sup.start_when_ready() is True
        assert h.sup.state == "online"
        await wait_until(lambda: len(h.timing.pop_times) >= 1)


async def test_start_when_ready_waits_for_the_engine_and_needs_no_further_ask() -> None:
    """The engine still loading: the start is armed, and the engine's ready event lets it go."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        loading(h)
        assert await h.sup.start_when_ready() is True
        await h.wait_idle()
        assert h.sup.state == "stopped"
        assert h.of(WorkerEvent)[-1].detail == "waiting to start by itself: cannot start: a model is loading"
        assert h.timing.pop_times == []
        await h.bus.publish(EngineEvent(state="loading", facts=h.engine.facts))
        await h.wait_idle()
        assert h.sup.state == "stopped"  # still loading: nothing starts
        ready(h)
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await wait_until(lambda: h.sup.state == "online")
        await wait_until(lambda: len(h.timing.pop_times) >= 1)


async def test_manual_managed_start_waits_for_ready_and_launches_only_once() -> None:
    async with harness() as h:
        h.engine.managed = True
        h.engine.state = "down"
        h.engine.facts.reachable = False
        assert not h.engine.actions
        await h.sup.start_worker()
        await h.sup.start_worker()
        await h.wait_idle()
        assert h.engine.actions == [("launch", None)]
        assert (
            h.of(WorkerEvent)[-1].detail
            == "Engine is loading, horde worker will be launched once the engine is available"
        )
        assert not h.timing.pop_times
        h.engine.facts = dataclasses.replace(h.engine.facts, reachable=True)
        ready(h)
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await wait_until(lambda: bool(h.timing.pop_times))


async def test_an_explicit_stop_disarms_the_launch_start() -> None:
    """Stopped by hand while it waits for the engine: the ready event starts nothing."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        loading(h)
        await h.sup.start_when_ready()
        await h.sup.stop_worker(maintenance=False)
        ready(h)  # the engine the armed start was waiting for arrives …
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await h.wait_idle()
        for _ in range(20):
            await asyncio.sleep(0)
        assert h.sup.state == "stopped"  # … and starts nothing: the stop by hand disarmed it
        assert h.timing.pop_times == []


async def test_a_horde_outage_at_launch_is_retried_when_the_horde_answers() -> None:
    """The horde unreachable at launch: the worker says so, and starts on the horde's next good poll."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.down = True
        assert await h.sup.start_when_ready() is True
        await h.wait_idle()
        assert h.sup.state == "stopped"
        assert "the horde refused the start" in h.of(WorkerEvent)[-1].detail
        h.horde.down = False
        await h.bus.publish(HordeEvent(kind="worker", payload={}))  # what the monitor publishes on a good cycle
        await wait_until(lambda: h.sup.state == "online")
        await wait_until(lambda: len(h.timing.pop_times) >= 1)


async def test_a_horde_outage_during_the_wait_is_retried_when_the_horde_answers() -> None:
    """The horde fine at launch and down when the engine is ready: the due start is postponed, then retried."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        loading(h)
        await h.sup.start_when_ready()  # refused before any horde call: the engine is loading
        await h.wait_idle()
        h.horde.down = True
        ready(h)
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await wait_until(lambda: any("the horde refused the start" in event.detail for event in h.of(WorkerEvent)))
        assert h.sup.state == "stopped"
        assert h.sup._resume_when_ready is True  # postponed, not abandoned
        h.horde.down = False
        await h.bus.publish(HordeEvent(kind="worker", payload={}))
        await wait_until(lambda: h.sup.state == "online")


async def test_a_refused_manual_start_does_not_cancel_the_armed_one() -> None:
    """Start pressed by hand while the engine loads: refused — and the armed start still fires."""
    async with harness() as h:
        h.horde.add_worker(NAME)
        loading(h)
        await h.sup.start_when_ready()
        with pytest.raises(WorkerRefused):
            await h.sup.start_worker()
        assert h.sup._resume_when_ready is True  # the refusal by hand left the armed start alone
        ready(h)
        await h.bus.publish(EngineEvent(state="ready", facts=h.engine.facts))
        await wait_until(lambda: h.sup.state == "online")


async def test_start_when_ready_has_nothing_to_arm_without_a_key_or_the_lock() -> None:
    """No key, or another instance owns the worker: False, and no start is left armed."""
    async with harness(key=None) as h:
        assert await h.sup.start_when_ready() is False
        assert h.sup.state == "unconfigured"
        assert h.worker_states() == []
    async with harness(lock=False) as h:
        h.horde.add_worker(NAME)
        assert await h.sup.start_when_ready() is False
        assert h.sup.state == "stopped"
        await h.bus.publish(HordeEvent(kind="worker", payload={}))
        for _ in range(20):
            await asyncio.sleep(0)
        assert h.sup.state == "stopped"
        assert h.timing.pop_times == []


async def test_an_attached_restart_passes_straight_through() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        await h.sup.start_worker()
        await wait_until(lambda: len(h.timing.pop_times) >= 1)
        result = await h.sup.engine_action("restart")
        assert result == {"status": "ok", "action": "restart"}
        assert h.engine.actions == [("restart", None)]
        assert h.sup.state == "online"  # no pause around an attached engine
        await wait_until(lambda: len(h.timing.pop_times) >= 2)  # the loop was never stopped


# -- Exit (rule I) --------------------------------------------------------------------------------


async def test_request_exit_drains_faults_leftovers_puts_maintenance_and_returns() -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    settings = Settings(worker=WorkerSettings(name=NAME, exit_drain_timeout_s=1.0))
    async with harness(settings=settings, basalt_client=gated_basalt(entered, gate)) as h:
        record = h.horde.add_worker(NAME)
        h.horde.jobs.append({"id": "j-exit", "model": "test-model", "payload": {"prompt": "hi", "max_length": 16}})
        run_task = asyncio.create_task(h.sup.run())
        await wait_until(lambda: h.worker_states() == ["stopped"])  # run published the initial state
        await h.sup.start_worker()
        await wait_until(lambda: h.sup.running_jobs == 1)
        await h.sup.request_exit()
        await h.sup.request_exit()  # never raises, twice is fine
        await asyncio.wait_for(run_task, 15)
        await h.bus.wait_idle()
        assert h.sup.state == "maintenance"  # the settings' default maintenance on stop
        assert record["maintenance_mode"] is True
        assert record["maintenance_msg"] == "Stopped by its operator (BasaltWorker)"
        fault = h.horde.submitted[0]
        assert fault["id"] == "j-exit" and fault["fault_reason"] == "generation_error"
        assert h.lock.released
        assert any(event.message == "worker stopped" for event in h.of(LogEvent))
        with pytest.raises(WorkerRefused, match="exiting"):
            await h.sup.start_worker()


# -- Idle alert and skip counters (rules B/E) -----------------------------------------------------


async def test_the_idle_alert_fires_once_after_ten_minutes_and_resets_with_a_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.skipped = {"queue_full": 5, "no_workers": 2, "kudos": 9, "too_many": 1}
        records: list[RecordedJob] = []
        monkeypatch.setattr(supervisor_module, "run_prompt_job", recording_runner(h.clock, records))
        await h.sup.start_worker()
        await wait_until(lambda: len(h.timing.pop_times) >= 1)
        assert h.alerts("worker-idle") == []
        h.clock.now += 601.0
        await wait_until(lambda: bool(h.alerts("worker-idle")))
        alert = h.alerts("worker-idle")[0]
        assert alert.level == "warning" and alert.title == "Online but idle for 10 minutes"
        body = alert.body
        assert "compare the model name" in body
        assert "too_many" not in body  # only the top three reasons
        assert body.index("kudos=") < body.index("queue_full=") < body.index("no_workers=")  # ordered by count
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(h.alerts("worker-idle")) == 1  # ONE
        h.horde.jobs.append({"id": "j-idle", "model": "test-model", "payload": {"prompt": "hi"}})
        await wait_until(lambda: h.sup._last_job_at is not None)  # a job resets the episode
        h.clock.now += 601.0
        await wait_until(lambda: len(h.alerts("worker-idle")) == 2)


async def test_skipped_counters_accumulate_into_a_skipped_job_event() -> None:
    async with harness() as h:
        h.horde.add_worker(NAME)
        h.horde.skipped = {"queue_full": 2}
        h.horde.messages = [{"message": "the horde says hi"}]
        await h.sup.start_worker()
        await wait_until(lambda: len(h.timing.pop_times) >= 2)
        h.sup._pool.request_stop()  # stop producing; the dispatcher then drains the queue
        await h.bus.wait_idle()
        skipped = [event for event in h.of(JobEvent) if event.kind == "skipped"]
        assert skipped[0].skipped == {"queue_full": 2}
        assert skipped[-1].skipped == {"queue_full": 4}  # cumulative across pops
        assert skipped[0].messages == [{"message": "the horde says hi"}]
        assert h.sup.skipped == {"queue_full": 4}


# -- The fault guard (rule F) ---------------------------------------------------------------------


async def test_the_fault_guard_fires_once_per_episode_and_pauses_when_enabled() -> None:
    settings = Settings(worker=WorkerSettings(name=NAME, fault_guard_auto_pause=True))
    async with harness(settings=settings) as h:
        record = h.horde.add_worker(NAME)
        await h.sup.start_worker()

        async def publish_fault(job_id: str) -> None:
            await h.bus.publish(
                JobEvent(
                    kind="faulted",
                    job_id=job_id,
                    job_kind="prompt",
                    model="test-model",
                    detail="x",
                    outcome=Outcome(state="faulted", detail="x"),
                )
            )

        for i in range(11):
            await publish_fault(f"f{i}")
        await h.bus.wait_idle()
        assert len(h.alerts("fault-guard")) == 1
        assert h.alerts("fault-guard")[0].title == "Fault guard"
        await wait_until(lambda: h.sup.state == "maintenance")  # auto-pause stopped with maintenance
        assert record["maintenance_mode"] is True
        assert record["maintenance_msg"] == "Paused by the fault guard"
        for i in range(5):
            await publish_fault(f"g{i}")
        await h.bus.wait_idle()
        assert len(h.alerts("fault-guard")) == 1  # no second alert inside the episode
        await h.bus.publish(
            JobEvent(
                kind="submitted",
                job_id="s1",
                job_kind="prompt",
                model="test-model",
                outcome=Outcome(state="submitted", reward=1.0),
            )
        )
        await h.bus.wait_idle()
        for i in range(11):
            await publish_fault(f"h{i}")
        await h.bus.wait_idle()
        assert len(h.alerts("fault-guard")) == 2  # the submitted job ended the episode
