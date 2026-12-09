"""End-to-end prompt-job runner tests against the in-process fakes (plan §4 W2A).

Proves the submit shape, the KoboldAI output rules (output flags, stop backfill), the
engine error ladder (overflow / more-samplers / top_k / grammar / 500 / transport), the
bridge-side cut-offs (cap, deadline, thinking budget), the empty-generation fallback, the
sampler policy, privacy of the prep info, and the cancellation path.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from basalt_worker.adapters.horde_client import HordeClient, HordeError
from basalt_worker.config.settings import Settings
from basalt_worker.core.faults import FaultReason
from basalt_worker.core.prompt_adapter import THINK_OFF
from basalt_worker.core.prompt_jobs import build_raw_request
from basalt_worker.core.samplers import MORE_SAMPLERS_KEYS
from basalt_worker.core.thinking import THINK_CLOSE
from basalt_worker.engine import capabilities, job_prompt, submit
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.capabilities import Capabilities
from basalt_worker.engine.events import Event, JobEvent, LogEvent
from basalt_worker.engine.job_prompt import adapter_set, classify_fault, fallback_prompt, run_prompt_job
from basalt_worker.engine.jobs_types import JobContext
from basalt_worker.engine.submit import SUBMIT_ATTEMPTS
from tests.contract.fake_basalt import FakeBasalt, RawScript
from tests.contract.fake_horde import FakeHorde

PROMPT = "Write a haiku about rain."
JOB_ID = "gen-w2a-1"
MODEL = "test-model"
REWARD = 1.25
RAW_PATH = "/api/extra/generate/stream"
SEED_MAX = 2**31 - 1


def expected_fault_body(job_id: str, reason: FaultReason | None = None) -> dict[str, Any]:
    """The submit body a prompt-job fault must produce: the reason rides along for an engine refusal only."""
    body: dict[str, Any] = {"id": job_id, "state": "faulted", "generation": "faulted", "seed": -1}
    if reason is not None:
        body["fault_reason"] = reason.value
    return body


@dataclass
class Rig:
    """One test's harness: the job context, the fakes and the recorded events."""

    ctx: JobContext
    bus: EventBus
    horde: FakeHorde
    basalt: FakeBasalt
    job_events: list[JobEvent]
    log_events: list[LogEvent]


@asynccontextmanager
async def rig(
    payload: dict[str, Any],
    *,
    settings: Settings | None = None,
    job_id: str = JOB_ID,
    model: str = MODEL,
    reward: float = REWARD,
    deadline_s: float = 60.0,
    popped: bool = True,
    basalt_client: BasaltClient | None = None,
) -> AsyncIterator[Rig]:
    """Build one prompt-job harness: a horde job popped from the fake (or fabricated for the
    stale case), a scripted engine and a bus whose events are recorded split by type."""
    fake_horde = FakeHorde()
    fake_basalt = FakeBasalt()
    bus = EventBus()
    job_events: list[JobEvent] = []
    log_events: list[LogEvent] = []

    def record(event: Event) -> None:
        """Split the published events by type for the assertions."""
        if isinstance(event, JobEvent):
            job_events.append(event)
        elif isinstance(event, LogEvent):
            log_events.append(event)

    bus.subscribe(record)
    horde_client = fake_horde.client()
    if popped:
        fake_horde.jobs.append({"id": job_id, "model": model, "payload": payload, "reward": reward})
        served = await horde_client.pop({"name": "BasaltWorker-Test", "models": [model], "amount": 1})
        assert served.job is not None
        pop = dict(served.job)
    else:
        # the stale case: the runner sees a job the horde no longer knows
        pop = {"id": job_id, "ttl": 150, "model": model, "payload": payload}
    client = basalt_client if basalt_client is not None else fake_basalt.client()
    value = Rig(
        ctx=JobContext(
            job_id=job_id,
            kind="prompt",
            model=model,
            engine_model=model,
            pop=pop,
            deadline=time.monotonic() + deadline_s,
            settings=settings if settings is not None else Settings(),
            horde=horde_client,
            basalt=client,
            bus=bus,
        ),
        bus=bus,
        horde=fake_horde,
        basalt=fake_basalt,
        job_events=job_events,
        log_events=log_events,
    )
    try:
        yield value
    finally:
        await horde_client.aclose()
        await client.aclose()


def raw_bodies(value: Rig) -> list[dict[str, Any] | None]:
    """The JSON bodies sent to the raw generate endpoint, in order."""
    return [call[2] for call in value.basalt.calls if call[1] == RAW_PATH]


@pytest.fixture(autouse=True)
def _pass_through_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep this file's jobs in passthrough mode: the rewriter and the template snapshot are
    stubbed (``current()`` returns None), so no prompt is rendered with the engine's template
    here — the bridge's own behaviour is covered by ``test_prompt_bridge.py``. Imported lazily
    because that module imports this one's harness."""
    from tests.integration.test_prompt_bridge import ensure_bridge_modules, no_snapshot

    _, snapshot = ensure_bridge_modules(monkeypatch)
    monkeypatch.setattr(snapshot, "current", lambda client: None)
    monkeypatch.setattr(snapshot, "refresh", no_snapshot)


def _unreachable_basalt() -> BasaltClient:
    """A BasaltClient whose transport always refuses the connection."""

    async def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    return BasaltClient("http://fakebasalt.test", transport=httpx.MockTransport(refuse))


def _gated_basalt(entered: asyncio.Event, gate: asyncio.Event) -> BasaltClient:
    """A BasaltClient whose engine accepts the raw request (recording ``entered``) and then
    stalls until ``gate`` is set — the mid-generation state the supervisor cancels."""

    async def hold(request: httpx.Request) -> httpx.Response:
        entered.set()
        await gate.wait()
        return httpx.Response(200, content=b"data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    return BasaltClient("http://fakebasalt.test", transport=httpx.MockTransport(hold))


class FlakySubmitHorde:
    """Duck-typed HordeClient wrapper recording submit attempts: the scripted leading entries
    raise, the rest forward (the submit counterpart of the chat suite's ``ProgressSpy``)."""

    def __init__(self, inner: HordeClient, errors: list[HordeError]) -> None:
        self.inner = inner
        self.errors = list(errors)
        self.attempts = 0

    async def submit(self, body: dict[str, Any]) -> float | None:
        self.attempts += 1
        if not self.errors:
            return await self.inner.submit(body)
        raise self.errors.pop(0)


async def test_happy_path_submits_exactly_id_generation_seed_and_reports_kudos() -> None:
    async with rig({"prompt": PROMPT, "max_length": 32}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["Hello ", "world"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "submitted"
        assert outcome.submit_body is not None
        assert set(outcome.submit_body) == {"id", "generation", "seed"}
        assert outcome.submit_body["id"] == JOB_ID
        assert outcome.submit_body["generation"] == "Hello world"
        assert 1 <= outcome.submit_body["seed"] <= SEED_MAX
        assert outcome.reward == REWARD
        assert outcome.usage == {"finish_reason": "stop"}
        assert value.horde.submitted == [outcome.submit_body]
        assert [call[1] for call in value.basalt.calls] == [RAW_PATH]
        first_body = value.basalt.calls[0][2]
        assert first_body is not None
        assert first_body["prompt"] == PROMPT  # passthrough: as the client wrote it, no think-off prefill
        assert [event.kind for event in value.job_events] == ["started", "submitted"]
        assert value.job_events[0].detail == "32 tokens"
        assert value.job_events[1].kudos == REWARD


async def test_singleline_flag_applies_to_the_generation() -> None:
    async with rig({"prompt": PROMPT, "singleline": True}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["two lines\n", "second"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "two lines"


async def test_single_stop_is_backfilled_when_the_engine_does_not_keep_it() -> None:
    payload = {"prompt": PROMPT, "max_length": 32, "stop_sequence": ["END"]}
    async with rig(payload) as value:
        value.basalt.raw_script.append(RawScript(pieces=["text before "], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        body = value.basalt.calls[0][2]
        assert body is not None
        assert "trim_stop" not in body
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "text before END"


async def test_a_stop_the_engine_kept_is_left_in_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capabilities, "CAPABILITIES", Capabilities(max_length=512, engine_keeps_stop=True))
    payload = {"prompt": PROMPT, "max_length": 32, "stop_sequence": ["END", "STOP"]}
    async with rig(payload) as value:
        value.basalt.raw_script.append(RawScript(pieces=["text before ", "END"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        body = value.basalt.calls[0][2]
        assert body is not None
        assert body["trim_stop"] is False
        assert outcome.submit_body is not None
        # passthrough: the engine already kept the client's stop. Do not cut it.
        assert outcome.submit_body["generation"] == "text before END"


async def test_prompt_overflow_faults_with_prompt_overflow_and_the_reason_on_the_wire() -> None:
    async with rig({"prompt": PROMPT}) as value:
        value.basalt.raw_script.append(RawScript(pieces=[], status=400, error_text="prompt exceeds the context window"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "faulted"
        assert outcome.fault_reason is FaultReason.PROMPT_OVERFLOW
        assert outcome.submit_body == expected_fault_body(JOB_ID, FaultReason.PROMPT_OVERFLOW)
        assert value.horde.submitted == [expected_fault_body(JOB_ID, FaultReason.PROMPT_OVERFLOW)]
        assert [event.kind for event in value.job_events] == ["started", "faulted"]


async def test_more_samplers_refusal_drops_the_optional_samplers_and_remembers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capabilities, "CAPABILITIES", Capabilities())
    async with rig({"prompt": PROMPT, "tfs": 0.5}) as value:
        value.basalt.raw_script.append(
            RawScript(pieces=[], status=400, error_text="the server was not started with --more-samplers")
        )
        value.basalt.raw_script.append(RawScript(pieces=["ok"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        bodies = raw_bodies(value)
        assert len(bodies) == 2
        assert bodies[0] is not None
        assert bodies[0]["tfs"] == 0.5
        assert bodies[1] is not None
        assert all(name not in bodies[1] for name in MORE_SAMPLERS_KEYS)
        assert capabilities.CAPABILITIES.more_samplers is False
        assert outcome.state == "submitted"
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "ok"


async def test_top_k_refusal_retries_with_top_k_64() -> None:
    async with rig({"prompt": PROMPT, "top_k": 100}) as value:
        value.basalt.raw_script.append(RawScript(pieces=[], status=400, error_text="top_k 100 outside top_k 1..64"))
        value.basalt.raw_script.append(RawScript(pieces=["narrowed"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        bodies = raw_bodies(value)
        assert len(bodies) == 2
        assert bodies[0] is not None
        assert bodies[0]["top_k"] == 64  # clipped before the engine is asked; a later refusal still retries at 64
        assert bodies[1] is not None
        assert bodies[1]["top_k"] == 64
        assert outcome.state == "submitted"
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "narrowed"


async def test_grammar_refusal_faults_unbuildable_grammar() -> None:
    async with rig({"prompt": PROMPT}) as value:
        value.basalt.raw_script.append(RawScript(pieces=[], status=400, error_text="grammar error in the constraint"))
        outcome = await run_prompt_job(value.ctx)
        assert outcome.state == "faulted"
        assert outcome.fault_reason is FaultReason.UNBUILDABLE_GRAMMAR
        assert value.horde.submitted == [expected_fault_body(JOB_ID, FaultReason.UNBUILDABLE_GRAMMAR)]


async def test_engine_500_faults_generation_error() -> None:
    async with rig({"prompt": PROMPT}) as value:
        value.basalt.raw_script.append(RawScript(pieces=[], status=500, error_text="the engine is on fire"))
        outcome = await run_prompt_job(value.ctx)
        assert outcome.state == "faulted"
        assert outcome.fault_reason is FaultReason.GENERATION_ERROR
        assert outcome.detail == "http (status 500)"
        assert value.horde.submitted == [expected_fault_body(JOB_ID, FaultReason.GENERATION_ERROR)]


async def test_transport_failure_faults_generation_error() -> None:
    async with rig({"prompt": PROMPT}, basalt_client=_unreachable_basalt()) as value:
        outcome = await run_prompt_job(value.ctx)
        assert outcome.state == "faulted"
        assert outcome.fault_reason is FaultReason.GENERATION_ERROR
        assert outcome.detail == "transport (status 0)"
        assert value.horde.submitted == [expected_fault_body(JOB_ID, FaultReason.GENERATION_ERROR)]


async def test_a_transient_503_submit_is_retried_and_then_submitted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(submit, "SUBMIT_BACKOFF_S", (0.0, 0.0, 0.0, 0.0))  # no real waiting in tests
    async with rig({"prompt": PROMPT, "max_length": 32}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["Hello"], finish_reason="stop"))
        spy = FlakySubmitHorde(value.ctx.horde, [HordeError(503, "Boom", "try later")])
        value.ctx.horde = spy  # type: ignore[assignment]
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()

    assert outcome.state == "submitted"
    assert outcome.reward == REWARD
    assert outcome.submit_body is not None
    assert value.horde.submitted == [outcome.submit_body]  # exactly the one body reached the fake horde
    assert spy.attempts == 2  # one retry, then the forwarded success
    retrying = [event for event in value.log_events if event.level == "warning" and "retrying" in event.message]
    assert len(retrying) == 1
    assert "status 503" in retrying[0].message  # metadata only — never the generation text (G11)


async def test_a_permanent_400_submit_still_faults_through_the_existing_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(submit, "SUBMIT_BACKOFF_S", (0.0, 0.0, 0.0, 0.0))  # no real waiting in tests
    async with rig({"prompt": PROMPT, "max_length": 32}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["Hello"], finish_reason="stop"))
        spy = FlakySubmitHorde(value.ctx.horde, [HordeError(400, "BadGen", "nope")] * SUBMIT_ATTEMPTS)
        value.ctx.horde = spy  # type: ignore[assignment]
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()

    assert outcome.state == "faulted"
    assert outcome.fault_reason is FaultReason.GENERATION_ERROR
    assert outcome.detail == "submit refused (status 400, rc BadGen)"
    assert outcome.submit_body == expected_fault_body(JOB_ID, FaultReason.GENERATION_ERROR)
    assert spy.attempts == 2  # the 400 gave up at once; the only further call is the fault submit
    assert value.horde.submitted == []  # every attempt was refused before reaching the fake horde
    assert [event.kind for event in value.job_events] == ["started", "faulted"]
    assert any("fault submit refused (status 400, rc BadGen)" in event.message for event in value.log_events)


async def test_cap_cut_submits_the_partial_generation_with_finish_length() -> None:
    async with rig({"prompt": PROMPT, "max_length": 16}) as value:
        pieces = [f"c{i} " for i in range(40)]
        value.basalt.raw_script.append(RawScript(pieces=pieces, finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "submitted"
        assert outcome.usage == {"finish_reason": "length"}
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "".join(pieces[:32])
        assert any("cut the raw stream at the cap" in event.message for event in value.log_events)


async def test_thinking_budget_closes_the_block_and_submits_only_the_answer() -> None:
    payload = {"prompt": PROMPT, "max_length": 64, "thinking_budget_tokens": 2}
    async with rig(payload) as value:
        value.basalt.raw_script.append(RawScript(pieces=["<think>", "reasoning "]))
        value.basalt.raw_script.append(RawScript(pieces=["the answer"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        bodies = raw_bodies(value)
        assert len(bodies) == 2
        assert bodies[0] is not None
        assert bodies[0]["prompt"] == PROMPT  # passthrough: the prompt goes as the client wrote it
        assert bodies[1] is not None
        assert bodies[1]["prompt"] == PROMPT + "<think>reasoning " + THINK_CLOSE + "\n\n"
        assert bodies[1]["max_length"] == 62
        assert bodies[1]["seed"] == bodies[0]["seed"] + 1
        assert outcome.state == "submitted"
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "the answer"
        assert outcome.submit_body["seed"] == bodies[0]["seed"]  # the continuation's seed stays internal
        assert any("thinking budget of 2 tokens reached" in event.message for event in value.log_events)


async def test_empty_generation_retries_once_as_the_client_wrote_it() -> None:
    async with rig({"prompt": PROMPT}) as value:
        value.basalt.raw_script.append(RawScript(pieces=[], finish_reason="stop"))
        value.basalt.raw_script.append(RawScript(pieces=["recovered"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "submitted"
        assert outcome.submit_body is not None
        assert outcome.submit_body["generation"] == "recovered"
        bodies = raw_bodies(value)
        assert len(bodies) == 2
        assert bodies[0] is not None
        assert bodies[0]["prompt"] == PROMPT  # passthrough: live thinking, no think-off prefill
        assert bodies[1] is not None
        assert bodies[1]["prompt"] == PROMPT + THINK_OFF  # the retry runs with the thinking switched off
        assert outcome.submit_body["seed"] == bodies[1]["seed"]
        assert any(
            "retrying once as it came with the thinking switched off" in event.message for event in value.log_events
        )


async def test_empty_generation_on_the_fallback_too_faults() -> None:
    async with rig({"prompt": PROMPT}) as value:
        value.basalt.raw_script.append(RawScript(pieces=[], finish_reason="stop"))  # repeats
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "faulted"
        assert outcome.fault_reason is None
        assert outcome.detail == "empty generation"
        assert outcome.submit_body == expected_fault_body(JOB_ID)
        assert len(raw_bodies(value)) == 2  # the fallback retry ran, then the job was faulted
        assert value.horde.submitted == [expected_fault_body(JOB_ID)]


async def test_strict_policy_faults_on_unsupported_samplers_before_the_engine() -> None:
    settings = Settings(worker={"sampler_policy": "strict"})
    async with rig({"prompt": PROMPT, "mirostat": 2}, settings=settings) as value:
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "faulted"
        assert outcome.fault_reason is None
        assert "mirostat=2" in outcome.detail
        assert value.basalt.calls == []
        assert value.horde.submitted == [expected_fault_body(JOB_ID)]
        assert [event.kind for event in value.job_events] == ["faulted"]


async def test_closest_policy_logs_the_drop_and_continues() -> None:
    async with rig({"prompt": PROMPT, "mirostat": 2}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["ok"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "submitted"
        assert outcome.dropped == ["mirostat=2"]
        assert any("dropped mirostat=2" in event.message for event in value.log_events)


async def test_deadline_passed_before_generation_faults_without_an_engine_call() -> None:
    async with rig({"prompt": PROMPT}, deadline_s=-1.0) as value:
        outcome = await run_prompt_job(value.ctx)
        assert outcome.state == "faulted"
        assert outcome.fault_reason is FaultReason.GENERATION_ERROR
        assert outcome.detail == "deadline passed before generation started"
        assert value.basalt.calls == []
        assert value.horde.submitted == [expected_fault_body(JOB_ID, FaultReason.GENERATION_ERROR)]


async def test_an_internal_error_still_faults_the_job_before_it_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_adapter_table(settings: Settings) -> None:
        raise ValueError("no adapter table named 'Nope'")  # a broken adapters.* setting, before any engine call

    monkeypatch.setattr(job_prompt, "adapter_set", no_adapter_table)
    async with rig({"prompt": PROMPT}) as value:
        with pytest.raises(ValueError, match="no adapter table"):  # the error still surfaces through the pool
            await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert value.basalt.calls == []
        assert value.horde.submitted == [expected_fault_body(JOB_ID, FaultReason.GENERATION_ERROR)]
        assert [event.kind for event in value.job_events] == ["faulted"]
        assert value.job_events[0].detail == "internal error: ValueError"  # the type only, never the message


async def test_stale_job_is_abandoned_before_submit() -> None:
    async with rig({"prompt": PROMPT}, popped=False) as value:
        value.basalt.raw_script.append(RawScript(pieces=["gone"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "abandoned"
        assert outcome.detail == "job went stale before submit"
        assert outcome.reward is None
        assert outcome.submit_body is not None
        assert set(outcome.submit_body) == {"id", "generation", "seed"}
        assert value.horde.submitted == []
        assert [event.kind for event in value.job_events] == ["started", "abandoned"]


async def test_outcome_prep_and_events_never_carry_the_prompt_text() -> None:
    async with rig({"prompt": PROMPT, "max_length": 32}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["Hello"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert "original" not in outcome.prep
        assert set(outcome.prep) == {"action", "source", "thinking", "budget_from"}
        assert all(PROMPT not in event.message for event in value.log_events)
        assert all(PROMPT not in event.detail for event in value.job_events)


async def test_empty_prompt_faults_without_a_reason() -> None:
    async with rig({"prompt": "   \n"}) as value:
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        assert outcome.state == "faulted"
        assert outcome.fault_reason is None
        assert outcome.detail == "empty prompt"
        assert value.basalt.calls == []
        assert value.horde.submitted == [expected_fault_body(JOB_ID)]
        assert [event.kind for event in value.job_events] == ["faulted"]


async def test_non_numeric_max_length_defaults_to_80_tokens() -> None:
    async with rig({"prompt": PROMPT, "max_length": "soon"}) as value:
        value.basalt.raw_script.append(RawScript(pieces=["fine"], finish_reason="stop"))
        outcome = await run_prompt_job(value.ctx)
        await value.bus.wait_idle()
        body = value.basalt.calls[0][2]
        assert body is not None
        assert body["max_length"] == 80
        assert [event.kind for event in value.job_events] == ["started", "submitted"]
        assert value.job_events[0].detail == "80 tokens"
        assert outcome.state == "submitted"


async def test_cancellation_faults_best_effort_publishes_and_reraises() -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    async with rig({"prompt": PROMPT}, basalt_client=_gated_basalt(entered, gate)) as value:
        task = asyncio.create_task(run_prompt_job(value.ctx))
        assert await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await value.bus.wait_idle()
        assert value.horde.submitted == [
            {"id": JOB_ID, "state": "faulted", "generation": "faulted", "seed": -1, "fault_reason": "generation_error"}
        ]
        assert [event.kind for event in value.job_events] == ["started", "faulted"]
        assert value.job_events[1].outcome is not None
        assert value.job_events[1].outcome.fault_reason is FaultReason.GENERATION_ERROR


def test_classify_fault_maps_the_engine_error_kinds() -> None:
    assert classify_fault(BasaltError(400, "overflow")) is FaultReason.PROMPT_OVERFLOW
    assert classify_fault(BasaltError(400, "grammar")) is FaultReason.UNBUILDABLE_GRAMMAR
    for kind in ("more_samplers", "top_k_clamp", "auth", "busy", "starting", "http", "transport"):
        assert classify_fault(BasaltError(500, kind)) is FaultReason.GENERATION_ERROR


def test_fallback_prompt_renders_a_plain_prompt_as_one_nothink_user_turn() -> None:
    adapters = adapter_set(Settings())
    build = build_raw_request({}, prompt="unused", think_budget=0, seed=1, max_length_cap=512)
    prompt, note = fallback_prompt(
        {"action": "prefilled", "source": None, "thinking": "off"}, "hello world  ", build, adapters
    )
    nothink = adapters.nothink
    expected = nothink.roles["user"]["start"] + "hello world" + nothink.roles["user"]["end"] + nothink.assistant_start
    assert note == "as one user turn, thinking off"
    assert prompt == expected


def test_fallback_prompt_sends_an_adapted_prompt_as_the_client_wrote_it() -> None:
    adapters = adapter_set(Settings())
    build = build_raw_request({}, prompt="unused", think_budget=0, seed=1, max_length_cap=512)
    original = "### Instruction:\nSay hi\n### Response:\n"
    prompt, note = fallback_prompt(
        {"action": "adapted", "source": "Alpaca", "thinking": "unrestricted"}, original, build, adapters
    )
    assert note == "with the prompt as the client wrote it"
    assert prompt == original.rstrip()


def test_adapter_set_is_cached_and_loads_extra_dirs(tmp_path: Path) -> None:
    first = adapter_set(Settings())
    assert adapter_set(Settings()) is first
    assert first.target.name == "ChatML"
    table = tmp_path / "TestFmt.json"
    table.write_text(
        json.dumps(
            {
                "name": "TestFmt",
                "roles": {"user": {"start": "U> ", "end": ""}, "assistant": {"start": "A> ", "end": ""}},
            }
        ),
        encoding="utf-8",
    )
    extended = adapter_set(Settings(adapters={"extra_dirs": [str(tmp_path)]}))
    assert any(candidate.name == "TestFmt" for candidate in extended.candidates)
