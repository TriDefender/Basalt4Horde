"""Integration tests for ``engine/pool``: capacity gating, pop rate, concurrency, stop/drain/cancel, error isolation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from basalt_worker.engine.pool import Job, Pool, Popper


class FakeClock:
    """Deterministic clock: ``sleep`` records the delay, advances the fake time and yields one scheduler turn."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        """Current fake monotonic time."""
        return self.now

    async def sleep(self, delay: float) -> None:
        """Record ``delay``, advance the fake time by it and yield once so other tasks make progress."""
        self.sleeps.append(delay)
        self.now += delay
        await asyncio.sleep(0)


async def wait_until(predicate: Callable[[], bool], spins: int = 200) -> None:
    """Yield to the scheduler until ``predicate`` holds; fail after ``spins`` turns instead of hanging."""
    for _ in range(spins):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached within the scheduled turns")


def make_job(job_id: str) -> Job:
    """A minimal job dict shaped like a popped horde job."""
    return {"id": job_id}


def queue_pop(clock: FakeClock, jobs: list[Job | None]) -> tuple[Popper, list[float]]:
    """A popper handing out ``jobs`` in order (``None`` forever after) and recording the clock reading per pop."""
    times: list[float] = []

    async def pop() -> Job | None:
        times.append(clock.time())
        return jobs.pop(0) if jobs else None

    return pop, times


async def failing_run_job(job: Job) -> None:
    """Runner that fails the test if the pool ever dispatches a job to it."""
    raise AssertionError(f"unexpected job dispatch: {job!r}")


async def test_no_pop_while_capacity_is_zero() -> None:
    clock = FakeClock()
    pop, times = queue_pop(clock, [make_job("1")])
    pool = Pool(run_job=failing_run_job, threads=lambda: 0, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    for _ in range(20):
        await asyncio.sleep(0)
    assert pool.pops == 0
    assert times == []
    assert clock.sleeps  # the loop was alive and waiting on the capacity gate, it just never popped
    pool.request_stop()
    await run_task


async def test_job_is_dispatched_and_busy_goes_one_to_zero() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    started: list[str] = []
    finished: list[str] = []

    async def run_job(job: Job) -> None:
        started.append(job["id"])
        await gate.wait()
        finished.append(job["id"])

    pop, _ = queue_pop(clock, [make_job("a")])
    pool = Pool(run_job=run_job, threads=lambda: 1, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: bool(started))  # busy goes 1 at dispatch, the runner body starts on its next turn
    assert started == ["a"]
    assert pool.busy == 1
    assert pool.running() == ["a"]
    gate.set()
    await wait_until(lambda: pool.busy == 0)
    assert finished == ["a"]
    assert pool.running() == []
    pool.request_stop()
    await run_task


async def test_third_job_is_only_popped_after_a_runner_frees_when_threads_is_two() -> None:
    clock = FakeClock()
    gates = {job_id: asyncio.Event() for job_id in ("1", "2", "3")}
    concurrent = 0
    peak = 0

    async def run_job(job: Job) -> None:
        nonlocal concurrent, peak
        concurrent += 1
        peak = max(peak, concurrent)
        await gates[str(job["id"])].wait()
        concurrent -= 1

    pop, _ = queue_pop(clock, [make_job("1"), make_job("2"), make_job("3")])
    pool = Pool(run_job=run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.pops == 2)
    assert pool.busy == 2
    gates["1"].set()
    await wait_until(lambda: pool.pops == 3)  # job 3 waits for a free slot, not for the queue
    assert pool.running() == ["2", "3"]
    assert peak == 2  # two jobs ran at once, never three
    gates["2"].set()
    gates["3"].set()
    await wait_until(lambda: pool.busy == 0)
    pool.request_stop()
    await run_task


async def test_pops_are_spread_at_least_one_interval_apart() -> None:
    clock = FakeClock()
    pop_times: list[float] = []

    async def pop() -> Job | None:
        pop_times.append(clock.time())
        if len(pop_times) == 3:
            pool.request_stop()
        return None

    pool = Pool(run_job=failing_run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    await pool.run(pop)
    assert pool.pops == 3
    assert pop_times == [0.0, 1.0, 2.0]  # first pop immediate, then exactly one interval between pops
    assert all(later - earlier >= 1.0 for earlier, later in zip(pop_times, pop_times[1:], strict=False))
    assert sum(clock.sleeps) >= 2.0  # three pops spread over >= (N - 1) intervals on the fake clock


async def test_raising_threads_mid_run_allows_three_concurrent_jobs() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    thread_count = [1]

    async def run_job(job: Job) -> None:
        await gate.wait()

    pop, _ = queue_pop(clock, [make_job("1"), make_job("2"), make_job("3")])
    pool = Pool(run_job=run_job, threads=lambda: thread_count[0], interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.busy == 1)
    for _ in range(10):
        await asyncio.sleep(0)
    assert pool.pops == 1  # capacity 1: no further pop while the single runner holds its slot
    thread_count[0] = 3
    await wait_until(lambda: pool.busy == 3)
    assert pool.running() == ["1", "2", "3"]  # the new capacity takes effect on the next loop iteration
    gate.set()
    await wait_until(lambda: pool.busy == 0)
    pool.request_stop()
    await run_task


async def test_request_stop_stops_pops_and_wait_resolves() -> None:
    clock = FakeClock()
    pop, _ = queue_pop(clock, [])
    pool = Pool(run_job=failing_run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.pops == 2)
    pool.request_stop()
    await pool.wait()
    assert run_task.done()
    for _ in range(10):
        await asyncio.sleep(0)
    assert pool.pops == 2  # no further pop after the in-flight one returned


async def test_drain_waits_for_running_jobs_and_returns_zero() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    finished: list[str] = []

    async def run_job(job: Job) -> None:
        await gate.wait()
        finished.append(job["id"])

    pop, _ = queue_pop(clock, [make_job("1")])
    pool = Pool(run_job=run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.busy == 1)
    drained = asyncio.create_task(pool.drain(30.0))
    await wait_until(lambda: run_task.done())  # drain stopped the popping first
    assert finished == []  # drain never cancels: the runner is still held open
    gate.set()
    assert await drained == 0
    assert pool.busy == 0
    assert finished == ["1"]  # the runner finished normally inside the drain window
    await run_task


async def test_drain_timeout_returns_the_number_still_running_without_cancelling() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    finished: list[str] = []

    async def run_job(job: Job) -> None:
        await gate.wait()
        finished.append(job["id"])

    pop, _ = queue_pop(clock, [make_job("1")])
    pool = Pool(run_job=run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.busy == 1)
    assert await pool.drain(0.5) == 1
    assert pool.busy == 1
    assert pool.running() == ["1"]
    assert finished == []  # the runner was held open, not cancelled
    gate.set()
    await wait_until(lambda: pool.busy == 0)
    assert finished == ["1"]
    await run_task


async def test_cancel_all_cancels_the_held_runner_and_busy_returns_to_zero() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    started: list[str] = []
    cancelled: list[str] = []

    async def run_job(job: Job) -> None:
        started.append(job["id"])
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(job["id"])
            raise

    pop, _ = queue_pop(clock, [make_job("1")])
    pool = Pool(run_job=run_job, threads=lambda: 1, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: started == ["1"])  # the runner must be parked inside gate.wait() before cancelling
    await pool.cancel_all()
    assert cancelled == ["1"]  # the runner task itself saw the CancelledError
    assert pool.busy == 0
    assert pool.running() == []
    gate.set()
    pool.request_stop()
    await run_task


async def test_pop_exception_is_reported_and_the_loop_continues() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    errors: list[BaseException] = []
    boom = RuntimeError("pop boom")
    calls = 0

    async def pop() -> Job | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise boom
        if calls == 2:
            return make_job("after")
        return None

    async def run_job(job: Job) -> None:
        await gate.wait()

    pool = Pool(run_job=run_job, threads=lambda: 1, interval=1.0, clock=clock.time, sleep=clock.sleep)
    pool.set_error_handler(errors.append)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.busy == 1)
    assert errors == [boom]
    assert errors[0] is boom  # the handler receives the exception object itself
    assert pool.pops == 2  # the failed pop counted, then the loop continued and popped again
    gate.set()
    await wait_until(lambda: pool.busy == 0)
    pool.request_stop()
    await run_task


async def test_run_job_exception_is_reported_and_the_loop_continues() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    errors: list[BaseException] = []
    started: list[str] = []

    async def run_job(job: Job) -> None:
        started.append(job["id"])
        if job["id"] == "1":
            raise ValueError("job boom")
        await gate.wait()

    pop, _ = queue_pop(clock, [make_job("1"), make_job("2")])
    pool = Pool(run_job=run_job, threads=lambda: 1, interval=1.0, clock=clock.time, sleep=clock.sleep)
    pool.set_error_handler(errors.append)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: started == ["1", "2"])  # both runners must have entered their bodies
    assert pool.running() == ["2"]
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)
    assert str(errors[0]) == "job boom"
    gate.set()
    await wait_until(lambda: pool.busy == 0)
    pool.request_stop()
    await run_task


async def test_drain_and_cancel_before_run_are_immediate_no_ops() -> None:
    clock = FakeClock()
    pool = Pool(run_job=failing_run_job, threads=lambda: 1, interval=1.0, clock=clock.time, sleep=clock.sleep)
    assert await pool.drain(5.0) == 0
    await pool.wait()  # resolves immediately: run was never started
    await pool.cancel_all()  # no runners yet: must not raise
    assert clock.sleeps == []


async def test_no_pool_tasks_are_left_after_drain() -> None:
    clock = FakeClock()

    async def run_job(job: Job) -> None:
        await asyncio.sleep(0)  # one scheduler turn: an instant job

    pop, _ = queue_pop(clock, [make_job("1"), make_job("2")])
    pool = Pool(run_job=run_job, threads=lambda: 1, interval=1.0, clock=clock.time, sleep=clock.sleep)
    run_task = asyncio.create_task(pool.run(pop))
    await wait_until(lambda: pool.pops >= 1)  # drain a running loop, not a merely scheduled one
    assert await pool.drain(10.0) == 0
    assert run_task.done()
    assert [task for task in asyncio.all_tasks() if task is not asyncio.current_task()] == []


async def test_start_makes_wait_reliable_before_the_loop_task_has_run() -> None:
    clock = FakeClock()
    pop, times = queue_pop(clock, [])
    pool = Pool(run_job=failing_run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    loop_task = pool.start(pop)
    pool.request_stop()  # same scheduler turn: the loop task has not entered ``run`` yet
    await pool.wait()
    assert loop_task.done()  # ``wait`` saw the loop it would have missed through ``create_task(pool.run(...))``
    assert loop_task.exception() is None
    assert times == []  # the sticky stop was honoured before the first pop


async def test_wait_still_resolves_when_the_loop_task_is_cancelled_before_it_runs() -> None:
    clock = FakeClock()
    pop, _ = queue_pop(clock, [])
    pool = Pool(run_job=failing_run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    loop_task = pool.start(pop)
    loop_task.cancel()  # the coroutine never starts, so its own ``finally`` never runs
    await asyncio.wait_for(pool.wait(), timeout=5.0)  # a lost completion would hang here instead
    assert loop_task.cancelled()


async def test_start_twice_while_the_loop_runs_is_rejected() -> None:
    clock = FakeClock()
    pop, _ = queue_pop(clock, [])
    pool = Pool(run_job=failing_run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    pool.start(pop)
    await wait_until(lambda: pool.pops >= 1)
    with pytest.raises(RuntimeError, match="already running"):
        pool.start(pop)
    pool.request_stop()
    await pool.wait()


async def test_a_raising_error_handler_neither_stops_the_loop_nor_poisons_a_runner() -> None:
    clock = FakeClock()
    gate = asyncio.Event()
    calls = 0
    reported: list[str] = []

    async def pop() -> Job | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("pop boom")
        if calls == 2:
            return make_job("1")
        if calls == 3:
            return make_job("2")
        pool.request_stop()
        return None

    async def run_job(job: Job) -> None:
        await gate.wait()
        if job["id"] == "1":
            raise ValueError("job boom")

    def broken_handler(exc: BaseException) -> None:
        reported.append(type(exc).__name__)
        raise ValueError("handler boom") from exc

    pool = Pool(run_job=run_job, threads=lambda: 2, interval=1.0, clock=clock.time, sleep=clock.sleep)
    pool.set_error_handler(broken_handler)
    loop_task = pool.start(pop)
    await wait_until(lambda: pool.pops == 3)  # the loop kept popping past the failed pop *and* the failed report
    runners = [task for task in asyncio.all_tasks() if task.get_name() == "pool-runner"]
    assert len(runners) == 2
    gate.set()
    results = await asyncio.gather(*runners, return_exceptions=True)
    assert results == [None, None]  # the failing report did not replace the runner's normal completion
    await pool.wait()
    assert calls == 4
    assert loop_task.exception() is None
    assert sorted(reported) == ["RuntimeError", "ValueError"]  # both failures reached the handler
