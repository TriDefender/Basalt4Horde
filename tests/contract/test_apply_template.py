"""Contract tests for ``BasaltClient.apply_template`` driven through ``httpx.MockTransport``.

Covers the request shape (POST, Bearer key, optional fields only when given),
the rendered prompt returned from a 2xx body, and the failures: a non-2xx
status and a 2xx body whose ``prompt`` is missing or not a string.
"""

import json
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError

KEY = "fake-basalt-key"
MESSAGES = [{"role": "user", "content": "hi"}]


def template_transport(payload: Any, *, status: int = 200) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """A transport answering every request with ``payload`` while recording the requests."""
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler), requests


async def test_posts_to_apply_template_with_bearer_key_and_only_messages() -> None:
    transport, requests = template_transport({"prompt": "rendered"})
    async with BasaltClient("http://basalt.test", api_key=KEY, transport=transport) as basalt:
        await basalt.apply_template(MESSAGES)
    (request,) = requests
    assert request.method == "POST"
    assert request.url.path == "/apply-template"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content) == {"messages": MESSAGES}


async def test_optional_fields_are_sent_only_when_given() -> None:
    transport, requests = template_transport({"prompt": "rendered"})
    async with BasaltClient("http://basalt.test", api_key=KEY, transport=transport) as basalt:
        await basalt.apply_template(MESSAGES)
        await basalt.apply_template(
            MESSAGES,
            model="test-model",
            chat_template_kwargs={"enable_thinking": False},
            reasoning_effort="high",
        )
    assert json.loads(requests[0].content) == {"messages": MESSAGES}
    assert json.loads(requests[1].content) == {
        "messages": MESSAGES,
        "model": "test-model",
        "chat_template_kwargs": {"enable_thinking": False},
        "reasoning_effort": "high",
    }


async def test_returns_the_prompt_string_from_a_200_body() -> None:
    rendered = "<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant\n"
    transport, _ = template_transport({"prompt": rendered})
    async with BasaltClient("http://basalt.test", transport=transport) as basalt:
        assert await basalt.apply_template(MESSAGES) == rendered


async def test_non_2xx_status_raises_basalt_error() -> None:
    transport, _ = template_transport({"error": "boom"}, status=500)
    async with BasaltClient("http://basalt.test", transport=transport) as basalt:
        with pytest.raises(BasaltError) as excinfo:
            await basalt.apply_template(MESSAGES)
    assert (excinfo.value.status, excinfo.value.kind) == (500, "http")


@pytest.mark.parametrize("payload", [{"prompt": 5}, {"prompt": None}, {"text": "rendered"}, ["rendered"], "rendered"])
async def test_200_body_without_a_string_prompt_raises_basalt_error(payload: Any) -> None:
    transport, _ = template_transport(payload)
    async with BasaltClient("http://basalt.test", transport=transport) as basalt:
        with pytest.raises(BasaltError) as excinfo:
            await basalt.apply_template(MESSAGES)
    assert (excinfo.value.status, excinfo.value.kind) == (200, "http")
