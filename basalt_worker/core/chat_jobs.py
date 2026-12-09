"""Chat-job mapping: the horde's OpenAI-shaped payload onto Basalt's chat completion.

A chat job carries messages, tools, response_format, reasoning_effort and
stream_progress. This module is the pure half of the runner: it builds the
`POST /v1/chat/completions` request, salvages JSON replies, and assembles a
streamed reply from parsed SSE chunks into the message the horde submits. The
runner (plan §3.5 `run_chat_job`) owns all I/O around it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from basalt_worker.core.samplers import clamp_samplers

EFFORT_MAP: dict[str, str] = {"minimal": "low", "xhigh": "max"}  # horde effort -> Basalt effort
STOP_LIMIT = 4  # OpenAI `stop` list cap (the horde chat cap is also 4)
VALID_FINISH: tuple[str, ...] = ("stop", "length", "content_filter", "tool_calls")

_MIN_TOKENS = 16
_DEFAULT_TOKENS = 512


@dataclass
class ChatBuild:
    """The engine request for a chat job plus what the caller needs around it."""

    request: dict[str, Any]
    client_streams: bool
    dropped: list[str] = field(default_factory=list)


@dataclass
class Assembled:
    """A reply assembled from stream deltas, in the shape the horde submits."""

    message: dict[str, Any]
    finish_reason: str
    usage: dict[str, Any]
    chunks: int


def strip_images(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The messages without image parts: text parts joined into one string (None when empty).

    A text-only worker cannot read images, and a content array that only carried
    them would otherwise arrive at the engine as an unsupported shape. Messages
    whose content is not a list pass through untouched; other keys are preserved.
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            parts = [
                c
                for c in content
                if not (isinstance(c, dict) and ("image" in c or "image_url" in c or c.get("type") == "image_url"))
            ]
            joined = "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in parts)
            m = {**m, "content": joined or None}
        else:
            m = {**m}
        out.append(m)
    return out


def _max_tokens(raw: Any, cap: int) -> int:
    """The engine's max_tokens: a missing or non-numeric value means 512, clamped to [16, cap]."""
    value = int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0
    return max(_MIN_TOKENS, min(value or _DEFAULT_TOKENS, cap))


def build_chat_request(
    payload: Mapping[str, Any],
    *,
    engine_model: str,
    vision: bool,
    max_length_cap: int,
    messages: Sequence[Mapping[str, Any]] | None = None,
) -> ChatBuild:
    """Map a horde chat payload onto a Basalt `POST /v1/chat/completions` request.

    `messages` is the caller-fetched list (e.g. from a signed messages_url) and
    beats the payload's own messages; None means payload["messages"] or []. On a
    non-vision engine image parts are stripped. Sampling parameters are forwarded
    when the engine accepts them (a negative penalty means "reward"); a value past
    the engine's range is clipped to that bound. Stop sequences
    beyond four are cut and reported in `dropped`.
    """
    if messages is None:
        messages = payload.get("messages") or []
    if not vision:
        messages = strip_images(messages)
    request: dict[str, Any] = {
        "model": engine_model,
        "messages": messages,
        "max_tokens": _max_tokens(payload.get("max_length"), max_length_cap),
        "stream": bool(payload.get("stream_progress")),
    }
    for name in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
        if payload.get(name) is not None:
            request[name] = payload[name]
    dropped = clamp_samplers(request)
    if payload.get("stop_sequence"):
        stops = [s for s in payload["stop_sequence"] if s]
        request["stop"] = stops[:STOP_LIMIT]
        dropped.extend(stops[STOP_LIMIT:])
    if payload.get("seed"):
        request["seed"] = payload["seed"]
    effort = payload.get("reasoning_effort")
    if effort:
        request["reasoning_effort"] = EFFORT_MAP.get(effort, effort)
        if request["reasoning_effort"] == "none":
            # Basalt: reasoning_effort "none" on a reasoning model = no thinking
            request["chat_template_kwargs"] = {"enable_thinking": False}
    if payload.get("tools"):
        request["tools"] = payload["tools"]
        if payload.get("tool_choice") is not None:
            request["tool_choice"] = payload["tool_choice"]
        if payload.get("parallel_tool_calls") is not None:
            request["parallel_tool_calls"] = payload["parallel_tool_calls"]
    if payload.get("response_format"):
        # both together: the backend's grammar allows either a tool call or the JSON value
        request["response_format"] = payload["response_format"]
    return ChatBuild(request=request, client_streams=bool(payload.get("stream_progress")), dropped=dropped)


def coerce_json_content(text: str) -> str | None:
    """Return `text` as valid JSON, or extract the first JSON object/array from it.

    The horde rejects chat submissions with response_format json_object/json_schema
    when the reply content is not parseable JSON (ChatSubmitNonconformant). Models
    sometimes wrap JSON in markdown fences or add preamble text, so we salvage what
    we can before the caller faults the job. None when nothing parses or `text` is
    empty.
    """
    if not text:
        return None
    stripped = text.strip()
    try:
        json.loads(stripped)
        return stripped
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    m = re.search(r"```(?:json)?\s*\n?(.*?)```", stripped, re.DOTALL | re.IGNORECASE)
    if m:
        candidate = m.group(1).strip()
        try:
            json.loads(candidate)
            return candidate
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = stripped.find(opener)
        end = stripped.rfind(closer)
        if start >= 0 and end > start:
            candidate = stripped[start : end + 1]
            try:
                json.loads(candidate)
                return candidate
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
    return None


def map_finish_reason(finish: Any, has_tool_calls: bool) -> str:
    """The horde's finish_reason for a reply: a call overrides (except "length"), unknown -> "stop"."""
    if has_tool_calls and finish != "length":
        return "tool_calls"
    if finish not in VALID_FINISH:
        return "stop"
    return str(finish)


def assemble_message(deltas: Iterable[Mapping[str, Any]], *, parallel_tool_calls: bool | None = None) -> Assembled:
    """Assemble a reply from parsed OpenAI stream chunks (the pure half of stream accumulation).

    Each delta is a chunk like {"choices": [{"delta": {...}, "finish_reason": ...}],
    "usage": {...}?}. Content and reasoning are concatenated; tool-call fragments
    are merged per slot by "index" (id, function.name and function.arguments are
    concatenated; a slot that never got a name is dropped). With
    `parallel_tool_calls` False only the first call is kept. The finish_reason is
    the last non-null one, mapped through `map_finish_reason`.
    """
    content_acc: list[str] = []
    reasoning_acc: list[str] = []
    slots: list[dict[str, Any]] = []
    finish: Any = None
    usage: dict[str, Any] = {}
    chunks = 0
    for chunk in deltas:
        if chunk.get("usage"):
            usage = chunk["usage"]
        choice = (chunk.get("choices") or [{}])[0]
        delta = choice.get("delta") or {}
        piece = delta.get("content") or ""
        rpiece = delta.get("reasoning_content") or delta.get("reasoning") or ""
        if piece:
            content_acc.append(piece)
        if rpiece:
            reasoning_acc.append(rpiece)
        if piece or rpiece:
            chunks += 1
        for tc in delta.get("tool_calls") or []:
            index = tc.get("index") or 0
            while len(slots) <= index:
                slots.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            slot = slots[index]
            if tc.get("id"):
                slot["id"] += tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] += fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]
        if choice.get("finish_reason"):
            finish = choice["finish_reason"]
    calls = [s for s in slots if s["function"]["name"]]
    if parallel_tool_calls is False and len(calls) > 1:
        calls = calls[:1]
    message: dict[str, Any] = {"role": "assistant", "content": "".join(content_acc) or None}
    if "".join(reasoning_acc):
        message["reasoning_content"] = "".join(reasoning_acc)
    if calls:
        message["tool_calls"] = calls
    return Assembled(
        message=message,
        finish_reason=map_finish_reason(finish, bool(calls)),
        usage=usage,
        chunks=chunks,
    )
