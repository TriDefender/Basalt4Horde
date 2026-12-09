"""Tests for the in-process :class:`~tests.contract.fake_horde.FakeHorde` itself (W1G).

These pin the fake's state machine — pop ordering and error ladder, submit rules, the
chat-progress sequence machine, worker administration and the call log — independently
of the client, using either the bound client or a raw ``httpx.AsyncClient`` for requests
the client would refuse to send.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from basalt_worker.adapters.horde_client import HordeClient, HordeError
from tests.contract.fake_horde import FakeHorde

FAKE_KEY = "fake-key-0000"
BASE_URL = "https://fakehorde.test"
POP_PATH = "/api/v2/generate/text/pop"


async def _raw(fake: FakeHorde, method: str, path: str, **kwargs: Any) -> httpx.Response:
    """Send one raw request through the fake's transport, bypassing HordeClient."""
    async with httpx.AsyncClient(transport=fake.transport) as client:
        return await client.request(method, f"{BASE_URL}{path}", **kwargs)


async def test_pop_serves_queued_jobs_fifo_then_empty() -> None:
    """Jobs come out in queue order; an exhausted queue answers id=None with the ttl."""
    fake = FakeHorde(ttl=42)
    fake.jobs.append({"id": "job-1", "payload": {"prompt": "one"}})
    fake.jobs.append({"id": "job-2", "payload": {"prompt": "two"}})
    async with fake.client() as client:
        first = await client.pop({"name": "bridge"})
        second = await client.pop({"name": "bridge"})
        third = await client.pop({"name": "bridge"})
    assert first.job is not None and first.job["id"] == "job-1"
    assert second.job is not None and second.job["id"] == "job-2"
    assert third.job is None
    assert first.job is not None and first.job["ttl"] == 42
    assert third.skipped == {} and third.messages == []


async def test_pop_records_every_received_body() -> None:
    """Every pop body is logged even when the request is rejected for a bad key."""
    fake = FakeHorde()
    client = HordeClient(BASE_URL, "wrong-key-9999", transport=fake.transport)
    with pytest.raises(HordeError):
        await client.pop({"name": "bridge", "models": ["gemma-3"]})
    await client.aclose()
    assert fake.pops == [{"name": "bridge", "models": ["gemma-3"]}]


async def test_pop_without_api_key_answers_401() -> None:
    """A pop with no apikey header at all is rejected with InvalidAPIKey."""
    response = await _raw(FakeHorde(), "POST", POP_PATH, json={"name": "bridge"})
    assert response.status_code == 401
    assert response.json() == {"rc": "InvalidAPIKey"}


async def test_pop_maintenance_latches_until_cleared() -> None:
    """While maintenance is set every pop answers 503; clearing it resumes serving."""
    fake = FakeHorde()
    fake.maintenance = True
    async with fake.client() as client:
        with pytest.raises(HordeError) as first:
            await client.pop({"name": "bridge"})
        with pytest.raises(HordeError) as second:
            await client.pop({"name": "bridge"})
        assert first.value.rc == "WorkerMaintenance"
        assert second.value.status == 503
        fake.maintenance = False
        assert (await client.pop({"name": "bridge"})).job is None


async def test_pop_flagged_answers_flagged_rc() -> None:
    """The flagged latch answers 503 with WorkerFlaggedMaintenance."""
    fake = FakeHorde()
    fake.flagged = True
    async with fake.client() as client:
        with pytest.raises(HordeError) as excinfo:
            await client.pop({"name": "bridge"})
    assert excinfo.value.status == 503
    assert excinfo.value.rc == "WorkerFlaggedMaintenance"


async def test_next_pop_error_serves_once_then_resets() -> None:
    """A one-shot error is served exactly once and the latch clears itself."""
    fake = FakeHorde()
    fake.next_pop_error = (500, {"rc": "HordeDown", "message": "try later"})
    async with fake.client() as client:
        with pytest.raises(HordeError) as excinfo:
            await client.pop({"name": "bridge"})
        assert excinfo.value.status == 500
        assert excinfo.value.rc == "HordeDown"
        assert fake.next_pop_error is None
        assert (await client.pop({"name": "bridge"})).job is None


async def test_rate_limit_starts_after_threshold() -> None:
    """Pops up to the threshold are served; beyond it every pop answers 429."""
    fake = FakeHorde()
    fake.rate_limit_after = 2
    async with fake.client() as client:
        assert (await client.pop({"name": "bridge"})).job is None
        assert (await client.pop({"name": "bridge"})).job is None
        with pytest.raises(HordeError) as excinfo:
            await client.pop({"name": "bridge"})
        assert excinfo.value.status == 429
        assert excinfo.value.rc == "TooManyRequests"
    assert fake.pops_since_limit == 2


async def test_pop_marks_the_named_worker_online() -> None:
    """Pop is registration: the worker named in the body flips to online."""
    fake = FakeHorde()
    fake.add_worker("bridge")
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
    assert fake.workers["w-1"]["online"] is True


async def test_submit_unknown_job_answers_404() -> None:
    """A submit for an id the horde never popped is InvalidJobID."""
    fake = FakeHorde()
    async with fake.client() as client:
        assert await client.submit({"id": "job-x", "generation": "text"}) is None
    assert fake.submitted == []


async def test_submit_requires_the_job_to_have_been_popped() -> None:
    """A queued-but-never-popped job is still unknown to the horde."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "reward": 3.0})
    async with fake.client() as client:
        assert await client.submit({"id": "job-1", "generation": "text"}) is None
        await client.pop({"name": "bridge"})
        assert await client.submit({"id": "job-1", "generation": "text"}) == 3.0


async def test_submit_accepts_records_and_then_duplicates_reject() -> None:
    """The first submit records the body and pays the default reward; a second is DuplicateGen."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1"})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        assert await client.submit({"id": "job-1", "generation": "answer"}) == 1.5
        assert await client.submit({"id": "job-1", "generation": "answer"}) is None
    assert fake.submitted == [{"id": "job-1", "generation": "answer"}]


async def test_submit_nonconformant_rejects_without_recording() -> None:
    """A nonconformant job is rejected with its rc and never lands in submitted."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "nonconformant": True})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        with pytest.raises(HordeError) as excinfo:
            await client.submit({"id": "job-1", "generation": "answer"})
        assert excinfo.value.rc == "ChatSubmitNonconformant"
    assert fake.submitted == []


async def test_progress_requires_a_streaming_popped_job() -> None:
    """Unknown ids and popped jobs without stream_progress both answer ChatProgressNotStreaming."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1"})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        assert (await client.progress("job-unknown", 1, {"content": "x"})).status == 404
        assert (await client.progress("job-1", 1, {"content": "x"})).status == 404


async def test_progress_sequence_accepts_retry_and_resync() -> None:
    """seq current+1 accepts, an exact retry of the last seq is idempotent, gaps answer 409."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        first = await client.progress("job-1", 1, {"content": "a"})
        assert first.status == 200 and first.accepted_seq == 1
        retry = await client.progress("job-1", 1, {"content": "a"})
        assert retry.status == 200 and retry.accepted_seq == 1
        second = await client.progress("job-1", 2, {"content": "b"})
        assert second.status == 200 and second.accepted_seq == 2
        gap = await client.progress("job-1", 4, {"content": "c"})
        assert gap.status == 409 and gap.expected_seq == 3
        rewind = await client.progress("job-1", 1, {"content": "a"})
        assert rewind.status == 409 and rewind.expected_seq == 3


async def test_progress_first_seq_must_be_one() -> None:
    """Nothing accepted yet: only seq 1 is acceptable, anything else is a 409."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        early = await client.progress("job-1", 2, {"content": "a"})
        assert early.status == 409 and early.expected_seq == 1
        assert (await client.progress("job-1", 1, {"content": "a"})).status == 200


async def test_progress_cancelled_surfaces_on_accept_and_retry() -> None:
    """Cancellation shows up on every later answer for that job."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    fake.cancelled.add("job-1")
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        assert (await client.progress("job-1", 1, {"content": "a"})).cancelled is True
        assert (await client.progress("job-1", 1, {"content": "a"})).cancelled is True


async def test_progress_oversized_delta_is_413_and_does_not_advance() -> None:
    """A delta past the 262144 cap is refused and the sequence does not move."""
    fake = FakeHorde()
    fake.jobs.append({"id": "job-1", "payload": {"stream_progress": True}})
    async with fake.client() as client:
        await client.pop({"name": "bridge"})
        assert (await client.progress("job-1", 1, {"content": "x" * 262145})).status == 413
        ok = await client.progress("job-1", 1, {"content": "x" * 262144})
        assert ok.status == 200 and ok.accepted_seq == 1


async def test_worker_crud_round_trip() -> None:
    """Create, read by id and name, modify, list and delete — full admin cycle."""
    fake = FakeHorde()
    record = fake.add_worker("bridge", info="seeded")
    assert record["id"] == "w-1"
    assert record["type"] == "text" and record["online"] is False
    fake.add_worker("second")
    async with fake.client() as client:
        assert (await client.worker_get("w-1"))["name"] == "bridge"
        assert (await client.worker_get("second", by_name=True))["id"] == "w-2"
        await client.worker_modify("w-1", info="hello", team="solo", name="renamed")
        page = await client.workers_mine(name_contains="renamed")
        assert page["total"] == 1
        deleted = await client.worker_delete("w-1")
    assert deleted == {"deleted_id": "w-1", "deleted_name": "renamed"}
    assert set(fake.workers) == {"w-2"}


async def test_worker_modify_unknown_worker_is_404() -> None:
    """PUT and DELETE on an unknown id answer WorkerNotFound."""
    fake = FakeHorde()
    async with fake.client() as client:
        with pytest.raises(HordeError) as modify_error:
            await client.worker_modify("w-404", info="x")
        with pytest.raises(HordeError) as delete_error:
            await client.worker_delete("w-404")
    assert modify_error.value.rc == "WorkerNotFound"
    assert delete_error.value.rc == "WorkerNotFound"


async def test_worker_put_with_empty_body_answers_no_mod_selected() -> None:
    """An empty PUT on an existing worker is rejected with NoWorkerModSelected."""
    fake = FakeHorde()
    fake.add_worker("bridge")
    response = await _raw(fake, "PUT", "/api/v2/workers/w-1", json={})
    assert response.status_code == 400
    assert response.json() == {"rc": "NoWorkerModSelected"}


async def test_worker_name_conflict_answers_already_exists() -> None:
    """Renaming a worker onto another's name is rejected with WorkerNameAlreadyExists."""
    fake = FakeHorde()
    fake.add_worker("bridge")
    fake.add_worker("twin")
    async with fake.client() as client:
        with pytest.raises(HordeError) as excinfo:
            await client.worker_modify("w-1", name="twin")
    assert excinfo.value.rc == "WorkerNameAlreadyExists"
    assert fake.workers["w-1"]["name"] == "bridge"


async def test_worker_modify_renaming_to_own_name_is_no_conflict() -> None:
    """Renaming a worker to its own current name is not a conflict."""
    fake = FakeHorde()
    fake.add_worker("bridge")
    async with fake.client() as client:
        await client.worker_modify("w-1", name="bridge", team="x")
    assert fake.workers["w-1"]["team"] == "x"


async def test_mine_filters_and_limit() -> None:
    """type, online and name_contains combine; limit slices while total stays whole."""
    fake = FakeHorde()
    fake.add_worker("alpha")
    fake.add_worker("beta-two")
    fake.add_worker("gamma", type="image")
    fake.workers["w-2"]["online"] = True
    async with fake.client() as client:
        page = await client.workers_mine(type="text", online="false")
        assert [w["name"] for w in page["workers"]] == ["alpha"] and page["total"] == 1
        sliced = await client.workers_mine(limit=2)
        assert len(sliced["workers"]) == 2 and sliced["total"] == 3


async def test_worker_messages_filtering() -> None:
    """Messages filter by worker_id and validity, defaulting to active."""
    fake = FakeHorde()
    fake.messages = [
        {"worker_id": "w-1", "validity": "active", "message": "a"},
        {"worker_id": "w-1", "validity": "expired", "message": "b"},
        {"worker_id": "w-2", "validity": "active", "message": "c"},
    ]
    async with fake.client() as client:
        assert len(await client.worker_messages()) == 2
        assert [m["message"] for m in await client.worker_messages("w-1")] == ["a"]
        assert [m["message"] for m in await client.worker_messages(validity="expired")] == ["b"]


async def test_status_endpoints_serve_their_state() -> None:
    """The read-only status routes return the configured containers; heartbeat is empty."""
    fake = FakeHorde()
    fake.news = [{"title": "hello"}]
    fake.models = [{"name": "gemma-3", "count": 1}]
    async with fake.client() as client:
        assert await client.find_user() == fake.account
        assert await client.performance() == fake.performance
        assert await client.modes() == fake.modes
        assert await client.news() == fake.news
        assert await client.models() == fake.models
        assert await client.heartbeat() is True


async def test_unknown_route_answers_404() -> None:
    """Anything the fake does not implement answers a plain 404 JSON body."""
    response = await _raw(FakeHorde(), "GET", "/api/v2/status/unknown")
    assert response.status_code == 404


async def test_call_log_records_method_path_and_key() -> None:
    """Every request lands in calls as (method, path, apikey) in order."""
    fake = FakeHorde()
    async with fake.client() as client:
        await client.find_user()
        await client.pop({"name": "bridge"})
        await client.heartbeat()
    assert fake.calls == [
        ("GET", "/api/v2/find_user", FAKE_KEY),
        ("POST", POP_PATH, FAKE_KEY),
        ("GET", "/api/v2/status/heartbeat", FAKE_KEY),
    ]


async def test_down_refuses_every_connection_until_the_horde_is_back() -> None:
    """``down`` models an unreachable horde: every call is a transport failure, logged, until cleared."""
    fake = FakeHorde()
    async with fake.client() as client:
        fake.down = True
        with pytest.raises(HordeError) as excinfo:
            await client.find_user()
        with pytest.raises(HordeError):
            await client.pop({"name": "bridge"})
        assert (excinfo.value.status, excinfo.value.rc) == (0, None)
        fake.down = False
        assert (await client.find_user())["username"] == "fake-owner"
    assert fake.calls[-1] == ("GET", "/api/v2/find_user", FAKE_KEY)


async def test_a_chat_job_is_served_marked_chat_and_a_prompt_job_is_not() -> None:
    """As on the real horde: a chat pop carries ``chat: true``; a prompt job has no such field."""
    fake = FakeHorde()
    fake.jobs.append({"id": "chat-1", "model": "m", "chat": True, "payload": {"messages": [], "stream_progress": True}})
    fake.jobs.append({"id": "prompt-1", "model": "m", "payload": {"prompt": "hi"}})
    async with fake.client() as client:
        chat = await client.pop({"name": "bridge"})
        prompt = await client.pop({"name": "bridge"})
    assert chat.job is not None and chat.job["chat"] is True
    assert prompt.job is not None and "chat" not in prompt.job  # how the worker tells the kinds apart
    # the marker lives on the served job, never inside the payload
    assert "stream_progress" in chat.job["payload"] and "chat" not in chat.job["payload"]
