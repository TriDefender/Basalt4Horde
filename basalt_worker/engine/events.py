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
