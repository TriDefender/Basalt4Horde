"""Contract tests for :mod:`basalt_worker.adapters.horde_client`.

Every test drives the real ``HordeClient`` through an ``httpx.MockTransport`` — either
the in-process :class:`~tests.contract.fake_horde.FakeHorde` for endpoint behaviour or
small static transports for header capture and transport-failure mapping. No network.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.horde_client import HordeClient, HordeError, PopResult, ProgressAck
from basalt_worker.constants import BRIDGE_AGENT, USER_AGENT
from tests.contract.fake_horde import FakeHorde

FAKE_KEY = "fake-key-0000"
BASE_URL = "https://fakehorde.test"


class _StaticTransport(httpx.AsyncBaseTransport):
    """Serve one canned JSON answer to every request while recording the requests."""

    def __init__(self, status: int = 200, payload: dict[str, Any] | None = None) -> None:
        self.status = status
        self.payload = payload if payload is not None else {}
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Record the request and answer with the canned status/payload."""
        self.requests.append(request)
        return httpx.Response(self.status, json=self.payload)


class _BrokenTransport(httpx.AsyncBaseTransport):
    """Raise a canned exception to simulate a dead connection or timeout."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise self.exc


async def test_every_request_carries_identity_headers() -> None:
    """GET and POST alike must carry apikey, Client-Agent, User-Agent and JSON content type."""
    transport = _StaticTransport()
    client = HordeClient(BASE_URL, FAKE_KEY, transport=transport)
    await client.find_user()
    await client.pop({"name": "bridge"})
    await client.aclose()
    assert len(transport.requests) == 2
    for request in transport.requests:
        headers = request.headers
        assert headers["apikey"] == FAKE_KEY
        assert headers["Client-Agent"] == BRIDGE_AGENT
        assert headers["User-Agent"] == USER_AGENT
        assert headers["Content-Type"] == "application/json"


async def test_base_url_trailing_slash_is_normalized() -> None:
    """A trailing slash on base_url must not produce a double slash on the wire."""
    fake = FakeHorde()
    client = HordeClient(f"{BASE_URL}/", FAKE_KEY, transport=fake.transport)
    await client.find_user()
    await client.aclose()
    assert fake.calls == [("GET", "/api/v2/find_user", FAKE_KEY)]


async def test_pop_with_job_returns_job_and_submit_returns_reward() -> None:
    """A pop that carries an id surfaces the payload, and submitting it pays the reward."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"prompt": "hello"}, "model": "gemma-3", "reward": 2.25})
    async with fake.client() as client:
        result = await client.pop({"name": "bridge"})
        assert isinstance(result, PopResult)
        assert result.job is not None
        assert result.job["id"] == "job-1"
        assert result.job["payload"] == {"prompt": "hello"}
        assert result.job["model"] == "gemma-3"
        reward = await client.submit({"id": "job-1", "generation": "answer"})
        assert reward == 2.25


async def test_pop_without_job_still_surfaces_skipped_and_messages() -> None:
    """An empty pop is not an error: skipped counters and moderator messages ride along."""
    fake = FakeHorde()
    fake.skipped = {"models": 3, "bridge_version": 1}
    fake.messages = [{"message": "keep it clean", "origin": "AI Horde Moderators"}]
    async with fake.client() as client:
        result = await client.pop({"name": "bridge"})
        assert result.job is None
        assert result.skipped == {"models": 3, "bridge_version": 1}
        assert result.messages == fake.messages


async def test_pop_with_wrong_api_key_raises_invalid_api_key() -> None:
    """A rejected key surfaces as HordeError with the horde return code."""
    fake = FakeHorde()
    client = HordeClient(BASE_URL, "wrong-key-9999", transport=fake.transport)
    with pytest.raises(HordeError) as excinfo:
        await client.pop({"name": "bridge"})
    await client.aclose()
    assert excinfo.value.status == 401
    assert excinfo.value.rc == "InvalidAPIKey"


async def test_pop_maintenance_and_flagged_carry_their_rc() -> None:
    """The two shutdown latches answer 503 with distinct return codes."""
    maintenance = FakeHorde()
    maintenance.maintenance = True
    client = HordeClient(BASE_URL, FAKE_KEY, transport=maintenance.transport)
    with pytest.raises(HordeError) as maintenance_error:
        await client.pop({"name": "bridge"})
    await client.aclose()
    assert maintenance_error.value.status == 503
    assert maintenance_error.value.rc == "WorkerMaintenance"

    flagged = FakeHorde()
    flagged.flagged = True
    client = HordeClient(BASE_URL, FAKE_KEY, transport=flagged.transport)
    with pytest.raises(HordeError) as flagged_error:
        await client.pop({"name": "bridge"})
    await client.aclose()
    assert flagged_error.value.status == 503
    assert flagged_error.value.rc == "WorkerFlaggedMaintenance"


async def test_pop_rate_limited_raises_429() -> None:
    """Hitting the pop rate limit raises HordeError 429 with TooManyRequests."""
    fake = FakeHorde()
    fake.rate_limit_after = 0
    client = HordeClient(BASE_URL, FAKE_KEY, transport=fake.transport)
    with pytest.raises(HordeError) as excinfo:
        await client.pop({"name": "bridge"})
    await client.aclose()
    assert excinfo.value.status == 429
    assert excinfo.value.rc == "TooManyRequests"


async def test_submit_with_non_numeric_reward_returns_none() -> None:
    """A reward that is not a number collapses to None instead of crashing."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "reward": "not-a-number"})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        assert await client.submit({"id": "job-1", "generation": "answer"}) is None


async def test_submit_with_missing_reward_field_returns_none() -> None:
    """A 2xx body without any reward field yields None."""
    transport = _StaticTransport(status=200, payload={"processed": 1})
    client = HordeClient(BASE_URL, FAKE_KEY, transport=transport)
    assert await client.submit({"id": "job-1", "generation": "answer"}) is None
    await client.aclose()


async def test_submit_stale_job_returns_none() -> None:
    """A 404 on submit (job expired on the horde) is None, not an exception."""
    fake = FakeHorde()
    async with fake.client() as client:
        assert await client.submit({"id": "job-gone", "generation": "answer"}) is None


async def test_submit_duplicate_generation_returns_none() -> None:
    """Submitting the same job twice is None on the second attempt."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "reward": 1.5})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        assert await client.submit({"id": "job-1", "generation": "answer"}) == 1.5
        assert await client.submit({"id": "job-1", "generation": "answer"}) is None


async def test_submit_already_submitted_message_returns_none() -> None:
    """A 400 whose message (not rc) says "already submitted" also collapses to None."""
    transport = _StaticTransport(status=400, payload={"message": "this job was already submitted"})
    client = HordeClient(BASE_URL, FAKE_KEY, transport=transport)
    assert await client.submit({"id": "job-1", "generation": "answer"}) is None
    await client.aclose()


async def test_submit_nonconformant_reply_raises() -> None:
    """A nonconformant rejection is a real error carrying the horde return code."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "nonconformant": True})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        with pytest.raises(HordeError) as excinfo:
            await client.submit({"id": "job-1", "generation": "answer"})
    assert excinfo.value.status == 400
    assert excinfo.value.rc == "ChatSubmitNonconformant"


async def test_progress_accepted_ack_reports_seq_and_cancelled() -> None:
    """An accepted delta answers 200 with the accepted seq and a False cancel flag."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        ack = await client.progress("job-1", 1, {"content": "Hel"})
        assert ack == ProgressAck(status=200, accepted_seq=1, cancelled=False)


async def test_progress_out_of_sequence_reports_expected_seq() -> None:
    """Skipping a seq answers 409 and tells the runner which seq the horde wants next."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        await client.progress("job-1", 1, {"content": "Hel"})
        ack = await client.progress("job-1", 3, {"content": "lo"})
        assert ack.status == 409
        assert ack.expected_seq == 2
        assert ack.accepted_seq is None


async def test_progress_unknown_job_maps_to_404() -> None:
    """Streaming against a job the horde never offered answers 404 without raising."""
    fake = FakeHorde()
    async with fake.client() as client:
        ack = await client.progress("job-unknown", 1, {"content": "x"})
        assert ack.status == 404


async def test_progress_non_streaming_job_maps_to_404() -> None:
    """A popped job without stream_progress answers 404 too."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1"})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        ack = await client.progress("job-1", 1, {"content": "x"})
        assert ack.status == 404


async def test_progress_oversized_delta_maps_to_413() -> None:
    """A delta beyond the 262144 character cap answers 413 without raising."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        ack = await client.progress("job-1", 1, {"content": "x" * 262145})
        assert ack.status == 413


async def test_progress_cancelled_flag_surfaces_on_accept() -> None:
    """A cancelled job still accepts deltas but reports cancelled=True."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    fake.cancelled.add("job-1")
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        ack = await client.progress("job-1", 1, {"content": "Hel"})
        assert ack.status == 200
        assert ack.cancelled is True


async def test_worker_modify_sends_only_given_fields_and_never_paused() -> None:
    """The PUT body mirrors exactly the non-None fields and can never contain paused."""
    transport = _StaticTransport(status=200, payload={})
    client = HordeClient(BASE_URL, FAKE_KEY, transport=transport)
    await client.worker_modify("w-1", name="renamed", info="updated info")
    await client.aclose()
    body = transport.requests[0].read()
    payload = json.loads(body)
    assert payload == {"name": "renamed", "info": "updated info"}
    assert "paused" not in payload
    assert transport.requests[0].url.path == "/api/v2/workers/w-1"


async def test_worker_modify_merges_into_fake_record() -> None:
    """maintenance lands in the record as maintenance_mode; msg and team merge too."""
    fake = FakeHorde()
    fake.add_worker("bridge", team="")
    async with fake.client() as client:
        result = await client.worker_modify("w-1", maintenance=True, maintenance_msg="back soon", team="loners")
    record = fake.workers["w-1"]
    assert record["maintenance_mode"] is True
    assert record["maintenance_msg"] == "back soon"
    assert record["team"] == "loners"
    assert result == {"maintenance": True, "paused": False}


async def test_worker_modify_without_fields_raises_value_error() -> None:
    """A modify call with every field None is a caller bug, not a request."""
    fake = FakeHorde()
    async with fake.client() as client:
        with pytest.raises(ValueError):
            await client.worker_modify("w-1")


async def test_worker_delete_returns_deleted_ids() -> None:
    """Deleting answers with the worker's id and name and removes the record."""
    fake = FakeHorde()
    fake.add_worker("bridge")
    async with fake.client() as client:
        result = await client.worker_delete("w-1")
    assert result == {"deleted_id": "w-1", "deleted_name": "bridge"}
    assert "w-1" not in fake.workers


async def test_worker_get_by_id_and_by_name() -> None:
    """The same record is reachable under /workers/{id} and /workers/name/{name}."""
    fake = FakeHorde()
    record = fake.add_worker("bridge")
    async with fake.client() as client:
        by_id = await client.worker_get("w-1")
        by_name = await client.worker_get("bridge", by_name=True)
    assert by_id == record
    assert by_name == record
    assert ("GET", "/api/v2/workers/w-1", FAKE_KEY) in fake.calls
    assert ("GET", "/api/v2/workers/name/bridge", FAKE_KEY) in fake.calls


async def test_worker_get_missing_raises_worker_not_found() -> None:
    """An unknown worker id raises HordeError 404 with the horde return code."""
    fake = FakeHorde()
    async with fake.client() as client:
        with pytest.raises(HordeError) as excinfo:
            await client.worker_get("w-404")
    assert excinfo.value.status == 404
    assert excinfo.value.rc == "WorkerNotFound"


async def test_workers_mine_applies_filters_and_returns_page_shape() -> None:
    """The mine endpoint filters by type, online and name_contains and pages by limit."""
    fake = FakeHorde()
    fake.add_worker("alpha-one")
    fake.add_worker("beta-two")
    fake.workers["w-2"]["online"] = True
    fake.add_worker("gamma-three", type="image")
    async with fake.client() as client:
        page = await client.workers_mine()
        assert page["total"] == 3
        assert page["next_cursor"] is None
        assert [w["name"] for w in page["workers"]] == ["alpha-one", "beta-two", "gamma-three"]

        assert (await client.workers_mine(type="text"))["total"] == 2
        online = await client.workers_mine(online="true")
        assert [w["name"] for w in online["workers"]] == ["beta-two"]
        contained = await client.workers_mine(name_contains="two")
        assert [w["name"] for w in contained["workers"]] == ["beta-two"]
        limited = await client.workers_mine(limit=1)
        assert len(limited["workers"]) == 1
        assert limited["total"] == 3


async def test_worker_messages_filters_by_worker_and_validity() -> None:
    """Messages are narrowed by worker_id and validity, defaulting to active ones."""
    fake = FakeHorde()
    fake.messages = [
        {"worker_id": "w-1", "validity": "active", "message": "a"},
        {"worker_id": "w-2", "validity": "active", "message": "b"},
        {"worker_id": "w-1", "validity": "expired", "message": "c"},
    ]
    async with fake.client() as client:
        active = await client.worker_messages()
        assert [m["message"] for m in active] == ["a", "b"]
        mine = await client.worker_messages("w-1")
        assert [m["message"] for m in mine] == ["a"]
        expired = await client.worker_messages("w-1", validity="expired")
        assert [m["message"] for m in expired] == ["c"]


async def test_status_endpoints_return_fake_state() -> None:
    """find_user, performance, modes, news and models each return the configured state."""
    fake = FakeHorde()
    fake.news = [{"title": "hello"}]
    fake.models = [{"name": "gemma-3", "count": 2, "type": "text"}]
    async with fake.client() as client:
        assert await client.find_user() == fake.account
        assert await client.performance() == fake.performance
        assert await client.modes() == fake.modes
        assert await client.news() == fake.news
        assert await client.models() == fake.models
    assert ("GET", "/api/v2/status/models", FAKE_KEY) in fake.calls


async def test_heartbeat_true_on_2xx_and_false_on_error_status() -> None:
    """Heartbeat is a boolean probe: True on 2xx, False on any HTTP error status."""
    fake = FakeHorde()
    async with fake.client() as client:
        assert await client.heartbeat() is True

    transport = _StaticTransport(status=503, payload={})
    client = HordeClient(BASE_URL, FAKE_KEY, transport=transport)
    assert await client.heartbeat() is False
    await client.aclose()


async def test_heartbeat_transport_failure_raises_horde_error_status_0() -> None:
    """A dead connection raises HordeError(0) with the "horde unreachable" marker."""
    client = HordeClient(BASE_URL, FAKE_KEY, transport=_BrokenTransport(httpx.ConnectError("nope")))
    with pytest.raises(HordeError) as excinfo:
        await client.heartbeat()
    await client.aclose()
    assert excinfo.value.status == 0
    assert excinfo.value.rc is None
    assert excinfo.value.message.startswith("horde unreachable")


async def test_timeout_wraps_as_horde_error_status_0() -> None:
    """Timeouts are wrapped exactly like other transport failures."""
    client = HordeClient(BASE_URL, FAKE_KEY, transport=_BrokenTransport(httpx.ReadTimeout("slow horde")))
    with pytest.raises(HordeError) as excinfo:
        await client.pop({"name": "bridge"})
    await client.aclose()
    assert excinfo.value.status == 0
    assert excinfo.value.rc is None


async def test_stalled_request_times_out_once_and_next_request_succeeds() -> None:
    calls = []

    async def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            await asyncio.Event().wait()
        return httpx.Response(200, json={"workers": []})

    async with HordeClient(BASE_URL, FAKE_KEY, transport=httpx.MockTransport(handle), timeout=0.05) as client:
        with pytest.raises(HordeError) as error:
            await asyncio.wait_for(client.pop({"name": "bridge"}), 2)
        assert error.value.status == 0
        assert await client.workers_mine() == {"workers": []}
        assert calls == ["POST", "GET"]


async def test_non_json_error_body_becomes_message_excerpt() -> None:
    """An HTML-ish error page surfaces as a HordeError whose message is the body excerpt."""

    class _HtmlTransport(httpx.AsyncBaseTransport):
        """Serve a non-JSON error page the way an intermediary proxy would."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, content=b"<html>bad gateway</html>")

    client = HordeClient(BASE_URL, FAKE_KEY, transport=_HtmlTransport())
    with pytest.raises(HordeError) as excinfo:
        await client.find_user()
    await client.aclose()
    assert excinfo.value.status == 502
    assert excinfo.value.rc is None
    assert excinfo.value.message == "<html>bad gateway</html>"
