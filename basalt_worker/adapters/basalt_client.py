"""Async client for the Basalt engine's HTTP API.

Everything the bridge needs from the engine lives here: plain probes
(``/health``, ``/v1/status``, ...), control routes (load/unload/sleep/wake),
SSE token streams (OpenAI chat completions and KoboldCpp raw generate) and a
single error classifier so callers only ever see ``BasaltError(status, kind)``.
HTTP statuses are classified, never raised, for streams; plain probes raise.
Base URL and API key are constructor arguments (G7 generic); no network is
touched in tests because a transport can be injected (``httpx.MockTransport``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

#: Kinds a failure can be classified into, documented for callers.
#: ``overflow``: prompt/context too long. ``more_samplers``: optional sampler refused.
#: ``top_k_clamp``: ``top_k`` outside 1..64. ``grammar``: GBNF compile error.
#: ``auth``: missing/wrong key. ``busy``: engine serving, control refused.
#: ``starting``: server up, engine still loading. ``http``: any other HTTP status.
#: ``transport``: connection/protocol failure before or during a request.
_ERROR_KINDS = (
    "overflow",
    "more_samplers",
    "top_k_clamp",
    "grammar",
    "auth",
    "busy",
    "starting",
    "http",
    "transport",
)

_JSON = "application/json"


class BasaltError(Exception):
    """A classified failure while talking to Basalt.

    ``status`` is the HTTP status, or 0 when the transport failed before any
    response headers arrived. ``kind`` is one of the documented kinds above.
    Raised by the plain probes and control routes; returned inside stream
    results (streams never raise for HTTP statuses or transport errors).
    """

    status: int
    kind: str

    def __init__(self, status: int, kind: str) -> None:
        super().__init__(f"basalt {kind} (status {status})")
        self.status = status
        self.kind = kind


@dataclass
class ChatStreamResult:
    """Outcome of one ``POST /v1/chat/completions`` SSE call."""

    chunks: list[
        dict[str, Any]
    ]  # every parsed SSE JSON object in order (delta frames AND usage frames AND the final frame)
    status: int  # HTTP status of the response (0 when the transport failed before headers)
    error: BasaltError | None
    stopped: bool  # True when reading ended because `cancel` was set or `stop_when` returned True


@dataclass
class RawStreamResult:
    """Outcome of one ``POST /api/extra/generate/stream`` SSE call."""

    pieces: list[str]  # the "token" pieces in order
    text: str | None  # the final frame's full "text" when one arrived
    finish_reason: str | None
    status: int
    error: BasaltError | None
    stopped: bool


#: Receives the chunks parsed so far; returning True ends the stream.
StopWhenChat = Callable[[list[dict[str, Any]]], bool]
#: Awaited once per parsed chunk, before the cancel/stop checks: the hook that forwards deltas while generating.
OnChunk = Callable[[dict[str, Any]], Awaitable[None]]
#: Receives the raw pieces collected so far; returning True ends the stream.
StopWhenRaw = Callable[[list[str]], bool]


def _classify(status: int, body_text: str) -> str:
    """Classify an HTTP failure from its status plus lowercased body text.

    The order follows the engine's behaviour: identity first, then the 400
    sampler/grammar/overflow causes (first keyword wins), then busy/starting.
    """
    text = body_text.lower()
    if status in (401, 403):
        return "auth"
    if status == 400:
        if "more-samplers" in text:
            return "more_samplers"
        if "top_k 1..64" in text:
            return "top_k_clamp"
        if "grammar" in text:
            return "grammar"
        if any(marker in text for marker in ("context", "prompt", "too long", "exceeds")):
            return "overflow"
    if status == 409:
        return "busy"
    if status == 503:
        return "starting"
    return "http"


class BasaltClient:
    """Thin async client for one Basalt server (base URL + optional key).

    ``timeout`` is ``(connect, read)`` in seconds. ``transport`` exists for
    tests (``httpx.MockTransport``); when omitted the client uses the network.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: tuple[float, float] = (30.0, 120.0),
    ) -> None:
        self._api_key = api_key
        connect, read = timeout
        self._request_deadline = connect + read
        self._client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=httpx.Timeout(connect=connect, read=read, write=read, pool=read),
        )

    async def __aenter__(self) -> BasaltClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release the underlying HTTP connection pool."""
        await self._client.aclose()

    def _headers(self, *, auth: bool, request_id: str | None = None) -> dict[str, str]:
        """Per-request headers: JSON content type, Bearer key unless suppressed, optional stream id."""
        headers = {"Content-Type": _JSON}
        if auth and self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        if request_id is not None:
            headers["x-client-request-id"] = request_id
        return headers

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        expect_rows: bool = False,
    ) -> Any:
        """Send one plain request; return the parsed JSON body or raise BasaltError."""
        try:
            async with asyncio.timeout(self._request_deadline):
                response = await self._client.request(
                    method, path, headers=self._headers(auth=auth), params=params, json=json_body
                )
        except (TimeoutError, httpx.HTTPError) as exc:
            raise BasaltError(0, "transport") from exc
        if not 200 <= response.status_code < 300:
            raise BasaltError(response.status_code, _classify(response.status_code, response.text))
        body = self._decode_reply(response)
        if expect_rows:
            if isinstance(body, list) and all(isinstance(row, dict) for row in body):
                return body
        elif isinstance(body, dict):
            return body
        raise BasaltError(response.status_code, "http")

    @staticmethod
    def _decode_reply(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise BasaltError(response.status_code, "http") from exc

    # --- probes ---------------------------------------------------------

    async def health(self) -> dict[str, Any]:
        """``GET /health`` without an auth header; a 503 starting body is returned, not raised."""
        try:
            async with asyncio.timeout(self._request_deadline):
                response = await self._client.get("/health", headers=self._headers(auth=False))
        except (TimeoutError, httpx.HTTPError) as exc:
            raise BasaltError(0, "transport") from exc
        body = self._decode_reply(response)
        if not isinstance(body, dict):
            raise BasaltError(response.status_code, "http")
        return body

    async def version(self) -> dict[str, Any]:
        """``GET /api/extra/version`` — the Basalt fingerprint."""
        return await self._request_json("GET", "/api/extra/version")

    async def models(self) -> list[dict[str, Any]]:
        """``GET /v1/models`` — the router's model rows."""
        body: dict[str, Any] = await self._request_json("GET", "/v1/models")
        rows = body.get("data")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise BasaltError(200, "http")
        return rows

    async def status(self) -> dict[str, Any]:
        """``GET /v1/status`` — full engine state."""
        return await self._request_json("GET", "/v1/status")

    async def props(self) -> dict[str, Any]:
        """``GET /props`` — KoboldCpp-style props."""
        return await self._request_json("GET", "/props")

    async def slots(self) -> list[dict[str, Any]]:
        """``GET /slots`` — one row per serving slot."""
        return await self._request_json("GET", "/slots", expect_rows=True)

    async def logs(self, after: int | None = None, limit: int = 200) -> dict[str, Any]:
        """``GET /api/logs?after=&limit=`` — log lines newer than ``after``."""
        params: dict[str, Any] = {"after": after, "limit": limit} if after is not None else {"limit": limit}
        return await self._request_json("GET", "/api/logs", params=params)

    # --- streams --------------------------------------------------------

    async def _open_stream(
        self,
        path: str,
        json_body: dict[str, Any] | None,
        *,
        request_id: str | None,
    ) -> tuple[httpx.Response | None, BasaltError | None]:
        """Open a streaming POST; return (response, None) or (None, transport error)."""
        request = self._client.build_request(
            "POST", path, headers=self._headers(auth=True, request_id=request_id), json=json_body
        )
        try:
            return await self._client.send(request, stream=True), None
        except httpx.HTTPError as exc:
            error = BasaltError(0, "transport")
            error.__cause__ = exc
            return None, error

    async def chat_stream(
        self,
        request: dict[str, Any],
        *,
        request_id: str | None = None,
        cancel: asyncio.Event | None = None,
        stop_when: StopWhenChat | None = None,
        on_chunk: OnChunk | None = None,
    ) -> ChatStreamResult:
        """Stream ``POST /v1/chat/completions`` and collect every SSE JSON object.

        ``stream: True`` is forced into the body. ``data: [DONE]`` ends the
        stream normally; keep-alive comments and unparsable data lines are
        skipped. After every parsed chunk ``on_chunk`` is awaited (it may set
        ``cancel`` to end the stream), then ``cancel`` wins over ``stop_when``;
        either one stops reading and closes the response with ``stopped=True``.
        HTTP failures and transport errors are reported in the result, never raised.
        """
        body = dict(request)
        body["stream"] = True
        response, transport_error = await self._open_stream("/v1/chat/completions", body, request_id=request_id)
        if transport_error is not None or response is None:
            return ChatStreamResult(chunks=[], status=0, error=transport_error, stopped=False)
        status = response.status_code
        if not 200 <= status < 300:
            text = (await response.aread()).decode("utf-8", "replace")
            await response.aclose()
            return ChatStreamResult(
                chunks=[], status=status, error=BasaltError(status, _classify(status, text)), stopped=False
            )
        chunks: list[dict[str, Any]] = []
        stopped = False
        error: BasaltError | None = None
        try:
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue  # keep-alive comments and other SSE fields
                payload = line[len("data:") :].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue  # unparsable data line
                if not isinstance(chunk, dict):
                    continue
                chunks.append(chunk)
                if on_chunk is not None:
                    await on_chunk(chunk)
                if cancel is not None and cancel.is_set():
                    stopped = True
                    break
                if stop_when is not None and stop_when(chunks):
                    stopped = True
                    break
        except httpx.HTTPError:
            error = BasaltError(0, "transport")
        finally:
            await response.aclose()
        return ChatStreamResult(chunks=chunks, status=status, error=error, stopped=stopped)

    async def raw_stream(
        self,
        request: dict[str, Any],
        *,
        request_id: str | None = None,
        cancel: asyncio.Event | None = None,
        stop_when: StopWhenRaw | None = None,
    ) -> RawStreamResult:
        """Stream ``POST /api/extra/generate/stream`` and collect token pieces.

        Every ``{"token": ...}`` frame appends a piece; a final frame's
        ``text`` and ``finish_reason`` are captured when they arrive. Stop
        and error handling matches :meth:`chat_stream`.
        """
        body = dict(request)
        response, transport_error = await self._open_stream("/api/extra/generate/stream", body, request_id=request_id)
        if transport_error is not None or response is None:
            return RawStreamResult(
                pieces=[], text=None, finish_reason=None, status=0, error=transport_error, stopped=False
            )
        status = response.status_code
        if not 200 <= status < 300:
            text = (await response.aread()).decode("utf-8", "replace")
            await response.aclose()
            return RawStreamResult(
                pieces=[],
                text=None,
                finish_reason=None,
                status=status,
                error=BasaltError(status, _classify(status, text)),
                stopped=False,
            )
        pieces: list[str] = []
        text: str | None = None
        finish_reason: str | None = None
        stopped = False
        error: BasaltError | None = None
        try:
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:") :].strip()
                if payload == "[DONE]":
                    break
                try:
                    frame = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if "token" in frame:
                    pieces.append(frame["token"])
                if "text" in frame:
                    text = frame["text"]
                if "finish_reason" in frame:
                    finish_reason = frame["finish_reason"]
                if cancel is not None and cancel.is_set():
                    stopped = True
                    break
                if stop_when is not None and stop_when(pieces):
                    stopped = True
                    break
        except httpx.HTTPError:
            error = BasaltError(0, "transport")
        finally:
            await response.aclose()
        return RawStreamResult(
            pieces=pieces, text=text, finish_reason=finish_reason, status=status, error=error, stopped=stopped
        )

    # --- control routes ---------------------------------------------------

    async def load(self, model: str | None = None) -> dict[str, Any]:
        """``POST /v1/load`` — load ``model``, or the server default when None."""
        body: dict[str, Any] = {"model": model} if model is not None else {}
        return await self._request_json("POST", "/v1/load", json_body=body)

    async def unload(self, model: str | None = None) -> dict[str, Any]:
        """``POST /v1/unload`` — unload the current model."""
        body: dict[str, Any] = {"model": model} if model is not None else {}
        return await self._request_json("POST", "/v1/unload", json_body=body)

    async def sleep(self) -> dict[str, Any]:
        """``POST /sleep`` with an empty JSON object."""
        return await self._request_json("POST", "/sleep", json_body={})

    async def wake(self) -> dict[str, Any]:
        """``POST /wake`` with an empty JSON object."""
        return await self._request_json("POST", "/wake", json_body={})

    async def tokenize(self, content: str) -> list[int]:
        """``POST /tokenize`` — the engine's token ids for ``content``."""
        body: dict[str, Any] = await self._request_json("POST", "/tokenize", json_body={"content": content})
        return body["tokens"]

    async def apply_template(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        chat_template_kwargs: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        """``POST /apply-template`` — render ``messages`` with the model's chat template."""
        body: dict[str, Any] = {"messages": messages}
        if model is not None:
            body["model"] = model
        if chat_template_kwargs is not None:
            body["chat_template_kwargs"] = chat_template_kwargs
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        result: Any = await self._request_json("POST", "/apply-template", json_body=body)
        if not isinstance(result, dict) or not isinstance(result.get("prompt"), str):
            raise BasaltError(200, "http")
        return result["prompt"]
