"""Engine facts: one gather over the Basalt HTTP surface, a state classifier and a change-driven watch.

``gather_facts`` folds ``/health``, ``/api/extra/version``, ``/v1/models`` and ``/v1/status``
into an :class:`EngineFacts` (the model card's engine input, plan §3.2), classifies the
engine state, and — only when the model architecture claims image input and a model is
loaded — sends ONE tiny vision probe through a chat completion, optionally serialised by a
shared lock so concurrent gathers never double-probe. ``state_of`` derives the same state
from facts alone. ``EngineWatch`` repeats the gather on an interval and publishes an
:class:`EngineEvent` plus a log line to the bus only when something changed, so the UI
stays quiet while the engine sits still.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from basalt_worker.adapters.basalt_client import BasaltError
from basalt_worker.core.model_card import EngineFacts
from basalt_worker.engine.events import EngineEvent, LogEvent

if TYPE_CHECKING:
    from basalt_worker.adapters.basalt_client import BasaltClient
    from basalt_worker.engine.bus import EventBus

#: Every state the engine watch can report (frozen catalogue, kept in sync with the UI pills).
ENGINE_STATES = ("unknown", "down", "starting", "loading", "ready", "asleep", "error")

#: A 1×1 transparent PNG, base64-encoded: the smallest image that still parses as one.
VISION_PROBE_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="

#: Probe error kinds that say nothing about image support (retry later instead of declaring it off).
_INCONCLUSIVE_KINDS = frozenset({"auth", "busy", "starting", "transport"})

#: Seconds before the 2nd, 3rd, 4th… attempt of an inconclusive vision probe (the last value then repeats).
PROBE_BACKOFF_S = (5.0, 15.0, 30.0, 60.0)


async def gather_facts(
    client: BasaltClient,
    *,
    managed: bool = False,
    config_max_running: int | None = None,
    more_samplers: bool | None = None,
    fit_max_tokens: bool | None = None,
    probe_vision: bool = True,
    probe_lock: asyncio.Lock | None = None,
    should_probe: Callable[[EngineFacts], bool] | None = None,
) -> tuple[EngineFacts, str, bool | None]:
    """Gather one snapshot: ``(facts, state, vision_probe)``.

    ``vision_probe`` is True (accepted) / None (skipped or inconclusive) / False (refused).
    Flow: a failed ``/health`` → unreachable, state ``down``; a ``starting`` health body →
    ``starting`` with the load percent, skipping the deeper probes (they are not answerable
    yet). Otherwise version (Basalt fingerprint), models (rows, chosen id, context,
    modalities) and status (load/sleep/grammar/concurrency/vision) are folded in — a probe
    call that fails classification simply leaves partial facts. ``managed`` and the config
    flags are copied as given; ``config_max_running`` is accepted because the manager and
    UI hand it over together with the rest, but :class:`EngineFacts` (frozen contract) has
    no field for it yet. The vision probe runs only when the architecture claims image
    input, probing is on and a model is loaded — and, when ``should_probe`` is given, only
    when that policy asks for it (consulted with the fresh facts; see :class:`EngineWatch`).
    """
    facts = EngineFacts(managed=managed, more_samplers=more_samplers, fit_max_tokens=fit_max_tokens)
    try:
        health = await client.health()
    except BasaltError:
        return facts, "down", None
    facts.reachable = True
    if health.get("status") == "starting":
        facts.loading = True
        facts.load_percent = health.get("percent")
        return facts, "starting", None
    await _gather_version_models_status(client, health, facts)
    probe: bool | None = None
    eligible = "image" in facts.input_modalities and probe_vision and facts.loaded
    if eligible and (should_probe is None or should_probe(facts)):
        probe = await _probe_vision(client, facts.model_id, probe_lock)
    return facts, state_of(facts), probe


def state_of(facts: EngineFacts) -> str:
    """Classify facts into one of :data:`ENGINE_STATES`.

    Order matters: unreachable → ``down``; a reachable engine that reports loading but is
    not yet identified as Basalt is still booting (version/models/status were not
    answerable during startup) → ``starting``; a reachable non-Basalt engine → ``error``;
    then ``asleep``, ``loading`` (loading or no loaded model) and finally ``ready``.
    """
    if not facts.reachable:
        return "down"
    if facts.loading and not facts.is_basalt:
        return "starting"
    if not facts.is_basalt:
        return "error"
    if facts.asleep:
        return "asleep"
    if facts.loading or not facts.loaded:
        return "loading"
    return "ready"


async def _gather_version_models_status(client: BasaltClient, health: dict[str, Any], facts: EngineFacts) -> None:
    """Fold version, models and status into ``facts``; a failing probe leaves partial facts."""
    version_body = await _safe(client.version)
    if version_body is not None:
        version = version_body.get("version")
        facts.version = version if isinstance(version, str) else None
        facts.is_basalt = (
            version_body.get("result") == "KoboldCpp" and facts.version is not None and "basalt" in facts.version
        )
    rows = await _safe(client.models) or []
    chosen = next((row for row in rows if _row_status(row) == "loaded"), rows[0] if rows else None)
    if chosen is not None:
        facts.model_id = chosen.get("id")
        model_status = chosen.get("status")
        facts.model_status = dict(model_status) if isinstance(model_status, dict) else None
        meta = chosen.get("meta") if isinstance(chosen.get("meta"), dict) else {}
        facts.n_ctx = meta.get("n_ctx") or health.get("max_context")
        architecture = chosen.get("architecture") if isinstance(chosen.get("architecture"), dict) else {}
        facts.input_modalities = tuple(architecture.get("input_modalities") or ()) or ("text",)
    facts.model_ids = tuple(str(row.get("id")) for row in rows if row.get("id") is not None)
    status = await _safe(client.status)
    if status is not None:
        _apply_status(status, facts)
    slots = await _safe(client.slots)
    if isinstance(slots, list):
        facts.slots = tuple(dict(row) for row in slots if isinstance(row, dict))


async def _probe_vision(client: BasaltClient, model_id: str | None, probe_lock: asyncio.Lock | None) -> bool | None:
    """One tiny image chat; True = accepted, None = inconclusive (retry later), False = refused.

    Serialised through ``probe_lock`` when one is given, so overlapping gathers probe the
    engine one at a time.
    """
    request: dict[str, Any] = {
        "model": model_id,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Reply with one word."},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + VISION_PROBE_PNG}},
                ],
            }
        ],
        "max_tokens": 8,
        "temperature": 0,
    }
    lock = probe_lock if probe_lock is not None else asyncio.Lock()
    async with lock:
        result = await client.chat_stream(request)
    if result.error is None:
        return True
    if result.error.kind in _INCONCLUSIVE_KINDS or result.error.status >= 500:
        return None
    return False


def _apply_status(body: dict[str, Any], facts: EngineFacts) -> None:
    """Copy ``/v1/status`` fields into ``facts``; keys the engine omits leave the previous value."""
    facts.loaded = bool(body.get("loaded"))
    facts.loading = bool(body.get("loading"))
    facts.asleep = bool(body.get("asleep"))
    facts.external_sleep = bool(body.get("external_sleep"))  # a held GPU: nothing may be sent until /wake
    load = body.get("load") if isinstance(body.get("load"), dict) else {}
    if "percent" in load:
        facts.load_percent = load["percent"]
    structured = body.get("structured_output") if isinstance(body.get("structured_output"), dict) else {}
    if "constrained_decoding" in structured:
        facts.constrained_decoding = structured["constrained_decoding"]
    concurrency = body.get("concurrency") if isinstance(body.get("concurrency"), dict) else {}
    serving = concurrency.get("serving")
    facts.concurrency = serving if isinstance(serving, int) and not isinstance(serving, bool) and serving > 0 else None
    vision = body.get("vision") if isinstance(body.get("vision"), dict) else {}
    if "enabled" in vision:
        facts.vision_enabled = vision["enabled"]


def _row_status(row: dict[str, Any]) -> str | None:
    """A router row's status value (``loaded | loading | unloaded | failed``), or None."""
    status = row.get("status")
    return status.get("value") if isinstance(status, dict) else None


async def _safe(call: Callable[[], Awaitable[Any]]) -> Any | None:
    """Run one probe call, turning a classified BasaltError into None (partial facts beat a crash)."""
    try:
        return await call()
    except BasaltError:
        return None


class EngineWatch:
    """Periodic :func:`gather_facts` with change-only publishing to the bus and the vision-probe policy.

    ``refresh`` stores and returns the latest facts; an :class:`EngineEvent` and a
    ``LogEvent`` ("engine <state>[ <model>]") are published only when ``(state, facts)``
    changed since the previous publish — except the very first gather, which always
    publishes so the UI starts with a complete picture.

    The vision probe (one tiny chat completion on the user's engine) asks each loaded
    model once: a conclusive verdict (:attr:`vision_probe` True or False) holds until the
    model changes, the engine goes down or :meth:`reset_probe` is called; an inconclusive
    one is retried with back-off (:data:`PROBE_BACKOFF_S`). ``run`` loops refresh + sleep
    until :meth:`stop` ends it after the current iteration.
    """

    def __init__(
        self,
        client: BasaltClient,
        *,
        interval: float = 2.0,
        bus: EventBus | None = None,
        managed: bool = False,
        config_max_running: int | None = None,
        more_samplers: bool | None = None,
        fit_max_tokens: bool | None = None,
        launch_argv: tuple[str, ...] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._interval = interval
        self._bus = bus
        self._managed = managed
        self._config_max_running = config_max_running
        self._more_samplers = more_samplers
        self._fit_max_tokens = fit_max_tokens
        self._launch_argv = launch_argv
        self._sleep = sleep
        self._clock = clock
        self._probe_lock = asyncio.Lock()  # one vision probe at a time across refreshes
        self._facts = EngineFacts()
        self._state = "unknown"
        self._published: tuple[str, EngineFacts] | None = None
        self._stop = asyncio.Event()
        self._probe_model: str | None = None  # the model the verdict below belongs to
        self._probe_result: bool | None = None
        self._probe_attempts = 0
        self._probe_at: float | None = None  # clock reading of the latest attempt

    @property
    def facts(self) -> EngineFacts:
        """The latest gathered facts; a default :class:`EngineFacts` before the first refresh."""
        return self._facts

    @property
    def state(self) -> str:
        """The latest classified state; ``"unknown"`` before the first refresh."""
        return self._state

    @property
    def vision_probe(self) -> bool | None:
        """The loaded model's vision-probe verdict: True (accepted), False (refused), None (not known yet)."""
        return self._probe_result

    def reset_probe(self) -> None:
        """Forget the verdict: the next refresh of a loaded image-capable model probes again."""
        self._probe_model = None
        self._probe_result = None
        self._probe_attempts = 0
        self._probe_at = None

    def _should_probe(self, facts: EngineFacts) -> bool:
        """The probe policy, asked by ``gather_facts`` for a loaded image-capable model.

        Another model than the verdict's → start over. A conclusive verdict → no. An
        inconclusive one → not before the back-off since the latest attempt elapsed.
        """
        now = self._clock()
        if facts.model_id != self._probe_model:
            self.reset_probe()
            self._probe_model = facts.model_id
        elif self._probe_result is not None:
            return False
        else:
            # attempts made so far: the 2nd attempt waits PROBE_BACKOFF_S[0], the 3rd [1], then the last value
            wait = PROBE_BACKOFF_S[min(self._probe_attempts - 1, len(PROBE_BACKOFF_S) - 1)]
            if self._probe_at is not None and now - self._probe_at < wait:
                return False
        self._probe_at = now  # booked before the probe starts, so two refreshes never probe at once
        self._probe_attempts += 1
        return True

    async def refresh(self) -> EngineFacts:
        """One immediate gather; publishes to the bus when ``(state, facts)`` changed."""
        facts, state, probe = await gather_facts(
            self._client,
            managed=self._managed,
            config_max_running=self._config_max_running,
            more_samplers=self._more_samplers,
            fit_max_tokens=self._fit_max_tokens,
            probe_lock=self._probe_lock,
            should_probe=self._should_probe,
        )
        facts.launch_argv = self._launch_argv if self._managed else None
        if state == "down" or facts.model_id != self._probe_model:
            self.reset_probe()  # another engine session or another model: the old verdict says nothing
        if probe is not None:
            self._probe_result = probe
        self._facts = facts
        self._state = state
        if self._published is None or self._published[0] != state or self._published[1] != facts:
            await self._publish(state, facts)
        return facts

    async def run(self) -> None:
        """Refresh, then sleep one interval, until :meth:`stop` was called."""
        while not self._stop.is_set():
            await self.refresh()
            await self._sleep(self._interval)

    async def stop(self) -> None:
        """Make :meth:`run` return after its current iteration."""
        self._stop.set()

    async def _publish(self, state: str, facts: EngineFacts) -> None:
        """Emit the event pair and remember a snapshot for the next change comparison."""
        if self._bus is not None:
            await self._bus.publish(EngineEvent(state=state, facts=facts))
            message = f"engine {state}" + (f" {facts.model_id}" if facts.model_id else "")
            await self._bus.publish(LogEvent(level="info", message=message))
        self._published = (state, replace(facts))
