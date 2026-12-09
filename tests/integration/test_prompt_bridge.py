"""The prompt runner's bridge to the engine's own chat template (plan slice W2A follow-up).

An instruct prompt is rendered by ``POST /apply-template`` — never re-rendered locally into
ChatML — and a render that fails falls back to the client's text unchanged; a plain story
prompt never reaches the template; the model's markers are rewritten back into the client's
format before submit; and neither the prompt nor the render text ever reaches the logs (G11).

The rewriter and the template snapshot land with their own slices. When they are present
they are used as they are; while they are absent, ``ensure_bridge_modules`` installs a
contract-faithful stand-in in ``sys.modules`` for the duration of the test, and
``tests/integration/test_job_prompt.py`` reuses it so the output-rule suite keeps running.
"""

from __future__ import annotations

import importlib
import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest

from basalt_worker.adapters.basalt_client import BasaltError
from basalt_worker.config.settings import Settings
from basalt_worker.core import prompt_adapter
from basalt_worker.engine import capabilities
from basalt_worker.engine.capabilities import Capabilities
from basalt_worker.engine.job_prompt import adapter_set, run_prompt_job
from tests.contract.fake_basalt import RawScript
from tests.integration.test_job_prompt import raw_bodies, rig

ALPACA = "### Instruction:\nWrite a haiku about rain.\n### Response:\n"
RENDERED = "<engine-rendered>prompt</engine-rendered>"
STORY = "The tavern was quiet.\n\nElara drew her sword and waited."
SECRET = "the moonlit cabbage"


# --- the contract stand-ins (used only while the sibling modules are absent) ---------------

_PROBE_USER = "\u27e6BASALT_PROBE_USER\u27e7"
_PROBE_ASST = "\u27e6BASALT_PROBE_ASST\u27e7"
_PROBE_USER2 = "\u27e6BASALT_PROBE_USER2\u27e7"


class _ModelMarkers:
    """The served template's turn markers, straight from the frozen rewriter contract."""

    def __init__(
        self, user_start: str = "", user_end: str = "", assistant_start: str = "", assistant_end: str = ""
    ) -> None:
        self.user_start = user_start
        self.user_end = user_end
        self.assistant_start = assistant_start
        self.assistant_end = assistant_end


class _Incoming:
    """One prompt's classification: adapt the turns, or send the text as it came."""

    def __init__(self, action: str, source_name: str | None, turns: list[tuple[str, str]], reason: str = "") -> None:
        self.action = action
        self.source_name = source_name
        self.turns = turns
        self.reason = reason


def _classify_incoming(prompt: str, candidates: Any) -> _Incoming:
    """An instruct prompt ending in an assistant turn is adapted; anything else passes through."""
    source = prompt_adapter.detect(prompt, candidates)
    if source is None:
        return _Incoming("passthrough", None, [], "no instruct format")
    turns, ok = prompt_adapter.parse(prompt, source)
    if not ok or not turns or turns[-1][0] != "assistant":
        return _Incoming("passthrough", source.name, [], "not an instruct prompt ending in an assistant turn")
    return _Incoming("adapt", source.name, turns, "instruct prompt")


def _messages_for_template(turns: Any) -> list[dict[str, Any]]:
    return [{"role": role, "content": text} for role, text in turns]


def _thinking_kwargs(budget: int | None, payload: Any) -> dict[str, Any]:
    return {"enable_thinking": False} if budget == 0 else {}


def _engine_stops(client_stops: Any, source: Any, markers: Any) -> tuple[list[str], dict[str, str]]:
    pairs = (
        (source.user_start, markers.user_start),
        (source.user_end, markers.user_end),
        (source.assistant_start, markers.assistant_start),
        (source.assistant_end, markers.assistant_end),
    )
    translated = {client: model for client, model in pairs if client and model and client != model}
    stops: list[str] = []
    backfill: dict[str, str] = {}
    for stop in client_stops:
        model_stop = translated.get(stop)
        if model_stop is None:
            stops.append(stop)
        else:
            stops.append(model_stop)
            backfill[model_stop] = stop
    return stops, backfill


def _rewrite_continuation(text: str, source: Any, markers: Any) -> str:
    pairs = (
        (markers.user_start, source.user_start),
        (markers.assistant_start, source.assistant_start),
    )
    for model_marker, client_marker in sorted(pairs, key=lambda pair: -len(pair[0])):
        if model_marker and client_marker and model_marker != client_marker:
            text = text.replace(model_marker, client_marker)
    return text


def _markers_from_renders(user_only: str, user_then_asst: str, user_asst_user: str) -> Any:
    return None  # the probe is template_snapshot's own unit; this stand-in never derives markers


def _fake_rewrite_module() -> types.ModuleType:
    module = types.ModuleType("basalt_worker.core.prompt_adapter.rewrite")
    module.PROBE_USER = _PROBE_USER  # type: ignore[attr-defined]
    module.PROBE_ASST = _PROBE_ASST  # type: ignore[attr-defined]
    module.PROBE_USER2 = _PROBE_USER2  # type: ignore[attr-defined]
    module.ModelMarkers = _ModelMarkers  # type: ignore[attr-defined]
    module.Incoming = _Incoming  # type: ignore[attr-defined]
    module.classify_incoming = _classify_incoming  # type: ignore[attr-defined]
    module.messages_for_template = _messages_for_template  # type: ignore[attr-defined]
    module.thinking_kwargs = _thinking_kwargs  # type: ignore[attr-defined]
    module.engine_stops = _engine_stops  # type: ignore[attr-defined]
    module.rewrite_continuation = _rewrite_continuation  # type: ignore[attr-defined]
    module.markers_from_renders = _markers_from_renders  # type: ignore[attr-defined]
    return module


class _TemplateSnapshot:
    """The served model's template facts, straight from the frozen snapshot contract."""

    def __init__(self, model_alias: str, chat_template: str, caps: Any, markers: Any) -> None:
        self.model_alias = model_alias
        self.chat_template = chat_template
        self.caps = caps
        self.markers = markers


def _fake_snapshot_module() -> types.ModuleType:
    module = types.ModuleType("basalt_worker.engine.template_snapshot")

    def current(client: Any) -> Any:
        return None

    async def refresh(client: Any) -> Any:
        return None

    module.TemplateSnapshot = _TemplateSnapshot  # type: ignore[attr-defined]
    module.current = current  # type: ignore[attr-defined]
    module.refresh = refresh  # type: ignore[attr-defined]
    module.invalidate = lambda client: None  # type: ignore[attr-defined]
    return module


def _import_or_fake(name: str, factory: Any, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """The real module when its slice has landed, else a stand-in installed in ``sys.modules``."""
    try:
        return importlib.import_module(name)
    except ImportError:
        module = factory()
        monkeypatch.setitem(sys.modules, name, module)
        parent_name, _, attribute = name.rpartition(".")
        monkeypatch.setattr(importlib.import_module(parent_name), attribute, module, raising=False)
        return module


def ensure_bridge_modules(monkeypatch: pytest.MonkeyPatch) -> tuple[types.ModuleType, types.ModuleType]:
    """(rewriter, template snapshot): real when present, a contract stand-in otherwise."""
    rewrite = _import_or_fake("basalt_worker.core.prompt_adapter.rewrite", _fake_rewrite_module, monkeypatch)
    snapshot = _import_or_fake("basalt_worker.engine.template_snapshot", _fake_snapshot_module, monkeypatch)
    return rewrite, snapshot


# --- harness helpers ------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def bridge(monkeypatch: pytest.MonkeyPatch) -> tuple[types.ModuleType, types.ModuleType]:
    """The two modules the runner imports, real or stand-in, for this test only."""
    return ensure_bridge_modules(monkeypatch)


async def no_snapshot(client: Any) -> None:
    """A ``refresh`` that finds no snapshot (the template probe failed)."""
    return None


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


def _snapshot(snapshot_module: types.ModuleType, markers: Any) -> Any:
    return snapshot_module.TemplateSnapshot(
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


async def test_an_instruct_prompt_is_sent_as_the_engine_rendered_it(
    bridge: tuple[types.ModuleType, types.ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, snapshot_module = bridge
    monkeypatch.setattr(snapshot_module, "current", lambda client: _snapshot(snapshot_module, _markers()))
    monkeypatch.setattr(snapshot_module, "refresh", _refuse_refresh)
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


async def test_a_failed_template_render_sends_the_original_text_unchanged(
    bridge: tuple[types.ModuleType, types.ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, snapshot_module = bridge
    monkeypatch.setattr(snapshot_module, "current", lambda client: _snapshot(snapshot_module, _markers()))
    monkeypatch.setattr(snapshot_module, "refresh", _refuse_refresh)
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


async def test_a_plain_story_prompt_never_reaches_apply_template(
    bridge: tuple[types.ModuleType, types.ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, snapshot_module = bridge
    monkeypatch.setattr(snapshot_module, "current", lambda client: _snapshot(snapshot_module, _markers()))
    monkeypatch.setattr(snapshot_module, "refresh", _refuse_refresh)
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
    bridge: tuple[types.ModuleType, types.ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, snapshot_module = bridge
    markers = _markers()
    monkeypatch.setattr(snapshot_module, "current", lambda client: _snapshot(snapshot_module, markers))
    monkeypatch.setattr(snapshot_module, "refresh", _refuse_refresh)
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


async def test_a_kept_model_stop_is_cut_and_not_handed_back(
    bridge: tuple[types.ModuleType, types.ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, snapshot_module = bridge
    markers = _markers()
    monkeypatch.setattr(snapshot_module, "current", lambda client: _snapshot(snapshot_module, markers))
    monkeypatch.setattr(snapshot_module, "refresh", _refuse_refresh)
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


async def test_job_logs_do_not_contain_the_prompt_or_the_rendered_text(
    bridge: tuple[types.ModuleType, types.ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, snapshot_module = bridge
    markers = _markers()
    monkeypatch.setattr(snapshot_module, "current", lambda client: _snapshot(snapshot_module, markers))
    monkeypatch.setattr(snapshot_module, "refresh", _refuse_refresh)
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
