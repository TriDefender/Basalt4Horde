"""Asynchronous event bus (plan §3.5): producers publish without ever waiting; one dispatcher delivers in order.

``publish`` only enqueues; a dispatcher task is started lazily inside the first ``publish`` (a running loop exists
there) and delivers each event to every subscriber sequentially, so each subscriber sees events in publication order.
An exception in one handler is reported to the error handler (swallowed by default) and never stops delivery to the
other subscribers or to later events. ``close`` awaits the dispatcher, so no pending task leaks at loop shutdown.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress

from basalt_worker.engine.events import Event

Handler = Callable[[Event], Awaitable[None] | None]


class EventBus:
    """Publish/subscribe bus decoupling the runtime producers from the UI and tests."""

    def __init__(self) -> None:
        self._subscribers: list[Handler] = []
        self._queue: deque[Event] = deque()
        self._dispatcher: asyncio.Task[None] | None = None
        self._error_handler: Callable[[BaseException], None] | None = None

    def subscribe(self, handler: Handler) -> Callable[[], None]:
        """Register ``handler`` for every published event and return an idempotent unsubscribe callable."""
        self._subscribers.append(handler)

        def unsubscribe() -> None:
            with suppress(ValueError):
                self._subscribers.remove(handler)

        return unsubscribe

    @property
    def pending(self) -> int:
        """Number of events queued but not yet delivered."""
        return len(self._queue)

    def subscribers(self) -> int:
        """Number of currently subscribed handlers."""
        return len(self._subscribers)

    def set_error_handler(self, handler: Callable[[BaseException], None] | None) -> None:
        """Set the callback receiving exceptions raised by subscribers; ``None`` restores the default swallow."""
        self._error_handler = handler

    async def publish(self, event: Event) -> None:
        """Enqueue ``event`` and return immediately; delivery happens on the dispatcher task.

        The dispatcher is started lazily here because a running event loop is guaranteed; a finished dispatcher
        (``close`` or drained queue) is replaced, so publishing after ``close`` keeps working.
        """
        self._queue.append(event)
        if self._dispatcher is None or self._dispatcher.done():
            self._dispatcher = asyncio.create_task(self._dispatch(), name="event-bus-dispatcher")

    async def wait_idle(self) -> None:
        """Resolve once every published event has been delivered; tests use this instead of sleeping."""
        while self._queue or (self._dispatcher is not None and not self._dispatcher.done()):
            task = self._dispatcher
            if task is not None and not task.done():
                await task
            else:
                await asyncio.sleep(0)

    async def close(self) -> None:
        """Wait until the dispatcher has delivered everything published so far, then let it stop.

        Publishing again afterwards still works: the next ``publish`` starts a fresh dispatcher.
        """
        task = self._dispatcher
        if task is not None and not task.done():
            await task

    async def _dispatch(self) -> None:
        """Deliver queued events to a snapshot of the subscribers, one event at a time, in publication order."""
        while self._queue:
            event = self._queue.popleft()
            for handler in tuple(self._subscribers):
                try:
                    result = handler(event)
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:  # noqa: BLE001 - isolation of misbehaving handlers is the point
                    self._report_error(exc)

    def _report_error(self, exc: Exception) -> None:
        """Hand a subscriber exception to the error handler; when none is set the exception is swallowed."""
        if self._error_handler is not None:
            self._error_handler(exc)
