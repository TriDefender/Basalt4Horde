"""The derived advertisement: card, pop body and capabilities from facts, settings and the probe verdict."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from basalt_worker.config.settings import CardOverrideSettings, Settings, WorkerSettings
from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.core.model_card import HORDE_MAX_LENGTH, CardOverrides, EngineFacts, HordeFacts
from basalt_worker.core.pop import build_pop_body
from basalt_worker.engine.capabilities import Capabilities
from basalt_worker.engine.card_builder import (
    NO_MODEL_PLACEHOLDER,
    derive,
    known_more_samplers,
    overrides_from_settings,
    preview_body,
    readiness,
    signature,
)

NO_KEY_REASON = "the engine sleeps until /wake (an external GPU owner holds it)"


@pytest.mark.parametrize(("vision", "expected"), [("no", False), ("off", False), ("cpu", True), (0, True)])
def test_advertisement_uses_active_model_config(tmp_path: Path, vision: object, expected: bool) -> None:
    path = tmp_path / "engine.json"
    path.write_text(
        json.dumps(
            {
                "engine": {"max-context": 32768},
                "models": [
                    {"alias": "other", "max-running": 1},
                    {"alias": "qwen-test", "max-running": 3, "vision": vision},
                ],
            }
        )
    )
    settings = Settings()
    settings.engine.active_config = str(path)
    ad = derive(ready_engine(), HordeFacts(), settings, None)
    assert ad.pop_body["threads"] == 3
    assert ad.pop_body["max_context_length"] == ad.pop_body["chat_limits"]["max_context_length"] == 32768
    assert ad.capabilities.vision is expected


def ready_engine(**changes: Any) -> EngineFacts:
    """A ready Basalt engine with a loaded, named model and four serving slots."""
    facts = EngineFacts(
        reachable=True,
        is_basalt=True,
        model_id="qwen-test",
        n_ctx=65536,
        loaded=True,
        concurrency=4,
        version="1.122.1-basalt-raw",
    )
    for name, value in changes.items():
        setattr(facts, name, value)
    return facts


def test_a_ready_engine_yields_the_card_its_pop_body_and_agreeing_capabilities() -> None:
    settings = Settings(worker=WorkerSettings(name="bridge-alpha"))

    advertisement = derive(ready_engine(), HordeFacts(), settings, vision_probe=None)

    assert advertisement.ready is True and advertisement.reason == ""
    body = advertisement.pop_body
    assert body == build_pop_body(advertisement.card, worker_name="bridge-alpha")
    assert body["name"] == "bridge-alpha"  # the worker's configured name, never a default
    assert body["bridge_agent"] == BRIDGE_AGENT
    assert body["models"] == ["qwen-test"]
    assert body["threads"] == 4  # the engine's reported serving slots (D6)
    assert body["max_length"] == HORDE_MAX_LENGTH and body["max_context_length"] == 65536
    assert body["chat_jobs"] is True and body["amount"] == 1
    assert "extra_slow_worker" not in body
    capabilities = advertisement.capabilities
    assert capabilities.max_length == body["max_length"]  # the runners' cap is what was advertised
    assert capabilities.chat_jobs is True and capabilities.prompt_jobs is True
    assert capabilities.vision is False  # text-only model: nothing unobserved is declared
    assert capabilities.engine_keeps_stop is True  # the version reports 1.122, which keeps trim_stop
    assert capabilities.more_samplers is None  # an attached engine is unknown until it answers


@pytest.mark.parametrize(
    ("changes", "engine_state", "reason"),
    [
        ({"reachable": False}, "ready", "engine unreachable"),
        ({"external_sleep": True, "asleep": True}, "asleep", NO_KEY_REASON),
        ({}, "starting", "the engine is starting"),
        ({}, "error", "the engine at this URL is not Basalt"),
        ({}, "loading", "a model is loading"),
        ({"loaded": False}, "loading", "a model is loading"),
        ({"loaded": False}, "ready", "no model loaded"),
        ({"model_id": None}, "ready", "no model name advertised"),
    ],
)
def test_an_engine_that_cannot_serve_is_not_ready_with_a_reason(
    changes: dict[str, Any], engine_state: str, reason: str
) -> None:
    settings = Settings(worker=WorkerSettings(name="bridge-alpha"))

    advertisement = derive(ready_engine(**changes), HordeFacts(), settings, None, engine_state=engine_state)

    assert (advertisement.ready, advertisement.reason) == (False, reason)
    body = advertisement.pop_body  # a preview: the shape is complete, so the pane can show it
    assert body["name"] == "bridge-alpha" and body["bridge_agent"] == BRIDGE_AGENT
    assert body["models"] == ([NO_MODEL_PLACEHOLDER] if changes.get("model_id", "x") is None else ["qwen-test"])


def test_idle_sleep_is_ready_because_the_next_request_wakes_the_model() -> None:
    advertisement = derive(ready_engine(asleep=True), HordeFacts(), Settings(), None, engine_state="asleep")
    assert (advertisement.ready, advertisement.reason) == (True, "")


def test_an_override_reaches_the_card_the_body_and_the_capabilities() -> None:
    settings = Settings(card=CardOverrideSettings(model_name="my-model", max_length=4096, threads=2, chat_jobs=False))

    advertisement = derive(ready_engine(), HordeFacts(), settings, None)

    body = advertisement.pop_body
    assert body["models"] == ["my-model"] and body["max_length"] == 4096 and body["threads"] == 4
    assert "chat_jobs" not in body  # chat jobs switched off by the user
    assert advertisement.capabilities.max_length == 4096
    assert advertisement.capabilities.chat_jobs is False


@pytest.mark.parametrize("max_length", [1, 15, 16, 16384])
def test_output_limit_is_persistable_advertised_and_used_as_runner_cap(max_length: int) -> None:
    """A configured output limit survives settings, the fake pop, chat limits, and runner capabilities."""
    settings = Settings(card=CardOverrideSettings(max_length=max_length))
    advertisement = derive(ready_engine(), HordeFacts(), settings, None)
    assert advertisement.pop_body["max_length"] == max_length
    assert advertisement.pop_body["chat_limits"]["max_length"] == max_length
    assert advertisement.capabilities.max_length == max_length


def test_vision_follows_the_probe_verdict_and_an_inconclusive_one_keeps_it() -> None:
    engine = ready_engine(input_modalities=("text", "image"))
    settings = Settings()

    accepted = derive(engine, HordeFacts(), settings, True)
    refused = derive(engine, HordeFacts(), settings, False)
    inconclusive = derive(engine, HordeFacts(), settings, None)

    assert "vision" in accepted.pop_body["chat_features"] and accepted.capabilities.vision is True
    assert "vision" not in refused.pop_body["chat_features"] and refused.capabilities.vision is False
    assert accepted.pop_body["image_transports"] and "image_transports" not in refused.pop_body
    assert "vision" in inconclusive.pop_body["chat_features"]  # not proven either way: declared, retried later


def test_the_samplers_verdict_reaches_the_capabilities_only() -> None:
    engine, horde, settings = ready_engine(), HordeFacts(), Settings()

    with_samplers = derive(engine, horde, settings, None, more_samplers=True)
    without = derive(engine, horde, settings, None, more_samplers=False)

    assert (with_samplers.capabilities.more_samplers, without.capabilities.more_samplers) == (True, False)
    assert with_samplers.card == without.card and with_samplers.pop_body == without.pop_body


@pytest.mark.parametrize(
    ("declared", "seen", "expected"),
    [
        (False, None, False),
        (True, False, False),  # a refusal already seen beats a launch flag
        (None, None, None),
        (None, False, False),
        (True, None, True),
        (None, True, True),
        (False, True, False),
    ],
)
def test_known_more_samplers_table(declared: bool | None, seen: bool | None, expected: bool | None) -> None:
    assert known_more_samplers(ready_engine(more_samplers=declared), seen) is expected


def test_the_signature_changes_exactly_when_an_input_changes() -> None:
    engine, horde, settings = ready_engine(), HordeFacts(), Settings()
    base = signature(engine, horde, settings, None, None)
    assert base == signature(ready_engine(), HordeFacts(), settings, None, None)  # equal inputs, equal signature
    assert base != signature(ready_engine(loaded=False), horde, settings, None, None)
    assert base != signature(engine, HordeFacts(known_models=frozenset({"a"})), settings, None, None)
    assert base != signature(engine, horde, Settings(card=CardOverrideSettings(max_length=4096)), None, None)
    assert base != signature(engine, horde, Settings(worker=WorkerSettings(name="other")), None, None)
    assert base != signature(engine, horde, settings, True, None)
    assert base != signature(engine, horde, settings, None, False)


def test_overrides_from_settings_maps_every_setting_and_turns_lists_into_tuples() -> None:
    settings = Settings(
        card=CardOverrideSettings(
            model_name="m",
            max_length=2048,
            max_context_length=8192,
            threads=3,
            prompt_jobs=False,
            chat_jobs=False,
            chat_features=["tools"],
            image_transports=["url"],
            tools_max_temperature=0.5,
            priority_usernames=["alice"],
            vision="off",
            prompt_overflow_refused="on",
        )
    )

    overrides = overrides_from_settings(settings)

    assert overrides == CardOverrides(
        model_name="m",
        max_length=2048,
        prompt_jobs=False,
        chat_jobs=False,
        chat_features=None,  # Old saved feature selections no longer override detection.
        image_transports=("url",),
        tools_max_temperature=0.5,
        priority_usernames=("alice",),
        prompt_overflow_refused="auto",
    )
    assert overrides_from_settings(Settings()).chat_features is None  # None means auto
    assert overrides_from_settings(Settings()).priority_usernames == ()


def test_a_not_ready_advertisement_previews_the_body_it_would_send() -> None:
    settings = Settings(worker=WorkerSettings(name="bridge-alpha"))

    advertisement = derive(ready_engine(reachable=False), HordeFacts(), settings, None)

    assert advertisement.ready is False
    assert advertisement.pop_body == preview_body(advertisement.card, worker_name="bridge-alpha")
    # reachable is not part of the pop body, so the preview is already the body the ready engine gets
    assert advertisement.pop_body == derive(ready_engine(), HordeFacts(), settings, None).pop_body
    assert advertisement.pop_body["models"] == ["qwen-test"]
    assert advertisement.card.get("reachable") is False  # the card itself still tells the truth


def test_readiness_orders_unreachable_before_everything_else() -> None:
    engine = ready_engine(reachable=False, external_sleep=True, loaded=False)
    assert readiness(derive(engine, HordeFacts(), Settings(), None).card, engine, "loading") == (
        False,
        "engine unreachable",
    )


def test_the_advertisement_is_immutable() -> None:
    advertisement = derive(ready_engine(), HordeFacts(), Settings(), None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        advertisement.ready = False  # type: ignore[misc]
    assert isinstance(advertisement.capabilities, Capabilities)
