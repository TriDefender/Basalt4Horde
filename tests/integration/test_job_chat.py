"""Integration tests for the chat-job runner: pop → stream → enforce → submit against the fakes.

Every test drives :func:`basalt_worker.engine.job_chat.run_chat_job` with the in-process fake
horde and fake Basalt, one ``EventBus`` per test, and asserts after ``bus.wait_idle()``. The
progress pacer and the stream cut-offs are deterministic because the tests monkeypatch the
module's ``_clock`` with a scripted clock (the final scripted value holds forever, so any
unscripted call keeps returning it instead of advancing time).
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import basalt_worker.engine.job_chat as job_chat
from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from basalt_worker.adapters.horde_client import HordeClient, HordeError, ProgressAck
from basalt_worker.config.settings import Settings, WorkerSettings
from basalt_worker.core.faults import FaultReason
from basalt_worker.engine import capabilities, submit
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.capabilities import Capabilities
from basalt_worker.engine.events import Event, JobEvent, LogEvent
from basalt_worker.engine.job_chat import PROGRESS_INTERVAL_S, classify_fault, run_chat_job
from basalt_worker.engine.jobs_types import JobContext, Outcome
from basalt_worker.engine.submit import SUBMIT_ATTEMPTS
from tests.contract.fake_basalt import ChatScript, FakeBasalt
from tests.contract.fake_horde import FakeHorde

MODEL = "test-model"


class ScriptedClock:
    """Deterministic clock: hands out scripted values in order, holding the last one forever."""

    def __init__(self, *values: float) -> None:
        self._values = list(values)
        self._now = values[-1] if values else 0.0

    def __call__(self) -> float:
        if self._values:
            self._now = self._values.pop(0)
        return self._now


class ProgressSpy:
    """Duck-typed HordeClient wrapper recording progress posts while forwarding them.

    ``first_ack`` (when given) is answered instead of forwarding the first post, e.g. a 409.
    """

    def __init__(self, inner: HordeClient, *, first_ack: ProgressAck | None = None) -> None:
        self.inner = inner
        self.posts: list[tuple[int, dict[str, Any]]] = []
        self._first_ack = first_ack

    async def progress(self, job_id: str, seq: int, delta: dict[str, Any]) -> ProgressAck:
        self.posts.append((seq, delta))
        if self._first_ack is not None:
            ack, self._first_ack = self._first_ack, None
            return ack
        return await self.inner.progress(job_id, seq, delta)

    async def submit(self, body: dict[str, Any]) -> float | None:
        return await self.inner.submit(body)


class FlakySubmitHorde:
    """Duck-typed HordeClient wrapper recording submit attempts: the scripted leading entries
    raise, the rest forward (the submit counterpart of ``ProgressSpy``)."""

    def __init__(self, inner: HordeClient, errors: list[HordeError]) -> None:
        self.inner = inner
        self.errors = list(errors)
        self.attempts = 0

    async def submit(self, body: dict[str, Any]) -> float | None:
        self.attempts += 1
        if not self.errors:
            return await self.inner.submit(body)
        raise self.errors.pop(0)


class Rig:
    """One popped chat job plus everything around it: fakes, bus, collected events, clients."""

    def __init__(self) -> None:
        self.fake_horde = FakeHorde()
        self.fake_basalt = FakeBasalt()
        self.bus = EventBus()
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)
        self.horde: HordeClient | None = None
        self.basalt: BasaltClient | None = None

    async def __aenter__(self) -> Rig:
        self.horde = self.fake_horde.client()
        self.basalt = self.fake_basalt.client()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        assert self.horde is not None and self.basalt is not None
        await self.horde.aclose()
        await self.basalt.aclose()

    async def pop(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        nonconformant: bool = False,
        reward: float = 1.5,
    ) -> dict[str, Any]:
        """Queue a chat job on the fake horde and pop it, as the pop loop would; returns ctx.pop.

        Whether the client streams is the payload's ``stream_progress`` alone, exactly as on
        the real horde: a popped job carries no such flag at its top level.
        """
        self.fake_horde.jobs.append(
            {
                "id": job_id,
                "model": MODEL,
                "payload": payload,
                "reward": reward,
                "nonconformant": nonconformant,
            }
        )
        async with self.fake_horde.client() as popper:
            popped = await popper.pop({"name": "basalt-worker-test"})
        assert popped.job is not None
        return dict(popped.job)

    def ctx(
        self,
        pop: dict[str, Any],
        *,
        deadline: float | None = None,
        settings: Settings | None = None,
        horde: Any = None,
        job_id: str = "job-1",
    ) -> JobContext:
        """Build the JobContext; ``horde`` defaults to the rig's client (pass a ProgressSpy to record posts)."""
        return JobContext(
            job_id=job_id,
            kind="chat",
            model=MODEL,
            engine_model=MODEL,
            pop=pop,
            deadline=deadline if deadline is not None else time.monotonic() + 600,
            settings=settings or Settings(),
            horde=horde if horde is not None else self.horde,
            basalt=self.basalt,
            bus=self.bus,
        )

    async def run(self, ctx: JobContext) -> Outcome:
        """Run the job and drain the bus so the event assertions see every published event."""
        outcome = await run_chat_job(ctx)
        await self.bus.wait_idle()
        return outcome

    def job_events(self) -> list[JobEvent]:
        return [e for e in self.events if isinstance(e, JobEvent)]

    def log_messages(self) -> list[str]:
        return [e.message for e in self.events if isinstance(e, LogEvent)]


# --- happy paths -----------------------------------------------------------


async def test_non_streaming_happy_path_submits_exact_body() -> None:
    """A plain chat job submits exactly the horde's chat submit shape plus the usage tokens."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(
                deltas=[{"content": "Hello"}],
                finish_reason="stop",
                usage={"prompt_tokens": 10, "completion_tokens": 5},
            )
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    assert outcome.reward == 1.5
    assert outcome.submit_body is not None
    assert set(outcome.submit_body) == {
        "id",
        "model_id",
        "message",
        "finish_reason",
        "native_finish_reason",
        "prompt_tokens",
        "completion_tokens",
    }
    assert outcome.submit_body["id"] == "job-1"
    assert outcome.submit_body["model_id"] == MODEL
    assert outcome.submit_body["message"] == {"role": "assistant", "content": "Hello"}
    assert outcome.submit_body["finish_reason"] == "stop"
    assert outcome.submit_body["native_finish_reason"] == "stop"
    assert outcome.submit_body["prompt_tokens"] == 10
    assert outcome.submit_body["completion_tokens"] == 5
    assert r.fake_horde.submitted == [outcome.submit_body]
    assert r.job_events()[-1].kind == "submitted"
    assert r.job_events()[-1].kudos == 1.5
    assert "submitted generation job-1 (kudos 1.5)" in r.log_messages()


async def test_streaming_happy_path_posts_progress_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """A streaming job posts seq 1..n in order; content is always present, reasoning only when generated."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(
                deltas=[{"content": "c1"}, {"reasoning_content": "r1"}, {"content": "c2"}, {"content": "c3"}],
                finish_reason="stop",
                usage={"prompt_tokens": 2, "completion_tokens": 3},
            )
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        assert "stream_progress" not in pop  # the horde's pop shape: the flag lives in the payload only
        spy = ProgressSpy(r.horde)  # type: ignore[arg-type]
        # the first chunk (clock 1.0) fires a paced post; the rest accumulate until the flush
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 1.0))
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert outcome.progress_posts == 2
    assert [seq for seq, _ in spy.posts] == [1, 2]
    assert spy.posts[0][1] == {"content": "c1"}
    assert spy.posts[1][1] == {"content": "c2c3", "reasoning_content": "r1"}
    assert isinstance(spy.posts[0][1]["content"], str)  # delta.content: required horde-side, always present
    assert "reasoning_content" not in spy.posts[0][1]  # only posted when there was reasoning
    body = outcome.submit_body
    assert body is not None
    assert body["message"]["content"] == "c1c2c3"
    assert body["message"]["reasoning_content"] == "r1"
    assert body["prompt_tokens"] == 2 and body["completion_tokens"] == 3


async def test_chunks_within_one_interval_share_one_post_and_the_flush_posts_the_remainder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pacer collapses several chunks into one post per interval; the final window is flushed."""
    # clock call order: started, deadline check, last_post init, then (on_chunk, stop_when) per chunk
    step = 0.2  # three chunks span 0.6 > PROGRESS_INTERVAL_S, so exactly one mid-stream post fires
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": f"c{i}"} for i in range(1, 6)], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        spy = ProgressSpy(r.horde)  # type: ignore[arg-type]
        monkeypatch.setattr(
            job_chat,
            "_clock",
            ScriptedClock(0.0, 0.0, 0.0, step, step, step, step, step, step, PROGRESS_INTERVAL_S + 0.1),
        )
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert outcome.progress_posts == 2
    assert spy.posts == [(1, {"content": "c1c2c3c4"}), (2, {"content": "c5"})]


async def test_progress_409_resyncs_to_expected_seq(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a 409 the next post carries the horde's expected_seq and a warning is logged."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": "c1"}, {"content": "c2"}, {"content": "c3"}], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        spy = ProgressSpy(r.horde, first_ack=ProgressAck(status=409, expected_seq=1))  # type: ignore[arg-type]
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 1.0))
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert [seq for seq, _ in spy.posts] == [1, 1]  # the resynced post re-uses expected_seq = 1
    assert spy.posts[0][1] == {"content": "c1"}
    assert spy.posts[1][1] == {"content": "c2c3"}
    assert any("resyncing" in message for message in r.log_messages())


async def test_progress_404_stops_progress_but_generation_completes_and_submits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 404 answer switches progress off; the generation still runs to completion and is submitted."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": "c1"}, {"content": "c2"}], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        # the horde stopped taking progress for this job (it lapsed or was cancelled server-side)
        spy = ProgressSpy(r.horde, first_ack=ProgressAck(status=404))  # type: ignore[arg-type]
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 1.0))
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert outcome.progress_posts == 0
    assert [seq for seq, _ in spy.posts] == [1]  # exactly one attempt, then progress stays off
    assert outcome.submit_body is not None
    assert outcome.submit_body["message"]["content"] == "c1c2"
    assert any("no longer takes progress" in message for message in r.log_messages())


async def test_client_cancel_via_progress_stops_without_submitting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled=True progress ack stops the stream; nothing is submitted and the job is 'cancelled'."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": "c1"}, {"content": "c2"}, {"content": "c3"}], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        spy = ProgressSpy(r.horde)  # type: ignore[arg-type]
        r.fake_horde.cancelled.add("job-1")
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 1.0))
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "cancelled"
    assert outcome.progress_posts == 1
    assert r.fake_horde.submitted == []
    assert [e.kind for e in r.job_events()] == ["started", "cancelled"]
    assert r.job_events()[-1].detail == "cancelled by the client via progress"


async def test_runaway_stream_is_cut_at_the_cap_and_submitted_with_finish_length() -> None:
    """A backend that ignores max_tokens is cut at max_tokens + grace, with finish_reason 'length'."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "x"}] * 40, finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "max_length": 16})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    assert outcome.submit_body is not None
    assert outcome.submit_body["message"]["content"] == "x" * 32  # 16 + max(16, 16 // 4) chunks
    assert outcome.submit_body["finish_reason"] == "length"
    assert outcome.submit_body["native_finish_reason"] == "length"


async def test_deadline_reached_mid_stream_cuts_with_finish_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline check inside the stream cuts it and the partial reply is submitted as 'length'."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": "c1"}, {"content": "c2"}, {"content": "c3"}], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        # non-streaming: on_chunk never calls the clock (the post check short-circuits), so the
        # call order is: started, deadline check, last_post init, then stop_when per chunk — the
        # second chunk's stop_when sees the deadline
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 0.0, 10.0))
        outcome = await r.run(r.ctx(pop, deadline=10.0))

    assert outcome.state == "submitted"
    assert outcome.submit_body is not None
    assert outcome.submit_body["message"]["content"] == "c1c2"  # the chunk that tripped the deadline is kept
    assert outcome.submit_body["finish_reason"] == "length"


async def test_a_tool_call_being_assembled_prevents_the_cap_cut() -> None:
    """Counting past the cap does not cut while a tool call is mid-assembly; the full reply is submitted."""
    fragments = (
        [{"content": "x"}] * 20
        + [
            {
                "tool_calls": [
                    {"index": 0, "id": "c1", "type": "function", "function": {"name": "ping", "arguments": '{"x":'}}
                ]
            },
            {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
        ]
        + [{"content": "y"}] * 20
    )
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=fragments, finish_reason="tool_calls"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "max_length": 16})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    body = outcome.submit_body
    assert body is not None
    assert body["message"]["content"] == "x" * 20 + "y" * 20  # 40 > 32 chunks, but no cut mid call
    assert body["message"]["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "ping", "arguments": '{"x":1}'}}
    ]
    assert body["finish_reason"] == "tool_calls"


async def test_tool_call_fragments_assemble_with_finish_tool_calls() -> None:
    """Fragmented tool-call deltas merge into one assembled call and finish as 'tool_calls'."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(
                deltas=[
                    {
                        "tool_calls": [
                            {"index": 0, "id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{"}}
                        ]
                    },
                    {"tool_calls": [{"index": 0, "function": {"arguments": '"x": 1}'}}]},
                ],
                finish_reason="tool_calls",
            )
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    body = outcome.submit_body
    assert body is not None
    assert body["message"] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ping", "arguments": '{"x": 1}'}}],
    }
    assert body["finish_reason"] == "tool_calls"
    assert body["native_finish_reason"] == "tool_calls"


# --- engine failures --------------------------------------------------------


async def test_overflow_400_faults_prompt_overflow() -> None:
    """A 400 about the context length faults the job as prompt_overflow (request-caused)."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[], status=400, error_text="prompt exceeds context"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.PROMPT_OVERFLOW
    assert "overflow" in outcome.detail and "400" in outcome.detail
    assert r.fake_horde.submitted[0]["fault_reason"] == "prompt_overflow"


async def test_grammar_400_faults_unbuildable_grammar() -> None:
    """A 400 about the grammar faults the job as unbuildable_grammar (request-caused)."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[], status=400, error_text="grammar rule broken"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.UNBUILDABLE_GRAMMAR
    assert r.fake_horde.submitted[0]["fault_reason"] == "unbuildable_grammar"


async def test_http_500_faults_generation_error() -> None:
    """Any other engine failure (here a 500) faults the job as generation_error."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[], status=500, error_text="boom"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.GENERATION_ERROR
    assert "http" in outcome.detail and "500" in outcome.detail
    assert r.fake_horde.submitted[0]["fault_reason"] == "generation_error"


async def test_deadline_passed_before_generation_faults_without_touching_the_engine() -> None:
    """A deadline that has already passed faults immediately — no Basalt call is made."""
    async with Rig() as r:
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop, deadline=0.0))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.GENERATION_ERROR
    assert outcome.detail == "deadline passed before generation started"
    assert r.fake_basalt.calls == []
    assert r.fake_horde.submitted[0]["state"] == "faulted"


# --- empty reply and the reasoning-only retry --------------------------------


async def test_reasoning_only_reply_is_retried_with_reasoning_effort_none() -> None:
    """auto_think_off: an empty reply is retried once with reasoning_effort=none and the retry is submitted."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"reasoning_content": "hmm"}], finish_reason="stop"))
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "Answer"}], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    assert outcome.submit_body is not None
    assert outcome.submit_body["message"]["content"] == "Answer"
    assert len(r.fake_basalt.calls) == 2
    first, second = (call[2] for call in r.fake_basalt.calls)
    assert first is not None and "reasoning_effort" not in first
    assert second["reasoning_effort"] == "none"
    assert second["chat_template_kwargs"] == {"enable_thinking": False}
    assert any(
        "reasoning-only reply; retrying once with reasoning_effort=none" in message for message in r.log_messages()
    )


async def test_reasoning_only_with_auto_think_off_disabled_submits_empty_content() -> None:
    """Without auto_think_off there is no retry; a reasoning-only reply is submitted with content ''."""
    settings = Settings(worker=WorkerSettings(auto_think_off=False))
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"reasoning_content": "hmm"}], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop, settings=settings))

    assert outcome.state == "submitted"
    assert outcome.submit_body is not None
    assert outcome.submit_body["message"] == {"role": "assistant", "content": "", "reasoning_content": "hmm"}
    chat_calls = [call for call in r.fake_basalt.calls if call[1] == "/v1/chat/completions"]
    assert len(chat_calls) == 1  # no retry


async def test_truly_empty_reply_with_a_payload_effort_skips_the_retry_and_faults_empty() -> None:
    """A payload that names its own reasoning_effort never gets the retry; a truly empty reply faults."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "reasoning_effort": "low"})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.GENERATION_ERROR
    assert outcome.detail == "empty reply"
    chat_calls = [call for call in r.fake_basalt.calls if call[1] == "/v1/chat/completions"]
    assert len(chat_calls) == 1  # no retry


# --- structured output enforcement -------------------------------------------


async def test_fenced_json_is_coerced_for_json_object() -> None:
    """A json_object reply wrapped in markdown fences is salvaged, logged and submitted coerced."""
    fenced = 'Sure!\n```json\n{"a": 1}\n```'
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": fenced}], finish_reason="stop"))
        pop = await r.pop(
            "job-1",
            {"messages": [{"role": "user", "content": "json please"}], "response_format": {"type": "json_object"}},
        )
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    assert outcome.submit_body is not None
    assert outcome.submit_body["message"]["content"] == '{"a": 1}'
    assert any("coerced response_format reply to valid JSON" in message for message in r.log_messages())


async def test_non_json_reply_faults_reply_refused() -> None:
    """A json_object reply that cannot be salvaged faults as reply_refused."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "I cannot comply."}], finish_reason="stop"))
        pop = await r.pop(
            "job-1",
            {"messages": [{"role": "user", "content": "json please"}], "response_format": {"type": "json_object"}},
        )
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.REPLY_REFUSED
    assert outcome.detail == "reply is not valid JSON"
    assert r.fake_horde.submitted[0]["fault_reason"] == "reply_refused"


async def test_json_array_reply_faults_reply_refused() -> None:
    """A parseable but non-object reply (an array) faults as reply_refused."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "[1, 2]"}], finish_reason="stop"))
        pop = await r.pop(
            "job-1",
            {"messages": [{"role": "user", "content": "json please"}], "response_format": {"type": "json_schema"}},
        )
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.REPLY_REFUSED
    assert outcome.detail == "reply is not a JSON object"


async def test_tool_choice_required_without_a_call_faults_tool_violation() -> None:
    """tool_choice_enforced: 'required' but the reply is plain text → tool_violation."""
    payload = {
        "messages": [{"role": "user", "content": "call ping"}],
        "tools": [
            {"type": "function", "function": {"name": "ping", "parameters": {"type": "object", "properties": {}}}}
        ],
        "tool_choice": "required",
    }
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "text answer"}], finish_reason="stop"))
        pop = await r.pop("job-1", payload)
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.TOOL_VIOLATION
    assert "was not honoured" in outcome.detail
    assert r.fake_horde.submitted[0]["fault_reason"] == "tool_violation"


async def test_strict_schema_mismatch_faults_reply_refused() -> None:
    """structured_output_enforced: a strict json_schema reply that does not validate → reply_refused."""
    payload = {
        "messages": [{"role": "user", "content": "json please"}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "thing",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"a": {"type": "string"}},
                    "required": ["a"],
                    "additionalProperties": False,
                },
            },
        },
    }
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": '{"a": 1}'}], finish_reason="stop"))
        pop = await r.pop("job-1", payload)
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.REPLY_REFUSED
    assert outcome.detail.startswith("$.a:")  # the first validation error
    assert r.fake_horde.submitted[0]["fault_reason"] == "reply_refused"


async def test_nonconformant_submit_faults_reply_refused() -> None:
    """A horde refusal of the reply itself (ChatSubmitNonconformant) faults as reply_refused."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "Hello"}], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]}, nonconformant=True)
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.REPLY_REFUSED
    assert "nonconformant" in outcome.detail
    assert r.fake_horde.submitted == []  # only the fault submit happened


async def test_never_popped_job_is_abandoned() -> None:
    """A submit answered 404 (the horde never served this job) leaves the job 'abandoned', not faulted."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "Hello"}], finish_reason="stop"))
        pop = {
            "id": "ghost-job",
            "payload": {"messages": [{"role": "user", "content": "hello"}]},
            "stream_progress": False,
        }
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "abandoned"
    assert outcome.detail == "job went stale before submit"
    assert outcome.reward is None
    assert r.fake_horde.submitted == []
    assert r.job_events()[-1].kind == "abandoned"


async def test_a_transient_503_submit_is_retried_and_then_submitted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(submit, "SUBMIT_BACKOFF_S", (0.0, 0.0, 0.0, 0.0))  # no real waiting in tests
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "Hello"}], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        spy = FlakySubmitHorde(r.horde, [HordeError(503, "Boom", "try later")])  # type: ignore[arg-type]
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert outcome.reward == 1.5
    assert outcome.submit_body is not None
    assert r.fake_horde.submitted == [outcome.submit_body]  # exactly the one body reached the fake horde
    assert spy.attempts == 2  # one retry, then the forwarded success
    retrying = [message for message in r.log_messages() if "retrying" in message]
    assert len(retrying) == 1
    assert "status 503" in retrying[0]  # metadata only — never the reply text (G11)


async def test_a_permanent_400_submit_still_faults_through_the_existing_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(submit, "SUBMIT_BACKOFF_S", (0.0, 0.0, 0.0, 0.0))  # no real waiting in tests
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "Hello"}], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        spy = FlakySubmitHorde(r.horde, [HordeError(400, "BadGen", "nope")] * SUBMIT_ATTEMPTS)  # type: ignore[arg-type]
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.GENERATION_ERROR
    assert outcome.detail == "submit failed (status 400, rc BadGen)"
    assert spy.attempts == 2  # the 400 gave up at once; the only further call is the fault submit
    assert r.fake_horde.submitted == []  # every attempt was refused before reaching the fake horde
    assert [event.kind for event in r.job_events()] == ["started", "faulted"]
    assert any("fault submit for job-1 failed (400 BadGen); ignored" in message for message in r.log_messages())


# --- messages_url ------------------------------------------------------------


async def test_messages_url_is_fetched_and_used_when_messages_are_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """messages_url replaces the payload's (absent) messages on the engine request (vision engine)."""
    fetched = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://img.test/1.png"}}]}]
    seen_urls: list[str] = []

    async def fake_fetch(url: str) -> list[dict[str, Any]]:
        seen_urls.append(url)
        return fetched

    monkeypatch.setattr(job_chat, "fetch_messages", fake_fetch)
    monkeypatch.setattr(capabilities, "CAPABILITIES", Capabilities(vision=True))
    async with Rig() as r:
        r.fake_basalt.chat_script.append(ChatScript(deltas=[{"content": "Hi"}], finish_reason="stop"))
        pop = await r.pop("job-1", {"messages_url": "https://signed.test/messages?token=x"})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    assert seen_urls == ["https://signed.test/messages?token=x"]
    engine_body = r.fake_basalt.calls[0][2]
    assert engine_body is not None
    assert engine_body["messages"] == fetched


async def test_messages_url_fetch_failure_faults_generation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed fetch faults the job as generation_error without ever calling the engine."""

    async def failing_fetch(url: str) -> list[dict[str, Any]]:
        raise ValueError("messages_url did not contain a messages array")

    monkeypatch.setattr(job_chat, "fetch_messages", failing_fetch)
    async with Rig() as r:
        pop = await r.pop("job-1", {"messages_url": "https://signed.test/messages?token=x"})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.GENERATION_ERROR
    assert outcome.detail == "messages_url could not be fetched"
    assert r.fake_basalt.calls == []
    assert r.fake_horde.submitted[0]["fault_reason"] == "generation_error"


# --- privacy and the classifier ----------------------------------------------


async def test_no_log_or_job_event_carries_reply_text() -> None:
    """G11: neither the reply content nor its reasoning may leak into any published event."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(
                deltas=[{"reasoning_content": "TOPSECRET-thinking"}, {"content": "TOPSECRET-reply"}],
                finish_reason="stop",
            )
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        outcome = await r.run(r.ctx(pop))

    assert outcome.state == "submitted"
    for event in r.events:
        text = getattr(event, "detail", "") + getattr(event, "message", "")
        assert "TOPSECRET-reply" not in text
        assert "TOPSECRET-thinking" not in text


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("overflow", FaultReason.PROMPT_OVERFLOW),
        ("grammar", FaultReason.UNBUILDABLE_GRAMMAR),
        ("http", FaultReason.GENERATION_ERROR),
        ("transport", FaultReason.GENERATION_ERROR),
        ("auth", FaultReason.GENERATION_ERROR),
        ("busy", FaultReason.GENERATION_ERROR),
        ("more_samplers", FaultReason.GENERATION_ERROR),
        ("top_k_clamp", FaultReason.GENERATION_ERROR),
        ("starting", FaultReason.GENERATION_ERROR),
    ],
)
def test_classify_fault_table(kind: str, expected: FaultReason) -> None:
    """overflow maps to prompt_overflow, grammar to unbuildable_grammar, everything else to generation_error."""
    assert classify_fault(BasaltError(400, kind)) is expected


# --- progress robustness, never-drop, durations and the messages_url download -----------------


class FlakyProgressSpy(ProgressSpy):
    """ProgressSpy whose first post dies on the wire (a transport failure, as a dropped connection would cause)."""

    async def progress(self, job_id: str, seq: int, delta: dict[str, Any]) -> ProgressAck:
        if not self.posts:
            self.posts.append((seq, delta))
            raise HordeError(0, None, "horde unreachable: connection reset")  # the client's transport-error shape
        return await super().progress(job_id, seq, delta)


async def test_a_transport_failure_on_a_progress_post_is_logged_and_leaves_no_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": "c1"}, {"content": "c2"}], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        spy = FlakyProgressSpy(r.horde)  # type: ignore[arg-type]
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 1.0))
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert any("progress post failed" in message for message in r.log_messages())  # the warning is really published
    assert [seq for seq, _ in spy.posts] == [1, 1]  # the failed seq is retried, carrying the whole text again
    assert spy.posts[1][1] == {"content": "c1c2"}


async def test_progress_409_resyncs_even_when_the_horde_names_seq_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """``expected_seq`` 0 is a real answer (the horde lost its progress state): the next post carries seq 0."""
    async with Rig() as r:
        r.fake_basalt.chat_script.append(
            ChatScript(deltas=[{"content": "c1"}, {"content": "c2"}], finish_reason="stop")
        )
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}], "stream_progress": True})
        # the resynced post reaches the fake, which has accepted nothing either and answers 409 (expects 1)
        spy = ProgressSpy(r.horde, first_ack=ProgressAck(status=409, expected_seq=0))  # type: ignore[arg-type]
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 0.0, 1.0))
        outcome = await r.run(r.ctx(pop, horde=spy))

    assert outcome.state == "submitted"
    assert [seq for seq, _ in spy.posts] == [1, 0]  # a falsy-looking 0 is honoured, not replaced by seq + 1
    assert any("expects 0" in message for message in r.log_messages())


async def test_an_internal_error_still_faults_the_job_before_it_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(payload: dict[str, Any], **kwargs: Any) -> None:
        raise TypeError("unexpected payload shape")

    monkeypatch.setattr(job_chat, "build_chat_request", broken)
    async with Rig() as r:
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        with pytest.raises(TypeError):  # the error still surfaces through the pool
            await job_chat.run_chat_job(r.ctx(pop))
        await r.bus.wait_idle()

    assert r.fake_horde.submitted == [
        {"id": "job-1", "state": "faulted", "generation": "faulted", "seed": -1, "fault_reason": "generation_error"}
    ]
    assert [event.kind for event in r.job_events()] == ["faulted"]
    assert r.job_events()[0].detail == "internal error: TypeError"  # the type only, never the message
    assert r.fake_basalt.calls == []


async def test_every_terminal_outcome_reports_how_long_the_job_took(monkeypatch: pytest.MonkeyPatch) -> None:
    async with Rig() as r:
        pop = await r.pop("job-1", {"messages": [{"role": "user", "content": "hello"}]})
        # clock order: started (0.0), the deadline check (0.0), then the fault's own stamp (5.0)
        monkeypatch.setattr(job_chat, "_clock", ScriptedClock(0.0, 0.0, 5.0))
        outcome = await r.run(r.ctx(pop, deadline=0.0))

    assert outcome.state == "faulted"
    assert outcome.detail == "deadline passed before generation started"
    assert outcome.duration_s == 5.0


def _serve_messages_url(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Point ``fetch_messages`` at an in-process transport instead of the network."""
    factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)  # noqa: E731
    monkeypatch.setattr(job_chat, "httpx", SimpleNamespace(AsyncClient=factory))


async def test_fetch_messages_downloads_and_decodes_a_messages_array(monkeypatch: pytest.MonkeyPatch) -> None:
    async def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"role": "user", "content": "hi"}])

    _serve_messages_url(monkeypatch, serve)
    assert await job_chat.fetch_messages("https://signed.test/messages") == [{"role": "user", "content": "hi"}]


async def test_fetch_messages_stops_downloading_at_the_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    async def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"[1, 2, 3, 4, 5, 6, 7, 8, 9]")

    monkeypatch.setattr(job_chat, "_MAX_MESSAGES_BYTES", 8)
    _serve_messages_url(monkeypatch, serve)
    with pytest.raises(ValueError, match="36 MiB"):
        await job_chat.fetch_messages("https://signed.test/messages")


async def test_fetch_messages_rejects_a_non_list_and_an_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_a_list(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"not": "a list"})

    async def expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "signature expired"})

    _serve_messages_url(monkeypatch, not_a_list)
    with pytest.raises(ValueError, match="messages array"):
        await job_chat.fetch_messages("https://signed.test/messages")
    _serve_messages_url(monkeypatch, expired)
    with pytest.raises(httpx.HTTPStatusError):
        await job_chat.fetch_messages("https://signed.test/messages")
