"""The composition root: the one place the runtime's parts are built and run together (plan §3.5).

:func:`build_runtime` wires the engine supervisor, the horde monitor and the worker supervisor
exactly as their ports describe them — the clients, the engine key, the single-instance lock —
and :func:`run_runtime` runs their loops until the worker is asked to exit, then stops
everything in order. Nothing is decided here; the parts decide (``engine/``), this module only
knows how they fit together.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from basalt_worker.adapters import basalt_config
from basalt_worker.adapters.basalt_client import BasaltClient
from basalt_worker.adapters.basalt_process import Spawner
from basalt_worker.adapters.horde_client import HordeClient
from basalt_worker.config import instance_lock, paths
from basalt_worker.config.settings import HordeSettings, Settings
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.engine_supervisor import EngineSupervisor
from basalt_worker.engine.monitors import HordeMonitor
from basalt_worker.engine.ports import WorkerRefused
from basalt_worker.engine.supervisor import WorkerSupervisor

if TYPE_CHECKING:
    from basalt_worker.config.instance_lock import InstanceLock


def config_fit_max_tokens(config_path: Path | None) -> bool | None:
    """Whether a Basalt config turns ``fit-max-tokens`` on for every model entry.

    The card may only withdraw ``prompt_overflow_refused`` on a config that answers this for all
    of its models: ``True`` when every entry has it on, ``False`` when every entry has it off,
    ``None`` when the entries differ, the value is not a switch, or the config cannot be read.
    """
    if config_path is None or not config_path.is_file():
        return None
    try:
        config = basalt_config.load(config_path)
    except OSError:
        return None
    values: set[Any] = set()
    for index in range(len(config.entries)):
        value = config.effective(index, "fit-max-tokens")
        if value is not None:
            values.add(value)
    if not values or not all(isinstance(value, bool) for value in values):
        return None
    return values.pop() if len(values) == 1 else None


@dataclass
class Runtime:
    """The built runtime: its parts, its clients and what they were built with."""

    settings: Settings
    bus: EventBus
    engine: EngineSupervisor
    monitor: HordeMonitor  # always built; its loop runs only with a horde key
    worker: WorkerSupervisor
    horde: HordeClient
    basalt: BasaltClient
    horde_key: str | None
    basalt_key: str | None  # the engine key in use (generated in managed mode when none was given)
    lock: InstanceLock | None  # held when this process owns the worker
    start_when_ready: bool = False  # the program's launch setting: the worker starts by itself
    _monitor_task: asyncio.Task[None] | None = None
    _runtime_running: bool = False
    _runtime_closed: bool = False

    @property
    def owns_instance(self) -> bool:
        """True when this process holds the single-instance lock and may run the worker."""
        return self.lock is not None

    async def install_horde_credentials(self, *, url: str, api_key: str) -> None:
        """Install validated credentials in-place; keeps the running runtime and transport."""
        if self._runtime_closed or self.worker.exiting:
            raise WorkerRefused("the runtime is exiting or has exited")
        if self.lock is None:
            raise WorkerRefused("another instance owns this worker; credentials cannot be installed here")
        if self.worker.state in ("online", "starting", "draining") or self.worker.running_jobs:
            raise WorkerRefused("stop the worker and let its jobs finish before changing Horde credentials")
        horde_settings = HordeSettings.model_validate(self.settings.horde.model_dump() | {"url": url})
        updated = Settings.model_validate(self.settings.model_dump() | {"horde": horde_settings.model_dump()})
        was_unconfigured = self.horde_key is None
        self.horde.configure(url, api_key)
        self.settings = updated
        self.monitor.update_settings(updated)
        await self.worker.install_horde_key(api_key)
        self.horde_key = api_key
        if was_unconfigured and self.start_when_ready:
            await self.worker.start_when_ready()
        if self._monitor_task is None and self._runtime_running:
            self._monitor_task = asyncio.create_task(self.monitor.run(), name="horde-monitor")


def build_runtime(
    settings: Settings,
    *,
    horde_key: str | None,
    basalt_key: str | None = None,
    horde_transport: httpx.AsyncBaseTransport | None = None,
    basalt_transport: httpx.AsyncBaseTransport | None = None,
    lock_path: Path | None = None,
    engine_work_dir: Path | None = None,
    save_settings: Callable[[Settings], None] | None = None,
    spawn: Spawner | None = None,
    engine_interval_s: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    start_when_ready: bool = False,
) -> Runtime:
    """Build every part from ``settings`` and the keys; nothing runs yet.

    ``horde_key`` None leaves the worker unconfigured (no pop, no horde monitor). In managed
    mode the engine runs with ``basalt_key``, or with a key generated for this launch when
    none was given. The single-instance lock is taken at ``lock_path`` (default: the config
    directory's); a second instance on the same directory builds read-only — it may not run
    the worker, and in managed mode its engine loop never launches an engine. The transports,
    the spawner, the work directory, the clock and the sleep are seams for tests.
    ``start_when_ready`` is the program's launch setting: :func:`run_runtime` then starts the
    worker by itself, as soon as the engine and the horde let it.
    """
    bus = EventBus()
    managed = settings.engine.mode == "managed"
    lock = instance_lock.acquire(lock_path if lock_path is not None else paths.lock_path(paths.config_dir()))
    if lock is None and managed:
        # A second instance never owns an engine: its loop must not launch one beside the first's.
        settings = settings.model_copy(update={"engine": settings.engine.model_copy(update={"auto_restart": False})})
    engine_key = (basalt_key or secrets.token_urlsafe(32)) if managed else basalt_key
    basalt = BasaltClient(settings.engine.url, api_key=engine_key, transport=basalt_transport)
    active = settings.engine.active_config
    config_path = Path(active) if managed and active else None
    engine = EngineSupervisor(
        settings=settings,
        bus=bus,
        basalt=basalt,
        basalt_key=engine_key if managed else None,
        spawn=spawn,
        work_dir=engine_work_dir,
        interval_s=engine_interval_s,
        clock=clock,
        sleep=sleep,
        fit_max_tokens=config_fit_max_tokens(config_path),
    )
    horde = HordeClient(settings.horde.url, horde_key or "", transport=horde_transport)
    monitor = HordeMonitor(horde=horde, settings=settings, bus=bus, clock=clock, sleep=sleep)
    worker = WorkerSupervisor(
        settings=settings,
        bus=bus,
        engine=engine,
        horde_facts=monitor,
        horde=horde,
        basalt=basalt,
        horde_key=horde_key,
        clock=clock,
        sleep=sleep,
        lock=lock,
        save_settings=save_settings if lock is not None else None,  # a read-only instance never persists
    )
    return Runtime(
        settings=settings,
        bus=bus,
        engine=engine,
        monitor=monitor,
        worker=worker,
        horde=horde,
        basalt=basalt,
        horde_key=horde_key,
        basalt_key=engine_key,
        lock=lock,
        start_when_ready=start_when_ready and settings.engine.mode != "managed",
    )


async def run_runtime(runtime: Runtime) -> None:
    """Run the engine watch, the horde monitor (with a key) and the worker until the worker exits.

    ``worker.run()`` returns once :meth:`WorkerSupervisor.request_exit` was answered — the
    worker has then drained, faulted its leftovers and put itself into maintenance. Whatever
    happens next, the owned engine is stopped, the loops are ended and the clients closed.
    With ``runtime.start_when_ready`` the worker starts by itself once the loops and the
    interface's listeners are attached, so nothing of it is missed.
    """
    loops = [asyncio.create_task(runtime.engine.run(), name="engine-loop")]
    runtime._runtime_running = True
    monitor_task: asyncio.Task[None] | None = None
    if runtime.horde_key:
        monitor_task = asyncio.create_task(runtime.monitor.run(), name="horde-monitor")
        runtime._monitor_task = monitor_task
        loops.append(monitor_task)
    try:
        await runtime.worker.run(start_when_ready=runtime.start_when_ready)
    finally:
        runtime._runtime_running = False
        runtime._runtime_closed = True
        await runtime.engine.stop()  # managed: this stops the owned engine process
        for loop in loops:
            loop.cancel()
        if runtime._monitor_task is not None and runtime._monitor_task not in loops:
            runtime._monitor_task.cancel()
            loops.append(runtime._monitor_task)
        await asyncio.gather(*loops, return_exceptions=True)
        if monitor_task is not None:
            await runtime.monitor.stop()
        await runtime.bus.close()
        await runtime.horde.aclose()
        await runtime.basalt.aclose()
