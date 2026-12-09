"""Contract tests for the fake Basalt server's own state machine.

Drives ``FakeBasalt.transport`` directly (no client in the loop) to pin the
auth rules, control-route guards, script FIFO behaviour, SSE frame shapes and
the request call log that later tests rely on.
"""

import json
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltError
from tests.contract.fake_basalt import ChatScript, FakeBasalt, RawScript

KEY = "fake-basalt-key"
URL = "http://fakebasalt.test"


async def call(
    fake: FakeBasalt,
    method: str,
    path: str,
    *,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
    auth: bool = True,
) -> httpx.Response:
    """Send one hand-built request straight into the fake's handler (Bearer by default)."""
    merged = dict(headers or {})
    if auth and fake.api_key is not None:
        merged.setdefault("Authorization", f"Bearer {fake.api_key}")
    request = httpx.Request(method, URL + path, json=json_body, headers=merged)
    return await fake.transport.handle_async_request(request)


def sse_frames(response: httpx.Response) -> list[Any]:
    """Parse a fake SSE response into its JSON frames (without the ``[DONE]`` marker)."""
    frames = []
    for line in response.text.split("\n"):
        line = line.strip()
        if line.startswith("data:"):
            payload = line[len("data:") :].strip()
            if payload != "[DONE]":
                frames.append(json.loads(payload))
    return frames


async def test_health_and_version_are_exempt_from_auth() -> None:
    fake = FakeBasalt(api_key=KEY)
    assert (await call(fake, "GET", "/health")).status_code == 200
    assert (await call(fake, "GET", "/api/extra/version")).status_code == 200


async def test_protected_routes_reject_missing_and_wrong_keys() -> None:
    fake = FakeBasalt(api_key=KEY)
    assert (await call(fake, "GET", "/v1/models", auth=False)).status_code == 401
    assert (await call(fake, "GET", "/v1/models", headers={"Authorization": "Bearer wrong"})).status_code == 401
    assert (
        await call(fake, "POST", "/sleep", json_body={}, headers={"Authorization": "Bearer nope"})
    ).status_code == 401
    assert (await call(fake, "GET", "/health", headers={"Authorization": f"Bearer {KEY}"})).status_code == 200


async def test_open_fake_accepts_any_route_without_a_key() -> None:
    fake = FakeBasalt()
    assert (await call(fake, "GET", "/v1/models")).status_code == 200
    assert (await call(fake, "POST", "/sleep", json_body={})).status_code == 200


async def test_control_route_without_json_content_type_is_415() -> None:
    fake = FakeBasalt(api_key=KEY)
    request = httpx.Request(
        "POST", URL + "/sleep", content=b"{}", headers={"Authorization": f"Bearer {KEY}", "Content-Type": "text/plain"}
    )
    assert (await fake.transport.handle_async_request(request)).status_code == 415


async def test_control_route_with_origin_header_is_403() -> None:
    fake = FakeBasalt(api_key=KEY)
    response = await call(fake, "POST", "/sleep", json_body={}, headers={"Origin": "http://evil.test"})
    assert response.status_code == 403


async def test_sleep_and_wake_reject_non_empty_bodies() -> None:
    fake = FakeBasalt(api_key=KEY)
    assert (await call(fake, "POST", "/sleep", json_body={"force": True})).status_code == 400
    assert fake.asleep is False
    assert (await call(fake, "POST", "/wake", json_body={"now": 1})).status_code == 400
    assert (await call(fake, "POST", "/sleep", json_body={})).status_code == 200
    assert fake.asleep is True
    assert (await call(fake, "POST", "/wake", json_body={})).status_code == 200
    assert fake.asleep is False


async def test_control_routes_answer_409_while_busy() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.busy = True
    for path in ("/sleep", "/wake", "/v1/load", "/v1/unload"):
        response = await call(fake, "POST", path, json_body={})
        assert response.status_code == 409
        assert response.json() == {"status": "busy"}
    assert fake.asleep is False and fake.loaded is None


async def test_load_unknown_model_is_404_and_known_model_loads() -> None:
    fake = FakeBasalt(api_key=KEY)
    assert (await call(fake, "POST", "/v1/load", json_body={"model": "nope"})).status_code == 404
    assert fake.loaded is None
    assert (await call(fake, "POST", "/v1/load", json_body={"model": "test-model"})).status_code == 200
    assert fake.loaded == "test-model"
    assert (await call(fake, "POST", "/v1/unload", json_body={})).status_code == 200
    assert fake.loaded is None


async def test_load_without_model_loads_the_first_configured_model() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.models_configured = ["alpha", "beta"]
    assert (await call(fake, "POST", "/v1/load", json_body={})).status_code == 200
    assert fake.loaded == "alpha"


async def test_chat_script_fifo_with_last_entry_repeating() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(ChatScript(deltas=[{"content": "first"}]))
    fake.chat_script.append(ChatScript(deltas=[{"content": "second"}], finish_reason="length"))
    bodies = []
    for _ in range(3):
        response = await call(fake, "POST", "/v1/chat/completions", json_body={"stream": True})
        assert response.status_code == 200
        bodies.append(sse_frames(response))
    assert bodies[0][0]["choices"][0]["delta"] == {"content": "first"}
    assert bodies[1][0]["choices"][0]["delta"] == {"content": "second"}
    assert bodies[2] == bodies[1]  # the last script repeats


async def test_chat_script_frame_order_deltas_finish_usage_done() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(
        ChatScript(
            deltas=[{"content": "a"}, {"reasoning_content": "t"}], finish_reason="stop", usage={"total_tokens": 2}
        )
    )
    frames = sse_frames(await call(fake, "POST", "/v1/chat/completions", json_body={}))
    assert frames[0]["choices"][0]["delta"] == {"content": "a"}
    assert frames[1]["choices"][0]["delta"] == {"reasoning_content": "t"}
    assert frames[2]["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
    assert frames[3] == {"choices": [], "usage": {"total_tokens": 2}}


async def test_chat_script_error_status_and_text() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(ChatScript(deltas=[], status=400, error_text="prompt exceeds context"))
    response = await call(fake, "POST", "/v1/chat/completions", json_body={})
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "prompt exceeds context"}}


async def test_raw_script_frames_tokens_then_final() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.raw_script.append(RawScript(pieces=["He", "y"], finish_reason="stop"))
    frames = sse_frames(await call(fake, "POST", "/api/extra/generate/stream", json_body={"prompt": "p"}))
    assert [frame["token"] for frame in frames[:2]] == ["He", "y"]
    final = frames[2]
    assert final == {"text": "Hey", "events": None, "finish_reason": "stop"}


async def test_raw_script_repeats_last_entry() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.raw_script.append(RawScript(pieces=["one"]))
    fake.raw_script.append(RawScript(pieces=["two"]))
    first = sse_frames(await call(fake, "POST", "/api/extra/generate/stream", json_body={}))
    second = sse_frames(await call(fake, "POST", "/api/extra/generate/stream", json_body={}))
    third = sse_frames(await call(fake, "POST", "/api/extra/generate/stream", json_body={}))
    assert first[0]["token"] == "one"
    assert second[0]["token"] == "two"
    assert third == second


async def test_raw_script_error_status_and_text() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.raw_script.append(RawScript(pieces=[], status=503, error_text="engine starting"))
    response = await call(fake, "POST", "/api/extra/generate/stream", json_body={})
    assert response.status_code == 503
    assert response.json() == {"error": {"message": "engine starting"}}


async def test_empty_script_queues_answer_500() -> None:
    fake = FakeBasalt(api_key=KEY)
    assert (await call(fake, "POST", "/v1/chat/completions", json_body={})).status_code == 500
    assert (await call(fake, "POST", "/api/extra/generate/stream", json_body={})).status_code == 500


async def test_tokenize_route_counts_characters() -> None:
    fake = FakeBasalt(api_key=KEY)
    response = await call(fake, "POST", "/tokenize", json_body={"content": "abcd"})
    assert response.status_code == 200
    assert response.json() == {"tokens": [4]}


async def test_call_log_records_method_path_body_and_auth() -> None:
    fake = FakeBasalt(api_key=KEY)
    await call(fake, "GET", "/v1/status", headers={"Authorization": f"Bearer {KEY}"})
    await call(fake, "POST", "/sleep", json_body={}, headers={"Authorization": f"Bearer {KEY}"})
    await call(fake, "GET", "/api/logs?after=2&limit=5", auth=False)
    request = httpx.Request("POST", URL + "/v1/load", content=b"not json", headers={"Authorization": f"Bearer {KEY}"})
    await fake.transport.handle_async_request(request)
    assert fake.calls == [
        ("GET", "/v1/status", None, f"Bearer {KEY}"),
        ("POST", "/sleep", {}, f"Bearer {KEY}"),
        ("GET", "/api/logs?after=2&limit=5", None, None),
        ("POST", "/v1/load", None, f"Bearer {KEY}"),  # unparsable body recorded as None
    ]


async def test_health_starting_flag_answers_503() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.starting = True
    response = await call(fake, "GET", "/health")
    assert response.status_code == 503
    assert response.json() == {"status": "starting"}
    fake.starting = False
    assert (await call(fake, "GET", "/health")).status_code == 200


async def test_client_helper_is_bound_to_the_fake() -> None:
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        assert await basalt.version() == fake.version
    assert fake.calls == [("GET", "/api/extra/version", None, f"Bearer {KEY}")]


async def test_down_refuses_every_connection_until_the_engine_is_back() -> None:
    """``down`` models an engine that is not running: every route is a transport failure until cleared."""
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        fake.down = True
        with pytest.raises(BasaltError) as excinfo:
            await basalt.health()
        with pytest.raises(BasaltError):
            await basalt.version()
        assert (excinfo.value.status, excinfo.value.kind) == (0, "transport")
        fake.down = False
        assert isinstance(await basalt.health(), dict)
