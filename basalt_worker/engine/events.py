"""Runtime event types (frozen contract, plan §3.5). Dataclasses only; no behaviour, no I/O."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from basalt_worker.engine.jobs_types import Outcome


@dataclass(slots=True)
class Event:
    ts: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class JobEvent(Event):
    kind: str = "started"  # popped|started|progress|submitted|faulted|cancelled|abandoned|skipped
    job_id: str = ""
    job_kind: str = ""  # chat|prompt
    model: str = ""
    detail: str = ""
    kudos: float | None = None
    outcome: Outcome | None = None
    skipped: dict[str, int] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class StatsEvent(Event):
    snapshot: Any = None  # core.stats.SessionStats


@dataclass(slots=True)
class EngineEvent(Event):
    state: str = "unknown"  # unknown|unconfigured|down|starting|loading|ready|asleep|error
    facts: Any = None  # adapters.engine_facts.EngineFacts
    message: str = ""


@dataclass(slots=True)
class HordeEvent(Event):
    kind: str = ""  # worker|account|performance|modes|news|messages|error
    payload: Any = None


@dataclass(slots=True)
class AlertEvent(Event):
    level: str = "warning"  # info|warning|error
    title: str = ""
    body: str = ""
    key: str = ""


@dataclass(slots=True)
class LogEvent(Event):
    level: str = "info"  # debug|info|warning|error
    message: str = ""


@dataclass(slots=True)
class WorkerEvent(Event):
    """The worker's own state, published on every change of :data:`basalt_worker.engine.ports.WORKER_STATES`."""

    state: str = "unconfigured"  # unconfigured|stopped|starting|online|draining|maintenance|blocked|error
    detail: str = ""  # why: the maintenance message, the horde's refusal, "engine is down", ...


@dataclass(slots=True)
class CardEvent(Event):
    """The worker's advertisement as it stands right now, published on every rebuild of the model card."""

    card: Any = None  # core.model_card.ModelCard
    pop_body: dict[str, Any] = field(default_factory=dict)
    ready: bool = False  # a pop may be sent right now
    reason: str = ""  # why not, for the Dashboard ("engine is down", "no model loaded", ...)
