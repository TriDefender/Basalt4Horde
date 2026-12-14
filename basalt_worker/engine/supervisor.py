"""The worker supervisor: the state machine, the horde actions, the pop loop with
its runners, the model card, the session statistics and the exit path.

The supervisor is what the horde sees. It owns the ``Pool`` (one pop per poll interval, up to
``threads`` concurrent jobs) and drives it with :meth:`WorkerSupervisor._pop` and
:meth:`WorkerSupervisor._run_job`; the job runners come from :mod:`basalt_worker.engine.job_prompt`
and :mod:`basalt_worker.engine.job_chat`. The engine side and the horde monitors are reached only
through the :class:`basalt_worker.engine.ports.EnginePort` and
:class:`basalt_worker.engine.ports.HordeFactsSource` protocols, so each part is tested against
stubs and the three are composed at the end.

Timing contract: every deadline and idle measurement goes through the injected ``clock``
(``time.monotonic`` by default) — the injected clock must stay comparable with the one the job
runners use internally (also ``time.monotonic``), or job deadlines would not line up. Events and
logs carry ids, counters and states, never prompt or reply text; an arbitrary exception is
logged by its type name only.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from basalt_worker.adapters.horde_client import HordeClient, HordeError
from basalt_worker.config.instance_lock import InstanceLock
from basalt_worker.console import terminal_safe
from basalt_worker.core.model_card import ModelCard
from basalt_worker.core.stats import SessionStats, should_alert_faults
from basalt_worker.engine import capabilities
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.card_builder import Advertisement, derive, known_more_samplers, signature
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
from basalt_worker.engine.job_chat import run_chat_job
from basalt_worker.engine.job_prompt import adapter_set, run_prompt_job
from basalt_worker.engine.jobs_types import JobContext
from basalt_worker.engine.pool import Pool
from basalt_worker.engine.ports import EngineError, EnginePort, HordeFactsSource, WorkerRefused

if TYPE_CHECKING:
    from basalt_worker.config.settings import Settings

#: JobEvent kinds that finish a job; the statistics fold exactly these.
_TERMINAL_JOB_KINDS = frozenset({"submitted", "faulted", "cancelled", "abandoned"})

#: Pop-failure back-off: one second the first time, then doubled, capped at one minute.
_BACKOFF_START_S = 1.0
_BACKOFF_MAX_S = 60.0

#: Idle alert: online for ten minutes without a single job.
_IDLE_ALERT_S = 600.0
_IDLE_TOP_REASONS = 3

#: Job deadlines: the pop's ``ttl`` when positive (else 150), minus a 15 s submit margin, never
#: below 5 s; a streaming chat job may run ``owner_cap - 10`` with the owner's trust cap instead.
_DEFAULT_TTL_S = 150.0
_SUBMIT_MARGIN_S = 15.0
_MIN_DEADLINE_S = 5.0
_STREAMING_CHAT_TRUSTED_S = 600.0
_STREAMING_CHAT_UNTRUSTED_S = 200.0

#: What the interface may be shown of a job (only while prompts are shown): as many jobs as it
#: lists, and at most this many characters per job.
_PROMPT_HISTORY = 200
_PROMPT_CHARS = 16_384


def _given_text(job: dict[str, Any]) -> dict[str, Any]:
    """What a job was given, for the interface's eyes only: its prompt, or the chat's messages.

    Nothing else of the pop is kept. A chat message whose content is not text is named, not
    kept, and the whole is capped at :data:`_PROMPT_CHARS` characters per job. Text that is
    shown goes through :func:`~basalt_worker.console.terminal_safe`: the terminal must not
    obey control characters a request may carry inside its prompt.
    """
    payload = job.get("payload") or {}
    if not isinstance(payload, dict):
        return {"kind": "chat" if job.get("chat") else "prompt"}
    if not job.get("chat"):
        prompt = terminal_safe(str(payload.get("prompt") or ""))
        return {"kind": "prompt", "prompt": _clip(prompt, 0)[0]}
    messages: list[dict[str, str]] = []
    used = 0
    for message in payload.get("messages") or []:
        if not isinstance(message, dict) or used > _PROMPT_CHARS:
            continue
        content = message.get("content")
        text, used = _clip(terminal_safe(content) if isinstance(content, str) else "(not text)", used)
        messages.append({"role": terminal_safe(str(message.get("role") or "")), "content": text})
    return {"kind": "chat", "messages": messages}


def _clip(text: str, used: int) -> tuple[str, int]:
    """``text`` cut so that it and the ``used`` characters before it stay within the cap."""
    room = _PROMPT_CHARS - used
    if len(text) <= room:
        return text, used + len(text)
    return text[: max(room, 0)] + "…", _PROMPT_CHARS


class WorkerSupervisor:
    """Owns the worker's state machine, the pop loop and the horde actions; satisfies
    :class:`basalt_worker.engine.ports.SupervisorPort`."""

    def __init__(
        self,
        *,
        settings: Settings,
        bus: EventBus,
        engine: EnginePort,
        horde_facts: HordeFactsSource,
        horde: HordeClient,
        basalt: BasaltClient,
        horde_key: str | None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        maintenance_budget_s: float = 5.0,
        lock: InstanceLock | None = None,
        save_settings: Callable[[Settings], None] | None = None,
        select_launch_config: Callable[[str | None], None] | None = None,
    ) -> None:
        self._settings = settings
        self._bus = bus
        self._engine = engine
        self._horde_facts = horde_facts
        self._horde = horde
        self._basalt = basalt
        self._horde_key = horde_key
        self._clock = clock
        self._sleep = sleep
        self._maintenance_budget_s = maintenance_budget_s
        self._lock = lock
        self._save_settings = save_settings
        self._select_launch_config = select_launch_config
        self._state = "unconfigured" if not horde_key else "stopped"
        self.card: ModelCard | None = None  # the current card; None before the first rebuild
        self.pop_body: dict[str, Any] = {}  # the body the next pop sends; {} while not ready
        self.stats = SessionStats.start(clock())
        self.worker_id: str | None = None  # the horde's id; None until the horde knows it
        self._skipped: dict[str, int] = {}
        self._adv: Advertisement | None = None
        self._signature: tuple[Any, ...] | None = None
        self._card_key: tuple[Any, ...] | None = None  # the last published (signature, ready, reason)
        self._pool: Pool | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._online_since: float | None = None
        self._last_job_at: float | None = None
        self._backoff_until = 0.0
        self._backoff_delay = 0.0
        self._idle_alerted = False
        self._fault_guard_fired = False
        self._vision_alerted = False
        self._resume_when_ready = False
        self._exiting = False
        self._exit_event = asyncio.Event()
        self._show_prompts = settings.ui.show_prompts
        self._prompts: dict[str, dict[str, Any]] = {}  # job id -> what it was given; only while prompts are shown
        self._background: set[asyncio.Task[None]] = set()  # keeps short-lived tasks alive until they are done
        bus.subscribe(self._on_bus_event)

    def _spawn(self, coro: Awaitable[None]) -> None:
        """Run ``coro`` in the background and keep a reference to it until it is done."""
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # -- Inspector surface (the interface reads these) -------------------------------------------

    @property
    def state(self) -> str:
        """One of :data:`basalt_worker.engine.ports.WORKER_STATES`."""
        return self._state

    @property
    def ready(self) -> bool:
        """True when a pop may be sent right now: online and the advertisement ready."""
        return self._state == "online" and self._adv is not None and self._adv.ready

    @property
    def exiting(self) -> bool:
        """Whether exit has been requested and no further start/configuration is allowed."""
        return self._exiting

    @property
    def not_ready_reason(self) -> str:
        """Why the worker is not ready to pop; empty when it is."""
        if self.ready:
            return ""
        if self._state != "online" or self._adv is None:
            return f"worker is {self._state}"
        return self._adv.reason

    @property
    def skipped(self) -> dict[str, int]:
        """This session's cumulative skip counters."""
        return dict(self._skipped)

    @property
    def running_jobs(self) -> int:
        """Runner tasks alive right now."""
        return self._pool.busy if self._pool is not None else 0

    # -- SupervisorPort: the worker's own actions -------------------------------------------------

    async def start_worker(self) -> None:
        """Bring the pop loop up: clears a stale maintenance flag first. A no-op while running.

        Raises :class:`WorkerRefused` when there is no key, another instance owns the lock, the
        app is exiting, or the advertisement is not ready; a horde refusal of the start itself
        (the look-up or the maintenance clear) propagates as :class:`HordeError`.
        """
        if self._state in ("online", "starting"):
            return
        if not self._horde_key:
            raise WorkerRefused("no horde API key is set; add one to secrets.toml or the environment")
        if self._lock is None:
            raise WorkerRefused("another instance owns this worker; only one instance may poll")
        if self._exiting:
            raise WorkerRefused("the worker is exiting")
        await self._refresh_advertisement()
        if self._adv is None or not self._adv.ready:
            if self._engine.managed and self._engine.state in ("down", "starting", "loading"):
                if self._resume_when_ready:
                    return
                if self._engine.state == "down":
                    try:
                        await self._engine.action("launch")
                    except EngineError as exc:
                        raise WorkerRefused(str(exc)) from exc
                self._resume_when_ready = True
                await self._set(
                    "stopped", "Engine is loading, horde worker will be launched once the engine is available"
                )
                self._take_resume_task()
                return
            reason = self._adv.reason if self._adv is not None else self.not_ready_reason
            raise WorkerRefused(f"cannot start: {reason}")
        await self._set("starting", "bringing the pop loop up")
        try:
            proceed = await self._clear_stale_maintenance()
        except HordeError as exc:
            await self._set("stopped", f"the horde refused the start ({exc.status} {exc.rc})")
            raise
        if not proceed:
            return
        self._resume_when_ready = False  # a start that went ahead ends any armed one
        pool = Pool(
            run_job=self._run_job,
            threads=lambda: int(self.card.get("threads") or 1) if self.card is not None else 1,
            interval=self._settings.horde.poll_interval_s,
            clock=self._clock,
            sleep=self._sleep,
        )
        pool.set_error_handler(self._on_pool_error)
        self._pool = pool
        self._online_since = self._clock()
        self._last_job_at = None
        loop_task = pool.start(self._pop)
        loop_task.add_done_callback(self._on_loop_done)
        self._loop_task = loop_task
        await self._set("online", f"popping as {self._settings.worker.name}")

    async def start_when_ready(self) -> bool:
        """Start the worker as soon as it can run — what the program does at launch.

        Brings the pop loop up at once when everything is ready. Otherwise the start stays
        armed: it goes ahead on the engine event that finds the engine ready, and — when the
        horde did not answer — on the horde poll that finds it answering again. An explicit
        stop (:meth:`stop_worker`) disarms it.

        Returns:
            True when the worker is running or its start is armed; False when there is nothing
            to arm — no key, another instance owns the worker, or the worker is exiting — in
            which case nothing was changed.
        """
        if not self._horde_key or self._lock is None or self._exiting:
            return False
        if self._state in ("online", "starting"):
            return True
        try:
            await self.start_worker()
        except HordeError as exc:
            await self._postpone_start(f"the horde refused the start ({exc.status} {exc.rc})")
        except WorkerRefused as exc:
            await self._postpone_start(exc.reason)
        return True

    async def stop_worker(
        self,
        *,
        maintenance: bool | None = None,
        message: str | None = None,
        drain_timeout: float | None = None,
    ) -> None:
        """Stop popping, drain the running jobs, then put the worker into maintenance when asked.

        ``maintenance`` None means the setting ``worker.maintenance_on_stop``; ``message`` None
        means ``worker.maintenance_message``; ``drain_timeout`` None means
        ``worker.stop_drain_timeout_s``. Safe and idempotent in every state.
        """
        if self._state == "unconfigured":
            return
        self._resume_when_ready = False
        want_maintenance = self._settings.worker.maintenance_on_stop if maintenance is None else maintenance
        msg = self._settings.worker.maintenance_message if message is None else message
        timeout = self._settings.worker.stop_drain_timeout_s if drain_timeout is None else drain_timeout
        pool = self._pool
        if pool is not None:
            if pool.busy > 0:
                await self._set("draining", "waiting for the running jobs")
            pool.request_stop()
            await pool.drain(timeout)
            if pool.busy > 0:  # what remains is cancelled; each cancelled runner faults its job itself
                await pool.cancel_all()
            self._pool = None
            self._loop_task = None
        if want_maintenance:
            await self._put_maintenance(True, msg)
            await self._set("maintenance", msg)
        else:
            await self._set("stopped", "")

    async def set_maintenance(self, on: bool, message: str = "") -> None:
        """Maintenance on: stop with that message. Off: clear the flag and return to ``stopped``."""
        if on:
            await self.stop_worker(maintenance=True, message=message or self._settings.worker.maintenance_message)
            return
        await self._put_maintenance(False, message)
        if self._state == "maintenance":
            await self._set("stopped", "maintenance cleared")

    async def set_show_prompts(self, on: bool) -> None:
        """Keep what this session's jobs are given in memory, or forget it (the interface's privacy toggle).

        Off — the default — keeps nothing and forgets what it kept at once.
        """
        self._show_prompts = bool(on)
        if not self._show_prompts:
            self._prompts.clear()

    async def job_payload(self, job_id: str) -> dict[str, Any] | None:
        """What job ``job_id`` was given; ``None`` unless prompts are shown and the job is remembered."""
        if not self._show_prompts:
            return None
        kept = self._prompts.get(job_id)
        return dict(kept) if kept is not None else None

    def _remember(self, job: dict[str, Any]) -> None:
        """Keep one job's text, newest last, at most :data:`_PROMPT_HISTORY` jobs."""
        job_id = str(job.get("id"))
        self._prompts[job_id] = _given_text(job)
        while len(self._prompts) > _PROMPT_HISTORY:
            del self._prompts[next(iter(self._prompts))]

    async def update_worker_info(
        self, *, info: str | None = None, name: str | None = None, team: str | None = None
    ) -> None:
        """Edit the horde's worker record; a rename also becomes the configured worker name.

        A horde refusal propagates as :class:`HordeError` (a taken name, for example) and
        changes nothing.
        """
        if info is None and name is None and team is None:
            raise WorkerRefused("nothing to update")
        worker_id = await self._require_worker_id()
        await self._horde.worker_modify(worker_id, info=info, name=name, team=team)
        if name is not None:
            worker = self._settings.worker.model_copy(update={"name": name})
            self._settings = self._settings.model_copy(update={"worker": worker})
            if self._save_settings is not None:
                self._save_settings(self._settings)
        changed = ", ".join(field for field, value in (("info", info), ("name", name), ("team", team)) if value)
        await self._bus.publish(LogEvent(level="info", message=f"worker record updated ({changed})"))
        await self._refresh_advertisement()

    async def delete_worker(self, *, confirm_name: str) -> None:
        """Stop, then delete the worker and its statistics; ``confirm_name`` must be the exact name."""
        if confirm_name != self._settings.worker.name:
            raise WorkerRefused("type the worker's exact name to delete it")
        await self.stop_worker(maintenance=False)
        worker_id = await self._require_worker_id()
        await self._horde.worker_delete(worker_id)
        self.worker_id = None
        await self._bus.publish(LogEvent(level="info", message=f"worker {confirm_name} deleted"))
        await self._set("stopped", "")

    async def reload_settings(self, settings: Settings) -> None:
        """Apply new settings: overrides rebuild the card at once; intervals apply at the next start."""
        try:
            adapter_set(settings)
        except ValueError as exc:
            raise WorkerRefused(f"adapters: {exc}") from exc
        renamed = settings.worker.name != self._settings.worker.name
        if renamed and self._horde_key:
            record = await self._lookup_record()
            if record is not None:
                await self._horde.worker_modify(str(record.get("id")), name=settings.worker.name)
                self.worker_id = str(record.get("id"))
            # without a record the horde learns the worker under its new name on the first pop
        self._settings = settings
        if self._select_launch_config is not None:
            self._select_launch_config(settings.engine.active_config)
        await self.set_show_prompts(settings.ui.show_prompts)  # a save re-syncs the session with the setting
        await self._refresh_advertisement()
        await self._bus.publish(
            LogEvent(level="info", message="settings reloaded; the poll and monitor intervals apply at the next start")
        )

    async def engine_action(self, action: str, payload: Any = None) -> dict[str, Any]:
        """Run one of :data:`basalt_worker.engine.ports.ENGINE_ACTIONS`; a managed restart or stop
        pauses the worker around it (drained, the horde not flagged) and a restart resumes the
        worker once the engine reports ready again. An engine refusal raises
        :class:`basalt_worker.engine.ports.EngineError`."""
        coordinated = action in ("restart", "stop") and self._engine.managed and self._state in ("online", "starting")
        if coordinated:
            await self.stop_worker(maintenance=False)
        if coordinated and action == "restart":
            try:
                return await self._engine.action(action, payload)
            finally:
                self._resume_when_ready = True
                self._take_resume_task()
        return await self._engine.action(action, payload)

    async def request_exit(self) -> None:
        """Ask :meth:`run` to shut everything down and return; never raises."""
        self._exiting = True
        self._exit_event.set()

    async def install_horde_key(self, api_key: str) -> None:
        """Enable a newly configured worker and honor the armed launch policy."""
        self._horde_key = api_key
        if self._state == "unconfigured":
            await self._set("stopped", "horde credentials installed")
            self._take_resume_task()

    async def run(self, *, start_when_ready: bool = False) -> None:
        """Run the worker until :meth:`request_exit`, then shut it down.

        The engine watch and the horde monitors are run by whoever composes the runtime; the
        worker only needs their ports. ``start_when_ready`` is what the program asks at
        launch: the worker then starts by itself (:meth:`start_when_ready`).
        """
        await self._set(self._state, "")
        await self._refresh_advertisement()
        if start_when_ready:
            await self.start_when_ready()
        await self._exit_event.wait()
        await self._shutdown()

    # -- The pop loop and the job runner (given to the Pool) --------------------------------------

    async def _pop(self) -> dict[str, Any] | None:
        """The pool's popper: one horde pop, or None when there is nothing to ask for."""
        if self._state != "online":
            return None
        if self._clock() < self._backoff_until:
            return None
        await self._refresh_advertisement()
        if not self.ready or not self.pop_body:  # never pop a preview body
            return None
        try:
            result = await self._horde.pop(self.pop_body)
        except HordeError as exc:
            await self._on_pop_error(exc)
            return None
        self._backoff_delay = 0.0  # a success resets the back-off
        if result.skipped or result.messages:
            for reason, count in result.skipped.items():
                self._skipped[reason] = self._skipped.get(reason, 0) + int(count)
            await self._bus.publish(
                JobEvent(kind="skipped", skipped=dict(self._skipped), messages=list(result.messages))
            )
        await self._check_idle()
        return result.job

    async def _run_job(self, job: dict[str, Any]) -> None:
        """The pool's runner: build the job context, hand the job to its runner, refresh the card.

        The deadline uses the injected (monotonic) clock: ``ttl - 15`` for a normal job with a
        positive ``ttl`` (else 150 - 15), ``owner_cap - 10`` for a streaming chat job, never
        below 5 s. The runner itself reports the job to the horde and publishes its terminal
        :class:`JobEvent`; a raised exception surfaces through the pool's error handler.
        """
        now = self._clock()
        self._last_job_at = now
        self._idle_alerted = False
        payload = job.get("payload") or {}
        trusted = self._horde_facts.facts.owner_trusted is True
        chat = bool(job.get("chat"))
        ttl = job.get("ttl")
        budget = (
            float(ttl) if isinstance(ttl, int | float) and not isinstance(ttl, bool) and ttl > 0 else _DEFAULT_TTL_S
        )
        if chat and payload.get("stream_progress"):
            cap = _STREAMING_CHAT_TRUSTED_S if trusted else _STREAMING_CHAT_UNTRUSTED_S
            deadline = now + max(_MIN_DEADLINE_S, cap - 10.0)
        else:
            deadline = now + max(_MIN_DEADLINE_S, budget - _SUBMIT_MARGIN_S)
        model = str(job.get("model") or "")
        if self.card is not None and self.card.engine_model_id:
            engine_model = self.card.engine_model_id
        elif self._engine.facts.model_id:
            engine_model = self._engine.facts.model_id
        else:
            engine_model = model
        if self._show_prompts:
            self._remember(job)
        ctx = JobContext(
            job_id=str(job.get("id")),
            kind="chat" if chat else "prompt",
            model=model,
            engine_model=engine_model,
            pop=dict(job),
            deadline=deadline,
            settings=self._settings,
            horde=self._horde,
            basalt=self._basalt,
            bus=self._bus,
            trusted_owner=trusted,
        )
        try:
            if chat:
                await run_chat_job(ctx)
            else:
                await run_prompt_job(ctx)
        finally:
            await self._refresh_advertisement()  # a sampler refusal may have flipped more_samplers

    # -- Pop failures ------------------------------------------------------------------------------

    async def _on_pop_error(self, exc: HordeError) -> None:
        """Classify one failed pop: back-off for transient failures, a state and an alert otherwise."""
        if exc.status == 503 and exc.rc == "WorkerMaintenance":
            await self._set("maintenance", exc.message)
            self._stop_pool()
            return
        if exc.status == 503 and exc.rc == "WorkerFlaggedMaintenance":
            await self._set("blocked", exc.message)
            await self._bus.publish(
                AlertEvent(
                    level="warning",
                    title="Put into maintenance by the horde moderators",
                    body=exc.message,
                    key="worker-flagged",
                )
            )
            self._stop_pool()
            return
        if exc.status == 401 or exc.rc == "InvalidAPIKey":
            await self._set("error", exc.message)
            await self._bus.publish(
                AlertEvent(level="error", title="Horde API key rejected", body=exc.message, key="horde-key")
            )
            self._stop_pool()
            return
        if exc.status == 0 or exc.status == 429 or exc.status >= 500:
            delay = _BACKOFF_START_S if self._backoff_delay <= 0 else min(self._backoff_delay * 2, _BACKOFF_MAX_S)
            self._backoff_delay = delay
            self._backoff_until = self._clock() + delay
            await self._bus.publish(
                LogEvent(
                    level="warning",
                    message=f"pop failed (status {exc.status}, rc {exc.rc or 'unreachable'}); backing off {delay:g}s",
                )
            )
            return
        await self._set("error", exc.message)
        await self._bus.publish(
            AlertEvent(
                level="error",
                title="Pop refused",
                body=f"status {exc.status}, rc {exc.rc}: {exc.message}",
                key="pop-refused",
            )
        )
        self._stop_pool()

    def _stop_pool(self) -> None:
        """Ask the pop loop to stop: running jobs finish, no new pop."""
        if self._pool is not None:
            self._pool.request_stop()

    def _on_loop_done(self, task: asyncio.Task[None]) -> None:
        """Done-callback of the pool's loop task: an unexpected end while online is an error."""
        if task.cancelled() or self._state != "online":
            return
        exc = task.exception()
        if exc is None:
            return
        self._spawn(self._pop_loop_failed(exc))

    async def _pop_loop_failed(self, exc: BaseException) -> None:
        """Move to ``error`` with the exception's type name (never its message) and alert."""
        detail = type(exc).__name__
        if self._state != "online":
            return
        await self._set("error", detail)
        await self._bus.publish(
            AlertEvent(level="error", title="The pop loop stopped unexpectedly", body=detail, key="pop-loop")
        )

    def _on_pool_error(self, exc: BaseException) -> None:
        """The pool's error handler: log the type name (plus status/rc where they exist)."""
        detail = type(exc).__name__
        if isinstance(exc, HordeError):
            detail = f"{detail} (status {exc.status}, rc {exc.rc})"
        elif isinstance(exc, BasaltError):
            detail = f"{detail} (status {exc.status}, kind {exc.kind})"
        self._spawn(self._bus.publish(LogEvent(level="error", message=detail)))

    # -- Idle alert --------------------------------------------------------------------------------

    async def _check_idle(self) -> None:
        """One warning when online for ten minutes of clock without a single job; reset by the next."""
        if self._state != "online" or self._idle_alerted:
            return
        anchor = self._last_job_at if self._last_job_at is not None else self._online_since
        if anchor is None or self._clock() - anchor < _IDLE_ALERT_S:
            return
        self._idle_alerted = True
        top = sorted(self._skipped.items(), key=lambda item: (-item[1], item[0]))[:_IDLE_TOP_REASONS]
        reasons = ", ".join(f"{name}={count}" for name, count in top) or "none recorded"
        await self._bus.publish(
            AlertEvent(
                level="warning",
                title="Online but idle for 10 minutes",
                body=f"top skipped reasons: {reasons}; compare the model name with the horde's model list",
                key="worker-idle",
            )
        )

    # -- The advertisement --------------------------------------------------------------------------

    async def _refresh_advertisement(self) -> None:
        """Rebuild the card when an input changed and republish the card event when anything moved.

        Cheap by design: equal inputs give an equal :func:`signature`, so nothing is derived and
        nothing published. The runners' ``CAPABILITIES`` are replaced (never mutated) with the
        derived ones, so a sampler refusal the runner recorded stays recorded here.
        """
        resolved = known_more_samplers(self._engine.facts, capabilities.CAPABILITIES.more_samplers)
        sig = signature(
            self._engine.facts, self._horde_facts.facts, self._settings, self._engine.vision_probe, resolved
        )
        if sig != self._signature:
            self._signature = sig
            adv = derive(
                self._engine.facts,
                self._horde_facts.facts,
                self._settings,
                self._engine.vision_probe,
                engine_state=self._engine.state,
                more_samplers=resolved,
            )
            self._adv = adv
            self.card = adv.card
            self.pop_body = adv.pop_body if adv.ready else {}
            capabilities.CAPABILITIES = adv.capabilities
        if self._adv is None:
            return
        ready = self._state == "online" and self._adv.ready
        reason = self._adv.reason if self._state == "online" else f"worker is {self._state}"
        key = (sig, ready, reason)
        if key != self._card_key:
            self._card_key = key
            await self._bus.publish(CardEvent(card=self.card, pop_body=self._adv.pop_body, ready=ready, reason=reason))

    # -- The bus handler ----------------------------------------------------------------------------

    async def _on_bus_event(self, event: Event) -> None:
        """Fold terminal jobs into the statistics, keep the card fresh, guard faults and vision.

        Only cheap work runs inline; anything that can take time (a stop, a start) is scheduled.
        """
        if isinstance(event, JobEvent):
            await self._on_job_event(event)
        elif isinstance(event, EngineEvent):
            await self._refresh_advertisement()
            await self._check_vision_alert()
            self._take_resume_task()
        elif isinstance(event, HordeEvent) and event.kind in ("worker", "account"):
            await self._refresh_advertisement()
            self._take_resume_task()  # the horde answered: a start it had postponed may go ahead

    async def _on_job_event(self, event: JobEvent) -> None:
        """Fold one terminal job into ``stats``, publish the snapshot and run the fault guard."""
        if event.kind not in _TERMINAL_JOB_KINDS or event.outcome is None:
            return
        now = self._clock()
        record = self.stats.fold(event, now)
        if record is None:
            return
        await self._bus.publish(StatsEvent(snapshot=self.stats.to_snapshot(now)))
        if record.kudos is not None:
            await self._bus.publish(
                LogEvent(
                    level="info",
                    message=(
                        f"Job {event.job_id}: {record.kudos:.1f} kudos · total {self.stats.kudos_total:.1f}"
                        f" · {self.stats.kudos_per_job():.1f} kudos/job · {self.stats.kudos_per_hour(now):.1f} kudos/hr"
                    ),
                )
            )
        if event.kind == "submitted":
            self._fault_guard_fired = False  # the episode ends with the next submitted job
        if self._fault_guard_fired or not should_alert_faults(self.stats):
            return
        self._fault_guard_fired = True
        await self._bus.publish(
            AlertEvent(
                level="warning",
                title="Fault guard",
                body="More than half of the last 20 jobs faulted.",
                key="fault-guard",
            )
        )
        if self._settings.worker.fault_guard_auto_pause and self._state == "online":
            self._spawn(self.stop_worker(maintenance=True, message="Paused by the fault guard"))

    async def _check_vision_alert(self) -> None:
        """One warning per episode while the engine reports image input but the probe refused it."""
        image_input = "image" in self._engine.facts.input_modalities
        probe_refused = self._engine.vision_probe is False
        if image_input and probe_refused:
            if self._vision_alerted:
                return
            self._vision_alerted = True
            await self._bus.publish(
                AlertEvent(
                    level="warning",
                    title="Vision probe refused",
                    body="the engine advertises image input but the probe refused it; vision is not advertised",
                    key="vision-probe",
                )
            )
        else:
            self._vision_alerted = False

    def _take_resume_task(self) -> None:
        """Resume after a coordinated restart once the engine is ready and the worker is stopped.

        The engine's state is read live: its process actions refresh the facts before they
        return, so a "ready" read here never belongs to the engine that was just stopped.
        """
        if self._resume_when_ready and self._state == "stopped" and self._engine.state == "ready":
            self._resume_when_ready = False
            self._spawn(self._resume_start())

    async def _resume_start(self) -> None:
        """Start the worker once an armed start is due; a refusal is logged, never raised.

        A refusal that can pass — the advertisement is not ready at this moment, or the horde
        did not answer — leaves the start armed for the next engine event or horde poll: a
        launch while the engine still loads or the horde is down must not stay stopped
        unnoticed. Only an exit ends it.
        """
        try:
            await self.start_worker()
        except HordeError as exc:
            await self._postpone_start(f"the horde refused the start ({exc.status} {exc.rc})")
        except WorkerRefused as exc:
            if not self._exiting:
                await self._postpone_start(exc.reason)

    async def _postpone_start(self, reason: str) -> None:
        """Keep an armed start armed and say on the worker why it did not go ahead yet."""
        self._resume_when_ready = True
        await self._set(self._state, f"waiting to start by itself: {reason}")

    # -- State changes ---------------------------------------------------------------------------------

    async def _set(self, state: str, detail: str = "") -> None:
        """Store the state, publish the WorkerEvent and the readable log line, refresh the card."""
        previous = self._state
        self._state = state
        await self._bus.publish(WorkerEvent(state=state, detail=detail))
        if state != previous or detail:
            level = "warning" if state in ("blocked", "error") else "info"
            await self._bus.publish(
                LogEvent(level=level, message=f"worker {state}" + (f": {detail}" if detail else ""))
            )
        await self._refresh_advertisement()

    # -- Horde record helpers --------------------------------------------------------------------------

    async def _lookup_record(self) -> dict[str, Any] | None:
        """The horde's record of this worker, looked up by name; None when the horde has none yet.

        A 404 is that "none yet": the horde creates the worker under its name on the first pop.
        Any other horde refusal propagates.
        """
        try:
            return await self._horde.worker_get(self._settings.worker.name, by_name=True)
        except HordeError as exc:
            if exc.status == 404:
                return None
            raise

    async def _clear_stale_maintenance(self) -> bool:
        """Look the worker up by name and clear a stale maintenance flag before starting.

        False means "do not start": the horde's moderators have flagged the worker. Without a
        horde record there is nothing to clear; any other horde refusal propagates.
        """
        record = await self._lookup_record()
        if record is None:
            return True  # the horde has no record yet
        self.worker_id = str(record.get("id"))
        if record.get("flagged"):
            body = str(record.get("maintenance_msg") or record.get("info") or "no message from the moderators")
            await self._set("blocked", body)
            await self._bus.publish(
                AlertEvent(
                    level="warning",
                    title="Put into maintenance by the horde moderators",
                    body=body,
                    key="worker-flagged",
                )
            )
            return False
        if record.get("maintenance_mode"):
            await self._horde.worker_modify(self.worker_id, maintenance=False)
            await self._bus.publish(LogEvent(level="info", message="cleared the horde's stale maintenance flag"))
        return True

    async def _require_worker_id(self) -> str:
        """The horde's id for this worker, looking the record up once by name; refuses without one."""
        if self.worker_id is not None:
            return self.worker_id
        record = await self._lookup_record()
        found = None if record is None else record.get("id")
        if not found:
            raise WorkerRefused("the worker has no horde record yet: start it once so the horde knows it")
        self.worker_id = str(found)
        return self.worker_id

    async def _put_maintenance(self, on: bool, message: str) -> None:
        """Tell the horde the worker's maintenance flag; never raises, alerts when it cannot."""
        if not self._horde_key:
            return
        worker_id = self.worker_id
        if worker_id is None:
            try:
                record = await self._lookup_record()
            except HordeError as exc:
                await self._bus.publish(
                    LogEvent(
                        level="warning",
                        message=f"could not look the worker up ({exc.status} {exc.rc}); maintenance not sent",
                    )
                )
                return
            found = None if record is None else record.get("id")
            if not found:
                await self._bus.publish(
                    LogEvent(level="info", message="the horde has no record of this worker; maintenance not sent")
                )
                return
            self.worker_id = worker_id = str(found)
        reason = "-"
        try:
            await asyncio.wait_for(
                self._horde.worker_modify(
                    worker_id, maintenance=on, maintenance_msg=message if on and message else None
                ),
                timeout=self._maintenance_budget_s,
            )
        except HordeError as exc:
            reason = f"{exc.status} {exc.rc}"
        except TimeoutError:
            reason = "- timeout"
        except OSError as exc:
            reason = f"- {type(exc).__name__}"
        else:
            return
        await self._bus.publish(
            AlertEvent(
                level="warning",
                title="Could not tell the horde",
                body=f"maintenance={on} failed ({reason}); the worker may look online for up to 5 minutes.",
                key="maintenance-put",
            )
        )

    # -- Exit --------------------------------------------------------------------------------------------

    async def _shutdown(self) -> None:
        """The exit path: stop (settings' defaults, exit drain timeout), drop leftovers, release, log.

        Each step is guarded; this never raises.
        """
        with suppress(Exception):
            if self._horde_key:
                await self.stop_worker(maintenance=None, drain_timeout=self._settings.worker.exit_drain_timeout_s)
        with suppress(Exception, asyncio.CancelledError):
            loop_task = self._loop_task
            if loop_task is not None and not loop_task.done():
                loop_task.cancel()
                await loop_task
        with suppress(Exception):
            if self._lock is not None:
                self._lock.release()
        self._prompts.clear()  # nothing of the jobs' text outlives the session
        with suppress(Exception):
            await self._bus.publish(LogEvent(level="info", message="worker stopped"))
