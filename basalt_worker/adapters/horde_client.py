"""Async AI-Horde client for the text-worker API.

Every request carries the bridge identity (``Client-Agent``/``User-Agent`` from
``basalt_worker.constants``) and the owner key in the ``apikey`` header. Non-2xx JSON
responses raise :class:`HordeError` carrying the status, the horde return code ``rc`` and
the human message; timeouts and transport failures raise ``HordeError(0, ...)`` so callers
can treat "unreachable" uniformly. ``progress`` is the only endpoint that never raises for
HTTP statuses because the streaming runner branches on each status.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from basalt_worker.constants import BRIDGE_AGENT, USER_AGENT

_API = "/api/v2"
_POP = f"{_API}/generate/text/pop"
_SUBMIT = f"{_API}/generate/text/submit"
_PROGRESS = f"{_API}/generate/text/progress"
_WORKERS = f"{_API}/workers"


@dataclass(frozen=True)
class PopResult:
    """Outcome of one pop: the job response (if any), the skip counters and horde messages."""

    job: dict[str, Any] | None
    skipped: dict[str, int]
    messages: list[dict[str, Any]]


@dataclass(frozen=True)
class ProgressAck:
    """Answer to one streamed delta; ``status`` is never an exception for HTTP failures."""

    status: int
    accepted_seq: int | None = None
    cancelled: bool = False
    expected_seq: int | None = None


class HordeError(Exception):
    """A failed horde call: HTTP status, return code (may be None) and message."""

    def __init__(self, status: int, rc: str | None, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.rc = rc
        self.message = message


def _unreachable(exc: Exception) -> HordeError:
    """Wrap a timeout or transport failure into a status-0 error."""
    return HordeError(0, None, f"horde unreachable: {exc}")


class HordeClient:
    """Thin async wrapper over the horde text-worker endpoints; one client per worker."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 40.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._deadline = timeout
        self._headers = {
            "apikey": api_key,
            "Client-Agent": BRIDGE_AGENT,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        }
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(
                base_url=self._base_url, timeout=httpx.Timeout(timeout), transport=transport
            )
            self._owns_client = True

    async def __aenter__(self) -> HordeClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release the underlying HTTP client (only if this instance created it)."""
        if self._owns_client:
            await self._client.aclose()

    def configure(self, base_url: str, api_key: str) -> None:
        """Atomically change the endpoint and credential without replacing the transport."""
        normalized_url = base_url.rstrip("/")
        headers = {
            "apikey": api_key,
            "Client-Agent": BRIDGE_AGENT,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
        }
        self._base_url, self._headers = normalized_url, headers
        self._client.base_url = httpx.URL(normalized_url)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Send one request with the bridge identity headers; wrap transport failures."""
        try:
            async with asyncio.timeout(self._deadline):
                return await self._client.request(method, path, headers=self._headers, json=json_body, params=params)
        except (TimeoutError, httpx.RequestError) as exc:
            raise _unreachable(exc) from exc

    async def _send_ok(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send and demand a 2xx JSON object; raise :class:`HordeError` otherwise."""
        response = await self._send(method, path, json_body=json_body, params=params)
        if not 200 <= response.status_code < 300:
            _raise(response)
        return _json_object(response)

    async def _send_ok_list(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Send and demand a 2xx JSON list of objects; raise :class:`HordeError` otherwise."""
        response = await self._send(method, path, params=params)
        if not 200 <= response.status_code < 300:
            _raise(response)
        return _json_list(response)

    async def pop(self, body: dict[str, Any]) -> PopResult:
        """Ask for a text job; a response without a truthy ``id`` means "no job now"."""
        payload = await self._send_ok("POST", _POP, json_body=body)
        job = payload if payload.get("id") else None
        counters = payload.get("skipped") or {}
        messages = payload.get("messages") or []
        if not isinstance(counters, dict) or not isinstance(messages, list):
            raise HordeError(200, None, "invalid job response")
        try:
            skipped = {str(k): int(v) for k, v in counters.items()}
        except (TypeError, ValueError, OverflowError) as exc:
            raise HordeError(200, None, "invalid skipped job count") from exc
        return PopResult(job=job, skipped=skipped, messages=messages)

    async def submit(self, body: dict[str, Any]) -> float | None:
        """Submit a finished job; returns the reward, or None when the job went stale
        (404) or was already submitted (``DuplicateGen``/"already submitted" 400)."""
        response = await self._send("POST", _SUBMIT, json_body=body)
        status = response.status_code
        if 200 <= status < 300:
            reward = _json_object(response).get("reward")
            if isinstance(reward, (int, float)) and not isinstance(reward, bool):
                return float(reward)
            return None
        if status == 404:
            return None
        if status == 400:
            error = _error(response)
            if error.rc == "DuplicateGen" or "already submitted" in error.message.lower():
                return None
            raise error
        raise _error(response)

    async def progress(self, job_id: str, seq: int, delta: dict[str, Any]) -> ProgressAck:
        """Post one streamed delta; maps every HTTP status to an ack, only transport
        failures raise. 200 accepted, 409 resync (``expected_seq``), 404/413 stop."""
        body: dict[str, Any] = {"id": job_id, "seq": seq, "delta": delta}
        response = await self._send("POST", _PROGRESS, json_body=body)
        status = response.status_code
        if status == 200:
            payload = _json_object(response)
            return ProgressAck(
                status=200,
                accepted_seq=_opt_int(payload.get("accepted_seq")),
                cancelled=bool(payload.get("cancelled")),
            )
        if status == 409:
            return ProgressAck(status=409, expected_seq=_opt_int(_json_object(response).get("expected_seq")))
        return ProgressAck(status=status)

    async def workers_mine(self, limit: int = 100, cursor: str | None = None, **filters: str) -> dict:
        """List this account's workers (one page); ``filters`` become query parameters."""
        params: dict[str, Any] = {"limit": limit, **filters}
        if cursor is not None:
            params["cursor"] = cursor
        page = await self._send_ok("GET", f"{_WORKERS}/mine", params=params)
        rows = page.get("workers", [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise HordeError(200, None, "invalid workers list")
        return page

    async def worker_get(self, ref: str, *, by_name: bool = False) -> dict:
        """Fetch one worker by id, or by its globally unique name."""
        path = f"{_WORKERS}/name/{quote(ref, safe='')}" if by_name else f"{_WORKERS}/{quote(ref, safe='')}"
        return await self._send_ok("GET", path)

    async def worker_modify(
        self,
        worker_id: str,
        *,
        maintenance: bool | None = None,
        maintenance_msg: str | None = None,
        info: str | None = None,
        name: str | None = None,
        team: str | None = None,
    ) -> dict:
        """Modify a worker; only fields that differ from None are sent, never "paused"
        (mods-only). Every field None is a caller bug and raises ``ValueError``."""
        body = {
            key: value
            for key, value in {
                "maintenance": maintenance,
                "maintenance_msg": maintenance_msg,
                "info": info,
                "name": name,
                "team": team,
            }.items()
            if value is not None
        }
        if not body:
            raise ValueError("worker_modify requires at least one field")
        return await self._send_ok("PUT", f"{_WORKERS}/{quote(worker_id, safe='')}", json_body=body)

    async def worker_delete(self, worker_id: str) -> dict:
        """Delete a worker and its statistics; returns ``deleted_id``/``deleted_name``."""
        return await self._send_ok("DELETE", f"{_WORKERS}/{quote(worker_id, safe='')}")

    async def worker_messages(
        self,
        worker_id: str | None = None,
        validity: str = "active",
        page: int = 1,
        *,
        user_id: str | None = None,
    ) -> list[dict]:
        """List worker messages, optionally scoped to an owner, worker and validity."""
        params: dict[str, Any] = {"validity": validity, "page": page}
        if worker_id is not None:
            params["worker_id"] = worker_id
        if user_id is not None:
            params["user_id"] = user_id
        return await self._send_ok_list("GET", f"{_WORKERS}/messages", params=params)

    async def find_user(self) -> dict:
        """Fetch the owner account (trust level drives the chat-stream deadline)."""
        return await self._send_ok("GET", f"{_API}/find_user")

    async def performance(self) -> dict:
        """Fetch horde-wide performance counters."""
        return await self._send_ok("GET", f"{_API}/status/performance")

    async def modes(self) -> dict:
        """Fetch the horde-wide maintenance/invite/raid switches."""
        return await self._send_ok("GET", f"{_API}/status/modes")

    async def news(self) -> list[dict]:
        """Fetch horde news items."""
        return await self._send_ok_list("GET", f"{_API}/status/news")

    async def models(self, type_: str = "text") -> list[dict]:
        """Fetch active models, defaulting to the text ones."""
        return await self._send_ok_list("GET", f"{_API}/status/models", params={"type": type_})

    async def heartbeat(self) -> bool:
        """True when the horde heartbeat answers 2xx; False on any status; only
        transport failures raise."""
        response = await self._send("GET", f"{_API}/status/heartbeat")
        return 200 <= response.status_code < 300


def _opt_int(value: Any) -> int | None:
    """Return ``value`` when it is an integer (not a bool), else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise HordeError(response.status_code, None, "invalid JSON response") from exc


def _json_object(response: httpx.Response) -> dict[str, Any]:
    """Reject gateway pages and non-object replies before they reach the runtime."""
    if response.status_code == 204 and not response.content:
        return {}
    body = _parse_json(response)
    if isinstance(body, dict):
        return body
    raise HordeError(response.status_code, None, "unexpected response format")


def _json_list(response: httpx.Response) -> list[dict[str, Any]]:
    """Reject gateway pages and non-list replies before they reach the runtime."""
    if response.status_code == 204 and not response.content:
        return []
    body = _parse_json(response)
    if isinstance(body, list) and all(isinstance(row, dict) for row in body):
        return body
    raise HordeError(response.status_code, None, "unexpected response format")


def _error(response: httpx.Response) -> HordeError:
    """Build the failure from the horde body: ``rc``/``message``, or a text excerpt."""
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        return HordeError(status, None, response.text[:300])
    if not isinstance(body, dict):
        return HordeError(status, None, response.text[:300])
    rc = body.get("rc")
    message = body.get("message")
    if not isinstance(message, str):
        message = response.text[:300]
    return HordeError(status, str(rc) if rc is not None else None, message)


def _raise(response: httpx.Response) -> None:
    """Raise unless the response is a 2xx."""
    if not 200 <= response.status_code < 300:
        raise _error(response)
