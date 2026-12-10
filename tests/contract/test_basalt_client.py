"""Contract tests for ``BasaltClient`` driven through the fake Basalt transport.

Proves header behaviour (Bearer key everywhere except ``/health``), probe
shapes, the SSE parsers (deltas, usage, ``[DONE]``, keep-alive comments,
cancel/stop mid-stream), error classification on the wire, control-route
bodies and the transport-error path.
"""

import asyncio
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from tests.contract.fake_basalt import ChatScript, FakeBasalt, RawScript

KEY = "fake-basalt-key"


class CapturingTransport(httpx.AsyncBaseTransport):
    """Delegates to another transport while recording every request's headers."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self.inner.handle_async_request(request)


def sse_transport(status: int = 200, body: str = "", *, raise_error: bool = False) -> httpx.MockTransport:
    """A one-shot transport answering every request with raw SSE text or a connection failure."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if raise_error:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(status, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"})

    return httpx.MockTransport(handler)


async def test_authorization_header_on_probes_but_never_on_health() -> None:
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        await basalt.health()
        await basalt.version()
        await basalt.models()
    assert fake.calls == [
        ("GET", "/health", None, None),
        ("GET", "/api/extra/version", None, f"Bearer {KEY}"),
        ("GET", "/v1/models", None, f"Bearer {KEY}"),
    ]


async def test_no_authorization_header_when_client_has_no_key() -> None:
    fake = FakeBasalt()
    async with fake.client() as basalt:
        await basalt.health()
        await basalt.status()
    assert [call[3] for call in fake.calls] == [None, None]


async def test_health_returns_starting_dict_on_503_without_raising() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.starting = True
    async with fake.client() as basalt:
        assert await basalt.health() == {"status": "starting"}


async def test_truncated_reply_does_not_prevent_next_request() -> None:
    replies = iter([b'{"status":', b'{"status":', b'{"status":"ok"}'])
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=next(replies)))
    async with BasaltClient("http://basalt.test", transport=transport) as basalt:
        with pytest.raises(BasaltError):
            await basalt.health()
        with pytest.raises(BasaltError):
            await basalt.wake()
        assert await basalt.health() == {"status": "ok"}


async def test_health_ok_shape_matches_engine_state() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.loaded = "test-model"
    fake.load_percent = 100.0
    async with fake.client() as basalt:
        body = await basalt.health()
    assert body == {
        "status": "ok",
        "max_context": 65536,
        "model": "test-model",
        "images": True,
        "api_key": True,
        "loaded": True,
        "loading": False,
        "service": "basalt",
        "percent": 100.0,
        "swap": None,
    }


async def test_probe_shapes_models_status_props_slots() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.concurrency = 2
    row = {
        "id": "test-model",
        "object": "model",
        "owned_by": "basalt",
        "status": {"value": "unloaded"},
        "asleep": False,
        "meta": {"n_ctx": 65536},
        "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
    }
    async with fake.client() as basalt:
        assert await basalt.models() == [row]
        assert await basalt.status() == {
            "service": "basalt",
            "model": None,
            "loaded": False,
            "loading": False,
            "asleep": False,
            "external_sleep": False,
            "structured_output": {"constrained_decoding": True},
            "context": {"native": 65536, "max_positions": 65536},
            "concurrency": {"serving": 2, "requested": 2},
            "vision": {"enabled": True, "available": True},
            "models": [row],
        }
        assert await basalt.props() == {
            "default_generation_settings": {"n_ctx": 65536},
            "total_slots": 2,
            "model_alias": None,
            "modalities": {"vision": True, "video": False},
            "is_sleeping": False,
        }
        assert await basalt.slots() == [{"slot": 0, "busy": False}, {"slot": 1, "busy": False}]
    fake.busy = True
    async with fake.client() as basalt:
        assert await basalt.slots() == [{"slot": 0, "busy": True}, {"slot": 1, "busy": False}]


async def test_models_row_hides_image_modality_without_vision() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.vision = False
    async with fake.client() as basalt:
        (row,) = await basalt.models()
    assert row["architecture"]["input_modalities"] == ["text"]


async def test_logs_query_string_and_shape() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.log_lines = ["[server] one", "[server] two", "[server] three"]
    async with fake.client() as basalt:
        assert await basalt.logs(after=1, limit=1) == {"lines": ["[server] two"], "last": 3}
        assert await basalt.logs() == {"lines": fake.log_lines[:200], "last": 3}
    assert fake.calls[-2][1] == "/api/logs?after=1&limit=1"
    assert fake.calls[-1][1] == "/api/logs?limit=200"


async def test_version_probe_shape() -> None:
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        assert await basalt.version() == {"result": "KoboldCpp", "version": "1.122.1-basalt-raw"}


async def test_chat_stream_parses_deltas_and_usage_in_order_and_forces_stream_true() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(
        ChatScript(
            deltas=[{"content": "Hel"}, {"content": "lo"}],
            finish_reason="stop",
            usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        )
    )
    async with fake.client() as basalt:
        result = await basalt.chat_stream({"messages": [{"role": "user", "content": "hi"}]})
    assert result.status == 200
    assert result.error is None
    assert result.stopped is False
    assert [chunk["choices"][0]["delta"] for chunk in result.chunks[:2]] == [{"content": "Hel"}, {"content": "lo"}]
    assert result.chunks[2]["choices"][0]["finish_reason"] == "stop"
    assert result.chunks[3]["usage"] == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    assert len(result.chunks) == 4
    body = fake.calls[-1][2]
    assert body is not None and body["stream"] is True


async def test_x_client_request_id_header_sent_only_when_given() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(ChatScript(deltas=[{"content": "x"}]))
    capture = CapturingTransport(fake.transport)
    async with BasaltClient("http://fakebasalt.test", api_key=KEY, transport=capture) as basalt:
        await basalt.chat_stream({"messages": []}, request_id="job-9")
        assert capture.requests[-1].headers["x-client-request-id"] == "job-9"
        await basalt.chat_stream({"messages": []})
        assert "x-client-request-id" not in capture.requests[-1].headers


async def test_keep_alive_comments_and_unparsable_lines_are_skipped() -> None:
    body = "\n\n".join(
        [
            ": keep-alive ping",
            "data: {broken json",
            'data: {"choices": [{"index": 0, "delta": {"content": "a"}}]}',
            "data: notjson",
            'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}',
        ]
    )
    async with BasaltClient("http://basalt.test", transport=sse_transport(body=body)) as basalt:
        result = await basalt.chat_stream({})
    assert [chunk["choices"][0].get("delta", {}).get("content") for chunk in result.chunks] == ["a", None]
    assert result.stopped is False and result.error is None


async def test_done_marker_ends_stream_ignoring_later_frames() -> None:
    body = "\n\n".join(
        [
            'data: {"choices": [{"index": 0, "delta": {"content": "a"}}]}',
            "data: [DONE]",
            'data: {"choices": [{"index": 0, "delta": {"content": "after-done"}}]}',
            "data: [DONE]",
        ]
    )
    async with BasaltClient("http://basalt.test", transport=sse_transport(body=body)) as basalt:
        result = await basalt.chat_stream({})
    assert len(result.chunks) == 1
    assert result.chunks[0]["choices"][0]["delta"] == {"content": "a"}


async def test_cancel_event_set_mid_stream_stops_reading() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(ChatScript(deltas=[{"content": "1"}, {"content": "2"}, {"content": "3"}]))
    cancel = asyncio.Event()

    def set_cancel_on_first_chunk(chunks: list[dict[str, Any]]) -> bool:
        if chunks:
            cancel.set()
        return False

    async with fake.client() as basalt:
        result = await basalt.chat_stream({}, cancel=cancel, stop_when=set_cancel_on_first_chunk)
    assert result.stopped is True
    assert result.error is None
    assert len(result.chunks) == 2  # the chunk that set the event plus the first one evaluated after it


async def test_stop_when_stops_at_chunk_count() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(
        ChatScript(deltas=[{"content": "1"}, {"content": "2"}, {"content": "3"}], finish_reason="length")
    )
    async with fake.client() as basalt:
        result = await basalt.chat_stream({}, stop_when=lambda chunks: len(chunks) >= 2)
    assert result.stopped is True
    assert len(result.chunks) == 2
    assert all("finish_reason" not in chunk["choices"][0] for chunk in result.chunks)


@pytest.mark.parametrize(
    ("status", "error_text", "kind"),
    [
        (400, "sampler tfs requires --more-samplers on", "more_samplers"),
        (400, "top_k 1..64 required, got 128", "top_k_clamp"),
        (400, "failed to compile grammar", "grammar"),
        (400, "prompt exceeds context", "overflow"),
        (400, "request context is too long", "overflow"),
        (401, "invalid key", "auth"),
        (409, "engine busy", "busy"),
        (503, "engine starting", "starting"),
    ],
)
async def test_chat_stream_classifies_error_bodies_without_raising(status: int, error_text: str, kind: str) -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.chat_script.append(ChatScript(deltas=[], status=status, error_text=error_text))
    async with fake.client() as basalt:
        result = await basalt.chat_stream({"messages": []})
    assert result.status == status
    assert result.chunks == []
    assert result.stopped is False
    assert result.error is not None
    assert (result.error.status, result.error.kind) == (status, kind)


async def test_plain_probe_raises_classified_errors() -> None:
    def starting_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "warming up"}})

    fake = FakeBasalt(api_key=KEY)
    async with BasaltClient("http://fakebasalt.test", transport=fake.transport) as keyless:
        with pytest.raises(BasaltError) as excinfo:
            await keyless.models()  # no key on the client, the fake demands one
        assert (excinfo.value.status, excinfo.value.kind) == (401, "auth")
    async with BasaltClient("http://basalt.test", transport=httpx.MockTransport(starting_handler)) as basalt:
        with pytest.raises(BasaltError) as excinfo:
            await basalt.status()
        assert (excinfo.value.status, excinfo.value.kind) == (503, "starting")


async def test_raw_stream_pieces_final_text_and_finish_reason() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.raw_script.append(RawScript(pieces=["He", "llo"], finish_reason="length"))
    async with fake.client() as basalt:
        result = await basalt.raw_stream({"prompt": "hi"})
    assert result.pieces == ["He", "llo"]
    assert result.text == "Hello"
    assert result.finish_reason == "length"
    assert (result.status, result.error, result.stopped) == (200, None, False)


async def test_raw_stream_stop_when_stops_before_final_frame() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.raw_script.append(RawScript(pieces=["a", "b", "c"]))
    async with fake.client() as basalt:
        result = await basalt.raw_stream({"prompt": "hi"}, stop_when=lambda pieces: len(pieces) >= 1)
    assert result.stopped is True
    assert result.pieces == ["a"]
    assert result.text is None
    assert result.finish_reason is None


async def test_raw_stream_classifies_errors() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.raw_script.append(RawScript(pieces=[], status=400, error_text="prompt too long for the model"))
    async with fake.client() as basalt:
        result = await basalt.raw_stream({"prompt": "hi"})
    assert result.pieces == []
    assert result.text is None
    assert result.error is not None
    assert (result.error.status, result.error.kind) == (400, "overflow")


async def test_load_unload_with_and_without_model() -> None:
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        assert await basalt.load("test-model") == {"status": "loaded"}
        assert fake.loaded == "test-model"
        assert await basalt.unload() == {"status": "unloaded"}
        assert fake.loaded is None
        assert await basalt.load() == {"status": "loaded"}  # no model: the server's default entry
        assert fake.loaded == "test-model"
    assert fake.calls[-3][2] == {"model": "test-model"}
    assert fake.calls[-2][2] == {}
    assert fake.calls[-1][2] == {}


async def test_sleep_and_wake_send_empty_json_object() -> None:
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        assert await basalt.sleep() == {"status": "asleep"}
        assert fake.asleep is True
        assert await basalt.wake() == {"status": "awake"}
        assert fake.asleep is False
    assert fake.calls[-2][2] == {}
    assert fake.calls[-1][2] == {}


async def test_busy_control_route_raises_busy_error() -> None:
    fake = FakeBasalt(api_key=KEY)
    fake.busy = True
    async with fake.client() as basalt:
        with pytest.raises(BasaltError) as excinfo:
            await basalt.sleep()
    assert (excinfo.value.status, excinfo.value.kind) == (409, "busy")


async def test_tokenize_returns_token_ids() -> None:
    fake = FakeBasalt(api_key=KEY)
    async with fake.client() as basalt:
        assert await basalt.tokenize("hello world") == [11]
    assert fake.calls[-1][2] == {"content": "hello world"}


async def test_transport_failure_raises_for_plain_calls_and_reports_for_streams() -> None:
    async with BasaltClient("http://basalt.test", transport=sse_transport(raise_error=True)) as basalt:
        for call in (basalt.health, basalt.version, basalt.load, lambda: basalt.tokenize("x")):
            with pytest.raises(BasaltError) as excinfo:
                await call()
            assert (excinfo.value.status, excinfo.value.kind) == (0, "transport")
        chat = await basalt.chat_stream({"messages": []})
        assert (chat.status, chat.chunks, chat.stopped) == (0, [], False)
        assert chat.error is not None and (chat.error.status, chat.error.kind) == (0, "transport")
        raw = await basalt.raw_stream({"prompt": "hi"})
        assert raw.status == 0 and raw.pieces == []
        assert raw.error is not None and (raw.error.status, raw.error.kind) == (0, "transport")
