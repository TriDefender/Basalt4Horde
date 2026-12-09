"""Unit tests for ``engine/submit``: the submission retry ladder (plan §3.5).

Proves the attempt cap and the back-off delays, which failures are transient (status 0, 429,
5xx) and which give up at once (any other 4xx), the pass-through of rewards and stale-job
``None`` answers, the deadline cut-off, the ``on_retry`` hook contract, and that
``asyncio.CancelledError`` is never swallowed.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from basalt_worker.adapters.horde_client import HordeError
from basalt_worker.engine.submit import SUBMIT_ATTEMPTS, SUBMIT_BACKOFF_S, submit_with_retry

BODY = {"id": "job-1", "generation": "answer", "seed": 7}


class ScriptedHorde:
    """A duck-typed horde client whose ``submit`` answers from a script of results and exceptions.

    Each entry is a reward (``float``), ``None`` (stale / already submitted) or an exception
    instance to raise. A call that finds an empty script is a test bug and fails loudly, so a
    runaway retry ladder cannot hide behind a repeated answer.
    """

    def __init__(self, *script: float | None | BaseException) -> None:
        self.script = list(script)
        self.bodies: list[dict[str, Any]] = []
        self.calls = 0

    async def submit(self, body: dict[str, Any]) -> float | None:
        self.calls += 1
        self.bodies.append(body)
        if not self.script:
            raise AssertionError(f"unexpected submit call {self.calls}")
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


class SleepRecorder:
    """An ``asyncio.sleep`` stand-in that records every requested delay instead of waiting."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


class ScriptedClock:
    """A ``time.monotonic`` stand-in handing out scripted values in order, holding the last one."""

    def __init__(self, *values: float) -> None:
        self.values = list(values)
        self.now = values[-1] if values else 0.0

    def __call__(self) -> float:
        if self.values:
            self.now = self.values.pop(0)
        return self.now


async def test_the_constants_pin_the_retry_ladder() -> None:
    assert SUBMIT_ATTEMPTS == 5
    assert SUBMIT_BACKOFF_S == (1.0, 2.0, 4.0, 8.0)


async def test_success_returns_the_reward_after_exactly_one_call() -> None:
    horde = ScriptedHorde(2.5)
    sleep = SleepRecorder()
    reward = await submit_with_retry(horde, BODY, sleep=sleep)  # type: ignore[arg-type]
    assert reward == 2.5
    assert horde.calls == 1
    assert horde.bodies == [BODY]  # the body travels unchanged
    assert sleep.delays == []


async def test_a_stale_or_duplicate_none_comes_back_at_once() -> None:
    horde = ScriptedHorde(None)
    sleep = SleepRecorder()
    reward = await submit_with_retry(horde, BODY, sleep=sleep)  # type: ignore[arg-type]
    assert reward is None
    assert horde.calls == 1  # returned at once, no retry
    assert sleep.delays == []


@pytest.mark.parametrize("status", [0, 429, 500, 503])
async def test_every_transient_status_runs_the_full_ladder_then_raises_the_last_error(status: int) -> None:
    error = HordeError(status, "rc-1", "try later")
    horde = ScriptedHorde(*([error] * SUBMIT_ATTEMPTS))
    sleep = SleepRecorder()
    with pytest.raises(HordeError) as raised:
        await submit_with_retry(horde, BODY, sleep=sleep)  # type: ignore[arg-type]
    assert raised.value is error  # the last attempt's error is the one that surfaces
    assert horde.calls == SUBMIT_ATTEMPTS  # at most five calls in total
    assert sleep.delays == [1.0, 2.0, 4.0, 8.0]  # SUBMIT_BACKOFF_S[n - 1] before attempt n + 1


async def test_one_transient_failure_then_a_success_returns_the_reward_with_one_sleep() -> None:
    error = HordeError(500, "rc-1", "bad gateway")
    horde = ScriptedHorde(error, 1.5)
    sleep = SleepRecorder()
    trace: list[str] = []

    def on_retry(seen: HordeError, attempt: int, delay: float) -> None:
        trace.append(f"retry {attempt}")

    async def sleep_and_trace(delay: float) -> None:
        trace.append(f"sleep {delay}")
        await sleep(delay)

    reward = await submit_with_retry(horde, BODY, on_retry=on_retry, sleep=sleep_and_trace)  # type: ignore[arg-type]
    assert reward == 1.5
    assert horde.calls == 2
    assert sleep.delays == [1.0]
    assert trace == ["retry 2", "sleep 1.0"]  # on_retry fires right before each sleep


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_other_4xx_errors_raise_at_once_after_a_single_call(status: int) -> None:
    error = HordeError(status, "rc-1", "nope")
    horde = ScriptedHorde(error, 1.0)  # a second script entry must never be reached
    sleep = SleepRecorder()
    with pytest.raises(HordeError) as raised:
        await submit_with_retry(horde, BODY, sleep=sleep)  # type: ignore[arg-type]
    assert raised.value is error
    assert horde.calls == 1
    assert sleep.delays == []


async def test_a_deadline_that_the_next_retry_cannot_meet_raises_at_once() -> None:
    error = HordeError(503, "rc-1", "try later")
    horde = ScriptedHorde(error)
    sleep = SleepRecorder()
    retries: list[tuple[HordeError, int, float]] = []

    def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        retries.append((error, attempt, delay))

    clock = ScriptedClock(100.0)  # holds forever: clock() + delay = 101.0 is past the deadline
    with pytest.raises(HordeError) as raised:
        await submit_with_retry(
            horde,
            BODY,
            deadline=100.5,
            on_retry=on_retry,
            clock=clock,
            sleep=sleep,  # type: ignore[arg-type]
        )
    assert raised.value is error
    assert horde.calls == 1  # no further attempt
    assert sleep.delays == []  # and no sleep
    assert retries == []  # on_retry belongs to the sleep that never happened


async def test_the_deadline_is_rechecked_with_the_clock_before_every_retry() -> None:
    first, second = HordeError(500, "rc-1", "boom"), HordeError(429, "rc-2", "slow down")
    horde = ScriptedHorde(first, second, 1.0)
    sleep = SleepRecorder()
    clock = ScriptedClock(100.0, 102.0)  # the first retry fits (101 <= 103), the second does not (104 > 103)
    with pytest.raises(HordeError) as raised:
        await submit_with_retry(horde, BODY, deadline=103.0, clock=clock, sleep=sleep)  # type: ignore[arg-type]
    assert raised.value is second
    assert horde.calls == 2
    assert sleep.delays == [1.0]


async def test_a_retry_exactly_meeting_the_deadline_is_still_taken() -> None:
    horde = ScriptedHorde(HordeError(503, "rc-1", "try later"), 2.0)
    sleep = SleepRecorder()
    clock = ScriptedClock(100.0)  # clock() + delay = 101.0 is not past a 101.0 deadline (strict >)
    reward = await submit_with_retry(horde, BODY, deadline=101.0, clock=clock, sleep=sleep)  # type: ignore[arg-type]
    assert reward == 2.0
    assert horde.calls == 2
    assert sleep.delays == [1.0]


async def test_on_retry_sees_the_error_next_attempt_and_delay_for_every_retry() -> None:
    errors = [HordeError(status, f"rc-{n}", "try later") for n, status in enumerate((500, 429, 0, 503), start=1)]
    horde = ScriptedHorde(*errors, 3.0)
    sleep = SleepRecorder()
    seen: list[tuple[HordeError, int, float]] = []

    def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        seen.append((error, attempt, delay))

    reward = await submit_with_retry(horde, BODY, on_retry=on_retry, sleep=sleep)  # type: ignore[arg-type]
    assert reward == 3.0
    assert seen == [(errors[0], 2, 1.0), (errors[1], 3, 2.0), (errors[2], 4, 4.0), (errors[3], 5, 8.0)]
    assert all(entry[0] is error for entry, error in zip(seen, errors, strict=True))  # the very error instances
    assert horde.calls == SUBMIT_ATTEMPTS


async def test_an_on_retry_exception_propagates_before_the_sleep() -> None:
    horde = ScriptedHorde(HordeError(500, "rc-1", "boom"), 1.0)  # would recover if on_retry let it
    sleep = SleepRecorder()

    def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        raise RuntimeError("stop the ladder")

    with pytest.raises(RuntimeError, match="stop the ladder"):
        await submit_with_retry(horde, BODY, on_retry=on_retry, sleep=sleep)  # type: ignore[arg-type]
    assert horde.calls == 1
    assert sleep.delays == []


async def test_an_async_on_retry_is_awaited_before_each_sleep() -> None:
    horde = ScriptedHorde(HordeError(503, "rc-1", "later"), HordeError(503, "rc-2", "later"), 1.0)
    order: list[str] = []

    async def sleep(delay: float) -> None:
        order.append("sleep")

    async def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        order.append(f"notify {attempt}")  # what a bus publish does: an await inside the callback
        await asyncio.sleep(0)

    reward = await submit_with_retry(horde, BODY, on_retry=on_retry, sleep=sleep)  # type: ignore[arg-type]
    assert reward == 1.0
    assert order == ["notify 2", "sleep", "notify 3", "sleep"]  # the warning is out before the wait starts


async def test_an_exception_from_an_async_on_retry_propagates_before_the_sleep() -> None:
    horde = ScriptedHorde(HordeError(500, "rc-1", "boom"), 1.0)
    sleep = SleepRecorder()

    async def on_retry(error: HordeError, attempt: int, delay: float) -> None:
        raise RuntimeError("stop the ladder")

    with pytest.raises(RuntimeError, match="stop the ladder"):
        await submit_with_retry(horde, BODY, on_retry=on_retry, sleep=sleep)  # type: ignore[arg-type]
    assert horde.calls == 1
    assert sleep.delays == []


async def test_a_cancellation_raised_by_submit_propagates() -> None:
    horde = ScriptedHorde(asyncio.CancelledError(), 1.0)
    sleep = SleepRecorder()
    with pytest.raises(asyncio.CancelledError):
        await submit_with_retry(horde, BODY, sleep=sleep)  # type: ignore[arg-type]
    assert horde.calls == 1
    assert sleep.delays == []


async def test_a_cancellation_raised_by_the_sleep_propagates() -> None:
    horde = ScriptedHorde(HordeError(503, "rc-1", "try later"), 1.0)

    async def cancelling_sleep(delay: float) -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await submit_with_retry(horde, BODY, sleep=cancelling_sleep)  # type: ignore[arg-type]
    assert horde.calls == 1  # the ladder stops where the cancellation hit
