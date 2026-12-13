"""The prompt runner's bridge to the engine's own chat template.

An instruct prompt is rendered by ``POST /apply-template`` — never re-rendered locally into
ChatML — and a render that fails falls back to the client's text unchanged; a plain story
prompt never reaches the template; the model's markers are rewritten back into the client's
format before submit; and neither the prompt nor the render text ever reaches the logs.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from basalt_worker.adapters.basalt_client import BasaltError
from basalt_worker.config.settings import Settings
from basalt_worker.engine import capabilities, template_snapshot
from basalt_worker.engine.capabilities import Capabilities
from basalt_worker.engine.job_prompt import adapter_set, run_prompt_job
from tests.contract.fake_basalt import RawScript
from tests.integration.test_job_prompt import raw_bodies, rig

ALPACA = "### Instruction:\nWrite a haiku about rain.\n### Response:\n"
RENDERED = "<engine-rendered>prompt</engine-rendered>"
STORY = "The tavern was quiet.\n\nElara drew her sword and waited."
SECRET = "the moonlit cabbage"


async def _refuse_refresh(client: Any) -> None:
    raise AssertionError("a stored snapshot exists: refresh() must not run")


def _markers() -> SimpleNamespace:
    """The served model's markers: the configured target table's (ChatML by default)."""
    target = adapter_set(Settings()).target
    return SimpleNamespace(
        user_start=target.user_start,
        user_end=target.user_end,
        assistant_start=target.assistant_start,
        assistant_end=target.assistant_end,
    )


def _snapshot(markers: Any) -> template_snapshot.TemplateSnapshot:
    return template_snapshot.TemplateSnapshot(
        model_alias="test-model", chat_template="<template>", caps={}, markers=markers
    )


def _stub_render(value: Any, renders: list[dict[str, Any]], rendered: str) -> None:
    """Stub ``apply_template`` on the job's client (the fake engine has no such route)."""

    async def apply_template(
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        chat_template_kwargs: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        renders.append(
            {
                "messages": messages,
                "model": model,
                "chat_template_kwargs": chat_template_kwargs,
                "reasoning_effort": reasoning_effort,
            }
        )
        return rendered

    value.ctx.basalt.apply_template = apply_template


def _logged_text(value: Any) -> list[str]:
    """Every log message, job detail and prep value a job published."""
    text = [event.message for event in value.log_events]
    text += [event.detail for event in value.job_events]
    return text


# --- 1. an instruct prompt is rendered by the engine's template ----------------------------


async def test_an_instruct_prompt_is_sent_as_the_engine_rendered_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(template_snapshot, "current", lambda client: _snapshot(_markers()))
    monkeypatch.setattr(template_snapshot, "refresh", _refuse_refresh)
    async with rig({"prompt": ALPACA, "max_length": 32}) as value:
        renders: list[dict[str, Any]] = []
        _stub_render(value, renders, RENDERED)
        value.basalt.raw_script.append(RawScript(pieces=["rain on the roof"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()

        bodies = raw_bodies(value)
        assert len(bodies) == 1
        assert bodies[0] is not None
        assert bodies[0]["prompt"] == RENDERED  # the engine's own render, verbatim
        assert bodies[0]["prompt"] != ALPACA.rstrip()  # not the client's text
        assert outcome.state == "submitted"
        assert outcome.prep["action"] == "engine"
        assert outcome.prep["source"] == "Alpaca"
        assert len(renders) == 1
        assert renders[0]["messages"][0] == {"role": "user", "content": "Write a haiku about rain."}
        assert RENDERED not in _logged_text(value)  # never logged


# --- 2. a refused render falls back to the client's text -----------------------------------


async def test_a_failed_template_render_sends_the_original_text_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(template_snapshot, "current", lambda client: _snapshot(_markers()))
    monkeypatch.setattr(template_snapshot, "refresh", _refuse_refresh)
    async with rig({"prompt": ALPACA, "max_length": 32}) as value:

        async def refuse(messages: list[dict[str, Any]], **kwargs: Any) -> str:
            raise BasaltError(400, "grammar")

        value.ctx.basalt.apply_template = refuse
        value.basalt.raw_script.append(RawScript(pieces=["an answer"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()

        bodies = raw_bodies(value)
        assert bodies[0] is not None
        assert bodies[0]["prompt"] == ALPACA.rstrip()
        assert outcome.state == "submitted"
        assert outcome.prep["action"] == "passthrough"
        assert outcome.prep["reason"] == "apply-template failed"
        assert any("template render failed (BasaltError)" in event.message for event in value.log_events)
        assert not any("Write a haiku" in text for text in _logged_text(value))


# --- 3. a plain story prompt never reaches the template ------------------------------------


async def test_a_plain_story_prompt_never_reaches_apply_template(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(template_snapshot, "current", lambda client: _snapshot(_markers()))
    monkeypatch.setattr(template_snapshot, "refresh", _refuse_refresh)
    async with rig({"prompt": STORY, "max_length": 32}) as value:

        async def refuse(messages: list[dict[str, Any]], **kwargs: Any) -> str:
            raise AssertionError("apply_template must not be called for a plain prompt")

        value.ctx.basalt.apply_template = refuse
        value.basalt.raw_script.append(RawScript(pieces=["she waited"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)

        bodies = raw_bodies(value)
        assert bodies[0] is not None
        assert bodies[0]["prompt"] == STORY.rstrip()
        assert outcome.state == "submitted"
        assert outcome.prep["action"] == "passthrough"


# --- 4. the model's marker never reaches the client ----------------------------------------


async def test_a_model_marker_in_the_continuation_is_rewritten_to_the_client_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markers = _markers()
    monkeypatch.setattr(template_snapshot, "current", lambda client: _snapshot(markers))
    monkeypatch.setattr(template_snapshot, "refresh", _refuse_refresh)
    adapters = adapter_set(Settings())
    alpaca = next(table for table in adapters.candidates if table.name == "Alpaca")
    client_stop = alpaca.user_start  # the client's own next-turn marker, as a stop
    async with rig({"prompt": ALPACA, "max_length": 64, "stop_sequence": [client_stop]}) as value:
        _stub_render(value, [], RENDERED)
        value.basalt.raw_script.append(RawScript(pieces=["first answer", markers.user_start], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)

        body = raw_bodies(value)[0]
        assert body is not None
        assert markers.user_start in body["stop_sequence"]  # the engine stops on the model's marker
        assert client_stop not in body["stop_sequence"]  # never on the client's own marker
        assert outcome.submit_body is not None
        generation = outcome.submit_body["generation"]
        assert markers.user_start not in generation
        assert generation == "first answer" + client_stop


async def test_a_kept_model_stop_is_cut_and_not_handed_back(monkeypatch: pytest.MonkeyPatch) -> None:
    markers = _markers()
    monkeypatch.setattr(template_snapshot, "current", lambda client: _snapshot(markers))
    monkeypatch.setattr(template_snapshot, "refresh", _refuse_refresh)
    monkeypatch.setattr(capabilities, "CAPABILITIES", Capabilities(max_length=512, engine_keeps_stop=True))
    async with rig({"prompt": ALPACA, "max_length": 64}) as value:
        _stub_render(value, [], RENDERED)
        value.basalt.raw_script.append(RawScript(pieces=["first answer", markers.user_start], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)

        assert outcome.submit_body is not None
        generation = outcome.submit_body["generation"]
        assert generation == "first answer"
        assert markers.user_start not in generation


# --- 5. the prompt and the render never reach the logs -------------------------------------


async def test_job_logs_do_not_contain_the_prompt_or_the_rendered_text(monkeypatch: pytest.MonkeyPatch) -> None:
    markers = _markers()
    monkeypatch.setattr(template_snapshot, "current", lambda client: _snapshot(markers))
    monkeypatch.setattr(template_snapshot, "refresh", _refuse_refresh)
    instruct = f"### Instruction:\n{SECRET}\n### Response:\n"
    rendered = f"<rendered>{SECRET}</rendered>"
    story = f"{SECRET} walked into the tavern."
    async with rig({"prompt": instruct, "max_length": 32}, job_id="gen-bridge-1") as adapted:
        _stub_render(adapted, [], rendered)
        adapted.basalt.raw_script.append(RawScript(pieces=["an answer"], finish_reason="stop"))
        outcome = await run_prompt_job(adapted.ctx)
        await adapted.bus.wait_idle()
        assert outcome.prep["action"] == "engine"
        assert not any(SECRET in text for text in _logged_text(adapted))
        assert not any(SECRET in str(value) for value in outcome.prep.values())
    async with rig({"prompt": story, "max_length": 32}, job_id="gen-bridge-2") as passed:
        passed.basalt.raw_script.append(RawScript(pieces=["she waited"], finish_reason="stop"))
        outcome = await run_prompt_job(passed.ctx)
        await passed.bus.wait_idle()
        assert outcome.prep["action"] == "passthrough"
        assert not any(SECRET in text for text in _logged_text(passed))
        assert not any(SECRET in str(value) for value in outcome.prep.values())
