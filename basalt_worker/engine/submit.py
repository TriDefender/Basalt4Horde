"""Submission retry for finished jobs (plan §3.5): network/5xx with back-off, permanent refusals at once.

The horde client makes ONE attempt per call, so a single hiccup — a dropped connection, a 429, a
502 — would otherwise count as a dropped job (the horde puts a worker into maintenance after 20
dropped jobs an hour). :func:`submit_with_retry` wraps one submission with a short back-off ladder
and gives up quietly on the answers a retry can never fix: a 404 (stale job) and an
"already submitted" / ``DuplicateGen`` 400 come back as ``None`` from the client itself and are
returned at once; any other 4xx is raised after that single call.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import Any

from basalt_worker.adapters.horde_client import HordeClient, HordeError

SUBMIT_ATTEMPTS = 5  # one first try plus at most four retries
SUBMIT_BACKOFF_S = (1.0, 2.0, 4.0, 8.0)  # the sleep before attempt n + 1 (n = 1..4)


def _transient(error: HordeError) -> bool:
    """True for a failure a retry can fix: unreachable (status 0), rate-limited (429) or a 5xx."""
    return error.status == 0 or error.status == 429 or error.status >= 500


async def submit_with_retry(
    horde: HordeClient,
    body: dict[str, Any],
    *,
    deadline: float | None = None,
    on_retry: Callable[[HordeError, int, float], Awaitable[None] | None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> float | None:
    """Submit ``body`` through ``horde.submit``, retrying transient failures with back-off.

    Returns exactly what :meth:`HordeClient.submit` returns: the reward, or ``None`` for a stale
    or already-submitted job — those come back at once, without a retry. Only a transient failure
    is retried: a ``HordeError`` whose status is 0 (unreachable), 429 or ≥ 500, at most
    ``SUBMIT_ATTEMPTS`` calls in total, sleeping ``SUBMIT_BACKOFF_S[n - 1]`` seconds before attempt
    n + 1; after the last failed attempt the last error is raised. Any other ``HordeError`` (a 4xx
    other than 429) is raised at once, after that single call.

    ``deadline`` is a ``time.monotonic()`` cut-off: when ``clock() + delay`` is past it, a retry
    that could not finish before it is not started — the last error is raised at once, without
    sleeping. ``on_retry``, when given, is called right before each sleep with ``(error, next
    attempt number, delay)``; an async callback (one that returns an awaitable) is awaited there,
    before the sleep, and an exception it raises propagates. ``asyncio.CancelledError`` is
    never caught, swallowed or converted: a cancelled submit, callback or sleep propagates
    unchanged. ``clock`` and ``sleep`` are seams for tests.
    """
    attempt = 1
    while True:
        try:
            return await horde.submit(body)
        except HordeError as error:
            if not _transient(error) or attempt >= SUBMIT_ATTEMPTS:
                raise
            delay = SUBMIT_BACKOFF_S[attempt - 1]
            if deadline is not None and clock() + delay > deadline:
                raise
            if on_retry is not None:
                notified = on_retry(error, attempt + 1, delay)
                if inspect.isawaitable(notified):
                    await notified
            await sleep(delay)
            attempt += 1
