"""Per-job context and result types (frozen contract, plan §3.5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from basalt_worker.core.faults import FaultReason

if TYPE_CHECKING:
    from basalt_worker.adapters.basalt_client import BasaltClient
    from basalt_worker.adapters.horde_client import HordeClient
    from basalt_worker.config.settings import Settings
    from basalt_worker.engine.bus import EventBus


@dataclass(slots=True)
class JobContext:
    job_id: str
    kind: Literal["chat", "prompt"]
    model: str  # the horde model name (as advertised)
    engine_model: str  # the model id the engine serves
    pop: dict[str, Any]  # the raw pop response
    deadline: float  # time.monotonic() cut-off
    settings: Settings
    horde: HordeClient
    basalt: BasaltClient
    bus: EventBus
    trusted_owner: bool = False


@dataclass(slots=True)
class Outcome:
    state: Literal["submitted", "faulted", "cancelled", "abandoned"]
    submit_body: dict[str, Any] | None = None
    fault_reason: FaultReason | None = None
    reward: float | None = None
    detail: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)
    prep: dict[str, Any] = field(default_factory=dict)
    duration_s: float = 0.0
    progress_posts: int = 0
