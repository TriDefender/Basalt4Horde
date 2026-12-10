"""The composed runtime (``basalt_worker/runtime.py``): the real parts, wired and run together.

These are the first tests in which the engine supervisor, the horde monitor and the worker
supervisor meet each other instead of stubs. The horde and the engine are the two contract
fakes behind the real clients, time is real (the loops run at a short interval), and every
test ends by asking the worker to exit and waiting for ``run_runtime`` to return.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from basalt_worker.adapters.basalt_process import KEY_FILE_NAME, LaunchPlan
from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.engine.events import (
    CardEvent,
    Event,
    StatsEvent,
)
from basalt_worker.engine.ports import WorkerRefused
from basalt_worker.runtime import Runtime, build_runtime, config_fit_max_tokens, run_runtime
from tests.contract.fake_basalt import ChatScript, FakeBasalt, RawScript
from tests.contract.fake_horde import FakeHorde

NAME = "bridge-alpha"
KEY = "fake-key-0000"
ENGINE_URL = "http://127.0.0.1:8080"


async def wait_until(predicate: Any, timeout: float = 20.0) -> None:
    """Poll ``predicate`` on real time; fail loudly instead of hanging."""
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


class FakeHandle:
    """A ``ProcessHandle`` double that dies on the graceful signal."""

    def __init__(self) -> None:
        self.pid = 424242
        self.lines: asyncio.Queue[str] = asyncio.Queue()
        self.actions: list[str] = []
        self.alive = True

    def is_running(self) -> bool:
        return self.alive

    def graceful(self) -> None:
        self.actions.append("graceful")
        self.alive = False

    def terminate(self) -> None:
        self.actions.append("terminate")
        self.alive = False

    def kill(self) -> None:
        self.actions.append("kill")
        self.alive = False

    async def wait(self, timeout: float | None = None) -> int | None:
        return 0 if not self.alive else None


class SpawnRecorder:
    def __init__(self) -> None:
        self.plans: list[LaunchPlan] = []
        self.handles: list[FakeHandle] = []

    def __call__(self, plan: LaunchPlan) -> FakeHandle:
        self.plans.append(plan)
        handle = FakeHandle()
        self.handles.append(handle)
        return handle


def attached_settings(**worker: Any) -> Settings:
    return Settings(worker=WorkerSettings(name=NAME, **worker), engine=EngineSettings(mode="attached", url=ENGINE_URL))


def ready_engine() -> FakeBasalt:
    fake = FakeBasalt()
    fake.loaded = "test-model"
    return fake


async def test_without_a_key_nothing_ever_calls_the_horde_but_the_engine_is_watched(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    runtime = build_runtime(
        attached_settings(),
        horde_key=None,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.05,
    )
    assert runtime.owns_instance and runtime.worker.state == "unconfigured"
    run = asyncio.create_task(run_runtime(runtime))
    await wait_until(lambda: runtime.engine.state == "ready")

    await runtime.worker.request_exit()
    await asyncio.wait_for(run, 15)
    assert horde.calls == []  # no pop, no monitor call: the horde never hears from an unconfigured worker
    assert runtime.worker.state == "unconfigured"


async def test_installing_credentials_in_running_unconfigured_runtime_enables_first_pop(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    runtime = build_runtime(
        attached_settings(),
        horde_key=None,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.05,
        start_when_ready=True,
    )
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.install_horde_credentials(url=runtime.settings.horde.url, api_key=KEY)
        await wait_until(lambda: bool(horde.pops))
        assert runtime.worker.state == "online"
        assert runtime.horde_key == KEY
        assert runtime.settings.horde.url == runtime.horde._base_url
    finally:
        await runtime.worker.request_exit()
        await asyncio.wait_for(run, 20)
    assert all(KEY not in repr(pop) for pop in horde.pops)


async def test_replacing_credentials_does_not_rearm_explicitly_stopped_worker(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    runtime = build_runtime(
        attached_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.05,
        start_when_ready=True,
    )
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.worker.state == "online")
        await runtime.worker.stop_worker(maintenance=False)
        before = len(horde.pops)
        await runtime.install_horde_credentials(url=runtime.settings.horde.url, api_key="fake-replacement-key")
        await asyncio.sleep(0.2)
        assert runtime.worker.state == "stopped"
        assert len(horde.pops) == before
    finally:
        await runtime.worker.request_exit()
        await asyncio.wait_for(run, 20)


async def test_install_credentials_refuses_readonly_and_exited_runtime(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    common: dict[str, Any] = {
        "horde_key": None,
        "horde_transport": horde.transport,
        "basalt_transport": basalt.transport,
        "lock_path": tmp_path / "lock",
    }
    owner = build_runtime(attached_settings(), **common)
    readonly = build_runtime(attached_settings(), **common)
    try:
        with pytest.raises(WorkerRefused, match="another instance"):
            await readonly.install_horde_credentials(url=readonly.settings.horde.url, api_key=KEY)
    finally:
        owner.lock.release()
        await owner.horde.aclose()
        await owner.basalt.aclose()
        await readonly.horde.aclose()
        await readonly.basalt.aclose()

    finished = build_runtime(
        attached_settings(),
        horde_key=None,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "finished-lock",
    )
    run = asyncio.create_task(run_runtime(finished))
    await finished.worker.request_exit()
    await asyncio.wait_for(run, 20)
    with pytest.raises(WorkerRefused, match="exiting or has exited"):
        await finished.install_horde_credentials(url=finished.settings.horde.url, api_key=KEY)


async def test_a_prompt_job_flows_end_to_end_and_exit_puts_the_worker_into_maintenance(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    record = horde.add_worker(NAME)
    horde.jobs.append({"id": "job-1", "model": "test-model", "payload": {"prompt": "Write a haiku.", "max_length": 16}})
    basalt.raw_script.append(RawScript(pieces=["Rain", " on", " tin"], finish_reason="stop"))
    runtime = build_runtime(
        attached_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.05,
    )
    events: list[Event] = []
    runtime.bus.subscribe(events.append)
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        assert runtime.worker.state == "online"
        await wait_until(lambda: len(horde.submitted) == 1)
    finally:
        await runtime.worker.request_exit()
        await asyncio.wait_for(run, 20)

    assert horde.submitted[0] == {"id": "job-1", "generation": "Rain on tin", "seed": horde.submitted[0]["seed"]}
    body = horde.pops[0]
    assert body["name"] == NAME and body["bridge_agent"] == BRIDGE_AGENT and body["amount"] == 1
    assert body["models"] == ["test-model"] and body["threads"] == 4  # the fake engine reports four slots
    published = {type(event).__name__ for event in events}
    assert {"WorkerEvent", "CardEvent", "EngineEvent", "HordeEvent", "JobEvent", "StatsEvent"} <= published
    card = next(event for event in events if isinstance(event, CardEvent) and event.ready)
    assert card.pop_body == body
    stats = [event for event in events if isinstance(event, StatsEvent)]
    assert stats and stats[-1].snapshot["kudos_total"] == 1.5  # the fake horde's default reward
    assert runtime.worker.state == "maintenance"
    assert record["maintenance_mode"] is True
    assert record["maintenance_msg"] == "Stopped by its operator (BasaltWorker)"


async def test_a_chat_job_streams_progress_and_submits_through_the_real_parts(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    horde.jobs.append(
        {
            "id": "chat-1",
            "model": "test-model",
            "chat": True,
            "payload": {"messages": [{"role": "user", "content": "hi"}], "stream_progress": True, "max_tokens": 16},
        }
    )
    basalt.chat_script.append(ChatScript(deltas=[{"content": "Hel"}, {"content": "lo"}], finish_reason="stop"))
    runtime = build_runtime(
        attached_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.05,
    )
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: runtime.engine.state == "ready")
        await runtime.worker.start_worker()
        await wait_until(lambda: len(horde.submitted) == 1)
    finally:
        await runtime.worker.request_exit()
        await asyncio.wait_for(run, 20)

    assert horde.submitted[0]["id"] == "chat-1"
    assert horde.submitted[0]["model_id"] == "test-model"
    assert horde.submitted[0]["message"] == {"role": "assistant", "content": "Hello"}
    progress = [call for call in horde.calls if call[1] == "/api/v2/generate/text/progress"]
    assert progress  # the streamed deltas kept the job's lease alive on the way


async def test_a_second_instance_on_the_same_directory_is_read_only(tmp_path: Path) -> None:
    horde, basalt = FakeHorde(), ready_engine()
    common: dict[str, Any] = {
        "horde_key": KEY,
        "horde_transport": horde.transport,
        "basalt_transport": basalt.transport,
        "lock_path": tmp_path / "config" / "lock",
        "engine_interval_s": 0.05,
    }
    first = build_runtime(attached_settings(), **common)
    second = build_runtime(attached_settings(), **common)
    try:
        assert first.owns_instance and not second.owns_instance
        with pytest.raises(WorkerRefused, match="another instance"):
            await second.worker.start_worker()
    finally:
        await first.horde.aclose()
        await first.basalt.aclose()
        await second.horde.aclose()
        await second.basalt.aclose()
    assert first.lock is not None
    first.lock.release()


async def test_run_runtime_starts_the_worker_by_itself_when_asked(tmp_path: Path) -> None:
    """``start_when_ready``: nothing calls start_worker, and the session still pops and submits.

    Without it the worker stays stopped until something starts it (the tests above).
    """
    horde, basalt = FakeHorde(), ready_engine()
    horde.add_worker(NAME)
    horde.jobs.append({"id": "job-1", "model": "test-model", "payload": {"prompt": "Write a haiku.", "max_length": 16}})
    basalt.raw_script.append(RawScript(pieces=["Rain", " on", " tin"], finish_reason="stop"))
    runtime = build_runtime(
        attached_settings(),
        horde_key=KEY,
        horde_transport=horde.transport,
        basalt_transport=basalt.transport,
        lock_path=tmp_path / "lock",
        engine_interval_s=0.05,
        start_when_ready=True,
    )
    assert runtime.start_when_ready
    run = asyncio.create_task(run_runtime(runtime))
    try:
        await wait_until(lambda: len(horde.submitted) == 1)
        assert runtime.worker.state == "online"
    finally:
        await runtime.worker.request_exit()
        await asyncio.wait_for(run, 20)
    assert runtime.worker.state == "maintenance"  # the exit path is the usual one


async def test_the_launch_setting_never_starts_a_read_only_second_instance(tmp_path: Path) -> None:
    """With the lock held by another instance the launch setting arms nothing: no pop is ever sent."""
    horde, basalt = FakeHorde(), ready_engine()
    common: dict[str, Any] = {
        "horde_key": KEY,
        "horde_transport": horde.transport,
        "basalt_transport": basalt.transport,
        "lock_path": tmp_path / "config" / "lock",
        "engine_interval_s": 0.05,
        "start_when_ready": True,
    }
    first = build_runtime(attached_settings(), **common)
    second = build_runtime(attached_settings(), **common)
    assert first.owns_instance and not second.owns_instance
    run = asyncio.create_task(run_runtime(second))
    try:
        await wait_until(lambda: second.engine.state == "ready")
        await asyncio.sleep(1.2)  # longer than the pop interval's settings minimum
        assert second.worker.state == "stopped"
        assert horde.pops == []
        await second.worker.request_exit()
        await asyncio.wait_for(run, 15)
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        await first.horde.aclose()
        await first.basalt.aclose()
    assert horde.pops == []


async def test_a_read_only_second_instance_never_launches_an_engine(tmp_path: Path) -> None:
    horde = FakeHorde()
    binary, config = tmp_path / "basalt.exe", tmp_path / "engine.json"
    binary.write_bytes(b"")
    config.write_text("{}", encoding="utf-8")

    def managed_runtime(spawn: SpawnRecorder) -> Runtime:
        return build_runtime(
            Settings(
                engine=EngineSettings(mode="managed", url=ENGINE_URL, binary=str(binary), active_config=str(config))
            ),
            horde_key=None,
            horde_transport=horde.transport,
            basalt_transport=FakeBasalt().transport,
            lock_path=tmp_path / "lock",
            engine_work_dir=tmp_path / "engine",
            spawn=spawn,
            engine_interval_s=0.05,
        )

    first_spawner, second_spawner = SpawnRecorder(), SpawnRecorder()
    first, second = managed_runtime(first_spawner), managed_runtime(second_spawner)
    assert first.owns_instance and not second.owns_instance
    run = asyncio.create_task(run_runtime(second))
    try:
        await asyncio.sleep(0.5)  # plenty of engine-loop iterations
        assert second.engine.managed is True  # still a managed engine …
    finally:
        await second.worker.request_exit()
        await asyncio.wait_for(run, 15)
        await first.horde.aclose()
        await first.basalt.aclose()
    assert second_spawner.handles == []  # … that the instance not owning the worker never launched
    assert first_spawner.handles == []  # (nor did the first: its loops were never run)
    assert first.lock is not None
    first.lock.release()


async def test_managed_mode_launches_its_own_engine_and_stops_it_on_exit(tmp_path: Path) -> None:
    horde = FakeHorde()
    binary, config = tmp_path / "basalt.exe", tmp_path / "engine.json"
    binary.write_bytes(b"")
    config.write_text(json.dumps({"version": 2, "models": [{"model": "m.basalt"}]}), encoding="utf-8")
    spawner, work_dir = SpawnRecorder(), tmp_path / "engine"
    settings = Settings(
        engine=EngineSettings(mode="managed", url=ENGINE_URL, binary=str(binary), active_config=str(config))
    )
    runtime = build_runtime(
        settings,
        horde_key=None,
        horde_transport=horde.transport,
        basalt_transport=FakeBasalt().transport,
        lock_path=tmp_path / "lock",
        engine_work_dir=work_dir,
        spawn=spawner,
        engine_interval_s=0.05,
    )
    assert runtime.basalt_key and runtime.basalt_key != KEY  # generated for this launch: the user set none

    run = asyncio.create_task(run_runtime(runtime))
    await wait_until(lambda: runtime.engine.facts.reachable)
    assert spawner.handles == []
    selected = tmp_path / "selected-Config.json"
    selected.write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    await runtime.worker.reload_settings(
        settings.model_copy(update={"engine": settings.engine.model_copy(update={"active_config": str(selected)})})
    )
    assert spawner.handles == []
    await runtime.engine.action("launch")
    await wait_until(lambda: len(spawner.handles) == 1)
    handle = spawner.handles[0]
    key_file = work_dir / KEY_FILE_NAME
    assert spawner.plans[0].argv == [
        str(binary),
        "serve",
        "--config",
        str(selected),
        "--more-samplers",
        "on",
        "--api-key-file",
        str(work_dir / KEY_FILE_NAME),
    ]  # the default port adds no flag; the key itself never appears on the command line
    assert key_file.read_text(encoding="utf-8") == runtime.basalt_key  # private to the engine's lifetime
    await runtime.worker.reload_settings(settings)
    assert len(spawner.handles) == 1 and handle.alive
    await runtime.worker.engine_action("restart")
    assert spawner.plans[-1].argv[spawner.plans[-1].argv.index("--config") + 1] == str(config)

    await runtime.worker.request_exit()
    await asyncio.wait_for(run, 20)
    assert handle.alive is False and handle.actions == ["graceful"]
    assert not key_file.exists()
    assert horde.calls == []  # no key: even a managed runtime never calls the horde


async def test_run_runtime_stops_the_engine_even_when_the_worker_loop_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    horde = FakeHorde()
    binary, config = tmp_path / "basalt.exe", tmp_path / "engine.json"
    binary.write_bytes(b"")
    config.write_text("{}", encoding="utf-8")
    spawner = SpawnRecorder()
    runtime = build_runtime(
        Settings(engine=EngineSettings(mode="managed", url=ENGINE_URL, binary=str(binary), active_config=str(config))),
        horde_key=None,
        horde_transport=horde.transport,
        basalt_transport=FakeBasalt().transport,
        lock_path=tmp_path / "lock",
        engine_work_dir=tmp_path / "engine",
        spawn=spawner,
        engine_interval_s=0.05,
    )

    async def broken_run(**_kwargs: Any) -> None:  # the signature of ``run``: keyword-only options
        await runtime.engine.action("launch")
        await wait_until(lambda: len(spawner.handles) == 1)  # the engine is up and owned …
        raise RuntimeError("the worker loop itself failed")  # … when the worker loop itself dies

    monkeypatch.setattr(runtime.worker, "run", broken_run)
    with pytest.raises(RuntimeError, match="worker loop itself failed"):
        await asyncio.wait_for(run_runtime(runtime), 20)
    assert [handle.alive for handle in spawner.handles] == [False]  # the owned engine did not outlive the app


def test_config_fit_max_tokens_reads_every_model_entry(tmp_path: Path) -> None:
    def config(*entries: dict[str, Any], **engine: Any) -> Path:
        path = tmp_path / f"engine-{len(list(tmp_path.iterdir()))}.json"
        path.write_text(json.dumps({"version": 2, "engine": engine, "models": list(entries)}), encoding="utf-8")
        return path

    on, off = {"model": "a.basalt", "fit-max-tokens": True}, {"model": "b.basalt", "fit-max-tokens": False}
    assert config_fit_max_tokens(None) is None
    assert config_fit_max_tokens(tmp_path / "missing.json") is None
    assert config_fit_max_tokens(tmp_path) is None  # not a file that can be read
    assert config_fit_max_tokens(config(on, on)) is True
    assert config_fit_max_tokens(config(off, off)) is False
    assert config_fit_max_tokens(config(on, off)) is None  # the models disagree
    assert config_fit_max_tokens(config({"model": "a.basalt"}, **{"fit-max-tokens": True})) is True  # inherited
    assert config_fit_max_tokens(config({"model": "a.basalt", "fit-max-tokens": "yes"})) is None  # not a switch
