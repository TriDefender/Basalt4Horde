"""In-process fake Basalt server behind ``httpx.MockTransport``.

Every later test that needs the engine uses this state machine instead of a
real binary: it speaks the same routes the client calls (health, version,
models, status, props, slots, logs, chat/raw SSE streams, control routes,
tokenize), enforces the same auth and control-route rules, scripts SSE
answers, and records every request so tests can assert on the wire shape.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import httpx

from basalt_worker.adapters.basalt_client import BasaltClient

_JSON = "application/json"
_SSE = "text/event-stream"


@dataclass
class ChatScript:
    """One scripted answer for ``POST /v1/chat/completions``."""

    # delta objects — the exact content of choices[0].delta on the wire:
    # {"content": "..."} | {"reasoning_content": "..."} | {"tool_calls": [{"index": 0, "id": ..., "function": {...}}]}
    # (a frame written as {"delta": {...}} is unwrapped, so both spellings work)
    deltas: list[dict[str, Any]]
    finish_reason: str = "stop"
    usage: dict[str, Any] | None = None
    status: int = 200  # anything else: the request is answered with this status and `error_text`
    error_text: str = ""


@dataclass
class RawScript:
    """One scripted answer for ``POST /api/extra/generate/stream``."""

    pieces: list[str] = field(default_factory=list)
    finish_reason: str = "stop"
    status: int = 200
    error_text: str = ""


def _sse(frames: list[dict[str, Any]]) -> bytes:
    """Encode SSE frames: ``data: <json>\\n\\n`` per frame plus the terminating ``[DONE]``."""
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    return (body + "data: [DONE]\n\n").encode("utf-8")


class FakeBasalt:
    """Scripted Basalt engine: state, SSE scripts, control routes and a call log."""

    def __init__(self, *, api_key: str | None = None, model_id: str = "test-model", n_ctx: int = 65536) -> None:
        self.api_key = api_key
        self.n_ctx = n_ctx
        self.models_configured: list[str] = [model_id]
        self.loaded: str | None = None
        self.loading: bool = False
        self.load_percent: float | None = None
        self.asleep: bool = False
        self.external_sleep: bool = False  # asleep through POST /sleep: inference would answer 503 until /wake
        self.busy: bool = False
        self.vision: bool = True
        self.constrained_decoding: bool = True
        self.concurrency: int = 4
        self.starting: bool = False
        self.version: dict[str, Any] = {"result": "KoboldCpp", "version": "1.122.1-basalt-raw"}
        self.chat_script: deque[ChatScript] = deque()
        self.raw_script: deque[RawScript] = deque()
        self.log_lines: list[str] = []
        # (method, path-with-query, json body or None, Authorization value or None)
        self.calls: list[tuple[str, str, dict[str, Any] | None, str | None]] = []
        self.down = False  # True: every connection is refused, as when the engine is not running

    # --- plumbing -------------------------------------------------------

    @property
    def transport(self) -> httpx.MockTransport:
        """An ``httpx.MockTransport`` wired to this fake's handler."""
        return httpx.MockTransport(self._handle)

    def client(self) -> BasaltClient:
        """A ``BasaltClient`` bound to this fake: fixed base URL, this key, this transport."""
        return BasaltClient("http://fakebasalt.test", api_key=self.api_key, transport=self.transport)

    # --- request handling -------------------------------------------------

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        """Route one request; record it before any check so tests can inspect 4xx calls."""
        body = self._parse_body(request)
        self.calls.append((request.method, request.url.raw_path.decode(), body, request.headers.get("Authorization")))
        if self.down:
            raise httpx.ConnectError("engine unreachable", request=request)
        path = request.url.path
        if path == "/health":
            return self._health()
        if path == "/api/extra/version":
            return httpx.Response(200, json=self.version)
        if self.api_key is not None and request.headers.get("Authorization") != f"Bearer {self.api_key}":
            return httpx.Response(401, json={"error": {"message": "missing or invalid Authorization"}})
        if request.method == "GET":
            return self._get(path, request)
        return self._post(path, request, body)

    @staticmethod
    def _parse_body(request: httpx.Request) -> dict[str, Any] | None:
        """Parse a JSON request body; None when absent or unparsable."""
        raw = request.read()
        if not raw:
            return None
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return body if isinstance(body, dict) else None

    def _health(self) -> httpx.Response:
        """``/health``: exempt from auth; 503 starting while the flag is set."""
        if self.starting:
            return httpx.Response(503, json={"status": "starting"})
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "max_context": self.n_ctx,
                "model": self.loaded,
                "images": self.vision,
                "api_key": self.api_key is not None,
                "loaded": self.loaded is not None,
                "loading": self.loading,
                "service": "basalt",
                "percent": self.load_percent,
                "swap": None,
            },
        )

    def _model_rows(self) -> list[dict[str, Any]]:
        """One router row per configured model."""
        return [
            {
                "id": model,
                "object": "model",
                "owned_by": "basalt",
                "status": {"value": "loaded" if model == self.loaded else "unloaded"},
                "asleep": self.asleep,
                "meta": {"n_ctx": self.n_ctx},
                "architecture": {
                    "input_modalities": ["text", "image"] if self.vision else ["text"],
                    "output_modalities": ["text"],
                },
            }
            for model in self.models_configured
        ]

    def _get(self, path: str, request: httpx.Request) -> httpx.Response:
        """The GET probes."""
        if path == "/v1/models":
            rows = self._model_rows()
            return httpx.Response(200, json={"object": "list", "data": rows, "models": rows})
        if path == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "service": "basalt",
                    "model": self.loaded,
                    "loaded": self.loaded is not None,
                    "loading": self.loading,
                    "asleep": self.asleep,
                    "external_sleep": self.external_sleep,
                    "structured_output": {"constrained_decoding": self.constrained_decoding},
                    "context": {"native": self.n_ctx, "max_positions": self.n_ctx},
                    "concurrency": {"serving": self.concurrency, "requested": self.concurrency},
                    "vision": {"enabled": self.vision, "available": self.vision},
                    "models": self._model_rows(),
                },
            )
        if path == "/props":
            return httpx.Response(
                200,
                json={
                    "default_generation_settings": {"n_ctx": self.n_ctx},
                    "total_slots": self.concurrency,
                    "model_alias": self.loaded,
                    "modalities": {"vision": self.vision, "video": False},
                    "is_sleeping": self.asleep,
                },
            )
        if path == "/slots":
            return httpx.Response(
                200,
                json=[{"slot": i, "busy": self.busy and i == 0} for i in range(self.concurrency)],
            )
        if path == "/api/logs":
            return self._logs(request)
        return httpx.Response(404, json={"error": {"message": f"no route {path}"}})

    def _logs(self, request: httpx.Request) -> httpx.Response:
        """``/api/logs``: lines after the ``after`` index, capped at ``limit``."""
        params = request.url.params
        try:
            after = int(params.get("after", 0))
            limit = int(params.get("limit", len(self.log_lines)))
        except ValueError:
            return httpx.Response(400, json={"error": {"message": "bad after/limit"}})
        lines = self.log_lines[after:][:limit]
        return httpx.Response(200, json={"lines": lines, "last": len(self.log_lines)})

    def _post(self, path: str, request: httpx.Request, body: dict[str, Any] | None) -> httpx.Response:
        """The POST routes: generation streams, control routes, tokenize."""
        if path == "/v1/chat/completions":
            return self._chat()
        if path == "/api/extra/generate/stream":
            return self._raw()
        if path in ("/sleep", "/wake", "/v1/load", "/v1/unload"):
            return self._control(path, request, body)
        if path == "/tokenize":
            content = str((body or {}).get("content", ""))
            return httpx.Response(200, json={"tokens": [len(content)]})
        return httpx.Response(404, json={"error": {"message": f"no route {path}"}})

    def _control(self, path: str, request: httpx.Request, body: dict[str, Any] | None) -> httpx.Response:
        """Control routes: JSON content type, no foreign Origin, 409 while busy."""
        if not request.headers.get("content-type", "").startswith(_JSON):
            return httpx.Response(415, json={"error": {"message": "Content-Type must be application/json"}})
        if request.headers.get("Origin") is not None:
            return httpx.Response(403, json={"error": {"message": "foreign Origin refused"}})
        if self.busy:
            return httpx.Response(409, json={"status": "busy"})
        if path in ("/sleep", "/wake") and body != {}:
            return httpx.Response(400, json={"error": {"message": "body must be {}"}})
        if path == "/sleep":
            self.asleep = True
            return httpx.Response(200, json={"status": "asleep"})
        if path == "/wake":
            self.asleep = False
            return httpx.Response(200, json={"status": "awake"})
        if path == "/v1/load":
            model = (body or {}).get("model")
            if model is None and self.models_configured:
                model = self.models_configured[0]
            if model not in self.models_configured:
                return httpx.Response(404, json={"error": {"message": f"model {model!r} is not configured"}})
            self.loaded = model
            return httpx.Response(200, json={"status": "loaded"})
        self.loaded = None  # /v1/unload
        return httpx.Response(200, json={"status": "unloaded"})

    def _next_script(self, script: deque[Any]) -> Any:
        """FIFO pop that repeats the last entry once the queue runs dry."""
        if not script:
            return None
        item = script[0]
        if len(script) > 1:
            script.popleft()
        return item

    def _chat(self) -> httpx.Response:
        """Answer chat completions from the next ``ChatScript``."""
        script = self._next_script(self.chat_script)
        if script is None:
            return httpx.Response(500, json={"error": {"message": "fake has no chat script"}})
        if script.status != 200:
            return httpx.Response(script.status, json={"error": {"message": script.error_text}})
        deltas = [
            item["delta"]
            if isinstance(item, dict) and set(item) == {"delta"} and isinstance(item["delta"], dict)
            else item
            for item in script.deltas
        ]
        frames = [{"choices": [{"index": 0, "delta": delta}]} for delta in deltas]
        frames.append({"choices": [{"index": 0, "delta": {}, "finish_reason": script.finish_reason}]})
        if script.usage is not None:
            frames.append({"choices": [], "usage": script.usage})
        return httpx.Response(200, content=_sse(frames), headers={"content-type": _SSE})

    def _raw(self) -> httpx.Response:
        """Answer raw generate streams from the next ``RawScript``."""
        script = self._next_script(self.raw_script)
        if script is None:
            return httpx.Response(500, json={"error": {"message": "fake has no raw script"}})
        if script.status != 200:
            return httpx.Response(script.status, json={"error": {"message": script.error_text}})
        frames: list[dict[str, Any]] = [{"token": piece} for piece in script.pieces]
        frames.append({"text": "".join(script.pieces), "events": None, "finish_reason": script.finish_reason})
        return httpx.Response(200, content=_sse(frames), headers={"content-type": _SSE})
