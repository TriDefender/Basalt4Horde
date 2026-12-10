"""Runtime refusal details and initial worker and card event values."""

from __future__ import annotations

import time

from basalt_worker.core.model_card import ModelCard
from basalt_worker.engine.events import CardEvent, WorkerEvent
from basalt_worker.engine.ports import (
    EngineError,
    WorkerRefused,
)


def test_refusals_carry_their_reason_as_given() -> None:
    assert WorkerRefused("engine is down").reason == "engine is down"
    assert str(WorkerRefused("engine is down")) == "engine is down"
    error = EngineError("sleep", "the engine answered 501 unsupported")
    assert (error.action, error.message) == ("sleep", "the engine answered 501 unsupported")
    assert str(error) == "sleep: the engine answered 501 unsupported"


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
