"""Behaviour tests for ``engine/bus``: non-blocking publish, ordered delivery, error isolation, lifecycle."""

from __future__ import annotations

import asyncio
from typing import Any

from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import JobEvent, LogEvent


def job_events(count: int) -> list[JobEvent]:
    """Distinct JobEvents with ids ``0..count-1`` so delivery order can be asserted."""
    return [JobEvent(kind="started", job_id=str(index)) for index in range(count)]


async def test_publish_without_subscribers_queues_then_drains() -> None:
    bus = EventBus()
    assert bus.subscribers() == 0
    event = LogEvent(level="info", message="hello")
    await bus.publish(event)
    assert bus.pending == 1  # publish returned before the dispatcher has run
    await bus.wait_idle()
    assert bus.pending == 0


async def test_every_subscriber_receives_every_event_in_publication_order() -> None:
    bus = EventBus()
    first: list[Any] = []
    second: list[Any] = []
    bus.subscribe(first.append)
    bus.subscribe(second.append)
    events = job_events(5)
    for event in events:
        await bus.publish(event)
    await bus.wait_idle()
    assert first == events
    assert second == events


async def test_mixed_sync_and_async_handlers_each_get_the_full_sequence() -> None:
    bus = EventBus()
    sync_seen: list[Any] = []
    async_seen: list[Any] = []

    async def async_handler(event: Any) -> None:
        await asyncio.sleep(0)  # yield once so delivery genuinely interleaves
        async_seen.append(event)

    stop_async = bus.subscribe(async_handler)
    stop_sync = bus.subscribe(sync_seen.append)
    events = job_events(4)
    for event in events:
        await bus.publish(event)
    await bus.wait_idle()
    assert sync_seen == events
    assert async_seen == events
    stop_async()
    stop_sync()


async def test_raising_handler_does_not_affect_other_subscribers_or_later_events() -> None:
    bus = EventBus()  # default error handler: swallow
    bad_seen: list[str] = []
    good_seen: list[str] = []

    def bad(event: JobEvent) -> None:
        bad_seen.append(event.job_id)
        if event.job_id == "1":
            raise RuntimeError("boom")

    def good(event: JobEvent) -> None:
        good_seen.append(event.job_id)

    bus.subscribe(bad)
    bus.subscribe(good)
    for event in job_events(3):
        await bus.publish(event)
    await bus.wait_idle()
    assert bad_seen == ["0", "1", "2"]  # the raiser keeps being called for later events
    assert good_seen == ["0", "1", "2"]


async def test_error_handler_receives_the_handler_exception() -> None:
    bus = EventBus()
    errors: list[BaseException] = []
    bus.set_error_handler(errors.append)

    def bad(event: JobEvent) -> None:
        raise ValueError(f"bad {event.job_id}")

    bus.subscribe(bad)
    await bus.publish(job_events(1)[0])
    await bus.wait_idle()
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)
    assert str(errors[0]) == "bad 0"


async def test_set_error_handler_none_restores_default_swallow() -> None:
    bus = EventBus()
    errors: list[BaseException] = []
    bus.set_error_handler(errors.append)
    bus.set_error_handler(None)

    def bad(event: JobEvent) -> None:
        raise RuntimeError("swallowed")

    bus.subscribe(bad)
    await bus.publish(job_events(1)[0])
    await bus.wait_idle()  # must not raise
    assert errors == []


async def test_unsubscribe_stops_delivery_and_is_idempotent() -> None:
    bus = EventBus()
    seen: list[Any] = []
    stop = bus.subscribe(seen.append)
    assert bus.subscribers() == 1
    first = job_events(1)[0]
    await bus.publish(first)
    await bus.wait_idle()
    assert seen == [first]
    stop()
    stop()  # idempotent: unsubscribing twice must not raise
    assert bus.subscribers() == 0
    second = job_events(2)[1]
    await bus.publish(second)
    await bus.wait_idle()
    assert seen == [first]


async def test_wait_idle_after_n_publishes_delivers_exactly_n() -> None:
    bus = EventBus()
    seen: list[Any] = []
    bus.subscribe(seen.append)
    events = job_events(7)
    for event in events:
        await bus.publish(event)
    assert bus.pending == 7
    await bus.wait_idle()
    assert bus.pending == 0
    assert seen == events


async def test_publish_does_not_wait_for_a_slow_async_handler() -> None:
    bus = EventBus()
    gate = asyncio.Event()
    seen: list[Any] = []

    async def slow(event: Any) -> None:
        await gate.wait()
        seen.append(event)

    bus.subscribe(slow)
    event = job_events(1)[0]
    await bus.publish(event)
    assert bus.pending == 1  # publish returned while the handler is still gated
    assert seen == []
    gate.set()
    await bus.wait_idle()
    assert seen == [event]


async def test_close_drains_published_events_and_later_publish_restarts_dispatcher() -> None:
    bus = EventBus()
    seen: list[Any] = []
    bus.subscribe(seen.append)
    first, second = job_events(2)
    await bus.publish(first)
    await bus.close()
    assert seen == [first]
    assert bus.pending == 0
    await bus.publish(second)  # documented choice: the dispatcher restarts on the next publish
    await bus.wait_idle()
    assert seen == [first, second]
    await bus.close()


async def test_wait_idle_without_events_returns_immediately() -> None:
    bus = EventBus()
    await bus.wait_idle()  # no dispatcher, nothing queued
    await bus.publish(job_events(1)[0])
    await bus.wait_idle()
    await bus.close()
    await bus.wait_idle()  # dispatcher stopped, nothing pending
