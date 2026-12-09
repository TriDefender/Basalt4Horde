"""Behaviour tests for ``adapters/engine_facts`` against the in-process FakeBasalt.

Covers the full gather flow (ready / starting / loading / asleep / error / down), the
vision probe's three outcomes and its serialisation, the state classifier table, the
change-only EngineWatch publishing and its vision-probe policy (once per model, back-off
while inconclusive, reset on model change / engine down / request).
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from basalt_worker.adapters.engine_facts import (
    ENGINE_STATES,
    PROBE_BACKOFF_S,
    VISION_PROBE_PNG,
    EngineWatch,
    gather_facts,
    state_of,
)
from basalt_worker.core.model_card import EngineFacts
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import EngineEvent, LogEvent
from tests.contract.fake_basalt import ChatScript, FakeBasalt

ACCEPT_SCRIPT = ChatScript(deltas=[{"content": "ok"}])


def loaded_fake(**kwargs: Any) -> FakeBasalt:
    """A FakeBasalt with a loaded model and one accepted probe script."""
    fake = FakeBasalt(**kwargs)
    fake.loaded = fake.models_configured[0]
    fake.chat_script.append(ACCEPT_SCRIPT)
    return fake


# --- gather_facts: the state catalogue -----------------------------------


def test_engine_states_catalogue_and_probe_png_are_intact() -> None:
    assert ENGINE_STATES == ("unknown", "down", "starting", "loading", "ready", "asleep", "error")
    assert base64.b64decode(VISION_PROBE_PNG).startswith(b"\x89PNG\r\n\x1a\n")  # a real PNG header


async def test_loaded_model_gathers_ready_facts() -> None:
    fake = loaded_fake()
    async with fake.client() as client:
        facts, state, probe = await gather_facts(client)
    assert state == "ready"
    assert state_of(facts) == state
    assert facts.reachable is True
    assert facts.is_basalt is True
    assert facts.version == "1.122.1-basalt-raw"
    assert facts.model_id == "test-model"
    assert facts.model_ids == ("test-model",)
    assert facts.n_ctx == 65536
    assert facts.concurrency == 4
    assert facts.constrained_decoding is True
    assert facts.vision_enabled is True
    assert facts.input_modalities == ("text", "image")
    assert facts.loaded is True
    assert facts.loading is False
    assert probe is True


async def test_managed_and_config_flags_are_copied_as_given() -> None:
    fake = FakeBasalt()
    async with fake.client() as client:
        facts, _state, _probe = await gather_facts(
            client, managed=True, config_max_running=8, more_samplers=True, fit_max_tokens=True
        )
    assert facts.managed is True
    assert facts.more_samplers is True
    assert facts.fit_max_tokens is True


async def test_loaded_row_wins_over_the_first_row() -> None:
    fake = loaded_fake(model_id="alpha")
    fake.models_configured = ["alpha", "beta"]
    fake.loaded = "beta"
    async with fake.client() as client:
        facts, state, _probe = await gather_facts(client, probe_vision=False)
    assert state == "ready"
    assert facts.model_id == "beta"
    assert facts.model_ids == ("alpha", "beta")


async def test_n_ctx_falls_back_to_health_and_modalities_default_to_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "max_context": 32768})
        if path == "/api/extra/version":
            return httpx.Response(200, json={"result": "KoboldCpp", "version": "1.99.0-basalt-x"})
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}, "meta": {}}]})
        if path == "/v1/status":
            return httpx.Response(200, json={"loaded": True, "loading": False, "asleep": False})
        return httpx.Response(404, json={})

    async with BasaltClient("http://fake.test", transport=httpx.MockTransport(handler)) as client:
        facts, state, probe = await gather_facts(client)
    assert state == "ready"
    assert facts.n_ctx == 32768  # the model row had no meta.n_ctx
    assert facts.input_modalities == ("text",)  # no architecture entry
    assert facts.concurrency is None  # status reported no serving slot
    assert facts.vision_enabled is None
    assert facts.constrained_decoding is None
    assert probe is None  # no image in the modalities, so no probe


async def test_slots_and_selected_model_status_project_http_rows() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/api/extra/version":
            return httpx.Response(200, json={"result": "KoboldCpp", "version": "1-basalt"})
        if path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "first", "status": {"value": "unloaded"}},
                        {"id": "active", "status": {"value": "loaded", "progress": 100}},
                    ]
                },
            )
        if path == "/v1/status":
            return httpx.Response(200, json={"loaded": True})
        if path == "/slots":
            return httpx.Response(
                200,
                json=[
                    {"id": 0, "state": "processing", "processing": {"model": "active"}},
                    {"id": 1, "state": "idle"},
                ],
            )
        return httpx.Response(404, json={})

    async with BasaltClient("http://fake.test", transport=httpx.MockTransport(handler)) as client:
        facts, state, _probe = await gather_facts(client, probe_vision=False)
    assert state == "ready"
    assert facts.model_id == "active"
    assert facts.model_status == {"value": "loaded", "progress": 100}
    assert facts.slots == (
        {"id": 0, "state": "processing", "processing": {"model": "active"}},
        {"id": 1, "state": "idle"},
    )
    assert "/slots" in calls


# --- gather_facts: starting / loading / asleep / error / down --------------


async def test_starting_engine_reports_starting_with_loading_flag() -> None:
    fake = FakeBasalt()
    fake.starting = True
    async with fake.client() as client:
        facts, state, probe = await gather_facts(client)
    assert state == "starting"
    assert state_of(facts) == "starting"
    assert facts.reachable is True
    assert facts.loading is True
    assert facts.version is None  # the deeper probes are skipped while starting
    assert probe is None


async def test_starting_percent_is_taken_from_health() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"status": "starting", "percent": 42.5})

    async with BasaltClient("http://fake.test", transport=httpx.MockTransport(handler)) as client:
        facts, state, _probe = await gather_facts(client)
    assert state == "starting"
    assert facts.load_percent == 42.5


async def test_unloaded_model_reports_loading_and_skips_the_probe() -> None:
    fake = FakeBasalt()  # nothing loaded
    async with fake.client() as client:
        facts, state, probe = await gather_facts(client)
    assert state == "loading"
    assert facts.loaded is False
    assert facts.model_id == "test-model"  # no loaded row → the first row's id
    assert probe is None
    assert not any(call[1] == "/v1/chat/completions" for call in fake.calls)


async def test_asleep_engine_reports_asleep() -> None:
    fake = loaded_fake()
    fake.asleep = True
    async with fake.client() as client:
        facts, state, _probe = await gather_facts(client, probe_vision=False)
    assert state == "asleep"
    assert facts.asleep is True
    assert facts.loaded is True


async def test_external_sleep_is_reported_alongside_asleep() -> None:
    fake = loaded_fake()
    fake.asleep = True  # idle sleep: the next request wakes the model
    async with fake.client() as client:
        facts, state, _probe = await gather_facts(client)
    assert state == "asleep"
    assert facts.external_sleep is False
    fake.external_sleep = True  # asleep through POST /sleep: inference would answer 503 until /wake
    async with fake.client() as client:
        facts, state, _probe = await gather_facts(client)
    assert state == "asleep"  # the same engine state; only the facts tell the two apart
    assert facts.asleep is True and facts.external_sleep is True
    assert EngineFacts().external_sleep is False


async def test_non_basalt_version_is_an_error_while_reachable() -> None:
    fake = loaded_fake()
    fake.version = {"result": "KoboldCpp", "version": "1.100.0-plain"}
    async with fake.client() as client:
        facts, state, _probe = await gather_facts(client, probe_vision=False)
    assert state == "error"
    assert facts.reachable is True
    assert facts.is_basalt is False
    assert facts.version == "1.100.0-plain"


async def test_unreachable_engine_is_down() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with BasaltClient("http://fake.test", transport=httpx.MockTransport(handler)) as client:
        facts, state, probe = await gather_facts(client)
    assert state == "down"
    assert state_of(facts) == "down"
    assert facts.reachable is False
    assert probe is None


# --- the vision probe ------------------------------------------------------


async def test_vision_probe_sends_a_tiny_image_chat() -> None:
    fake = loaded_fake()
    async with fake.client() as client:
        _facts, _state, probe = await gather_facts(client)
    assert probe is True
    chat_calls = [call for call in fake.calls if call[1] == "/v1/chat/completions"]
    assert len(chat_calls) == 1  # exactly one probe per gather
    body = chat_calls[0][2]
    assert body is not None
    assert body["model"] == "test-model"
    assert body["max_tokens"] == 8
    assert body["temperature"] == 0
    parts = body["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "Reply with one word."}
    assert parts[1]["image_url"]["url"] == "data:image/png;base64," + VISION_PROBE_PNG


async def test_vision_probe_refused_with_400_is_false() -> None:
    fake = FakeBasalt()
    fake.loaded = "test-model"
    fake.chat_script.append(ChatScript(deltas=[], status=400, error_text="images are not supported"))
    async with fake.client() as client:
        _facts, state, probe = await gather_facts(client)
    assert state == "ready"
    assert probe is False


async def test_vision_probe_busy_409_is_inconclusive() -> None:
    fake = FakeBasalt()
    fake.loaded = "test-model"
    fake.chat_script.append(ChatScript(deltas=[], status=409, error_text="busy"))
    async with fake.client() as client:
        _facts, _state, probe = await gather_facts(client)
    assert probe is None


async def test_vision_probe_server_error_is_inconclusive() -> None:
    fake = FakeBasalt()
    fake.loaded = "test-model"
    fake.chat_script.append(ChatScript(deltas=[], status=500, error_text="boom"))
    async with fake.client() as client:
        _facts, _state, probe = await gather_facts(client)
    assert probe is None


async def test_vision_probe_skipped_when_vision_is_off() -> None:
    fake = loaded_fake()
    fake.vision = False
    async with fake.client() as client:
        facts, _state, probe = await gather_facts(client)
    assert probe is None
    assert facts.input_modalities == ("text",)
    assert not any(call[1] == "/v1/chat/completions" for call in fake.calls)


async def test_vision_probe_skipped_when_probing_is_disabled() -> None:
    fake = loaded_fake()
    async with fake.client() as client:
        _facts, _state, probe = await gather_facts(client, probe_vision=False)
    assert probe is None
    assert not any(call[1] == "/v1/chat/completions" for call in fake.calls)


class ProbeTrackingClient(BasaltClient):
    """BasaltClient that counts concurrent chat streams so probe serialisation is observable."""

    def __init__(self, fake: FakeBasalt) -> None:
        super().__init__("http://fakebasalt.test", transport=fake.transport)
        self.in_flight = 0
        self.max_in_flight = 0

    async def chat_stream(self, request: dict[str, Any], **kwargs: Any) -> Any:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0)  # yield once so a second unserialised probe could overlap
        result = await super().chat_stream(request, **kwargs)
        self.in_flight -= 1
        return result


async def test_probe_lock_serialises_concurrent_probes() -> None:
    fake = loaded_fake()
    client = ProbeTrackingClient(fake)
    lock = asyncio.Lock()
    try:
        gathered = await asyncio.gather(
            gather_facts(client, probe_lock=lock),
            gather_facts(client, probe_lock=lock),
        )
    finally:
        await client.aclose()
    assert [probe for _facts, _state, probe in gathered] == [True, True]
    assert client.max_in_flight == 1  # the two probes never overlapped


# --- state_of ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("tweaks", "expected"),
    [
        ({}, "down"),  # default facts: unreachable
        ({"reachable": True, "loading": True}, "starting"),
        ({"reachable": True}, "error"),
        ({"reachable": True, "is_basalt": True, "asleep": True}, "asleep"),
        ({"reachable": True, "is_basalt": True, "loading": True}, "loading"),
        ({"reachable": True, "is_basalt": True}, "loading"),  # not loaded yet
        ({"reachable": True, "is_basalt": True, "loaded": True}, "ready"),
    ],
)
def test_state_of_table(tweaks: dict[str, Any], expected: str) -> None:
    assert state_of(EngineFacts(**tweaks)) == expected


# --- EngineWatch -------------------------------------------------------------


async def test_watch_starts_unknown_and_publishes_the_first_refresh() -> None:
    fake = loaded_fake()
    bus = EventBus()
    events: list[Any] = []
    bus.subscribe(events.append)
    client = fake.client()
    watch = EngineWatch(client, bus=bus)
    assert watch.state == "unknown"
    assert watch.facts == EngineFacts()
    try:
        facts = await watch.refresh()
        await bus.wait_idle()
        assert watch.state == "ready"
        assert watch.facts is facts
        assert [type(event) for event in events] == [EngineEvent, LogEvent]
        assert events[0].state == "ready"
        assert events[0].facts is facts
        assert events[1].level == "info"
        assert events[1].message == "engine ready test-model"
    finally:
        await bus.close()
        await client.aclose()


async def test_watch_facts_include_only_managed_display_argv() -> None:
    fake = FakeBasalt()
    client = fake.client()
    try:
        watch = EngineWatch(client, managed=True, launch_argv=("basalt", "serve", "--api-key-file", "safe/path"))
        facts = await watch.refresh()
        assert facts.launch_argv == ("basalt", "serve", "--api-key-file", "safe/path")
        attached = EngineWatch(client, managed=False, launch_argv=("must-not-show",))
        assert (await attached.refresh()).launch_argv is None
    finally:
        await client.aclose()


async def test_watch_stays_quiet_when_nothing_changed_and_publishes_changes() -> None:
    fake = loaded_fake()
    bus = EventBus()
    events: list[Any] = []
    bus.subscribe(events.append)
    client = fake.client()
    watch = EngineWatch(client, bus=bus)
    try:
        await watch.refresh()
        await bus.wait_idle()
        mark = len(events)
        await watch.refresh()  # identical facts and state → no publish
        await bus.wait_idle()
        assert len(events) == mark
        fake.asleep = True
        await watch.refresh()
        await bus.wait_idle()
        assert len(events) == mark + 2
        assert events[mark].state == "asleep"
        assert events[mark + 1].message == "engine asleep test-model"
        assert watch.state == "asleep"
    finally:
        await bus.close()
        await client.aclose()


async def test_watch_run_loops_with_the_injected_sleep_and_stop_ends_it() -> None:
    fake = loaded_fake()
    sleeps: list[float] = []
    client = fake.client()
    holder: dict[str, EngineWatch] = {}

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            await holder["watch"].stop()  # stop during the second interval ends the loop after it
        await asyncio.sleep(0)

    watch = EngineWatch(client, interval=2.0, sleep=sleep)
    holder["watch"] = watch
    try:
        await watch.run()
    finally:
        await client.aclose()
    assert sleeps == [2.0, 2.0]
    assert watch.state == "ready"


# --- EngineWatch: the vision-probe policy ---------------------------------------


def chat_calls(fake: FakeBasalt) -> int:
    return sum(1 for call in fake.calls if call[1] == "/v1/chat/completions")


async def test_watch_probes_a_model_once_and_keeps_the_verdict() -> None:
    fake = loaded_fake()
    client = fake.client()
    try:
        watch = EngineWatch(client)
        await watch.refresh()
        assert watch.vision_probe is True
        for _ in range(3):  # a settled engine is not asked again on every refresh
            await watch.refresh()
        assert chat_calls(fake) == 1
        assert watch.vision_probe is True
    finally:
        await client.aclose()


async def test_watch_retries_an_inconclusive_probe_with_backoff() -> None:
    fake = FakeBasalt()
    fake.loaded = "test-model"
    fake.chat_script.append(ChatScript(deltas=[], status=409, error_text="busy"))  # inconclusive
    fake.chat_script.append(ChatScript(deltas=[], status=500, error_text="boom"))  # inconclusive
    fake.chat_script.append(ACCEPT_SCRIPT)
    now = [100.0]
    client = fake.client()
    try:
        watch = EngineWatch(client, clock=lambda: now[0])
        await watch.refresh()
        assert watch.vision_probe is None
        await watch.refresh()  # the same instant: never two probes at once
        assert chat_calls(fake) == 1
        now[0] += PROBE_BACKOFF_S[0] - 0.5
        await watch.refresh()
        assert chat_calls(fake) == 1  # still inside the back-off before the 2nd attempt
        now[0] += 0.5
        await watch.refresh()
        assert chat_calls(fake) == 2
        assert watch.vision_probe is None
        now[0] += PROBE_BACKOFF_S[1] - 1.0
        await watch.refresh()
        assert chat_calls(fake) == 2  # the back-off grows before the 3rd attempt
        now[0] += 1.0
        await watch.refresh()
        assert chat_calls(fake) == 3
        assert watch.vision_probe is True
        await watch.refresh()  # conclusive: no further probe
        assert chat_calls(fake) == 3
    finally:
        await client.aclose()


async def test_watch_probes_again_for_another_model_or_after_a_reset() -> None:
    fake = FakeBasalt(model_id="first")
    fake.models_configured = ["first", "second"]
    fake.loaded = "first"
    fake.chat_script.extend([ACCEPT_SCRIPT, ACCEPT_SCRIPT, ACCEPT_SCRIPT])
    client = fake.client()
    try:
        watch = EngineWatch(client)
        await watch.refresh()
        assert chat_calls(fake) == 1
        fake.loaded = "second"  # a model swap: the first model's verdict says nothing about this one
        await watch.refresh()
        assert chat_calls(fake) == 2
        assert watch.vision_probe is True
        watch.reset_probe()  # the user asked for a fresh verdict
        await watch.refresh()
        assert chat_calls(fake) == 3
    finally:
        await client.aclose()


async def test_watch_forgets_the_verdict_when_the_engine_goes_down(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = loaded_fake()
    client = fake.client()
    try:
        watch = EngineWatch(client)
        await watch.refresh()
        assert watch.vision_probe is True

        async def unreachable() -> dict[str, Any]:
            raise BasaltError(0, "transport")

        monkeypatch.setattr(client, "health", unreachable)
        await watch.refresh()
        assert watch.state == "down"
        assert watch.vision_probe is None
        monkeypatch.undo()
        fake.chat_script.append(ACCEPT_SCRIPT)
        await watch.refresh()  # the engine is back: it is asked again
        assert watch.state == "ready"
        assert chat_calls(fake) == 2
        assert watch.vision_probe is True
    finally:
        await client.aclose()
