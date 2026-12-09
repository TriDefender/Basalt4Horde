"""Seam tests: the fake Basalt's chat stream, read through the client, assembles with the core assembler.

The fake, the client and the assembler are owned by different tasks and are each green on their own; these tests pin
the wire shape they share (`choices[0].delta` is the delta object), which is exactly what the real engine sends.
"""

from __future__ import annotations

import asyncio

from basalt_worker.adapters.basalt_client import BasaltClient
from basalt_worker.core.chat_jobs import assemble_message
from tests.contract.fake_basalt import ChatScript, FakeBasalt


async def test_fake_chat_stream_assembles_through_the_client() -> None:
    fake = FakeBasalt()
    fake.chat_script.append(
        ChatScript(
            deltas=[
                {"reasoning_content": "think"},
                {"content": "Hi "},
                {"content": "there"},
                {
                    "tool_calls": [
                        {"index": 0, "id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{"}}
                    ]
                },
                {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]},
            ],
            finish_reason="tool_calls",
            usage={"completion_tokens": 3},
        )
    )

    async with fake.client() as client:
        result = await client.chat_stream({"model": "test-model", "messages": []})

    assert result.error is None and result.status == 200 and not result.stopped
    assembled = assemble_message(result.chunks)
    assert assembled.message["content"] == "Hi there"
    assert assembled.message["reasoning_content"] == "think"
    assert assembled.message["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
    ]
    assert assembled.finish_reason == "tool_calls"
    assert assembled.usage == {"completion_tokens": 3}


async def test_a_delta_written_as_a_frame_is_unwrapped() -> None:
    fake = FakeBasalt()
    fake.chat_script.append(ChatScript(deltas=[{"delta": {"content": "Hi"}}]))

    async with fake.client() as client:
        result = await client.chat_stream({"model": "test-model", "messages": []})

    assert assemble_message(result.chunks).message["content"] == "Hi"


async def test_a_stopped_stream_delivers_only_what_was_read() -> None:
    fake = FakeBasalt()
    fake.chat_script.append(ChatScript(deltas=[{"content": "1"}, {"content": "2"}, {"content": "3"}]))

    async with fake.client() as client:
        result = await client.chat_stream(
            {"model": "test-model", "messages": []}, stop_when=lambda chunks: len(chunks) >= 2
        )

    assert result.stopped is True
    assert assemble_message(result.chunks).message["content"] == "12"


def test_client_type_is_what_the_fake_hands_out() -> None:
    assert isinstance(FakeBasalt().client(), BasaltClient)


async def test_on_chunk_is_awaited_per_chunk_in_order_and_can_cancel() -> None:
    fake = FakeBasalt()
    fake.chat_script.append(ChatScript(deltas=[{"content": "1"}, {"content": "2"}, {"content": "3"}]))
    cancel = asyncio.Event()
    seen: list[str] = []

    async def on_chunk(chunk: dict) -> None:
        seen.append(chunk["choices"][0]["delta"].get("content", ""))
        if len(seen) == 2:
            cancel.set()

    async with fake.client() as client:
        result = await client.chat_stream({"model": "test-model", "messages": []}, cancel=cancel, on_chunk=on_chunk)

    assert seen == ["1", "2"]
    assert result.stopped is True
    assert assemble_message(result.chunks).message["content"] == "12"
