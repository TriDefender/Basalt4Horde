"""The pop body is assembled only from card values and carries the frozen bridge identity."""

from __future__ import annotations

from typing import Any

import pytest

from basalt_worker import constants
from basalt_worker.core.model_card import CardField, CardOverrides, EngineFacts, HordeFacts, ModelCard, build_card
from basalt_worker.core.pop import build_pop_body

READY_ENGINE: dict[str, Any] = {
    "reachable": True,
    "is_basalt": True,
    "model_id": "test-model",
    "n_ctx": 8192,
    "loaded": True,
    "concurrency": 2,
}

CHAT_BODY_KEYS = {
    "name",
    "models",
    "max_length",
    "max_context_length",
    "threads",
    "prompt_jobs",
    "priority_usernames",
    "softprompts",
    "amount",
    "bridge_agent",
    "chat_jobs",
    "chat_features",
    "chat_limits",
    "model_id",
    "image_transports",
}
PROMPT_ONLY_KEYS = CHAT_BODY_KEYS - {"chat_jobs", "chat_features", "chat_limits", "model_id", "image_transports"}


def chat_card(vision: bool = True) -> ModelCard:
    """A ready card for a loaded Basalt advertising chat jobs and, by default, vision."""
    modalities: tuple[str, ...] = ("text", "image") if vision else ("text",)
    return build_card(EngineFacts(**READY_ENGINE, input_modalities=modalities), HordeFacts(), CardOverrides())


def prompt_only_card() -> ModelCard:
    """A ready card with chat jobs disabled by the user."""
    return build_card(EngineFacts(**READY_ENGINE), HordeFacts(), CardOverrides(chat_jobs=False))


def test_pop_body_exact_keys_for_a_chat_and_prompt_card() -> None:
    body = build_pop_body(chat_card(), worker_name="worker-1")
    assert set(body) == CHAT_BODY_KEYS
    assert body["name"] == "worker-1"
    assert body["models"] == ["test-model"]
    assert body["amount"] == 1
    assert body["softprompts"] == []
    assert body["chat_jobs"] is True
    assert body["chat_features"] == list(chat_card().features())
    assert body["image_transports"] == ["url", "base64", "messages_url"]


def test_pop_body_exact_keys_for_a_prompt_only_card() -> None:
    body = build_pop_body(prompt_only_card(), worker_name="worker-1")
    assert set(body) == PROMPT_ONLY_KEYS
    assert body["prompt_jobs"] is True


def test_pop_body_omits_chat_fields_when_chat_is_disabled() -> None:
    body = build_pop_body(prompt_only_card(), worker_name="worker-1")
    for key in ("chat_jobs", "chat_features", "chat_limits", "model_id", "image_transports"):
        assert key not in body


def test_pop_body_omits_image_transports_when_vision_is_not_advertised() -> None:
    body = build_pop_body(chat_card(vision=False), worker_name="worker-1")
    assert "image_transports" not in body
    assert body["chat_jobs"] is True
    assert "chat_features" in body


def test_pop_body_carries_the_frozen_bridge_agent() -> None:
    body = build_pop_body(chat_card(), worker_name="worker-1")
    assert body["bridge_agent"] == constants.BRIDGE_AGENT


def test_pop_body_values_mirror_the_card() -> None:
    built = chat_card()
    body = build_pop_body(built, worker_name="worker-1")
    assert body["max_context_length"] == built.get("max_context_length")
    assert body["max_length"] == built.get("max_length")
    assert body["threads"] == built.get("threads")
    assert body["priority_usernames"] == []
    assert body["chat_limits"] == built.get("chat_limits")
    assert body["model_id"] == built.get("model_id")


def test_pop_omits_unknown_engine_context_instead_of_advertising_a_guess() -> None:
    engine = EngineFacts(**{**READY_ENGINE, "n_ctx": None})
    card = build_card(engine, HordeFacts(), CardOverrides())
    body = build_pop_body(card, worker_name="worker-1")
    assert "max_context_length" not in body
    assert "max_context_length" not in body["chat_limits"]


def test_pop_body_never_contains_extra_slow_worker() -> None:
    assert "extra_slow_worker" not in build_pop_body(chat_card(), worker_name="worker-1")


def test_pop_body_ignores_an_injected_extra_slow_worker_field() -> None:
    built = chat_card()
    built.fields["extra_slow_worker"] = CardField("extra_slow_worker", True, "user")
    body = build_pop_body(built, worker_name="worker-1")
    assert "extra_slow_worker" not in body


def test_pop_body_refuses_an_unready_card() -> None:
    unready = build_card(EngineFacts(**{**READY_ENGINE, "loaded": False}), HordeFacts(), CardOverrides())
    with pytest.raises(ValueError, match="card is not ready"):
        build_pop_body(unready, worker_name="worker-1")
