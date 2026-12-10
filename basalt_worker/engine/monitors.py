"""Periodic read-only polls of the AI Horde (plan §3.5, engine monitors).

``HordeMonitor`` feeds the interface with the horde's kudo situation, the worker's record,
the owner account, horde-wide performance, modes, news and moderator messages, and gives
the worker side the two facts it cannot work without: which model names the horde knows and
whether the owner account is trusted. The worker side uses this object only through the
:class:`~basalt_worker.engine.ports.HordeFactsSource` seam (the :attr:`facts` property) and
the :class:`~basalt_worker.engine.events.HordeEvent` /
:class:`~basalt_worker.engine.events.AlertEvent` published on the bus.

Every cycle polls seven independent endpoints; a failure in one never skips the others, is
reported as exactly one ``error`` event per cycle and stretches the pause before the next
cycle up to a one-minute cap. Everything published here is horde data or metadata; no prompt
or reply text ever flows through this module (G11).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from basalt_worker.adapters.horde_client import HordeClient, HordeError
from basalt_worker.config.settings import Settings
from basalt_worker.core.model_card import HordeFacts
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import AlertEvent, HordeEvent

#: A worker search follows at most this many ``/workers/mine`` pages before giving up.
_MAX_WORKER_PAGES = 10
#: Upper bound of the failure back-off delay, in seconds.
_BACKOFF_CAP_S = 60.0


def _error_payload(exc: Exception) -> dict[str, Any]:
    """The ``error`` event payload for a failed step; unknown failures read like transport ones."""
    if isinstance(exc, HordeError):
        return {"status": exc.status, "rc": exc.rc, "message": exc.message}
    return {"status": 0, "rc": None, "message": str(exc)}


class HordeMonitor:
    """Read-only horde polls on a cycle; satisfies :class:`~basalt_worker.engine.ports.HordeFactsSource`.

    ``clock`` and ``sleep`` are injected so tests drive time deterministically; the defaults
    are the real monotonic clock and :func:`asyncio.sleep`.
    """

    def __init__(
        self,
        *,
        horde: HordeClient,
        settings: Settings,
        bus: EventBus,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._horde = horde
        self._settings = settings
        self._bus = bus
        self._clock = clock
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._account: dict[str, Any] | None = None
        self._worker_record: dict[str, Any] | None = None
        self._performance: dict[str, Any] | None = None
        self._modes: dict[str, Any] | None = None
        self._news: list[dict[str, Any]] = []
        self._published_news: list[dict[str, Any]] | None = None
        self._messages: list[dict[str, Any]] = []
        self._models: list[dict[str, Any]] = []
        self._models_ts: float | None = None
        self._published_models: list[dict[str, Any]] | None = None
        self._stale = False
        self._failures = 0
        self._last_ok_ts: float | None = None
        self._delay = float(settings.horde.monitor_interval_s)
        self._key_alert_active = False
        self._maintenance_alert_active = False
        self._seen_messages: set[Any] = set()

    # -- state ----------------------------------------------------------------

    @property
    def facts(self) -> HordeFacts:
        """The latest horde facts; the default facts before the first successful poll."""
        record = self._worker_record
        return HordeFacts(
            known_models=frozenset(entry["name"] for entry in self._models if isinstance(entry.get("name"), str)),
            owner_trusted=None if self._account is None else bool(self._account.get("trusted")),
            worker_maintenance=None if record is None else record.get("maintenance_mode"),
            worker_paused=None if record is None else record.get("paused"),
            worker_flagged=None if record is None else record.get("flagged"),
        )

    @property
    def account(self) -> dict[str, Any] | None:
        """The owner account as last fetched; ``None`` before the first success."""
        return self._account

    @property
    def worker_record(self) -> dict[str, Any] | None:
        """This worker's record as last fetched; ``None`` before the first success or while unknown."""
        return self._worker_record

    @property
    def performance(self) -> dict[str, Any] | None:
        """Horde-wide performance counters as last fetched; ``None`` before the first success."""
        return self._performance

    @property
    def modes(self) -> dict[str, Any] | None:
        """Horde-wide switches as last fetched; ``None`` before the first success."""
        return self._modes

    @property
    def news(self) -> list[dict[str, Any]]:
        """Horde news items as last fetched; empty before the first success."""
        return self._news

    @property
    def messages(self) -> list[dict[str, Any]]:
        """Active moderator messages as last fetched; empty before the first success."""
        return self._messages

    @property
    def models(self) -> list[dict[str, Any]]:
        """The horde's model reference as last fetched; empty before the first success."""
        return self._models

    @property
    def stale(self) -> bool:
        """True when the last poll cycle had a failure; False before the first cycle."""
        return self._stale

    @property
    def last_ok_ts(self) -> float | None:
        """The injected clock's reading at the end of the last fully successful cycle."""
        return self._last_ok_ts

    # -- polling ----------------------------------------------------------------

    async def refresh(self) -> None:
        """Run one poll cycle; never raises.

        The seven steps are independent: a failure in one does not skip the others. Any
        failure — expectedly a :class:`~basalt_worker.adapters.horde_client.HordeError`,
        which the client raises for every refusal and transport fault — marks the whole
        cycle failed: ``stale`` turns True, exactly one ``error`` event (the first failure)
        is published, every failed step keeps its last-known value, and the pause before
        the next cycle grows to ``max(interval, min(60 s, interval * 2 ** failures))`` with
        the count taken before this cycle, so the first failure waits the plain interval and
        a fully successful cycle resets it.
        """
        interval = float(self._settings.horde.monitor_interval_s)
        first_error: Exception | None = None
        succeeded = False

        # a) this worker's record, found by name among the account's text workers
        try:
            record = await self._find_worker_record()
        except Exception as exc:  # the cycle reports failures, it never raises them
            first_error = first_error or exc
            await self._alert_rejected_key(exc)
        else:
            self._worker_record = record
            await self._bus.publish(HordeEvent(kind="worker", payload=record))
            succeeded = True

        # b) owner account
        try:
            account = await self._horde.find_user()
        except Exception as exc:
            first_error = first_error or exc
            await self._alert_rejected_key(exc)
        else:
            self._account = account
            await self._bus.publish(HordeEvent(kind="account", payload=account))
            succeeded = True

        # c) horde-wide performance counters
        try:
            performance = await self._horde.performance()
        except Exception as exc:
            first_error = first_error or exc
            await self._alert_rejected_key(exc)
        else:
            self._performance = performance
            await self._bus.publish(HordeEvent(kind="performance", payload=performance))
            succeeded = True

        # d) horde-wide switches, which also drive the maintenance alert
        try:
            modes = await self._horde.modes()
        except Exception as exc:
            first_error = first_error or exc
            await self._alert_rejected_key(exc)
        else:
            self._modes = modes
            await self._bus.publish(HordeEvent(kind="modes", payload=modes))
            succeeded = True
            if modes.get("maintenance_mode"):
                if not self._maintenance_alert_active:
                    self._maintenance_alert_active = True
                    await self._bus.publish(
                        AlertEvent(
                            level="warning",
                            title="The horde is in maintenance mode",
                            body="The horde is not handing out work right now.",
                            key="horde-maintenance",
                        )
                    )
            else:
                self._maintenance_alert_active = False

        # e) horde news, republished only when the list changed since the last publish
        try:
            news = await self._horde.news()
        except Exception as exc:
            first_error = first_error or exc
            await self._alert_rejected_key(exc)
        else:
            self._news = news
            if self._published_news is None or news != self._published_news:
                self._published_news = news
                await self._bus.publish(HordeEvent(kind="news", payload=news))
            succeeded = True

        # f) active messages scoped to the owner's account (unscoped listing can be moderator-only)
        user_id = None if self._account is None else self._account.get("id")
        worker_id = None if self._worker_record is None else self._worker_record.get("id")
        if user_id is not None or worker_id is not None:
            try:
                messages = await self._horde.worker_messages(
                    worker_id=None if user_id is not None or worker_id is None else str(worker_id),
                    validity="active",
                    user_id=None if user_id is None else str(user_id),
                )
            except Exception as exc:
                first_error = first_error or exc
                await self._alert_rejected_key(exc)
            else:
                self._messages = messages
                await self._bus.publish(HordeEvent(kind="messages", payload=messages))
                for message in messages:
                    await self._alert_new_message(message)
                succeeded = True

        # g) the horde's model reference, fetched only once per configured interval and published on change
        now = self._clock()
        if self._models_ts is None or now - self._models_ts >= self._settings.horde.models_refresh_interval_s:
            try:
                models = await self._horde.models()
            except Exception as exc:
                first_error = first_error or exc
                await self._alert_rejected_key(exc)
            else:
                self._models = models
                self._models_ts = self._clock()
                succeeded = True
                if self._published_models is None or models != self._published_models:
                    self._published_models = models
                    await self._bus.publish(HordeEvent(kind="models", payload=models))

        # any successful call ends a rejected-key episode
        if succeeded:
            self._key_alert_active = False

        if first_error is not None:
            self._stale = True
            self._delay = max(interval, min(_BACKOFF_CAP_S, interval * 2**self._failures))
            self._failures += 1
            await self._bus.publish(HordeEvent(kind="error", payload=_error_payload(first_error)))
            return
        self._stale = False
        self._failures = 0
        self._last_ok_ts = self._clock()
        self._delay = interval

    async def run(self) -> None:
        """Refresh, sleep the cycle's delay, and repeat until :meth:`stop`; never raises but ``CancelledError``.

        The sleep is interruptible: it and the stop event race in one
        :func:`asyncio.wait` and the loser is cancelled.
        """
        while not self._stop.is_set():
            await self.refresh()
            sleeper = asyncio.create_task(self._sleep(self._delay))
            stopper = asyncio.create_task(self._stop.wait())
            done, pending = await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if stopper in done:
                break

    async def stop(self) -> None:
        """Ask :meth:`run` to finish; it leaves after the current cycle, interrupting the sleep."""
        self._stop.set()

    def update_settings(self, settings: Settings) -> None:
        """Use the newly installed endpoint's polling policy without rebuilding the monitor."""
        self._settings = settings

    # -- helpers ----------------------------------------------------------------

    async def _find_worker_record(self) -> dict[str, Any] | None:
        """Page through this account's text workers until the configured name turns up.

        At most :data:`_MAX_WORKER_PAGES` pages are followed; ``None`` when no record on
        them carries the name.
        """
        name = self._settings.worker.name
        cursor: str | None = None
        for _ in range(_MAX_WORKER_PAGES):
            body = await self._horde.workers_mine(type="text", cursor=cursor)
            for entry in body.get("workers") or []:
                if entry.get("name") == name:
                    return entry
            cursor = body.get("next_cursor")
            if cursor is None:
                break
        return None

    async def _alert_rejected_key(self, exc: Exception) -> None:
        """Raise the rejected-key alert for authentication failures, not permission refusals."""
        if (
            not isinstance(exc, HordeError)
            or (exc.status != 401 and exc.rc != "InvalidAPIKey")
            or self._key_alert_active
        ):
            return
        self._key_alert_active = True
        await self._bus.publish(
            AlertEvent(
                level="error",
                title="Horde API key rejected",
                body=f"status {exc.status}, rc {exc.rc}: {exc.message}. Check the key in Settings.",
                key="horde-key",
            )
        )

    async def _alert_new_message(self, message: dict[str, Any]) -> None:
        """Alert once for a moderator message never seen before, keyed by its id."""
        mid = message.get("id")
        if mid in self._seen_messages:
            return
        self._seen_messages.add(mid)
        text = message.get("message")
        await self._bus.publish(
            AlertEvent(
                level="warning",
                title="Message from the horde moderators",
                body="" if text is None else str(text),
                key=f"moderator-{mid}",
            )
        )
