"""End-to-end tests: whole worker sessions driven through the composed runtime (plan §4).

Each test is one session: the real :func:`~basalt_worker.runtime.build_runtime` wiring runs
against the two contract fakes behind the real clients (no network, G8), the interface's
:class:`~basalt_worker.tui.store.Store` is fed from the same event bus as the runtime, and
every test ends by asking the worker to exit and waiting for
:func:`~basalt_worker.runtime.run_runtime` to return — even when an assertion failed. Time
is real: the engine loop runs at a short interval while the pop interval stays at its 1 s
settings minimum, so every wait polls with a loud timeout instead of hanging. No assertion
ever looks at prompt or reply text in a log or an event (G11) — the tests assert the
absence instead.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from basalt_worker.adapters import basalt_config
from basalt_worker.adapters.basalt_process import LaunchPlan
from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
from basalt_worker.engine.events import AlertEvent, CardEvent, Event, JobEvent, LogEvent, StatsEvent
from basalt_worker.runtime import Runtime, build_runtime, run_runtime
from basalt_worker.tui.store import Store
from tests.contract.fake_basalt import ChatScript, FakeBasalt, RawScript
from tests.contract.fake_horde import FakeHorde

NAME = "bridge-alpha"
KEY = "fake-key-0000"
ENGINE_URL = "http://127.0.0.1:8080"
POLL_PATH = "/api/v2/generate/text/pop"
PROGRESS_PATH = "/api/v2/generate/text/progress"
MAINTENANCE_MESSAGE = "Stopped by its operator (BasaltWorker)"  # the settings' default message
PROMPT_TEXT = "the secret zebra prompt"
RAW_REPLY_TEXT = "Brontide mosaic answer"
CHAT_PROMPT_TEXT = "Tell me about the aurora, please."
CHAT_REPLY_TEXT = "Shimmering curtains"

FAULT_BODY_KEYS = {"id", "state", "generation", "seed", "fault_reason"}


async def wait_until(
    predicate: Callable[[], bool], timeout: float = 15.0, message: str = "condition not reached in time"
) -> None:
    """Poll ``predicate`` on real time; fail loudly instead of hanging."""
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(message)


def session_settings(**worker: Any) -> Settings:
    """Attached-engine settings under the fixed worker name, with worker overrides."""
    return Settings(worker=WorkerSettings(name=NAME, **worker), engine=EngineSettings(mode="attached", url=ENGINE_URL))


def ready_engine() -> FakeBasalt:
    """A fake Basalt with its model loaded: the usual starting point."""
    fake = FakeBasalt()
    fake.loaded = "test-model"
    return fake


def pop_attempts(horde: FakeHorde) -> list[tuple[str, str, str | None]]:
    """Every pop request the fake saw, including refused and unreachable ones."""
    return [call for call in horde.calls if call[1] == POLL_PATH]


def backoff_warnings(events: list[Event]) -> int:
    """How many pop back-off warnings the bus has carried so far."""
    return sum(
        1
        for event in events
        if isinstance(event, LogEvent) and event.level == "warning" and "backing off" in event.message
    )


def assert_no_prompt_or_reply_leak(events: list[Event], *secrets: str) -> None:
    """No published LogEvent message and no JobEvent detail ever carries job text (G11)."""
    for event in events:
        if isinstance(event, LogEvent):
            for secret in secrets:
                assert secret not in event.message, "prompt or reply text leaked into a log line"
        if isinstance(event, JobEvent):
            for secret in secrets:
                assert secret not in event.detail, "prompt or reply text leaked into a job detail"


async def exit_runtime(runtime: Runtime, run: asyncio.Task[None]) -> None:
    """Ask the worker to exit and wait for ``run_runtime`` to return; the session's last resort."""
    await runtime.worker.request_exit()
    await asyncio.wait_for(run, 20)


class ParkedEngine:
    """A Basalt transport wrapper that parks the raw generate stream of watched job ids.

    The one lever the fakes do not offer: the raw stream of a watched job records that it
    was entered and then waits on its own event, so a runner stays mid-generation until the
    test releases it (or the supervisor cancels it). Everything else is delegated to the fake.
    """

    def __init__(self, fake: FakeBasalt) -> None:
        self._fake = fake
        self._parks: dict[str, asyncio.Event] = {}
        self.entered: list[str] = []

    def park(self, job_id: str) -> None:
        """Park the raw stream of ``job_id`` from now on (register before the pop serves it)."""
        self._parks[job_id] = asyncio.Event()

    def release_all(self) -> None:
        """Let every parked stream continue into the fake."""
        for event in self._parks.values():
            event.set()
        self._parks.clear()

    @property
    def transport(self) -> httpx.MockTransport:
        """A MockTransport wired to this wrapper."""
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        request_id = request.headers.get("x-client-request-id")
        if request.url.path == "/api/extra/generate/stream" and request_id in self._parks:
            self.entered.append(request_id)
            await self._parks[request_id].wait()
        return await self._fake._handle(request)


async def test_a_whole_session_from_start_to_exit(tmp_path: Path) -> None:
    """Start → prompt submit → streaming chat submit → stop into maintenance → start again → exit."""
    horde, basalt = FakeHorde(), ready_engine()
    record = horde.add_worker(NAME)
    horde.jobs.append({"id": "job-p1", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}})
    horde.jobs.append(
        {
            "id": "job-c1",
            "model": "test-model",
            "chat": True,
            "payload": {
                "messages": [{"role": "user", "content": CHAT_PROMPT_TEXT}],
                "stream_progress": True,
                "max_tokens": 16,
            },
        }
    )
    basalt.raw_script.append(RawScript(pieces=["Brontide", " mosaic", " answer"], finish_reason="stop"))
    basalt.chat_script.append(
        ChatScript(deltas=[{"content": "Shimmering"}, {"content": " curtains"}], finish_reason="stop")
    )
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        assert runtime.worker.state == "online"
        await wait_until(lambda: len(horde.submitted) >= 2, message="the two queued jobs were never both submitted")

        prompt_body = next(body for body in horde.submitted if body["id"] == "job-p1")
        assert set(prompt_body) == {"id", "generation", "seed"}
        chat_body = next(body for body in horde.submitted if body["id"] == "job-c1")
        assert chat_body.get("model_id") == "test-model"
        assert isinstance(chat_body.get("message"), dict)
        assert [call for call in horde.calls if call[1] == PROGRESS_PATH]  # the chat lease was kept alive on the way

        pops_before = len(pop_attempts(horde))
        await runtime.worker.stop_worker()
        assert runtime.worker.state == "maintenance"
        assert record["maintenance_mode"] is True
        assert record["maintenance_msg"] == MAINTENANCE_MESSAGE
        await asyncio.sleep(1.5)
        assert len(pop_attempts(horde)) == pops_before  # maintenance pops nothing

        await runtime.worker.start_worker()
        assert record["maintenance_mode"] is False  # the start cleared the stale flag on the record
        await wait_until(
            lambda: len(pop_attempts(horde)) > pops_before, message="the worker did not pop again after start"
        )
    finally:
        await exit_runtime(runtime, run)

    assert runtime.worker.state == "maintenance"  # the exit put the worker back into maintenance
    assert record["maintenance_mode"] is True
    assert_no_prompt_or_reply_leak(events, PROMPT_TEXT, RAW_REPLY_TEXT, CHAT_PROMPT_TEXT, CHAT_REPLY_TEXT)


async def test_one_runtime_session_submits_cancels_faults_and_refreshes_its_card(tmp_path: Path) -> None:
    """A single composed session exercises jobs, cancellation, a fault, card refresh and maintenance."""
    horde, basalt = FakeHorde(), ready_engine()
    record = horde.add_worker(NAME)
    basalt.models_configured.append("next-model")
    horde.jobs.extend(
        [
            {"id": "session-prompt", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}},
            {
                "id": "session-cancel",
                "model": "next-model",
                "chat": True,
                "payload": {
                    "messages": [{"role": "user", "content": CHAT_PROMPT_TEXT}],
                    "stream_progress": True,
                    "max_tokens": 16,
                },
            },
            {"id": "session-fault", "model": "next-model", "payload": {"prompt": "overflow", "max_length": 16}},
        ]
    )
    horde.cancelled.add("session-cancel")
    basalt.raw_script.extend(
        [
            RawScript(pieces=["Brontide", " mosaic", " answer"], finish_reason="stop"),
            RawScript(status=400, error_text="the prompt exceeds the available context window"),
        ]
    )
    basalt.chat_script.append(ChatScript(deltas=[{"content": "cancel me"}], finish_reason="stop"))
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    store = Store()
    runtime.bus.subscribe(store.apply)
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(
            lambda: any(
                isinstance(event, CardEvent) and event.pop_body.get("models") == ["test-model"] for event in events
            )
        )
        await runtime.worker.engine_action("switch_model", "next-model")
        await wait_until(
            lambda: any(
                isinstance(event, CardEvent) and event.pop_body.get("models") == ["next-model"] for event in events
            ),
            message="engine model change was not reflected in the advertised card",
        )
        await wait_until(
            lambda: (
                store.job("session-prompt") is not None
                and store.job("session-prompt").state == "submitted"
                and store.job("session-cancel") is not None
                and store.job("session-cancel").state == "cancelled"
                and store.job("session-fault") is not None
                and store.job("session-fault").state == "faulted"
            ),
            message="the session did not complete its submit, cancel and fault paths",
        )

        assert [body["id"] for body in horde.submitted] == ["session-prompt", "session-fault"]
        assert horde.submitted[0]["generation"] == RAW_REPLY_TEXT
        assert horde.submitted[1]["fault_reason"] == "prompt_overflow"
        assert any(call[1] == PROGRESS_PATH for call in horde.calls)
        assert not [body for body in horde.submitted if body["id"] == "session-cancel"]

        await runtime.worker.stop_worker()
        assert runtime.worker.state == "maintenance"
        assert record["maintenance_mode"] is True
        assert record["maintenance_msg"] == MAINTENANCE_MESSAGE
    finally:
        await exit_runtime(runtime, run)
    assert_no_prompt_or_reply_leak(events, PROMPT_TEXT, RAW_REPLY_TEXT, CHAT_PROMPT_TEXT)


async def test_a_client_cancel_stops_the_runner_and_marks_the_job_cancelled(tmp_path: Path) -> None:
    """The horde cancels a streaming chat job: the runner stops, nothing is submitted, the store shows it."""
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    horde.jobs.append(
        {
            "id": "chat-x",
            "model": "test-model",
            "chat": True,
            "payload": {
                "messages": [{"role": "user", "content": CHAT_PROMPT_TEXT}],
                "stream_progress": True,
                "max_tokens": 16,
            },
        }
    )
    horde.cancelled.add("chat-x")  # cancelled before the runner posts its first progress
    basalt.chat_script.append(
        ChatScript(deltas=[{"content": "Shimmering"}, {"content": " curtains"}], finish_reason="stop")
    )
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    store = Store()
    runtime.bus.subscribe(store.apply)
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))

    def cancelled_in_store() -> bool:
        row = store.job("chat-x")
        return row is not None and row.state == "cancelled"

    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(cancelled_in_store, message="the cancel never reached the interface state")
        await wait_until(lambda: runtime.worker.running_jobs == 0, message="the cancelled runner never stopped")
        assert not [body for body in horde.submitted if body["id"] == "chat-x"]
        assert [call for call in horde.calls if call[1] == PROGRESS_PATH]  # the cancel arrived on a progress post
        assert runtime.worker.state == "online"
    finally:
        await exit_runtime(runtime, run)
    assert_no_prompt_or_reply_leak(events, CHAT_PROMPT_TEXT, CHAT_REPLY_TEXT)


async def test_an_overflowing_prompt_faults_prompt_overflow_and_stays_online(tmp_path: Path) -> None:
    """A 400 that names the context window faults the job prompt_overflow; the worker keeps popping."""
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    horde.jobs.append({"id": "job-big", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}})
    basalt.raw_script.append(RawScript(status=400, error_text="the prompt exceeds the available context window"))
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(
            lambda: any(body.get("fault_reason") == "prompt_overflow" for body in horde.submitted),
            message="the overflow fault never reached the horde",
        )
        await wait_until(
            lambda: any(isinstance(event, StatsEvent) and event.snapshot.get("jobs_faulted") == 1 for event in events),
            message="the session statistics never counted the faulted job",
        )
        assert runtime.worker.state == "online"  # a request-caused fault is not a worker error
    finally:
        await exit_runtime(runtime, run)

    body = next(body for body in horde.submitted if body.get("fault_reason") == "prompt_overflow")
    assert body == {
        "id": "job-big",
        "state": "faulted",
        "generation": "faulted",
        "seed": -1,
        "fault_reason": "prompt_overflow",
    }
    assert_no_prompt_or_reply_leak(events, PROMPT_TEXT)


async def test_stop_drains_cancels_and_exit_drains_the_same_way(tmp_path: Path) -> None:
    """A parked generation: stop with a short drain cancels and faults it; the exit path does the same."""
    horde, basalt = FakeHorde(), ready_engine()
    record = horde.add_worker(NAME)
    parking = ParkedEngine(basalt)
    runtime = build_runtime(
        session_settings(exit_drain_timeout_s=0.3),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=parking.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()

        parking.park("job-d1")
        horde.jobs.append({"id": "job-d1", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}})
        await wait_until(lambda: parking.entered == ["job-d1"], message="the raw stream never parked in the engine")
        assert horde.submitted == []

        await runtime.worker.stop_worker(drain_timeout=0.3)  # the drain times out, the runner is cancelled
        fault = next(body for body in horde.submitted if body["id"] == "job-d1")
        assert fault == {
            "id": "job-d1",
            "state": "faulted",
            "generation": "faulted",
            "seed": -1,
            "fault_reason": "generation_error",
        }
        assert runtime.worker.state == "maintenance"
        assert record["maintenance_mode"] is True

        await runtime.worker.start_worker()
        parking.park("job-d2")
        horde.jobs.append({"id": "job-d2", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}})
        await wait_until(lambda: parking.entered == ["job-d1", "job-d2"], message="the second job never parked")
    finally:
        await exit_runtime(runtime, run)  # the exit drains with exit_drain_timeout_s, then maintains

    fault = next(body for body in horde.submitted if body["id"] == "job-d2")
    assert fault == {
        "id": "job-d2",
        "state": "faulted",
        "generation": "faulted",
        "seed": -1,
        "fault_reason": "generation_error",
    }
    assert record["maintenance_mode"] is True
    assert runtime.worker.state == "maintenance"


async def test_the_card_follows_the_engine_and_three_parked_jobs_run_at_once(tmp_path: Path) -> None:
    """A model switch and a slot raise republish the card; three parked jobs run as three runners."""
    horde, basalt = FakeHorde(), ready_engine()
    basalt.models_configured.append("other-model")  # the router can then report it as the loaded row
    basalt.raw_script.append(RawScript(pieces=["Brontide", " mosaic", " answer"], finish_reason="stop"))
    horde.add_worker(NAME)
    parking = ParkedEngine(basalt)
    runtime = build_runtime(
        session_settings(exit_drain_timeout_s=0.5),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=parking.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        assert runtime.worker.state == "online"

        await runtime.worker.engine_action("switch_model", "other-model")
        await wait_until(
            lambda: any(
                isinstance(event, CardEvent) and event.pop_body.get("models") == ["other-model"] for event in events
            ),
            message="no card event advertised the new model",
        )
        basalt.concurrency = 8
        await wait_until(
            lambda: any(isinstance(event, CardEvent) and event.pop_body.get("threads") == 8 for event in events),
            message="no card event raised the serving slots to 8",
        )

        # Three jobs parked inside the engine: the pool pops one per interval and keeps three runners.
        for index in range(3):
            job_id = f"job-par-{index}"
            parking.park(job_id)
            horde.jobs.append(
                {"id": job_id, "model": "other-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}}
            )
        await wait_until(
            lambda: runtime.worker.running_jobs == 3, timeout=12.0, message="three runners never ran at once"
        )
        parking.release_all()
        await wait_until(lambda: len(horde.submitted) >= 3, timeout=10.0, message="the released jobs never finished")
    finally:
        parking.release_all()  # never leave a runner parked behind the exit
        await exit_runtime(runtime, run)

    for body in horde.submitted:
        assert set(body) == {"id", "generation", "seed"}
    assert_no_prompt_or_reply_leak(events, PROMPT_TEXT, RAW_REPLY_TEXT)


async def test_managed_config_max_running_restart_advertises_observed_slots(tmp_path: Path) -> None:
    """Edit the real config, restart the managed fake, and advertise its reported serving capacity."""

    class ConfigEngineHandle:
        """Managed process handle that switches the scripted HTTP server off on stop."""

        def __init__(self, stop_server: Callable[[], None]) -> None:
            self.pid = 424242
            self.lines: asyncio.Queue[str] = asyncio.Queue()
            self.alive = True
            self._stop_server = stop_server

        def is_running(self) -> bool:
            return self.alive

        def graceful(self) -> None:
            self.alive = False
            self._stop_server()

        def terminate(self) -> None:
            self.graceful()

        def kill(self) -> None:
            self.graceful()

        async def wait(self, timeout: float | None = None) -> int | None:
            return 0 if not self.alive else None

    horde = FakeHorde()
    horde.add_worker(NAME)
    basalt = FakeBasalt()
    binary = tmp_path / "basalt.exe"
    binary.write_bytes(b"fake executable marker")
    config_path = tmp_path / "engine.json"
    config_path.write_text(
        '{"version":2,"models":[{"model":"weights.basalt","alias":"test-model","max-running":2}]}',
        encoding="utf-8",
    )
    launches: list[tuple[int, ConfigEngineHandle]] = []

    def spawn_from_config(plan: LaunchPlan) -> ConfigEngineHandle:
        """Make this launch's reported slots derive from the config Basalt was actually given."""
        loaded_path = Path(plan.argv[plan.argv.index("--config") + 1])
        launched_config = basalt_config.load(loaded_path)
        configured = launched_config.effective(0, "max-running")
        assert isinstance(configured, int)
        # Model an engine that may realize fewer slots than requested; the report remains authoritative.
        serving = max(1, configured - 1)
        basalt.concurrency = serving
        basalt.models_configured = ["test-model"]
        basalt.loaded = "test-model"
        basalt.down = False
        handle = ConfigEngineHandle(lambda: setattr(basalt, "down", True))
        launches.append((configured, handle))
        return handle

    settings = Settings(
        worker=WorkerSettings(name=NAME),
        engine=EngineSettings(
            mode="managed",
            url=ENGINE_URL,
            binary=str(binary),
            active_config=str(config_path),
        ),
    )
    runtime = build_runtime(
        settings,
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_work_dir=tmp_path / "engine-work",
        spawn=spawn_from_config,
        engine_interval_s=0.02,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await runtime.engine.action("launch")
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(lambda: bool(horde.pops), message="initial managed config did not lead to a pop")
        assert launches[0][0] == 2
        assert runtime.engine.facts.concurrency == 1
        assert horde.pops[-1]["threads"] == 1
        assert any(isinstance(event, CardEvent) and event.pop_body.get("threads") == 1 for event in events), (
            "initial card did not use the engine's reported serving slots"
        )

        edited = basalt_config.load(config_path)
        basalt_config.set_entry_value(edited, 0, "max-running", 6)
        basalt_config.save(edited)
        assert basalt_config.load(config_path).effective(0, "max-running") == 6
        pops_before_restart = len(horde.pops)

        await runtime.worker.engine_action("restart")
        await wait_until(
            lambda: len(launches) == 2 and runtime.engine.state == "ready" and runtime.worker.state == "online",
            message="managed restart did not return the worker online",
        )
        await wait_until(
            lambda: len(horde.pops) > pops_before_restart and horde.pops[-1].get("threads") == 5,
            message="the next pop did not advertise the restarted engine's reported slots",
        )

        assert [configured for configured, _handle in launches] == [2, 6]
        assert launches[1][0] == basalt_config.load(config_path).effective(0, "max-running")
        assert runtime.engine.facts.concurrency == 5  # fake server reports six requested minus one realized slot
        assert runtime.worker.pop_body["threads"] == 5
        assert horde.pops[-1]["threads"] == 5
        assert horde.pops[-1]["threads"] != launches[-1][0]  # configured max-running is not the card authority
        assert any(isinstance(event, CardEvent) and event.pop_body.get("threads") == 5 for event in events), (
            "refreshed card ignored the observed serving slots"
        )
        assert not any(handle.is_running() for _configured, handle in launches[:-1])
    finally:
        await exit_runtime(runtime, run)

    assert all(not handle.is_running() for _configured, handle in launches)
    assert not (tmp_path / "engine-work" / "basalt-api-key").exists()


async def test_the_interface_store_follows_the_session(tmp_path: Path) -> None:
    """A Store on the same bus shows the online worker, the submitted job and the horde's staleness."""
    horde, basalt = FakeHorde(), ready_engine()
    record = horde.add_worker(NAME)
    horde.models = [{"name": "test-model"}, {"name": "another-model"}]
    horde.jobs.append({"id": "job-s1", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}})
    basalt.raw_script.append(RawScript(pieces=["Brontide", " mosaic", " answer"], finish_reason="stop"))
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    store = Store()
    runtime.bus.subscribe(store.apply)
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(lambda: len(horde.submitted) >= 1, message="the prompt job was never submitted")
        await runtime.monitor.refresh()  # one monitor cycle right now
        await runtime.bus.wait_idle()

        state = store.state
        assert state.worker_state == "online"
        assert state.card_ready is True
        row = store.job("job-s1")
        assert row is not None and row.state == "submitted" and row.reward == 1.5
        assert state.session["kudos_total"] == 1.5
        assert state.worker_record is not None and state.worker_record["name"] == NAME
        assert state.worker_record["id"] == record["id"]
        assert {"test-model", "another-model"} <= state.known_models
        assert state.horde_stale is False
        assert state.engine_state == "ready"

        horde.down = True
        await runtime.monitor.refresh()
        await runtime.bus.wait_idle()
        assert store.state.horde_stale is True
        assert store.state.worker_record is not None and store.state.worker_record["name"] == NAME  # last-known kept

        horde.down = False
        await runtime.monitor.refresh()
        await runtime.bus.wait_idle()
        assert store.state.horde_stale is False
    finally:
        await exit_runtime(runtime, run)
    assert_no_prompt_or_reply_leak(events, PROMPT_TEXT, RAW_REPLY_TEXT)


async def test_a_horde_outage_while_online_backs_off_and_recovers(tmp_path: Path) -> None:
    """An unreachable horde: online, warned, backing off; recovery pops and submits again."""
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    bus_errors: list[BaseException] = []
    runtime.bus.set_error_handler(bus_errors.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(lambda: len(pop_attempts(horde)) >= 1, message="the worker never popped before the outage")

        horde.down = True
        await wait_until(lambda: backoff_warnings(events) >= 2, timeout=10.0, message="no pop back-off warnings")
        assert runtime.worker.state == "online"  # an unreachable horde is a back-off, not an error
        frozen = len(pop_attempts(horde))
        await asyncio.sleep(1.2)
        assert len(pop_attempts(horde)) == frozen  # the doubled back-off keeps the loop quiet inside its delay

        horde.down = False
        horde.jobs.append({"id": "job-r1", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}})
        basalt.raw_script.append(RawScript(pieces=["Brontide", " mosaic", " answer"], finish_reason="stop"))
        await wait_until(
            lambda: any(body["id"] == "job-r1" for body in horde.submitted),
            timeout=12.0,
            message="pops never resumed after the horde came back",
        )
        assert runtime.worker.state == "online"
    finally:
        await exit_runtime(runtime, run)

    assert bus_errors == []  # no exception ever escaped to the bus's error handler
    assert not [event for event in events if isinstance(event, LogEvent) and event.level == "error"]
    assert_no_prompt_or_reply_leak(events, PROMPT_TEXT, RAW_REPLY_TEXT)


async def test_moderator_flagging_blocks_without_a_retry_storm(tmp_path: Path) -> None:
    """The moderators flag the worker: blocked at once, one alert, and a silent pop loop."""
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    runtime = build_runtime(
        session_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.02,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(lambda: len(pop_attempts(horde)) >= 1, message="the worker never popped")

        horde.flagged = True
        await wait_until(
            lambda: runtime.worker.state == "blocked", timeout=6.0, message="the worker never went blocked"
        )
        await wait_until(
            lambda: any(isinstance(event, AlertEvent) and event.key == "worker-flagged" for event in events),
            message="no worker-flagged alert was published",
        )
        frozen = len(pop_attempts(horde))
        await asyncio.sleep(2.5)
        assert len(pop_attempts(horde)) == frozen  # blocked: the pop loop stopped, no retry storm
        assert runtime.worker.state == "blocked"
    finally:
        await exit_runtime(runtime, run)
