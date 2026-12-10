"""Integration tests for ``engine/monitors``: poll cycles, facts, failure handling, alerts and the run loop.

Everything runs against :class:`~tests.contract.fake_horde.FakeHorde` through the real
:class:`~basalt_worker.adapters.horde_client.HordeClient` with an injected clock and a
recorded sleep — no network, no real horde (G8).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx

from basalt_worker.adapters.horde_client import HordeClient
from basalt_worker.config.settings import HordeSettings, Settings, WorkerSettings
from basalt_worker.core.model_card import HordeFacts
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import AlertEvent, Event, HordeEvent
from basalt_worker.engine.monitors import HordeMonitor
from basalt_worker.engine.ports import HordeFactsSource
from tests.contract.fake_horde import FakeHorde

BASE_URL = "https://fakehorde.test"
WORKER_NAME = "test-worker"
MODELS_PATH = "/api/v2/status/models"
MINE_PATH = "/api/v2/workers/mine"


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


class PagedMineFake(FakeHorde):
    """A fake horde whose ``/workers/mine`` serves one worker per page behind string cursors."""

    page_size = 1

    def _workers_mine(self, request: httpx.Request) -> httpx.Response:
        """One slice of the account's workers plus the cursor of the next slice."""
        params = request.url.params
        records = list(self.workers.values())
        if params.get("type") is not None:
            records = [w for w in records if w["type"] == params.get("type")]
        start = int(params.get("cursor", 0))
        end = start + min(self.page_size, int(params.get("limit", 100)))
        return httpx.Response(
            200,
            json={
                "workers": [dict(w) for w in records[start:end]],
                "next_cursor": str(end) if end < len(records) else None,
                "total": len(records),
            },
        )


async def wait_until(predicate: Callable[[], bool], spins: int = 200) -> None:
    """Yield to the scheduler until ``predicate`` holds; fail after ``spins`` turns instead of hanging."""
    for _ in range(spins):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached within the scheduled turns")


def make_settings() -> Settings:
    """The monitor settings under test: a 20 s cycle and a 300 s model refresh."""
    return Settings(
        worker=WorkerSettings(name=WORKER_NAME),
        horde=HordeSettings(monitor_interval_s=20.0, models_refresh_interval_s=300.0),
    )


def seeded_fake() -> FakeHorde:
    """A fake horde with one worker of ours, a trusted account and one answer on every read endpoint."""
    fake = FakeHorde()
    fake.add_worker(WORKER_NAME)
    fake.account = {"username": "owner", "id": "user-1", "kudos": 12.0, "trusted": True}
    fake.performance = {"queued_text_requests": 2, "text_worker_count": 7}
    fake.news = [{"id": "n-1", "title": "hello"}]
    fake.messages = [{"id": "m-1", "message": "please behave", "validity": "active", "worker_id": "w-1"}]
    fake.models = [{"name": "gemma-3", "count": 1}, {"count": 0}]
    return fake


def harness(client: HordeClient, clock: FakeClock, settings: Settings) -> tuple[HordeMonitor, EventBus, list[Event]]:
    """A monitor on ``client`` with the fake clock, plus a bus recording every published event."""
    bus = EventBus()
    events: list[Event] = []
    bus.subscribe(events.append)
    monitor = HordeMonitor(horde=client, settings=settings, bus=bus, clock=clock.time, sleep=clock.sleep)
    return monitor, bus, events


def horde_kinds(events: list[Event]) -> list[str]:
    """The kinds of the published :class:`HordeEvent` s in order."""
    return [event.kind for event in events if isinstance(event, HordeEvent)]


def error_payloads(events: list[Event]) -> list[Any]:
    """The payloads of the published ``error`` events in order."""
    return [event.payload for event in events if isinstance(event, HordeEvent) and event.kind == "error"]


def worker_payloads(events: list[Event]) -> list[Any]:
    """The payloads of the published ``worker`` events in order."""
    return [event.payload for event in events if isinstance(event, HordeEvent) and event.kind == "worker"]


def alerts(events: list[Event]) -> list[AlertEvent]:
    """The published :class:`AlertEvent` s in order."""
    return [event for event in events if isinstance(event, AlertEvent)]


async def test_one_cycle_stores_and_publishes_every_answer() -> None:
    """A full cycle publishes worker/account/performance/modes/news/messages in order and stores each answer."""
    fake = seeded_fake()
    clock = FakeClock()
    clock.now = 3.0
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
    record = fake.workers["w-1"]
    assert monitor.worker_record == record
    assert monitor.account == fake.account
    assert monitor.performance == fake.performance
    assert monitor.modes == fake.modes
    assert monitor.news == fake.news
    assert monitor.messages == fake.messages
    assert monitor.models == fake.models
    assert horde_kinds(events) == ["worker", "account", "performance", "modes", "news", "messages", "models"]
    assert monitor.stale is False
    assert monitor.last_ok_ts == 3.0
    # the unseen moderator message of the first cycle raised its alert
    assert [(a.level, a.title, a.body, a.key) for a in alerts(events)] == [
        ("warning", "Message from the horde moderators", "please behave", "moderator-m-1")
    ]


async def test_news_is_published_only_when_the_list_changes() -> None:
    """Equal news lists are silent; a changed list is published once with its payload."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
        fake.news = [{"id": "n-1", "title": "hello"}]  # a fresh but equal list
        await monitor.refresh()
        await bus.wait_idle()
        assert horde_kinds(events).count("news") == 1
        fake.news = [{"id": "n-2", "title": "update"}]
        await monitor.refresh()
        await bus.wait_idle()
    news_events = [e for e in events if isinstance(e, HordeEvent) and e.kind == "news"]
    assert len(news_events) == 2
    assert news_events[-1].payload == [{"id": "n-2", "title": "update"}]
    assert monitor.news == fake.news


async def test_the_models_event_is_published_on_the_first_fetch_and_only_when_the_list_changes() -> None:
    """The interface learns the horde's model names through ``models`` events, republished only on change."""
    fake = seeded_fake()
    original = fake.models
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
        clock.now = 400.0  # past the 300 s model interval
        fake.models = [{"name": "gemma-3", "count": 9}]  # the same name with another count: a new list
        await monitor.refresh()
        await bus.wait_idle()
        clock.now = 800.0
        await monitor.refresh()  # fetched again, equal to the last publish: silent
        await bus.wait_idle()
    published = [e.payload for e in events if isinstance(e, HordeEvent) and e.kind == "models"]
    assert published == [original, fake.models]
    assert [call for call in fake.calls if call[1] == MODELS_PATH] == [("GET", MODELS_PATH, fake.api_key)] * 3


async def test_models_are_fetched_once_per_refresh_interval_of_the_clock() -> None:
    """The model reference is fetched on the first cycle, skipped inside the interval, fetched at its edge."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, _, _ = harness(client, clock, make_settings())
        await monitor.refresh()
        assert monitor.models == fake.models
        clock.now = 100.0
        await monitor.refresh()
        clock.now = 300.0
        await monitor.refresh()
        clock.now = 400.0
        await monitor.refresh()
    assert [call for call in fake.calls if call[1] == MODELS_PATH] == [
        ("GET", MODELS_PATH, fake.api_key),
        ("GET", MODELS_PATH, fake.api_key),
    ]


async def test_facts_before_the_first_poll_are_the_defaults() -> None:
    """A fresh monitor answers the default facts, ``None`` records, ``stale`` False, and satisfies the seam."""
    fake = FakeHorde()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, _, _ = harness(client, clock, make_settings())
    assert monitor.facts == HordeFacts()
    assert monitor.account is None
    assert monitor.worker_record is None
    assert monitor.performance is None
    assert monitor.modes is None
    assert monitor.news == [] and monitor.messages == [] and monitor.models == []
    assert monitor.stale is False
    assert monitor.last_ok_ts is None
    assert isinstance(monitor, HordeFactsSource)


async def test_facts_after_a_poll_come_from_the_account_record_and_models() -> None:
    """Known model names come from the model entries, trust from the account, the flags from the record."""
    fake = FakeHorde()
    fake.add_worker(WORKER_NAME, maintenance_mode=True, paused=True, flagged=True)
    fake.account = {"username": "owner", "trusted": True}
    fake.models = [{"name": "gemma-3"}, {"count": 3}, {"name": 42}]
    clock = FakeClock()
    async with fake.client() as client:
        monitor, _, _ = harness(client, clock, make_settings())
        await monitor.refresh()
    assert monitor.facts == HordeFacts(
        known_models=frozenset({"gemma-3"}),
        owner_trusted=True,
        worker_maintenance=True,
        worker_paused=True,
        worker_flagged=True,
    )


async def test_the_worker_is_found_by_name_among_several() -> None:
    """The record whose name matches the settings is stored and published."""
    fake = FakeHorde()
    fake.add_worker("alpha-one")
    target = fake.add_worker(WORKER_NAME, info="ours")
    fake.add_worker("beta-two")
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
    assert monitor.worker_record == target
    assert worker_payloads(events) == [target]


async def test_the_worker_is_found_on_a_later_cursor_page() -> None:
    """The search follows ``next_cursor`` until the name turns up, here on the third page."""
    fake = PagedMineFake()
    fake.add_worker("alpha-one")
    fake.add_worker("beta-two")
    target = fake.add_worker(WORKER_NAME)
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
    assert monitor.worker_record == target
    assert worker_payloads(events) == [target]
    assert len([call for call in fake.calls if call[1] == MINE_PATH]) == 3


async def test_an_unknown_worker_gives_a_none_record_and_none_worker_facts() -> None:
    """No matching record: the worker event carries ``None`` and the worker facts stay ``None``."""
    fake = FakeHorde()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
    assert monitor.worker_record is None
    assert worker_payloads(events) == [None]
    facts = monitor.facts
    assert facts.worker_maintenance is None
    assert facts.worker_paused is None
    assert facts.worker_flagged is None


async def test_the_worker_search_gives_up_after_ten_pages() -> None:
    """A target only reachable beyond ten pages is reported absent after exactly ten page fetches."""
    fake = PagedMineFake()
    for index in range(11):
        fake.add_worker(f"filler-{index:02d}")
    fake.add_worker(WORKER_NAME)
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
    assert monitor.worker_record is None
    assert worker_payloads(events) == [None]
    assert len([call for call in fake.calls if call[1] == MINE_PATH]) == 10


async def test_a_failing_step_does_not_skip_the_other_steps() -> None:
    """A 500 on one endpoint fails the cycle, yet every other step still stores and publishes."""
    fake = seeded_fake()
    clock = FakeClock()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/find_user"):
            return httpx.Response(500, json={"rc": "Busy", "message": "try later"})
        return await fake._handle(request)  # delegate the healthy routes to the fake

    async with HordeClient(BASE_URL, fake.api_key, transport=httpx.MockTransport(handler)) as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
    assert monitor.stale is True
    assert monitor.account is None
    assert monitor.facts.owner_trusted is None
    assert monitor.worker_record == fake.workers["w-1"]
    assert monitor.performance == fake.performance
    assert monitor.modes == fake.modes
    assert monitor.models == fake.models
    assert horde_kinds(events) == ["worker", "performance", "modes", "news", "messages", "models", "error"]
    assert error_payloads(events) == [{"status": 500, "rc": "Busy", "message": "try later"}]


async def test_a_down_horde_marks_stale_keeps_last_known_values_and_errors_once_per_cycle() -> None:
    """A transport failure: one status-0 error event, every last-known value kept, recovery stamps a new cycle."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
        clock.now = 5.0
        baseline = (
            monitor.account,
            monitor.worker_record,
            monitor.performance,
            monitor.modes,
            monitor.news,
            monitor.messages,
            monitor.models,
            monitor.facts,
        )
        events.clear()
        fake.down = True
        await monitor.refresh()
        await bus.wait_idle()
        assert monitor.stale is True
        assert monitor.last_ok_ts == 0.0  # the failed cycle did not stamp the clock
        assert (
            monitor.account,
            monitor.worker_record,
            monitor.performance,
            monitor.modes,
            monitor.news,
            monitor.messages,
            monitor.models,
            monitor.facts,
        ) == baseline
        assert horde_kinds(events) == ["error"]  # no data events, exactly one error event
        payloads = error_payloads(events)
        assert len(payloads) == 1
        assert payloads[0]["status"] == 0 and payloads[0]["rc"] is None
        assert payloads[0]["message"].startswith("horde unreachable")
        fake.down = False
        await monitor.refresh()
        await bus.wait_idle()
        assert monitor.stale is False
        assert monitor.last_ok_ts == 5.0
        assert len(error_payloads(events)) == 1  # the recovery cycle added no error


async def test_run_backs_off_while_down_and_resets_after_recovery() -> None:
    """Failed cycles sleep 20/40/60/60 with the default interval; the first good cycle resets to 20."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        fake.down = True
        run_task = asyncio.create_task(monitor.run())
        await wait_until(lambda: len(clock.sleeps) >= 4, spins=5000)
        assert clock.sleeps == [20.0, 40.0, 60.0, 60.0]
        fake.down = False
        await wait_until(lambda: len(clock.sleeps) >= 5, spins=5000)
        assert monitor.stale is False
        await monitor.stop()
        await run_task
        await bus.wait_idle()
        assert clock.sleeps == [20.0, 40.0, 60.0, 60.0, 20.0]
        assert len(error_payloads(events)) == 4  # one error event per failed cycle
        await bus.close()


async def test_a_rejected_key_alerts_once_per_episode() -> None:
    """401 cycles alert ``horde-key`` once; a success in between starts a new episode."""
    fake = seeded_fake()
    clock = FakeClock()
    blocked = [True]

    async def handler(request: httpx.Request) -> httpx.Response:
        if blocked[0]:
            return httpx.Response(401, json={"rc": "InvalidAPIKey", "message": "bad key"})
        return await fake._handle(request)  # delegate the healthy routes to the fake

    async with HordeClient(BASE_URL, "wrong-key-9999", transport=httpx.MockTransport(handler)) as client:
        monitor, bus, events = harness(client, clock, make_settings())
        for _ in range(3):
            await monitor.refresh()
        await bus.wait_idle()
        key_alerts = [a for a in alerts(events) if a.key == "horde-key"]
        assert len(key_alerts) == 1
        assert key_alerts[0].level == "error"
        assert key_alerts[0].title == "Horde API key rejected"
        assert key_alerts[0].body == "status 401, rc InvalidAPIKey: bad key. Check the key in Settings."
        assert len(error_payloads(events)) == 3  # every cycle still reports its own error
        blocked[0] = False
        await monitor.refresh()  # the success in between ends the episode
        blocked[0] = True
        await monitor.refresh()
        await bus.wait_idle()
        assert len([a for a in alerts(events) if a.key == "horde-key"]) == 2


async def test_owner_monitor_scopes_messages_and_keeps_account_and_worker_stats() -> None:
    """A valid ordinary account gets its own messages without a moderator-only list request."""
    fake = seeded_fake()
    own_message = {"id": "owner-message", "message": "owner notice", "validity": "active"}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/workers/messages"):
            if request.url.params.get("user_id") != "user-1":
                return httpx.Response(403, json={"rc": "NotModerator", "message": "moderator access required"})
            return httpx.Response(200, json=[own_message])
        return await fake._handle(request)

    clock = FakeClock()
    async with HordeClient(BASE_URL, fake.api_key, transport=httpx.MockTransport(handler)) as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()

    assert monitor.account == fake.account
    assert monitor.worker_record == fake.workers["w-1"]
    assert monitor.messages == [own_message]
    assert [(alert.key, alert.body) for alert in alerts(events)] == [("moderator-owner-message", "owner notice")]
    assert not any(alert.key == "horde-key" for alert in alerts(events))
    assert monitor.stale is False


async def test_monitor_permission_403_is_not_reported_as_invalid_api_key() -> None:
    """A permission refusal remains a monitor error, not a rejected credential alert."""
    fake = seeded_fake()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/workers/messages"):
            return httpx.Response(403, json={"rc": "NotModerator", "message": "moderator access required"})
        return await fake._handle(request)

    clock = FakeClock()
    async with HordeClient(BASE_URL, fake.api_key, transport=httpx.MockTransport(handler)) as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()

    assert monitor.stale is True
    assert error_payloads(events) == [{"status": 403, "rc": "NotModerator", "message": "moderator access required"}]
    assert not any(alert.key == "horde-key" for alert in alerts(events))


async def test_monitor_skips_unscoped_messages_when_account_and_worker_ids_are_unknown() -> None:
    """Without either identity, the monitor never asks for the moderator-only unscoped list."""
    fake = seeded_fake()
    fake.account = {"username": "owner", "kudos": 12.0, "trusted": True}
    fake.workers.clear()
    clock = FakeClock()

    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()

    assert ("GET", "/api/v2/workers/messages", fake.api_key) not in fake.calls
    assert monitor.messages == []
    assert not any(alert.key == "horde-key" for alert in alerts(events))


async def test_maintenance_mode_alerts_once_per_episode() -> None:
    """Maintenance alerts once, stays quiet while it lasts and alerts again after a clear spell."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        fake.modes = {"maintenance_mode": True, "invite_only_mode": False, "raid_mode": False}
        await monitor.refresh()
        await bus.wait_idle()
        first = [a for a in alerts(events) if a.key == "horde-maintenance"]
        assert len(first) == 1
        assert (first[0].level, first[0].title, first[0].body) == (
            "warning",
            "The horde is in maintenance mode",
            "The horde is not handing out work right now.",
        )
        await monitor.refresh()
        await bus.wait_idle()
        assert len([a for a in alerts(events) if a.key == "horde-maintenance"]) == 1
        fake.modes = {"maintenance_mode": False, "invite_only_mode": False, "raid_mode": False}
        await monitor.refresh()
        await bus.wait_idle()
        fake.modes = {"maintenance_mode": True, "invite_only_mode": False, "raid_mode": False}
        await monitor.refresh()
        await bus.wait_idle()
        assert len([a for a in alerts(events) if a.key == "horde-maintenance"]) == 2
        assert monitor.modes == fake.modes


async def test_moderator_messages_alert_once_by_id() -> None:
    """A new message alerts once under ``moderator-<id>``; seeing it again never alerts twice."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, events = harness(client, clock, make_settings())
        await monitor.refresh()
        await bus.wait_idle()
        assert [a.key for a in alerts(events)] == ["moderator-m-1"]
        await monitor.refresh()  # the same message again
        await bus.wait_idle()
        assert [a.key for a in alerts(events)] == ["moderator-m-1"]
        fake.messages.append({"id": "m-2", "message": "second notice", "validity": "active", "worker_id": "w-1"})
        await monitor.refresh()
        await bus.wait_idle()
        mod_alerts = alerts(events)
        assert [a.key for a in mod_alerts] == ["moderator-m-1", "moderator-m-2"]
        assert mod_alerts[1].body == "second notice"
        assert monitor.messages == fake.messages


async def test_run_sleeps_the_interval_between_cycles() -> None:
    """Between two successful cycles ``run`` sleeps exactly the configured interval."""
    fake = seeded_fake()
    clock = FakeClock()
    async with fake.client() as client:
        monitor, bus, _ = harness(client, clock, make_settings())
        run_task = asyncio.create_task(monitor.run())
        await wait_until(lambda: len(clock.sleeps) >= 2, spins=5000)
        assert clock.sleeps == [20.0, 20.0]
        await monitor.stop()
        await run_task
        await bus.close()


async def test_stop_interrupts_the_sleep_promptly() -> None:
    """``stop`` breaks the real inter-cycle sleep instead of letting it run out."""
    fake = seeded_fake()
    bus = EventBus()
    async with fake.client() as client:
        monitor = HordeMonitor(horde=client, settings=make_settings(), bus=bus)
        run_task = asyncio.create_task(monitor.run())
        await wait_until(lambda: monitor.last_ok_ts is not None, spins=5000)
        started = time.monotonic()
        await monitor.stop()
        await asyncio.wait_for(run_task, timeout=5.0)
        await bus.close()
    assert time.monotonic() - started < 5.0
