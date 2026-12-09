"""The runtime seam (``engine/ports.py``) and the two events it rides on, pinned for its three builders."""

from __future__ import annotations

import time
from typing import Any

import pytest

from basalt_worker.core.model_card import EngineFacts, HordeFacts, ModelCard
from basalt_worker.engine import ports
from basalt_worker.engine.events import CardEvent, LogEvent, WorkerEvent
from basalt_worker.engine.ports import (
    ENGINE_ACTIONS,
    WORKER_STATES,
    EngineError,
    EnginePort,
    HordeFactsSource,
    SupervisorPort,
    WorkerRefused,
)


class StubEngine:
    """The least an engine side must offer to satisfy ``EnginePort``."""

    def __init__(self) -> None:
        self.facts = EngineFacts()

    @property
    def state(self) -> str:
        return "ready"

    @property
    def vision_probe(self) -> bool | None:
        return None

    @property
    def managed(self) -> bool:
        return False

    async def action(self, action: str, payload: Any = None) -> dict[str, Any]:
        return {"status": "ok"}


class StubHordeFacts:
    """The least a horde-facts source must offer to satisfy ``HordeFactsSource``."""

    def __init__(self) -> None:
        self.facts = HordeFacts()


def test_worker_states_and_engine_actions_are_the_planned_vocabularies() -> None:
    assert WORKER_STATES == (
        "unconfigured",
        "stopped",
        "starting",
        "online",
        "draining",
        "maintenance",
        "blocked",
        "error",
    )
    assert ENGINE_ACTIONS == ("launch", "stop", "restart", "switch_model", "load", "unload", "sleep", "wake")
    assert len(set(WORKER_STATES)) == len(WORKER_STATES)  # a state is named once


def test_the_engine_seam_is_satisfied_by_a_stub_and_nothing_less() -> None:
    assert isinstance(StubEngine(), EnginePort)
    without_action = type(
        "WithoutAction", (), {name: member for name, member in vars(StubEngine).items() if name != "action"}
    )
    assert not isinstance(without_action(), EnginePort)


def test_the_horde_facts_seam_is_satisfied_by_a_stub() -> None:
    assert isinstance(StubHordeFacts(), HordeFactsSource)
    assert not isinstance(object(), HordeFactsSource)


def test_every_supervisor_port_member_is_a_distinct_name() -> None:
    """The seam's exact membership.

    Changed once, on purpose, at the interface gate: ``set_show_prompts`` and ``job_payload``
    carry the plan's privacy feature (a job's text, shown only while prompt visibility is on).
    Any other change to this list is a change to a frozen file and must be reported, not made.
    """
    members = [name for name in vars(SupervisorPort) if not name.startswith("_")]
    assert sorted(members) == [
        "delete_worker",
        "engine_action",
        "job_payload",
        "reload_settings",
        "request_exit",
        "run",
        "set_maintenance",
        "set_show_prompts",
        "start_worker",
        "state",
        "stop_worker",
        "update_worker_info",
    ]


def test_refusals_carry_their_reason_as_given() -> None:
    assert WorkerRefused("engine is down").reason == "engine is down"
    assert str(WorkerRefused("engine is down")) == "engine is down"
    error = EngineError("sleep", "the engine answered 501 unsupported")
    assert (error.action, error.message) == ("sleep", "the engine answered 501 unsupported")
    assert str(error) == "sleep: the engine answered 501 unsupported"
    assert issubclass(WorkerRefused, Exception) and issubclass(EngineError, Exception)
    assert ports.WorkerRefused is WorkerRefused  # one definition, importable from either place


def test_worker_and_card_events_default_to_nothing_known() -> None:
    worker = WorkerEvent()
    assert worker.state == "unconfigured" and worker.detail == ""
    assert worker.ts <= time.monotonic()
    card = CardEvent()
    assert card.card is None and card.pop_body == {} and card.ready is False and card.reason == ""
    a_card = ModelCard(fields={})
    full = CardEvent(card=a_card, pop_body={"name": "w"}, ready=True, reason="engine is down")
    assert full.card is a_card and full.pop_body == {"name": "w"} and full.ready is True
    assert full.reason == "engine is down"


def test_the_two_new_events_are_events_with_their_own_defaults() -> None:
    assert WorkerEvent.__dataclass_fields__["state"].default == "unconfigured"
    assert CardEvent.__dataclass_fields__["ready"].default is False
    assert LogEvent().message == ""  # the frozen events before them are untouched


def test_worker_event_states_match_the_port_vocabulary() -> None:
    assert "unconfigured" in WORKER_STATES
    with pytest.raises(TypeError):
        WorkerEvent(state="unconfigured", unexpected=1)  # slots dataclasses refuse unknown fields
