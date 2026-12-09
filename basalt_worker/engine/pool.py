"""Pop loop + runner pool (plan §3.5, D17): at most one pop per interval, up to ``threads()`` concurrent jobs.

The pool is pure asyncio plumbing and knows nothing about the horde or Basalt: the popper, the job runner, the
thread count, the clock and the sleep function are all injected. ``run(pop)`` pops at most once per ``interval``
(measured with ``clock()``) and only while a runner slot is free, so the horde never sees more than one pop per
poll interval from this worker regardless of concurrency. ``request_stop`` ends the loop after the in-flight pop
returns; ``drain`` waits for the alive runners without cancelling; ``cancel_all`` cancels them. Runner tasks stay
referenced until they are done, so nothing leaks as "Task was destroyed but it is pending". Start the loop with
``start`` (not ``create_task(pool.run(...))``) so that ``wait``/``drain`` see it from the very first turn.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

Job = dict[str, Any]
JobRunner = Callable[[Job], Awaitable[None]]
Popper = Callable[[], Awaitable[Job | None]]
ErrorHandler = Callable[[BaseException], None]


class Pool:
    """One pop loop dispatching jobs to up to ``threads()`` concurrent runner tasks (D17)."""

    def __init__(
        self,
        *,
        run_job: JobRunner,
        threads: Callable[[], int],
        interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._run_job = run_job
        self._threads = threads
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._runners: set[asyncio.Task[None]] = set()
        self._job_ids: dict[asyncio.Task[None], str] = {}
        self._pop_calls = 0
        self._stop_requested = False
        self._error_handler: ErrorHandler | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._run_finished = asyncio.Event()

    @property
    def busy(self) -> int:
        """Runner tasks currently alive (created and not yet finished)."""
        return sum(1 for task in self._runners if not task.done())

    @property
    def capacity(self) -> int:
        """Maximum number of concurrent runners, re-read from ``threads()`` on every access."""
        return max(0, int(self._threads()))

    @property
    def pops(self) -> int:
        """Number of pop calls made so far, including calls that raised."""
        return self._pop_calls

    def running(self) -> list[str]:
        """Ids (``job["id"]``) of the jobs whose runner task is still alive, in dispatch order."""
        return [job_id for task, job_id in self._job_ids.items() if not task.done()]

    def set_error_handler(self, handler: ErrorHandler | None) -> None:
        """Set the callback receiving exceptions from ``pop`` and ``run_job``; ``None`` restores the swallow."""
        self._error_handler = handler

    def start(self, pop: Popper) -> asyncio.Task[None]:
        """Run the pop loop in a task owned by the pool; ``wait``/``drain`` are reliable from the moment this returns.

        ``create_task(pool.run(...))`` leaves a one-turn window in which the loop task has not entered ``run`` yet
        and ``wait`` resolves immediately; ``start`` closes it. A loop task cancelled before it ever ran still
        unblocks ``wait`` (the completion is observed through the task, not only inside the coroutine).
        """
        if self._run_task is not None and not self._run_task.done():
            raise RuntimeError("the pop loop is already running")
        self._run_finished.clear()
        self._run_task = asyncio.create_task(self.run(pop), name="pool-loop")
        self._run_task.add_done_callback(self._loop_finished)
        return self._run_task

    async def run(self, pop: Popper) -> None:
        """Pop until stopped: dispatch every popped job to a fresh runner task.

        Popping waits while ``busy >= capacity`` and enforces at most one pop per ``interval`` measured with
        ``clock()`` (the very first pop happens immediately). A raised exception from ``pop`` is reported to the
        error handler and counts as "no job"; an exception from ``run_job`` is reported and never stops the loop.
        ``request_stop`` ends the loop after the in-flight pop returns; runners alive at that point stay referenced
        and are awaited by ``drain``/``cancel_all``.
        """
        self._run_task = asyncio.current_task()
        self._run_finished.clear()
        last_pop_at: float | None = None
        try:
            while not self._stop_requested:
                if self.busy >= self.capacity:
                    await self._sleep(self._interval)
                    continue
                if last_pop_at is not None:
                    remaining = self._interval - (self._clock() - last_pop_at)
                    if remaining > 0:
                        await self._sleep(remaining)
                        continue
                last_pop_at = self._clock()
                self._pop_calls += 1
                try:
                    job = await pop()
                except Exception as exc:  # a failed pop must not kill the loop
                    self._report(exc)
                    job = None
                if job is None:
                    if self._stop_requested:  # stop arrived while the pop was in flight: return without waiting
                        break
                    await self._sleep(self._interval)
                    continue
                self._start_runner(job)
        finally:
            self._run_finished.set()

    def request_stop(self) -> None:
        """Ask ``run`` to stop popping: no further pop after the in-flight one returns; the stop is sticky."""
        self._stop_requested = True

    async def wait(self) -> None:
        """Resolve once ``run`` has returned; resolves immediately when ``run`` was never started."""
        if self._run_task is None:
            return
        await self._run_finished.wait()

    async def drain(self, timeout: float) -> int:
        """Stop popping and wait for the alive runners until ``timeout`` elapsed (measured with ``clock()``).

        Returns the number of runners still alive (0 = drained). Nothing is ever cancelled here: use
        ``cancel_all`` for that.
        """
        self.request_stop()
        await self.wait()
        deadline = self._clock() + timeout
        while self.busy > 0:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            await self._sleep(min(remaining, self._interval))
        return self.busy

    async def cancel_all(self) -> None:
        """Cancel every alive runner task and await its completion; ``busy`` is 0 afterwards."""
        tasks = [task for task in self._runners if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _start_runner(self, job: Job) -> None:
        """Create and track one runner task for ``job``; a done-callback keeps the tracking sets small."""
        task = asyncio.create_task(self._run_one(job), name="pool-runner")
        self._runners.add(task)
        self._job_ids[task] = str(job["id"])
        task.add_done_callback(self._forget_runner)

    def _loop_finished(self, task: asyncio.Task[None]) -> None:
        """Done-callback of the loop task: unblock ``wait``; a stale callback from an earlier loop is ignored."""
        if task is self._run_task:
            self._run_finished.set()

    def _forget_runner(self, task: asyncio.Task[None]) -> None:
        """Done-callback: drop the finished runner from the tracking sets (correctness relies on ``done()``)."""
        self._runners.discard(task)
        self._job_ids.pop(task, None)

    async def _run_one(self, job: Job) -> None:
        """Run one job to completion; report any non-cancellation exception to the error handler."""
        try:
            await self._run_job(job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a failed job must not stop the pop loop
            self._report(exc)

    def _report(self, exc: BaseException) -> None:
        """Hand ``exc`` to the error handler; without one the exception is swallowed (isolation is the point).

        An exception raised *by the handler* is swallowed as well: the handler is the reporting channel, and a
        broken channel must not take the pop loop (a failed pop) or a runner (a failed job) down with it.
        """
        if self._error_handler is None:
            return
        with suppress(Exception):  # a failing reporter must not kill the loop that feeds it
            self._error_handler(exc)
