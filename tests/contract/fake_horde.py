"""In-process fake of the AI Horde text-worker endpoints (plan §4 W1G).

Served through :class:`httpx.MockTransport` so every later test runs the real
:class:`~basalt_worker.adapters.horde_client.HordeClient` against it with no network.
The fake implements exactly the behaviours the bridge depends on: pop with its
error ladder (auth, maintenance, flagged, one-shot error, rate limit), FIFO job
serving, submit acceptance rules, the chat-progress sequence machine, worker
administration and the read-only status endpoints.
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

import httpx

from basalt_worker.adapters.horde_client import HordeClient

_BASE = "/api/v2"
_POP = f"{_BASE}/generate/text/pop"
_SUBMIT = f"{_BASE}/generate/text/submit"
_PROGRESS = f"{_BASE}/generate/text/progress"
_DELTA_LIMIT = 262144


class FakeHorde:
    """Scriptable horde server; mutate its public attributes between requests."""

    def __init__(self, *, api_key: str = "fake-key-0000", ttl: int = 150) -> None:
        self.api_key = api_key
        self.ttl = ttl
        self.jobs: deque[dict[str, Any]] = deque()
        self.submitted: list[dict[str, Any]] = []
        self.pops: list[dict[str, Any]] = []
        self.skipped: dict[str, int] = {}
        self.messages: list[dict[str, Any]] = []
        self.down = False  # True: every connection is refused, as when the horde is unreachable
        self.maintenance = False
        self.flagged = False
        self.next_pop_error: tuple[int, dict[str, Any]] | None = None
        self.rate_limit_after: int | None = None
        self.pops_since_limit = 0
        self.cancelled: set[str] = set()
        self.workers: dict[str, dict[str, Any]] = {}
        self.account: dict[str, Any] = {"username": "fake-owner", "id": "user-0", "kudos": 0.0, "trusted": False}
        self.performance: dict[str, Any] = {"queued_text_requests": 0, "text_worker_count": 0}
        self.modes: dict[str, Any] = {"maintenance_mode": False, "invite_only_mode": False, "raid_mode": False}
        self.news: list[dict[str, Any]] = []
        self.models: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, str | None]] = []
        self._served: dict[str, dict[str, Any]] = {}
        self._seq: dict[str, int] = {}
        self._submitted_ids: set[str] = set()
        self._next_worker = 0
        self._transport: httpx.MockTransport | None = None

    @property
    def transport(self) -> httpx.MockTransport:
        """A MockTransport whose async handler dispatches into this fake."""
        if self._transport is None:
            self._transport = httpx.MockTransport(self._handle)
        return self._transport

    def add_worker(self, name: str, **fields: Any) -> dict[str, Any]:
        """Create a worker record (default shape per ``WorkerDetails``), store and return it."""
        self._next_worker += 1
        record: dict[str, Any] = {
            "id": f"w-{self._next_worker}",
            "name": name,
            "type": "text",
            "online": False,
            "maintenance_mode": False,
            "paused": False,
            "info": "",
            "team": "",
            **fields,
        }
        self.workers[record["id"]] = record
        return record

    def client(self) -> HordeClient:
        """A real :class:`HordeClient` bound to this fake — the usual entry point for tests."""
        return HordeClient("https://fakehorde.test", self.api_key, transport=self.transport)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        """Route one request; every call is logged as (method, path, api key)."""
        api_key = request.headers.get("apikey")
        self.calls.append((request.method, request.url.path, api_key))
        if self.down:
            raise httpx.ConnectError("horde unreachable", request=request)
        method, path = request.method, request.url.path
        if path == _POP and method == "POST":
            return self._pop(request, api_key)
        if path == _SUBMIT and method == "POST":
            return self._submit(request)
        if path == _PROGRESS and method == "POST":
            return self._progress(request)
        if path == f"{_BASE}/workers/mine" and method == "GET":
            return self._workers_mine(request)
        if path == f"{_BASE}/workers/messages" and method == "GET":
            return self._worker_messages(request)
        if path.startswith(f"{_BASE}/workers/name/") and method == "GET":
            name = path.removeprefix(f"{_BASE}/workers/name/")
            return self._worker_by_name(name)
        if path.startswith(f"{_BASE}/workers/") and method == "GET":
            return self._worker_by_id(path.removeprefix(f"{_BASE}/workers/"))
        if path.startswith(f"{_BASE}/workers/") and method == "PUT":
            return self._worker_modify(request, path.removeprefix(f"{_BASE}/workers/"))
        if path.startswith(f"{_BASE}/workers/") and method == "DELETE":
            return self._worker_delete(path.removeprefix(f"{_BASE}/workers/"))
        if path == f"{_BASE}/find_user" and method == "GET":
            return self._json(200, self.account)
        if path == f"{_BASE}/status/performance" and method == "GET":
            return self._json(200, self.performance)
        if path == f"{_BASE}/status/modes" and method == "GET":
            return self._json(200, self.modes)
        if path == f"{_BASE}/status/news" and method == "GET":
            return self._json(200, self.news)
        if path == f"{_BASE}/status/models" and method == "GET":
            return self._json(200, self.models)
        if path == f"{_BASE}/status/heartbeat" and method == "GET":
            return self._json(200, {})
        return self._json(404, {"message": f"no fake route for {method} {path}"})

    def _body(self, request: httpx.Request) -> dict[str, Any]:
        """Parse the JSON request body; malformed bodies become an empty dict."""
        try:
            body = json.loads(request.read())
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def _json(self, status: int, payload: dict[str, Any] | list[Any]) -> httpx.Response:
        """Build a JSON response."""
        return httpx.Response(status, json=payload)

    # -- generation ---------------------------------------------------------

    def _pop(self, request: httpx.Request, api_key: str | None) -> httpx.Response:
        """Serve the next queued job, or the pop error ladder, in contract order."""
        body = self._body(request)
        self.pops.append(body)
        name = str(body.get("name", ""))
        if api_key != self.api_key:
            return self._json(401, {"rc": "InvalidAPIKey"})
        if self.maintenance:
            return self._json(503, {"rc": "WorkerMaintenance", "message": "worker is in maintenance"})
        if self.flagged:
            return self._json(503, {"rc": "WorkerFlaggedMaintenance", "message": "worker is flagged"})
        if self.next_pop_error is not None:
            status, payload = self.next_pop_error
            self.next_pop_error = None
            return self._json(status, payload)
        if self.rate_limit_after is not None and self.pops_since_limit >= self.rate_limit_after:
            return self._json(429, {"rc": "TooManyRequests"})
        self.pops_since_limit += 1
        for worker in self.workers.values():
            if worker["name"] == name:
                worker["online"] = True
        job = self.jobs.popleft() if self.jobs else None
        if job is None:
            payload = {"id": None, "ttl": self.ttl, "model": None, "payload": {}}
        else:
            self._served[str(job["id"])] = job
            payload = {"id": job["id"], "ttl": self.ttl, "model": job.get("model"), "payload": job.get("payload", {})}
            if job.get("chat"):
                payload["chat"] = True  # the horde marks a chat job this way; a prompt job has no such field
        payload["skipped"] = self.skipped
        payload["messages"] = self.messages
        return self._json(200, payload)

    def _submit(self, request: httpx.Request) -> httpx.Response:
        """Accept one finished job; reject unknown, duplicated and nonconformant ids."""
        body = self._body(request)
        job_id = str(body.get("id", ""))
        job = self._served.get(job_id)
        if job is None:
            return self._json(404, {"rc": "InvalidJobID"})
        if job_id in self._submitted_ids:
            return self._json(400, {"rc": "DuplicateGen"})
        if job.get("nonconformant"):
            return self._json(400, {"rc": "ChatSubmitNonconformant", "message": "reply rejected"})
        self._submitted_ids.add(job_id)
        self.submitted.append(body)
        return self._json(200, {"reward": job.get("reward", 1.5)})

    def _progress(self, request: httpx.Request) -> httpx.Response:
        """Apply the chat-progress sequence machine to one streamed delta."""
        body = self._body(request)
        job_id = str(body.get("id", ""))
        job = self._served.get(job_id)
        # The horde gates on the payload, not on the popped job: "a chat job whose payload carries
        # stream_progress: true" — nothing at the top level of a pop response says it.
        payload = job.get("payload") if job is not None else None
        if not isinstance(payload, dict) or not payload.get("stream_progress"):
            return self._json(404, {"rc": "ChatProgressNotStreaming"})
        seq = int(body.get("seq", 0))
        current = self._seq.get(job_id, 0)
        cancelled = job_id in self.cancelled
        if seq == current and current > 0:
            return self._json(200, {"accepted_seq": seq, "cancelled": cancelled})
        if seq != current + 1:
            return self._json(409, {"rc": "ChatProgressOutOfSequence", "expected_seq": current + 1})
        content = str((body.get("delta") or {}).get("content", ""))
        if len(content) > _DELTA_LIMIT:
            return self._json(413, {"message": "delta content exceeds the 262144 character cap"})
        self._seq[job_id] = seq
        return self._json(200, {"accepted_seq": seq, "cancelled": cancelled})

    # -- workers ------------------------------------------------------------

    def _workers_mine(self, request: httpx.Request) -> httpx.Response:
        """One page of this account's workers with ``type``/``online``/``name_contains`` filters."""
        params = request.url.params
        records = list(self.workers.values())
        if params.get("type") is not None:
            records = [w for w in records if w["type"] == params.get("type")]
        if params.get("online") is not None:
            want = params.get("online") == "true"
            records = [w for w in records if w["online"] == want]
        if params.get("name_contains") is not None:
            needle = str(params.get("name_contains"))
            records = [w for w in records if needle in w["name"]]
        limit = int(params.get("limit", 100))
        return self._json(
            200,
            {"workers": [dict(w) for w in records[:limit]], "next_cursor": None, "total": len(records)},
        )

    def _worker_by_id(self, worker_id: str) -> httpx.Response:
        """Serve one worker record by id."""
        record = self.workers.get(worker_id)
        if record is None:
            return self._json(404, {"rc": "WorkerNotFound"})
        return self._json(200, dict(record))

    def _worker_by_name(self, name: str) -> httpx.Response:
        """Serve one worker record by its unique name."""
        for record in self.workers.values():
            if record["name"] == name:
                return self._json(200, dict(record))
        return self._json(404, {"rc": "WorkerNotFound"})

    def _worker_modify(self, request: httpx.Request, worker_id: str) -> httpx.Response:
        """Merge a ModifyWorkerInput body into the record; empty body and name clashes fail."""
        record = self.workers.get(worker_id)
        if record is None:
            return self._json(404, {"rc": "WorkerNotFound"})
        body = self._body(request)
        if not body:
            return self._json(400, {"rc": "NoWorkerModSelected"})
        new_name = body.get("name")
        if new_name is not None and any(w["name"] == new_name for w in self.workers.values() if w["id"] != worker_id):
            return self._json(400, {"rc": "WorkerNameAlreadyExists"})
        if "maintenance" in body:
            record["maintenance_mode"] = bool(body["maintenance"])
        if "maintenance_msg" in body:
            record["maintenance_msg"] = body["maintenance_msg"]
        for key in ("info", "name", "team"):
            if key in body:
                record[key] = body[key]
        return self._json(200, {"maintenance": record["maintenance_mode"], "paused": record["paused"]})

    def _worker_delete(self, worker_id: str) -> httpx.Response:
        """Remove a worker; answer with its id and name."""
        record = self.workers.pop(worker_id, None)
        if record is None:
            return self._json(404, {"rc": "WorkerNotFound"})
        return self._json(200, {"deleted_id": record["id"], "deleted_name": record["name"]})

    def _worker_messages(self, request: httpx.Request) -> httpx.Response:
        """Serve the moderator messages filtered by ``worker_id`` and ``validity``."""
        params = request.url.params
        entries = self.messages
        if params.get("worker_id") is not None:
            entries = [m for m in entries if m.get("worker_id") == params.get("worker_id")]
        validity = params.get("validity", "active")
        entries = [m for m in entries if m.get("validity", "active") == validity]
        return self._json(200, [dict(m) for m in entries])
