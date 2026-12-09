"""Seams between the runtime's parts (frozen contract, plan §3.5).

``supervisor.py`` (the worker) talks to the engine side and to the horde monitors only
through the protocols here, so each part is built and tested against simple stubs and the
three are composed at the end. The interface calls the worker through :class:`SupervisorPort`.
Vocabularies, exception types and Protocols only; no behaviour, no I/O.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from basalt_worker.core.model_card import EngineFacts, HordeFacts

if TYPE_CHECKING:
    from basalt_worker.config.settings import Settings

#: Every state the worker can be in (plan §3.5); ``WorkerEvent.state`` is one of these.
WORKER_STATES = (
    "unconfigured",  # no API key: nothing is popped, no horde monitor runs
    "stopped",  # idle, not popping
    "starting",  # maintenance cleared, the pop loop is being brought up
    "online",  # the pop loop runs (a pop is sent only while the engine and the card are ready)
    "draining",  # popping stopped, running jobs are allowed to finish
    "maintenance",  # the horde holds this worker in maintenance; Start clears it
    "blocked",  # the horde's moderators put the worker into maintenance
    "error",  # a refused key or a refused pop; the alert says which
)

#: Engine actions; the interface's ``EngineAction`` message carries the same names.
ENGINE_ACTIONS = ("launch", "stop", "restart", "switch_model", "load", "unload", "sleep", "wake")


class WorkerRefused(Exception):
    """The worker could not do what was asked; ``reason`` is shown to the user as is."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EngineError(Exception):
    """An engine action was refused or failed; both parts are shown to the user as is."""

    def __init__(self, action: str, message: str) -> None:
        super().__init__(f"{action}: {message}")
        self.action = action
        self.message = message


@runtime_checkable
class EnginePort(Protocol):
    """The engine side as the worker sees it (``engine_supervisor.py``; a stub in the worker's tests)."""

    @property
    def state(self) -> str:
        """One of ``adapters.engine_facts.ENGINE_STATES``."""
        ...

    @property
    def facts(self) -> EngineFacts:
        """The latest gathered facts; the default facts before the first gather."""
        ...

    @property
    def vision_probe(self) -> bool | None:
        """The loaded model's vision-probe verdict (True / False / not known)."""
        ...

    @property
    def managed(self) -> bool:
        """True when the bridge owns the engine process."""
        ...

    async def action(self, action: str, payload: Any = None) -> dict[str, Any]:
        """Run one of :data:`ENGINE_ACTIONS`; raises :class:`EngineError` when refused or failed."""
        ...


@runtime_checkable
class HordeFactsSource(Protocol):
    """The horde monitors as the worker sees them (``monitors.py``; a stub in the worker's tests)."""

    @property
    def facts(self) -> HordeFacts:
        """The latest horde facts; the default facts before the first poll."""
        ...


@runtime_checkable
class SupervisorPort(Protocol):
    """What the interface may ask of the runtime (``supervisor.py``'s ``WorkerSupervisor``).

    Every method is safe to call in any state. Local refusals raise :class:`WorkerRefused`,
    engine ones :class:`EngineError`; a horde refusal propagates as ``HordeError`` so the
    interface can show its status and return code.
    """

    @property
    def state(self) -> str:
        """One of :data:`WORKER_STATES`."""
        ...

    async def start_worker(self) -> None:
        """Bring the pop loop up: clears a stale maintenance flag first. A no-op while running."""
        ...

    async def stop_worker(self, *, maintenance: bool | None = None, message: str | None = None) -> None:
        """Stop popping, drain the running jobs, then put the worker into maintenance when asked.

        ``maintenance`` None means the setting ``worker.maintenance_on_stop``; ``message`` None
        means ``worker.maintenance_message``. A no-op while stopped.
        """
        ...

    async def set_maintenance(self, on: bool, message: str = "") -> None:
        """Maintenance on: stop with that message. Off: clear the flag and return to ``stopped``."""
        ...

    async def update_worker_info(
        self, *, info: str | None = None, name: str | None = None, team: str | None = None
    ) -> None:
        """Edit the horde's worker record; a rename also becomes the configured worker name."""
        ...

    async def delete_worker(self, *, confirm_name: str) -> None:
        """Stop, then delete the worker and its statistics; ``confirm_name`` must be the exact name."""
        ...

    async def reload_settings(self, settings: Settings) -> None:
        """Apply new settings: overrides rebuild the card at once; intervals apply at the next start."""
        ...

    async def set_show_prompts(self, on: bool) -> None:
        """Keep what this session's jobs were given in memory for the interface, or forget it.

        Off — the default — keeps nothing and forgets what it kept. It is the interface's
        privacy toggle; nothing of it ever reaches an event or the log.
        """
        ...

    async def job_payload(self, job_id: str) -> dict[str, Any] | None:
        """What job ``job_id`` was given: ``{"kind": "prompt", "prompt"}`` or ``{"kind": "chat", "messages"}``.

        Only while prompts are shown and only for a job of this session that is still
        remembered; ``None`` otherwise.
        """
        ...

    async def engine_action(self, action: str, payload: Any = None) -> dict[str, Any]:
        """Run one of :data:`ENGINE_ACTIONS`; a managed restart pauses the worker around it."""
        ...

    async def request_exit(self) -> None:
        """Ask :meth:`run` to shut everything down and return; never raises."""
        ...

    async def run(self) -> None:
        """Run the worker until :meth:`request_exit`, then shut it down.

        The engine watch and the horde monitors are run by whoever composes the runtime;
        the worker only needs their ports.
        """
        ...
