"""Engine-side runtime: fresh facts, a supervised owned process, engine actions and output piping.

``EngineSupervisor`` is the engine half of the runtime (plan §3.5) and the bridge's
implementation of :class:`~basalt_worker.engine.ports.EnginePort`. Both modes keep an
:class:`~basalt_worker.adapters.engine_facts.EngineWatch` fresh every ``interval_s`` and
alert once per 30-s down episode. In **managed** mode it also owns the ``basalt serve``
process through :class:`~basalt_worker.adapters.basalt_process.EngineManager`: it launches
the engine when ``run`` starts (with ``auto_restart``), restarts it with a doubling
back-off when it dies (at most three restarts per rolling hour, then it gives up with one
alert), kills a running process that stays unreachable for 30 s, and pipes the engine's
output lines to the bus. In **attached** mode the bridge only talks HTTP to an engine the
user runs. The interface's engine actions (launch/stop/restart/model control) are served
by :meth:`EngineSupervisor.action`, with every classified ``BasaltError`` translated into
a user-facing :class:`~basalt_worker.engine.ports.EngineError`.

The worker side talks to this object only through ``EnginePort``; ``run`` and ``stop``
are public for whoever composes the runtime and are deliberately not part of the port.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from basalt_worker.adapters.basalt_config import config_fit_max_tokens
from basalt_worker.adapters.basalt_process import (
    EngineManager,
    ProcessError,
    ProcessHandle,
    Spawner,
    build_launch_plan,
    find_binary,
    spawn_subprocess,
)
from basalt_worker.adapters.engine_facts import EngineWatch
from basalt_worker.config.paths import config_dir
from basalt_worker.engine import template_snapshot
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import AlertEvent, LogEvent
from basalt_worker.engine.ports import ENGINE_ACTIONS, EngineError

if TYPE_CHECKING:
    from basalt_worker.config.settings import Settings
    from basalt_worker.core.model_card import EngineFacts

#: Seconds between loop iterations (facts refresh, output drain, supervision).
_INTERVAL_S = 2.0
#: Output lines of the owned engine kept for the interface.
_OUTPUT_LINES = 500
#: How long the output pump waits on a queue read before re-checking ``manager.running``.
_PUMP_POLL_S = 0.5
#: A down episode alerts once, after this many seconds of ``clock()``.
_UNREACHABLE_AFTER_S = 30.0
#: Auto-restarts allowed per rolling window, the window, and the back-off shape (10 s → 20 s → …).
_RESTART_BUDGET = 3
_RESTART_WINDOW_S = 3600.0
_RESTART_BASE_S = 10.0
_RESTART_MAX_DELAY_S = 300.0

_ATTACHED_REFUSAL = "attached mode: the bridge does not own the engine process"
_LAUNCH_REFUSAL = "could not launch the engine (see the alert)"


def _map_basalt_error(action: str, error: BasaltError) -> EngineError:
    """Translate a classified ``BasaltError`` into the user-facing ``EngineError``.

    The transport case wins (status 0 before headers, or the transport kind); then the
    dedicated statuses (501 unsupported control route, 409 busy, 401/403 auth, 503
    starting-or-asleep), the overflow kind, and finally the generic fallback.
    """
    if error.status == 0 or error.kind == "transport":
        message = "the engine is unreachable"
    elif error.status == 501:
        message = "not supported by this engine"
    elif error.status == 409 or error.kind == "busy":
        message = "the engine is busy; try again"
    elif error.status in (401, 403) or error.kind == "auth":
        message = "wrong engine API key"
    elif error.status == 503 or error.kind == "starting":
        message = "the engine is not ready (starting, or asleep until /wake)"
    elif error.kind == "overflow":
        message = "the engine refused the request (overflow)"
    else:
        message = f"the engine answered {error.status} ({error.kind})"
    return EngineError(action, message)


class EngineSupervisor:
    """Keeps engine facts fresh, supervises the owned process and serves the engine actions.

    One instance per runtime: build it with the settings, the event bus and a
    :class:`~basalt_worker.adapters.basalt_client.BasaltClient` bound to the engine (the
    same client backs the internal ``EngineWatch``), then hand it to the worker as its
    ``EnginePort`` and call :meth:`run` from the runtime composer.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        bus: EventBus,
        basalt: BasaltClient,
        basalt_key: str | None = None,
        spawn: Spawner | None = None,
        work_dir: Path | None = None,
        interval_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        more_samplers: bool | None = None,
        fit_max_tokens: bool | None = None,
    ) -> None:
        """Store the collaborators and build the facts watch.

        ``basalt_key`` is the engine's own API key (managed mode writes it to the key
        file); ``spawn`` replaces the subprocess spawner in tests; ``work_dir`` hosts the
        key file (default ``config_dir() / "engine"``); ``clock`` and ``sleep`` inject
        time so the loop, the down tracking and the restart back-off are testable.
        ``more_samplers`` handed to the watch is ``True`` in managed mode (the launch
        always passes ``--more-samplers on``) and ``None`` (unknown) in attached mode;
        ``fit_max_tokens`` is handed through as given.
        """
        self._settings = settings
        self._next_config = settings.engine.active_config
        self._bus = bus
        self._basalt = basalt
        self._basalt_key = basalt_key
        self._spawn: Spawner = spawn or spawn_subprocess
        self._work_dir = work_dir if work_dir is not None else config_dir() / "engine"
        self._interval = _INTERVAL_S if interval_s is None else interval_s
        self._clock = clock
        self._sleep = sleep
        managed = settings.engine.mode == "managed"
        if more_samplers is None:
            # A managed launch always passes --more-samplers on, whatever the setting says.
            more_samplers = True if managed else None
        self._watch = EngineWatch(
            basalt,
            bus=bus,
            managed=managed,
            more_samplers=more_samplers,
            fit_max_tokens=fit_max_tokens,
        )
        self._launch_argv: tuple[str, ...] | None = None
        self._watch._launch_argv = None
        #: Last output lines of the owned engine (empty in attached mode; bounded).
        self.engine_lines: deque[str] = deque(maxlen=_OUTPUT_LINES)
        self._stop_event = asyncio.Event()
        self._launch_lock = asyncio.Lock()  # the run loop and an explicit launch never spawn twice
        self._manager: EngineManager | None = None
        self._process: ProcessHandle | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._was_running = False  # the previous supervise saw a live process (death edge)
        self._user_stopped = False  # a stop was asked; the death must not schedule a restart
        self._down_since: float | None = None  # clock() of the current down episode's start
        self._down_alerted = False  # the current down episode already fired its alert
        self._restart_times: list[float] = []  # clock() of auto-restarts, pruned to the window
        self._restart_at: float | None = None  # clock() when the pending restart fires
        self._given_up = False  # restart budget spent until an explicit launch/restart
        self._launched_at: float | None = None  # clock() of the last successful launch (the start timeout)
        self._start_alerted = False  # the current launch already raised the start-timeout alert
        self._template_model: str | None = None  # model_id whose template snapshot was last synced

    # --- EnginePort views -------------------------------------------------

    @property
    def state(self) -> str:
        """The watch's classified state; ``"unknown"`` before the first refresh."""
        return self._watch.state

    @property
    def facts(self) -> EngineFacts:
        """The watch's latest gathered facts; the default facts before the first gather."""
        return self._watch.facts

    @property
    def vision_probe(self) -> bool | None:
        """The watch's vision-probe verdict: True / False / not known."""
        return self._watch.vision_probe

    @property
    def managed(self) -> bool:
        """True when the bridge owns the engine process (``engine.mode == "managed"``)."""
        return self._settings.engine.mode == "managed"

    @property
    def restarts_this_hour(self) -> int:
        """Auto-restarts started in the last 60 minutes of ``clock()`` (for the interface)."""
        self._prune_restarts()
        return len(self._restart_times)

    # --- engine actions ---------------------------------------------------

    def select_launch_config(self, path: str | None) -> None:
        """Stage the config for the next process without touching a running engine."""
        self._next_config = path

    async def action(self, action: str, payload: Any = None) -> dict[str, Any]:
        """Run one of :data:`~basalt_worker.engine.ports.ENGINE_ACTIONS`.

        Process actions are refused in attached mode; model control goes through the
        Basalt client (a classified failure becomes an :class:`EngineError` with a
        user-facing message) and refreshes the facts afterwards so the UI follows at once.
        """
        if action not in ENGINE_ACTIONS:
            raise EngineError(action, "unknown engine action")
        if action == "launch":
            return await self._action_launch()
        if action == "stop":
            return await self._action_stop()
        if action == "restart":
            return await self._action_restart()
        if action in ("switch_model", "load"):
            model = (
                payload if isinstance(payload, str) else payload.get("model") if isinstance(payload, Mapping) else None
            )
            return await self._control(lambda: self._basalt.load(model), action)
        if action == "unload":
            return await self._control(self._basalt.unload, action)
        if action == "sleep":
            return await self._control(self._basalt.sleep, action)
        return await self._control(self._basalt.wake, action)  # wake

    async def _action_launch(self) -> dict[str, Any]:
        """Launch the owned engine, or report the running one."""
        if not self.managed:
            raise EngineError("launch", _ATTACHED_REFUSAL)
        manager = self._manager
        if manager is not None and manager.running:
            return {"status": "running", "pid": manager.pid}
        self._reset_restart_bookkeeping()
        if not await self._launch():
            raise EngineError("launch", _LAUNCH_REFUSAL)
        await self._refresh_facts()
        manager = self._manager
        return {"status": "launched", "pid": manager.pid if manager is not None else None}

    async def _action_stop(self) -> dict[str, Any]:
        """Stop the owned engine; a no-op answer when nothing runs."""
        if not self.managed:
            raise EngineError("stop", _ATTACHED_REFUSAL)
        self._user_stopped = True  # before stopping: the loop must not read this death as a crash
        self._reset_restart_bookkeeping()
        self._launch_argv = None
        self._watch._launch_argv = None
        await self._teardown_process()
        await self._refresh_facts()
        return {"status": "stopped"}

    async def _action_restart(self) -> dict[str, Any]:
        """Replace a running owned process; only Launch can start a stopped engine."""
        if not self.managed:
            raise EngineError("restart", _ATTACHED_REFUSAL)
        if self._manager is None or not self._manager.running:
            await self._refresh_facts()
            return {"status": "stopped"}
        self._user_stopped = True  # before stopping: the loop must not read this death as a crash
        self._reset_restart_bookkeeping()
        self._launch_argv = None
        self._watch._launch_argv = None
        await self._teardown_process()
        if not await self._launch():
            raise EngineError("restart", _LAUNCH_REFUSAL)
        await self._refresh_facts()
        manager = self._manager
        return {"status": "launched", "pid": manager.pid if manager is not None else None}

    async def _refresh_facts(self) -> None:
        """Gather the facts now, so a process action returns with the engine's real state.

        Without this, ``state`` and ``facts`` would still describe the engine that was just
        stopped until the next loop iteration — and the worker would resume against an engine
        that is still restarting. Best effort: the action stands on its own result.
        """
        with contextlib.suppress(Exception):
            await self._watch.refresh()
            await self._sync_template()

    async def _control(self, call: Callable[[], Awaitable[dict[str, Any]]], action: str) -> dict[str, Any]:
        """Run one control call, translate failures, refresh the facts, return the answer."""
        try:
            answer = await call()
        except BasaltError as error:
            raise _map_basalt_error(action, error) from error
        await self._watch.refresh()
        await self._sync_template()
        return answer

    async def _sync_template(self) -> None:
        """Keep the served model's template snapshot in step with the watch (best effort).

        Only a ready (or asleep) engine with a loaded model is probed, and only once per
        ``model_id``: sleep and wake keep the id, so they never re-probe. A down or empty
        engine drops the snapshot. Never raises and never logs the template source.
        """
        state = self._watch.state
        model_id = self._watch.facts.model_id
        if state == "down" or not model_id:
            template_snapshot.invalidate(self._basalt)
            self._template_model = None
            return
        if state not in ("ready", "asleep"):
            return  # a load in progress must not probe
        if model_id == self._template_model:
            return
        with contextlib.suppress(Exception):
            snapshot = await template_snapshot.refresh(self._basalt)
            if snapshot is not None:
                self._template_model = model_id

    # --- run / stop ---------------------------------------------------------

    async def run(self) -> None:
        """Refresh, drain, supervise, sleep — until :meth:`stop` was called or cancellation.

        The initial watch never launches a process. Auto-restart supervises a process
        only after it has been launched explicitly. The sleep is interruptible even when
        the injected ``sleep`` would never finish. Nothing raises out of here except
        :class:`asyncio.CancelledError`.
        """
        try:
            while not self._stop_event.is_set():
                await self._watch.refresh()
                await self._sync_template()
                await self._drain_output()
                await self._supervise()
                if self._stop_event.is_set():
                    break
                await self._wait_interval()
        finally:
            await self._cancel_pump()

    async def stop(self) -> None:
        """End :meth:`run` promptly; managed mode also stops the owned engine process.

        Safe to call before ``run``, after it, twice, or never before it — idempotent.
        """
        self._stop_event.set()
        self._user_stopped = True  # the final iteration must not schedule a phantom restart
        await self._cancel_pump()
        if self._manager is not None:
            await self._manager.stop()

    async def _wait_interval(self) -> None:
        """Wait one interval, interruptibly: first of ``sleep`` / stop-event wins, the loser is cancelled."""
        sleep_task = asyncio.ensure_future(self._sleep(self._interval))
        stop_task = asyncio.ensure_future(self._stop_event.wait())
        try:
            await asyncio.wait({sleep_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleep_task, stop_task):
                task.cancel()
            await asyncio.gather(sleep_task, stop_task, return_exceptions=True)

    # --- supervision --------------------------------------------------------

    async def _supervise(self) -> None:
        """One supervision pass: the down watch (both modes), the start timeout and the process watch."""
        await self._watch_down()
        await self._watch_start_timeout()
        await self._watch_death()
        await self._watch_restart_due()

    async def _watch_start_timeout(self) -> None:
        """One alert when a launched engine has not become ready within ``engine.start_timeout_s``.

        A process that stays alive without ever answering ready is not "down" and never
        triggers the unreachable alert; this is what tells a long model load from a hung one.
        """
        if self._watch.state in ("ready", "asleep"):
            self._start_alerted = False
            return
        manager = self._manager
        if (
            self._start_alerted
            or self._launched_at is None
            or manager is None
            or not manager.running
            or self._clock() - self._launched_at < self._settings.engine.start_timeout_s
        ):
            return
        self._start_alerted = True
        await self._bus.publish(
            AlertEvent(
                level="warning",
                title="Engine did not become ready",
                body=(
                    f"The engine has not answered ready within {int(self._settings.engine.start_timeout_s)} s "
                    f"(it is {self._watch.state}). Check its config and its output below."
                ),
                key="engine-start-timeout",
            )
        )

    async def _watch_down(self) -> None:
        """Track the watch's down state: one alert per episode; in managed + auto-restart
        mode a 30-s down with a running process counts as dead (stop it, schedule a restart).
        """
        if self._watch.state != "down" or (self.managed and (self._manager is None or self._user_stopped)):
            self._down_since = None
            self._down_alerted = False
            return
        now = self._clock()
        if self._down_since is None:
            self._down_since = now
            return
        if self._down_alerted or now - self._down_since < _UNREACHABLE_AFTER_S:
            return
        self._down_alerted = True
        await self._bus.publish(
            AlertEvent(
                level="warning",
                title="Engine unreachable",
                body=f"No answer from {self._settings.engine.url} for {int(_UNREACHABLE_AFTER_S)} s.",
                key="engine-down",
            )
        )
        manager = self._manager
        if self.managed and self._settings.engine.auto_restart and manager is not None and manager.running:
            await manager.stop()
            self._was_running = False
            await self._schedule_restart()

    async def _watch_death(self) -> None:
        """React to a launched process that is no longer running: back-off restart, or one
        ``engine-exited`` warning when auto-restart is off. A user's stop is honoured as is.
        """
        manager = self._manager
        if manager is None or self._user_stopped:
            return
        if manager.running:
            self._was_running = True
            return
        if not self._was_running:
            return  # nothing new: the death was already handled
        self._was_running = False
        if not (self.managed and self._settings.engine.auto_restart):
            await self._bus.publish(
                AlertEvent(
                    level="warning",
                    title="Engine exited",
                    body="The managed engine process exited.",
                    key="engine-exited",
                )
            )
            return
        await self._schedule_restart()

    async def _watch_restart_due(self) -> None:
        """Fire the pending restart when its back-off delay has elapsed, and count it."""
        if self._restart_at is None or self._given_up or self._user_stopped:
            return
        if self._clock() < self._restart_at:
            return
        self._restart_at = None
        if await self._launch():
            self._restart_times.append(self._clock())

    async def _schedule_restart(self) -> None:
        """Book the next auto-restart after a doubling back-off; give up after the budget.

        Never more than three restarts per rolling 60 minutes of ``clock()``: once the
        budget is spent, one ``engine-restart-given-up`` alert is published and no further
        restart is scheduled until an explicit ``launch`` / ``restart`` action.
        """
        self._prune_restarts()
        if len(self._restart_times) >= _RESTART_BUDGET:
            self._restart_at = None
            if not self._given_up:
                self._given_up = True
                await self._bus.publish(
                    AlertEvent(
                        level="error",
                        title="Engine restarts given up",
                        body=(
                            f"The engine was restarted {_RESTART_BUDGET} times within an hour. "
                            "Fix its config, then use Launch."
                        ),
                        key="engine-restart-given-up",
                    )
                )
            return
        delay = min(_RESTART_BASE_S * 2 ** len(self._restart_times), _RESTART_MAX_DELAY_S)
        self._restart_at = self._clock() + delay

    def _prune_restarts(self) -> None:
        """Drop restart timestamps older than the rolling window."""
        cutoff = self._clock() - _RESTART_WINDOW_S
        self._restart_times = [stamp for stamp in self._restart_times if stamp > cutoff]

    def _reset_restart_bookkeeping(self) -> None:
        """Forget pending restarts, the budget and the given-up flag (explicit launch/stop)."""
        self._restart_times.clear()
        self._restart_at = None
        self._given_up = False

    # --- managed process ------------------------------------------------------

    async def _launch(self) -> bool:
        """Launch the managed engine per the settings; publish an alert and return False on failure.

        Success logs one ``engine launched (pid …)`` line and starts the output pump. One
        launch at a time: the run loop's automatic restart and an explicit action may
        overlap, and a second process would orphan the first.
        """
        async with self._launch_lock:
            running = self._manager
            if running is not None and running.running:
                return True  # launched meanwhile
            if self._basalt_key is None:
                await self._bus.publish(
                    AlertEvent(
                        level="error",
                        title="No engine API key",
                        body=(
                            "Managed mode starts the engine with an API key. Set basalt_api_key in Settings "
                            "or the BASALT_API_KEY environment variable."
                        ),
                        key="engine-key",
                    )
                )
                return False
            binary = find_binary(self._settings.engine.binary)
            if binary is None:
                await self._bus.publish(
                    AlertEvent(
                        level="error",
                        title="Basalt binary not found",
                        body="Set engine.binary to the basalt executable, or put basalt on PATH.",
                        key="engine-binary",
                    )
                )
                return False
            raw_config = self._next_config
            config = Path(raw_config) if raw_config else None
            if config is None or not config.is_file():
                await self._bus.publish(
                    AlertEvent(
                        level="error",
                        title="No engine config selected",
                        body="Select an existing Basalt config file in the engine settings, "
                        "or scan the configured config directories.",
                        key="engine-config",
                    )
                )
                return False
            plan = build_launch_plan(
                binary=binary,
                config=config,
                url=self._settings.engine.url,
                python=self._settings.engine.python,
                api_key=True,
                work_dir=self._work_dir,
            )
            self._launch_argv = tuple(plan.argv)
            self._watch._launch_argv = self._launch_argv
            manager = EngineManager(plan=plan, work_dir=self._work_dir, spawn=self._spawn)
            try:
                handle = await manager.start(api_key=self._basalt_key)
            except ProcessError as exc:
                await self._bus.publish(
                    AlertEvent(level="error", title="Engine launch failed", body=str(exc), key="engine-launch")
                )
                return False
            self._manager = manager
            self._watch._fit_max_tokens = config_fit_max_tokens(config)
            self._process = handle
            self._was_running = True
            self._user_stopped = False
            self._launched_at = self._clock()
            self._start_alerted = False
            await self._bus.publish(LogEvent(level="info", message=f"engine launched (pid {handle.pid})"))
            self._start_pump(manager, handle)
            return True

    async def _teardown_process(self) -> None:
        """Stop the owned engine (a not-running one is ignored)."""
        await self._cancel_pump()
        if self._manager is not None:
            await self._manager.stop()
        self._was_running = False

    # --- output pump ----------------------------------------------------------

    async def _drain_output(self) -> None:
        """Keep the output pump alive while the engine runs and give it a slot to run in."""
        manager, handle = self._manager, self._process
        if (
            manager is not None
            and manager.running
            and handle is not None
            and (self._pump_task is None or self._pump_task.done())
        ):
            self._start_pump(manager, handle)
        await asyncio.sleep(0)  # one yield so the pump makes progress every iteration

    def _start_pump(self, manager: EngineManager, handle: ProcessHandle) -> None:
        """Start the standing task that forwards the engine's output lines to the bus."""
        self._pump_task = asyncio.create_task(self._pump(manager, handle), name="engine-output-pump")

    async def _pump(self, manager: EngineManager, handle: ProcessHandle) -> None:
        """Append every output line to ``engine_lines`` and publish it as a debug log line.

        The pump ends once the process is no longer running and the queue is drained.
        """
        while True:
            if not manager.running and handle.lines.empty():
                return
            try:
                line = await asyncio.wait_for(handle.lines.get(), _PUMP_POLL_S)
            except TimeoutError:
                continue
            self.engine_lines.append(line)
            await self._bus.publish(LogEvent(level="debug", message=f"[engine] {line}"))

    async def _cancel_pump(self) -> None:
        """Cancel the pump task if it is still running; safe to call any number of times."""
        pump = self._pump_task
        self._pump_task = None
        if pump is None:
            return
        if not pump.done():
            pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
