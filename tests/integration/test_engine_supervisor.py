"""Behaviour tests for ``engine/engine_supervisor``: the loop, managed supervision, actions.

Everything runs in-process: the engine HTTP surface is ``FakeBasalt`` behind
``httpx.MockTransport``, the managed process is a recorded ``FakeHandle`` handed out by a
sync spawner (pattern copied from ``tests/unit/test_basalt_process.py``), and time is a
fake clock whose ``sleep`` advances it, so restart back-offs and the 30-s down threshold
are deterministic (interval steps are exact binary fractions). No network, no real engine.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient
from basalt_worker.adapters.basalt_process import KEY_FILE_NAME, LaunchPlan, build_launch_plan
from basalt_worker.config.settings import EngineSettings, Settings
from basalt_worker.core.model_card import EngineFacts
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.engine_supervisor import EngineSupervisor
from basalt_worker.engine.events import AlertEvent, Event, LogEvent
from basalt_worker.engine.ports import EngineError, EnginePort
from tests.contract.fake_basalt import FakeBasalt

FAKE_KEY = "fake-basalt-key-0000"


# --- test doubles -------------------------------------------------------


class FakeClock:
    """Injected ``clock`` + ``sleep`` pair: sleeping records the request and advances fake time."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Collector:
    """Bus subscriber recording every event so tests can assert on alerts and log lines."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def __call__(self, event: Event) -> None:
        self.events.append(event)

    def alerts(self, key: str) -> list[AlertEvent]:
        return [event for event in self.events if isinstance(event, AlertEvent) and event.key == key]

    def logs(self, level: str | None = None) -> list[LogEvent]:
        return [
            event for event in self.events if isinstance(event, LogEvent) and (level is None or event.level == level)
        ]


class FakeHandle:
    """``ProcessHandle`` double: records the stop-ladder signals, dies on the chosen one.

    ``wait`` mirrors the ladder's expectations: ``None`` (a timeout) while alive, the exit
    code once the chosen signal ended the fake.
    """

    def __init__(self, *, exit_on: str | None = "graceful") -> None:
        self.pid = 424242
        self.lines: asyncio.Queue[str] = asyncio.Queue()
        self.actions: list[str] = []
        self.alive = True
        self.exit_on = exit_on

    def is_running(self) -> bool:
        return self.alive

    def _act(self, name: str) -> None:
        self.actions.append(name)
        if name == self.exit_on:
            self.alive = False

    def graceful(self) -> None:
        self._act("graceful")

    def terminate(self) -> None:
        self._act("terminate")

    def kill(self) -> None:
        self._act("kill")

    async def wait(self, timeout: float | None = None) -> int | None:
        return None if self.alive else 0


class SpawnRecorder:
    """Sync ``Spawner`` double: records every plan, hands out one ``FakeHandle`` per call, can fail."""

    def __init__(self) -> None:
        self.plans: list[LaunchPlan] = []
        self.handles: list[FakeHandle] = []
        self.error: Exception | None = None

    def __call__(self, plan: LaunchPlan) -> FakeHandle:
        if self.error is not None:
            raise self.error
        self.plans.append(plan)
        handle = FakeHandle()
        self.handles.append(handle)
        return handle


@dataclass
class Rig:
    """One supervisor wired to a fake engine, a fake clock, a bus collector and a recorded spawner."""

    supervisor: EngineSupervisor
    bus: EventBus
    seen: Collector
    clock: FakeClock
    fake: FakeBasalt
    basalt: BasaltClient
    spawn: SpawnRecorder
    settings: Settings
    work_dir: Path
    binary_path: Path | None
    config_path: Path | None

    def alerts(self, key: str) -> list[AlertEvent]:
        return self.seen.alerts(key)

    @property
    def handles(self) -> list[FakeHandle]:
        return self.spawn.handles

    @property
    def plans(self) -> list[LaunchPlan]:
        return self.spawn.plans

    def start_run(self) -> asyncio.Task[None]:
        """Start ``run`` as a task the test steers with the helpers below."""
        return asyncio.create_task(self.supervisor.run())

    async def wait_idle(self) -> None:
        """Flush every published event through the bus dispatcher."""
        await self.bus.wait_idle()


def make_rig(
    tmp_path: Path,
    *,
    mode: str = "attached",
    auto_restart: bool = True,
    url: str = "http://127.0.0.1:59999",
    binary: bool = True,
    active_config: bool | str = True,
    interval: float = 0.25,  # an exact binary fraction: fake-clock arithmetic stays exact
    start_timeout: float = 10.0,
    loaded: str | None = None,
    vision: bool = False,
    sleep: Callable[[float], Any] | None = None,
    basalt: BasaltClient | None = None,
    spawn: SpawnRecorder | None = None,
    basalt_key: str | None = FAKE_KEY,
) -> Rig:
    """Build a supervisor over a fake engine, a fake clock and a recorded spawner (attached by default)."""
    fake = FakeBasalt(api_key=FAKE_KEY)
    fake.vision = vision
    fake.loaded = loaded
    engine: dict[str, Any] = {"mode": mode, "auto_restart": auto_restart, "url": url, "start_timeout_s": start_timeout}
    binary_path: Path | None = None
    if binary:
        binary_path = tmp_path / "basalt.exe"
        binary_path.write_bytes(b"")
        engine["binary"] = str(binary_path)
    else:
        engine["binary"] = str(tmp_path / "missing-basalt.exe")
    config_path: Path | None = None
    if active_config is True:
        config_path = tmp_path / "engine.json"
        config_path.write_text("{}", encoding="utf-8")
        engine["active_config"] = str(config_path)
    elif active_config is False:
        engine["active_config"] = None
    else:  # a selected config that does not exist on disk
        engine["active_config"] = str(tmp_path / "no-such-engine.json")
    settings = Settings(engine=EngineSettings(**engine))
    clock = FakeClock()
    bus = EventBus()
    seen = Collector()
    bus.subscribe(seen)
    recorder = spawn if spawn is not None else SpawnRecorder()
    basalt_client = basalt if basalt is not None else fake.client()
    work_dir = tmp_path / "engine"
    supervisor = EngineSupervisor(
        settings=settings,
        bus=bus,
        basalt=basalt_client,
        basalt_key=basalt_key,
        spawn=recorder,
        work_dir=work_dir,
        interval_s=interval,
        clock=clock,
        sleep=sleep if sleep is not None else clock.sleep,
    )
    return Rig(
        supervisor=supervisor,
        bus=bus,
        seen=seen,
        clock=clock,
        fake=fake,
        basalt=basalt_client,
        spawn=recorder,
        settings=settings,
        work_dir=work_dir,
        binary_path=binary_path,
        config_path=config_path,
    )


async def run_until(task: asyncio.Task[None], predicate: Callable[[], bool]) -> None:
    """Hop the loop (``sleep(0)``) until ``predicate`` holds; bounded so a stalled run fails loudly."""
    for _ in range(200_000):
        if predicate() or task.done():
            return
        await asyncio.sleep(0)
    raise AssertionError("the run task never reached the expected state")


async def run_until_clock(task: asyncio.Task[None], clock: FakeClock, until: float) -> None:
    """Advance fake time (one loop iteration per interval sleep) until ``clock() >= until``."""
    await run_until(task, lambda: clock() >= until)


# --- the loop and the EnginePort surface --------------------------------


async def test_supervisor_satisfies_engine_port(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    assert isinstance(rig.supervisor, EnginePort)


async def test_loop_refreshes_and_sleeps_each_iteration_and_stop_ends_it(tmp_path: Path) -> None:
    """One refresh and one interval sleep per iteration; ``stop`` ends the loop promptly."""
    rig = make_rig(tmp_path, interval=0.25)
    task = rig.start_run()
    await run_until(task, lambda: len(rig.clock.sleeps) >= 4)
    await asyncio.wait_for(rig.supervisor.stop(), 2)
    await asyncio.wait_for(task, 2)
    assert task.exception() is None
    assert rig.clock.sleeps[:4] == [0.25, 0.25, 0.25, 0.25]
    healths = [call for call in rig.fake.calls if call[1] == "/health"]
    assert len(healths) == 4  # one facts refresh per iteration
    assert len(rig.supervisor.engine_lines) == 0  # attached mode: no owned engine output


async def test_stop_interrupts_a_pending_interval_sleep(tmp_path: Path) -> None:
    """With a sleep that never returns, only the stop event can end the iteration wait."""
    release = asyncio.Event()

    async def hang(_seconds: float) -> None:
        await release.wait()

    rig = make_rig(tmp_path, interval=0.25, sleep=hang)
    task = rig.start_run()
    await run_until(task, lambda: len(rig.fake.calls) >= 1)  # refresh done, parked in the interval wait
    await asyncio.wait_for(rig.supervisor.stop(), 2)
    await asyncio.wait_for(task, 2)  # only reachable because stop() interrupted the wait
    assert task.exception() is None
    assert rig.fake.calls[0][1] == "/health"  # one iteration ran (the refresh), then it parked
    release.set()  # hygiene: nothing is left waiting on it (the sleep task was cancelled)


async def test_port_views_come_from_the_watch(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, loaded="test-model")
    supervisor = rig.supervisor
    assert supervisor.state == "unknown"  # before the first refresh
    assert isinstance(supervisor.facts, EngineFacts)
    assert supervisor.facts.model_id is None
    assert supervisor.vision_probe is None  # the text-only fake never becomes probe-eligible
    assert supervisor.managed is False
    task = rig.start_run()
    await run_until(task, lambda: len(rig.clock.sleeps) >= 1)
    await supervisor.stop()
    await task
    assert supervisor.state == "ready"
    assert supervisor.facts.model_id == "test-model"
    assert supervisor.vision_probe is None


# --- managed launch -------------------------------------------------------


async def test_managed_run_launches_once_with_exact_plan_and_key_file(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed")
    assert rig.supervisor.managed is True
    assert rig.binary_path is not None and rig.config_path is not None
    expected = build_launch_plan(
        binary=rig.binary_path,
        config=rig.config_path,
        url=rig.settings.engine.url,
        python=rig.settings.engine.python,
        api_key=True,
        work_dir=rig.work_dir,
    )
    task = rig.start_run()
    await run_until(task, lambda: len(rig.clock.sleeps) >= 2)
    assert not rig.handles
    await rig.supervisor.action("launch")
    assert rig.plans == [expected]  # the exact argv/env of build_launch_plan
    assert rig.supervisor.facts.launch_argv == tuple(expected.argv)
    assert FAKE_KEY not in " ".join(rig.supervisor.facts.launch_argv or ())
    assert "--api-key-file" in expected.argv  # the engine gets its key through the key file
    key_file = rig.work_dir / KEY_FILE_NAME
    assert key_file.read_text(encoding="utf-8") == FAKE_KEY  # present while the engine runs
    await rig.wait_idle()
    launch_logs = [event.message for event in rig.seen.logs("info") if event.message.startswith("engine launched")]
    assert launch_logs == ["engine launched (pid 424242)"]
    await rig.supervisor.stop()
    await task
    assert not key_file.exists()  # removed by stop()
    assert rig.handles[0].actions == ["graceful"]  # the stop ladder ran against the child


async def test_missing_binary_alerts_once_and_never_spawns(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", binary=False)
    with pytest.raises(EngineError):
        await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until(task, lambda: len(rig.clock.sleeps) >= 4)  # keep looping: still only one alert
    await rig.supervisor.stop()
    await task
    await rig.wait_idle()
    alerts = rig.alerts("engine-binary")
    assert len(alerts) == 1
    assert alerts[0].level == "error"
    assert alerts[0].title == "Basalt binary not found"
    assert alerts[0].body == "Set engine.binary to the basalt executable, or put basalt on PATH."
    assert rig.handles == []  # no spawn attempt without a binary


@pytest.mark.parametrize("active_config", [False, "missing"], ids=["unset", "missing-file"])
async def test_missing_config_alerts_once_and_never_spawns(tmp_path: Path, active_config: bool | str) -> None:
    rig = make_rig(tmp_path, mode="managed", active_config=active_config)
    with pytest.raises(EngineError):
        await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until(task, lambda: len(rig.clock.sleeps) >= 4)
    await rig.supervisor.stop()
    await task
    await rig.wait_idle()
    alerts = rig.alerts("engine-config")
    assert len(alerts) == 1
    assert alerts[0].level == "error"
    assert alerts[0].title == "No engine config selected"
    assert rig.handles == []


async def test_auto_restart_off_does_not_launch_at_run_start(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", auto_restart=False)
    task = rig.start_run()
    await run_until(task, lambda: len(rig.clock.sleeps) >= 2)
    await rig.supervisor.stop()
    await task
    assert rig.handles == []
    assert rig.alerts("engine-binary") == []  # not even attempted


# --- auto-restart ------------------------------------------------------------


async def test_death_schedules_restart_exactly_at_the_backoff_delay(tmp_path: Path) -> None:
    """First back-off step is 10 s: nothing at +9.75 s (steps of 0.25 keep floats exact), launch at +10 s."""
    rig = make_rig(tmp_path, mode="managed", interval=0.25)
    await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until_clock(task, rig.clock, 1000.5)  # two iterations done, third one refreshing
    rig.handles[0].alive = False  # the engine dies between iterations
    await run_until_clock(task, rig.clock, 1010.25)  # 9.75 s after the death was noticed
    assert len(rig.handles) == 1  # no restart before the delay elapsed
    await run_until_clock(task, rig.clock, 1010.5)  # the exact due moment, supervise not run yet
    assert len(rig.handles) == 1
    await run_until(task, lambda: len(rig.handles) >= 2)
    assert rig.clock() == 1010.5  # the restart fired in the supervise at exactly +10 s
    assert rig.supervisor.restarts_this_hour == 1
    assert rig.plans[1].argv == rig.plans[0].argv  # relaunched with the same plan
    await rig.supervisor.stop()
    await task


async def test_three_restarts_within_an_hour_give_up_until_explicit_launch(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", interval=1.0)
    await rig.supervisor.action("launch")
    task = rig.start_run()
    for death_at, expected_handles in ((1002.0, 2), (1014.0, 3), (1035.0, 4)):
        await run_until_clock(task, rig.clock, death_at)
        rig.handles[-1].alive = False  # the engine dies again
        await run_until(task, lambda n=expected_handles: len(rig.handles) >= n)
        assert rig.supervisor.restarts_this_hour == expected_handles - 1
    await run_until_clock(task, rig.clock, 1076.0)
    rig.handles[-1].alive = False  # the fourth death within the hour
    await run_until(task, lambda: len(rig.alerts("engine-restart-given-up")) >= 1)
    alerts = rig.alerts("engine-restart-given-up")
    assert alerts[0].level == "error"
    assert alerts[0].title == "Engine restarts given up"
    assert alerts[0].body == "The engine was restarted 3 times within an hour. Fix its config, then use Launch."
    for _ in range(2):  # a few more iterations: no second alert, no further restart
        await run_until_clock(task, rig.clock, rig.clock() + 1.0)
    assert len(rig.alerts("engine-restart-given-up")) == 1
    assert rig.alerts("engine-exited") == []
    assert len(rig.handles) == 4
    assert rig.supervisor.restarts_this_hour == 3
    answer = await rig.supervisor.action("launch")  # explicit launch resets the bookkeeping
    assert answer == {"status": "launched", "pid": 424242}
    assert len(rig.handles) == 5
    assert rig.supervisor.restarts_this_hour == 0
    await rig.supervisor.stop()
    await task


async def test_stop_action_resets_bookkeeping_and_does_not_relaunch(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", interval=1.0)
    await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until_clock(task, rig.clock, 1002.0)
    rig.handles[0].alive = False
    await run_until(task, lambda: len(rig.handles) >= 2)  # one auto-restart happened
    assert rig.supervisor.restarts_this_hour == 1
    assert await rig.supervisor.action("stop") == {"status": "stopped"}
    assert rig.supervisor.restarts_this_hour == 0  # the stop reset the bookkeeping
    await run_until_clock(task, rig.clock, rig.clock() + 15.0)  # loop well past the old delay
    assert len(rig.handles) == 2  # the user's stop is honoured: no relaunch
    await rig.supervisor.stop()
    await task


# --- the unreachable alert ---------------------------------------------------


async def test_unreachable_engine_alerts_once_per_down_episode(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, interval=0.25)
    rig.fake.down = True
    task = rig.start_run()
    await run_until(task, lambda: len(rig.alerts("engine-down")) >= 1)
    assert len(rig.alerts("engine-down")) == 1
    alert = rig.alerts("engine-down")[0]
    assert alert.level == "warning"
    assert alert.title == "Engine unreachable"
    assert alert.body == f"No answer from {rig.settings.engine.url} for 30 s."
    await run_until_clock(task, rig.clock, rig.clock() + 5.0)  # still down: still one alert
    assert len(rig.alerts("engine-down")) == 1
    rig.fake.down = False  # the engine answers again: the episode ends
    await run_until_clock(task, rig.clock, rig.clock() + 1.0)
    rig.fake.down = True  # a second episode alerts again
    await run_until(task, lambda: len(rig.alerts("engine-down")) >= 2)
    assert len(rig.alerts("engine-down")) == 2
    await rig.supervisor.stop()
    await task


async def test_thirty_seconds_down_with_running_managed_process_kills_and_restarts(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", interval=1.0)
    await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until(task, lambda: len(rig.handles) >= 1)  # auto-launch at run start
    rig.fake.down = True
    await run_until(task, lambda: len(rig.alerts("engine-down")) >= 1)
    await run_until(task, lambda: len(rig.handles) >= 2)  # 30 s down counted as dead: stopped, restarted
    assert rig.handles[0].actions == ["graceful"]  # the manager's stop ladder ran
    assert rig.handles[0].alive is False
    assert rig.supervisor.restarts_this_hour == 1
    assert rig.plans[1].argv == rig.plans[0].argv  # relaunched with the same plan
    await rig.supervisor.stop()
    await task
    assert len(rig.alerts("engine-down")) == 1


async def test_death_with_auto_restart_off_alerts_engine_exited_once(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", auto_restart=False, interval=1.0)
    task = rig.start_run()
    await run_until_clock(task, rig.clock, rig.clock() + 2.0)
    assert rig.handles == []  # auto_restart off: no launch at run start
    assert await rig.supervisor.action("launch") == {"status": "launched", "pid": 424242}
    rig.handles[0].alive = False
    await run_until(task, lambda: len(rig.alerts("engine-exited")) >= 1)
    alert = rig.alerts("engine-exited")[0]
    assert alert.level == "warning"
    assert alert.title == "Engine exited"
    await run_until_clock(task, rig.clock, rig.clock() + 5.0)
    assert len(rig.alerts("engine-exited")) == 1  # once per death, no storm
    assert len(rig.handles) == 1  # and no restart
    await rig.supervisor.stop()
    await task


# --- the output pump -----------------------------------------------------------


async def test_engine_output_becomes_debug_log_events_and_is_capped(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", interval=1.0)
    await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until(task, lambda: len(rig.handles) >= 1)
    for number in range(505):
        rig.handles[0].lines.put_nowait(f"line {number}")
    lines = rig.supervisor.engine_lines
    await run_until(task, lambda: len(lines) == 500 and lines[-1] == "line 504")
    await rig.wait_idle()
    assert len(lines) == 500  # the deque cap
    assert lines[0] == "line 5" and lines[-1] == "line 504"  # the oldest lines made room
    pumped = [event for event in rig.seen.logs("debug") if event.message.startswith("[engine] ")]
    assert len(pumped) == 505  # every line was published
    assert pumped[0].message == "[engine] line 0"
    await rig.supervisor.stop()
    await task


# --- engine actions ----------------------------------------------------------------


@pytest.mark.parametrize("payload", ["test-model", {"model": "test-model"}], ids=["str", "dict"])
async def test_switch_model_posts_json_loads_and_refreshes(tmp_path: Path, payload: Any) -> None:
    rig = make_rig(tmp_path)
    answer = await rig.supervisor.action("switch_model", payload)
    assert answer == {"status": "loaded"}
    # the fake answers 415 to a non-JSON content type, so the success below proves the header
    load_calls = [call for call in rig.fake.calls if call[1] == "/v1/load"]
    assert load_calls == [("POST", "/v1/load", {"model": "test-model"}, f"Bearer {FAKE_KEY}")]
    assert rig.supervisor.facts.model_id == "test-model"  # the refresh followed the load
    assert rig.supervisor.state == "ready"


async def test_load_without_model_uses_the_server_default(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    assert await rig.supervisor.action("load") == {"status": "loaded"}
    load_calls = [call for call in rig.fake.calls if call[1] == "/v1/load"]
    assert load_calls == [("POST", "/v1/load", {}, f"Bearer {FAKE_KEY}")]
    assert rig.supervisor.facts.model_id == "test-model"  # the fake's first configured model


async def test_sleep_wake_and_unload_refresh_the_facts(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, loaded="test-model")
    supervisor = rig.supervisor
    assert await supervisor.action("sleep") == {"status": "asleep"}
    assert supervisor.facts.asleep is True
    assert supervisor.state == "asleep"
    assert await supervisor.action("wake") == {"status": "awake"}
    assert supervisor.facts.asleep is False
    assert supervisor.state == "ready"
    assert await supervisor.action("unload") == {"status": "unloaded"}
    assert supervisor.facts.loaded is False
    assert supervisor.state == "loading"


async def test_unsupported_control_route_maps_to_engine_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sleep":
            return httpx.Response(501, json={"status": "unsupported"})
        return httpx.Response(404, json={})

    basalt = BasaltClient("http://engine.test", transport=httpx.MockTransport(handler))
    rig = make_rig(tmp_path, basalt=basalt)
    with pytest.raises(EngineError) as excinfo:
        await rig.supervisor.action("sleep")
    assert excinfo.value.action == "sleep"
    assert excinfo.value.message == "not supported by this engine"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (503, {"error": {"message": "warming up"}}, "the engine is not ready (starting, or asleep until /wake)"),
        (400, {"error": {"message": "prompt too long"}}, "the engine refused the request (overflow)"),
        (418, {"error": {"message": "teapot"}}, "the engine answered 418 (http)"),
    ],
    ids=["starting", "overflow", "other-http"],
)
async def test_control_statuses_map_to_user_messages(tmp_path: Path, status: int, body: Any, expected: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sleep":
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={})

    basalt = BasaltClient("http://engine.test", transport=httpx.MockTransport(handler))
    rig = make_rig(tmp_path, basalt=basalt)
    with pytest.raises(EngineError) as excinfo:
        await rig.supervisor.action("sleep")
    assert excinfo.value.action == "sleep"
    assert excinfo.value.message == expected


async def test_transport_busy_and_auth_map_to_their_messages(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.fake.down = True
    with pytest.raises(EngineError) as unreachable:
        await rig.supervisor.action("unload")
    assert unreachable.value.action == "unload"
    assert unreachable.value.message == "the engine is unreachable"
    rig.fake.down = False
    rig.fake.busy = True
    with pytest.raises(EngineError) as busy:
        await rig.supervisor.action("sleep")
    assert busy.value.message == "the engine is busy; try again"
    rig.fake.busy = False
    wrong = BasaltClient("http://fakebasalt.test", api_key="not-the-fake-key", transport=rig.fake.transport)
    other = make_rig(tmp_path, basalt=wrong)
    with pytest.raises(EngineError) as auth:
        await other.supervisor.action("unload")
    assert auth.value.message == "wrong engine API key"


@pytest.mark.parametrize("action_name", ["launch", "stop", "restart"])
async def test_attached_mode_refuses_process_actions(tmp_path: Path, action_name: str) -> None:
    rig = make_rig(tmp_path)
    with pytest.raises(EngineError) as excinfo:
        await rig.supervisor.action(action_name)
    assert excinfo.value.action == action_name
    assert excinfo.value.message == "attached mode: the bridge does not own the engine process"
    assert rig.handles == []


async def test_unknown_action_is_refused(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    with pytest.raises(EngineError) as excinfo:
        await rig.supervisor.action("reboot")
    assert excinfo.value.action == "reboot"
    assert excinfo.value.message == "unknown engine action"


async def test_managed_launch_stop_restart_actions(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", auto_restart=False)
    supervisor = rig.supervisor
    assert await supervisor.action("restart") == {"status": "stopped"}
    assert not rig.handles
    assert await supervisor.action("launch") == {"status": "launched", "pid": 424242}
    assert len(rig.handles) == 1
    assert (rig.work_dir / KEY_FILE_NAME).exists()
    assert await supervisor.action("launch") == {"status": "running", "pid": 424242}
    assert len(rig.handles) == 1  # no second spawn while it runs
    assert await supervisor.action("restart") == {"status": "launched", "pid": 424242}
    assert len(rig.handles) == 2
    assert await supervisor.action("stop") == {"status": "stopped"}
    assert rig.handles[0].actions == ["graceful"]
    assert not (rig.work_dir / KEY_FILE_NAME).exists()
    assert await supervisor.action("stop") == {"status": "stopped"}  # stopping again is fine
    assert await supervisor.action("restart") == {"status": "stopped"}
    assert len(rig.handles) == 2
    assert not (rig.work_dir / KEY_FILE_NAME).exists()
    await rig.wait_idle()
    launch_logs = [event.message for event in rig.seen.logs("info") if event.message.startswith("engine launched")]
    assert launch_logs == ["engine launched (pid 424242)", "engine launched (pid 424242)"]
    await supervisor.action("stop")
    await rig.supervisor.stop()


async def test_spawn_failure_alerts_and_refuses_launch(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed")
    rig.spawn.error = RuntimeError("no such binary")
    with pytest.raises(EngineError) as excinfo:
        await rig.supervisor.action("launch")
    assert excinfo.value.action == "launch"
    assert excinfo.value.message == "could not launch the engine (see the alert)"
    await rig.wait_idle()
    alerts = rig.alerts("engine-launch")
    assert len(alerts) == 1
    assert alerts[0].level == "error"
    assert alerts[0].title == "Engine launch failed"
    assert alerts[0].body == "spawner failed: RuntimeError"


async def test_stop_works_without_run_and_is_idempotent(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, mode="managed", auto_restart=False)
    await rig.supervisor.action("launch")
    handle = rig.handles[0]
    await rig.supervisor.stop()
    await rig.supervisor.stop()  # idempotent
    assert handle.alive is False
    assert handle.actions == ["graceful"]
    assert not (rig.work_dir / KEY_FILE_NAME).exists()


async def test_an_engine_that_never_becomes_ready_raises_one_start_timeout_alert(tmp_path: Path) -> None:
    """Alive but never ready is neither "down" nor "crashed": only the start timeout tells a hung start."""
    rig = make_rig(tmp_path, mode="managed")
    rig.fake.starting = True  # health answers 503 "starting" forever
    await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until_clock(task, rig.clock, rig.clock() + 9.75)  # inside the 10 s start timeout
    assert rig.alerts("engine-start-timeout") == []
    await run_until_clock(task, rig.clock, rig.clock() + 30.0)
    await rig.wait_idle()
    alerts = rig.alerts("engine-start-timeout")
    assert len(alerts) == 1 and alerts[0].level == "warning"
    assert "within 10 s" in alerts[0].body and "starting" in alerts[0].body
    rig.fake.starting = False
    rig.fake.loaded = "test-model"
    await run_until(task, lambda: rig.supervisor.state == "ready")
    await run_until_clock(task, rig.clock, rig.clock() + 20.0)  # a ready engine is not a late one
    assert len(rig.alerts("engine-start-timeout")) == 1
    await rig.supervisor.stop()
    await task


# --- orchestrator hardening: one launch at a time, a key before launch, odd payloads -----


class GatedSpawner:
    """An async ``Spawner`` double that records the plan and then parks until the gate opens."""

    def __init__(self) -> None:
        self.plans: list[LaunchPlan] = []
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def __call__(self, plan: LaunchPlan) -> FakeHandle:
        self.plans.append(plan)
        self.entered.set()
        await self.gate.wait()
        return FakeHandle()


async def test_a_user_launch_during_the_automatic_launch_spawns_one_engine_not_two(tmp_path: Path) -> None:
    """The run loop's launch and an explicit one may overlap inside the spawner: only one process results."""
    spawner = GatedSpawner()
    rig = make_rig(tmp_path, mode="managed", spawn=spawner)  # type: ignore[arg-type]
    task = rig.start_run()
    first_launch = asyncio.create_task(rig.supervisor.action("launch"))
    await asyncio.wait_for(spawner.entered.wait(), 5)
    user_launch = asyncio.create_task(rig.supervisor.action("launch"))
    for _ in range(4):
        await asyncio.sleep(0)  # the explicit launch runs up to its wait
    spawner.gate.set()
    await first_launch
    assert await asyncio.wait_for(user_launch, 5) == {"status": "launched", "pid": 424242}
    await run_until_clock(task, rig.clock, rig.clock() + 1.0)
    assert len(spawner.plans) == 1  # one engine: the second request found the first and did not spawn
    await rig.supervisor.stop()
    await task


async def test_a_managed_launch_without_an_engine_key_alerts_and_never_spawns(tmp_path: Path) -> None:
    """The launch plan names a key file: without a key the engine could not start, so say that instead."""
    rig = make_rig(tmp_path, mode="managed", basalt_key=None)
    with pytest.raises(EngineError):
        await rig.supervisor.action("launch")
    task = rig.start_run()
    await run_until(task, lambda: bool(rig.alerts("engine-key")))
    await rig.supervisor.stop()
    await task
    await rig.wait_idle()
    alerts = rig.alerts("engine-key")
    assert len(alerts) == 1 and alerts[0].level == "error" and alerts[0].title == "No engine API key"
    assert rig.handles == []
    assert not (rig.work_dir / KEY_FILE_NAME).exists()


@pytest.mark.parametrize("payload", [None, ["not", "a", "mapping"], 7, {"no": "model key"}])
async def test_a_payload_naming_no_model_means_the_server_default(tmp_path: Path, payload: Any) -> None:
    rig = make_rig(tmp_path)
    assert await rig.supervisor.action("switch_model", payload) == {"status": "loaded"}
    # the client omits "model" for the server default, exactly as a plain "load" does
    assert [call for call in rig.fake.calls if call[1] == "/v1/load"] == [
        ("POST", "/v1/load", {}, f"Bearer {FAKE_KEY}")
    ]


@pytest.mark.parametrize("action_name", ["launch", "stop", "restart"])
async def test_a_process_action_returns_with_the_engines_real_state_not_a_stale_one(
    tmp_path: Path, action_name: str
) -> None:
    """Whoever asked must be able to trust ``state`` at once: the worker resumes a restart on it."""
    rig = make_rig(tmp_path, mode="managed", loaded="test-model", auto_restart=False)
    loop = rig.start_run()
    await run_until(loop, lambda: rig.supervisor.state == "ready")
    assert rig.supervisor.facts.loaded is True

    rig.fake.down = True  # the engine just went away; the loop has not looked yet
    await rig.supervisor.action(action_name)

    assert rig.supervisor.state == "down"  # gathered by the action itself, not left over from before
    assert rig.supervisor.facts.reachable is False
    await rig.supervisor.stop()
    await loop
