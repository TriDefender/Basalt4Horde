"""The worker's advertisement, derived in one place (plan §3.2, D6).

``derive`` turns the inputs — engine facts, horde facts, the settings' overrides, the
vision-probe verdict and what is known about the optional samplers — into the three things
that must always agree: the model card, the pop body built from it and the job runners'
capabilities. The worker supervisor calls it whenever an input changes and installs the
result; nothing else builds a card or a pop body.

Two rules live here because they are about the advertisement itself:

* Never declare a capability the engine was not observed to have — that is
  :func:`basalt_worker.core.model_card.build_card`'s own rule; this module only feeds it
  the observed facts and the probe verdict.
* A pop is sent only when the advertisement is *ready*: the engine answers and a model and
  a name are advertised. An engine in idle sleep is ready (its next request wakes it in
  seconds); one asleep through ``POST /sleep`` is not (inference answers 503 until
  ``/wake``), and neither is one that is still starting, loading or not Basalt at all.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from basalt_worker.adapters.basalt_config import engine_keeps_stop
from basalt_worker.config.settings import Settings
from basalt_worker.core.model_card import (
    HORDE_MAX_LENGTH,
    CardField,
    CardOverrides,
    EngineFacts,
    HordeFacts,
    ModelCard,
    build_card,
)
from basalt_worker.core.pop import build_pop_body
from basalt_worker.engine.capabilities import Capabilities

#: What a pop body preview shows where the real one would have no model name yet.
NO_MODEL_PLACEHOLDER = "<no model name>"


@dataclass(frozen=True)
class Advertisement:
    """One derived advertisement: the card, the pop body built from it and the runners' capabilities."""

    card: ModelCard
    pop_body: dict[str, Any]  # the body that is sent; a preview of it while not ready
    capabilities: Capabilities  # what the runners may assume; agrees with the card
    ready: bool  # a pop may be sent right now
    reason: str = ""  # why not, for the Dashboard; empty when ready


def overrides_from_settings(settings: Settings) -> CardOverrides:
    """The card overrides exactly as the settings name them (lists become tuples; None stays None = auto)."""
    card = settings.card
    return CardOverrides(
        model_name=card.model_name,
        max_length=card.max_length,
        prompt_jobs=card.prompt_jobs,
        chat_jobs=card.chat_jobs,
        chat_features=tuple(card.chat_features) if card.chat_features is not None else None,
        image_transports=tuple(card.image_transports) if card.image_transports is not None else None,
        tools_max_temperature=card.tools_max_temperature,
        priority_usernames=tuple(card.priority_usernames),
        prompt_overflow_refused=card.prompt_overflow_refused,
    )


def known_more_samplers(engine: EngineFacts, seen: bool | None) -> bool | None:
    """What is known about the optional samplers: the engine's own declaration, lowered by a refusal already seen.

    A server that refused them once does not have them, whatever a launch flag says; an attached
    engine's declaration is unknown until the first answer either way.
    """
    if engine.more_samplers is False or seen is False:
        return False
    return engine.more_samplers if engine.more_samplers is not None else seen


@lru_cache(maxsize=16)
def _config_values(path: Path, stamp: int, size: int, model: str) -> tuple[Any, Any, Any]:
    document = json.loads(path.read_bytes())
    entries = document.get("models") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return None, None, None
    matches = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and model
        in (
            entry.get("alias"),
            entry.get("model"),
            Path(str(entry.get("model", ""))).name,
            Path(str(entry.get("model", ""))).stem,
        )
    ]
    if len(matches) != 1:
        return None, None, None
    defaults = document.get("engine")
    options = {**(defaults if isinstance(defaults, dict) else {}), **matches[0]}
    return options.get("max-running"), options.get("max-context"), options.get("vision")


def _model_config(engine: EngineFacts, settings: Settings) -> tuple[Any, Any, Any]:
    if engine.loaded and engine.model_id and settings.engine.active_config:
        path = Path(settings.engine.active_config)
        try:
            stat = path.stat()
            return _config_values(path, stat.st_mtime_ns, stat.st_size, engine.model_id)
        except (OSError, ValueError):
            pass
    return None, None, None


def signature(
    engine: EngineFacts,
    horde: HordeFacts,
    settings: Settings,
    vision_probe: bool | None,
    more_samplers: bool | None,
) -> tuple[Any, ...]:
    """Everything the card, the pop body and the capabilities depend on.

    Two equal signatures mean the same advertisement: a caller keeping the last one can skip
    the rebuild. Readiness is not part of it — it also depends on the engine's state, which
    changes far more often than the card does.
    """
    return (
        engine,
        horde,
        overrides_from_settings(settings),
        vision_probe,
        more_samplers,
        settings.worker.name,
        _model_config(engine, settings),
    )


def readiness(card: ModelCard, engine: EngineFacts, engine_state: str) -> tuple[bool, str]:
    """``(ready, reason)`` for sending a pop with ``card``; ``reason`` is empty when ready."""
    if not engine.reachable:
        return False, "engine unreachable"
    if engine.external_sleep:
        return False, "the engine sleeps until /wake (an external GPU owner holds it)"
    if engine_state == "starting":
        return False, "the engine is starting"
    if engine_state == "error":
        return False, "the engine at this URL is not Basalt"
    if engine_state == "loading":
        return False, "a model is loading"
    if not engine.loaded:
        return False, "no model loaded"
    if not card.is_ready():
        return False, "no model name advertised"
    return True, ""  # ready, or asleep from idle sleep: the next request wakes it in seconds


def preview_body(card: ModelCard, *, worker_name: str) -> dict[str, Any]:
    """The pop body as it would look once the card is ready (for the Model card pane's preview)."""
    forced = {
        **card.fields,
        "reachable": CardField("reachable", True, "preview"),
        "loaded": CardField("loaded", True, "preview"),
    }
    if not card.get("models"):
        forced["models"] = CardField("models", [NO_MODEL_PLACEHOLDER], "preview")
    return build_pop_body(ModelCard(fields=forced, engine_model_id=card.engine_model_id), worker_name=worker_name)


def derive(
    engine: EngineFacts,
    horde: HordeFacts,
    settings: Settings,
    vision_probe: bool | None,
    *,
    engine_state: str = "ready",
    more_samplers: bool | None = None,
) -> Advertisement:
    """Derive the whole advertisement from the current inputs.

    ``engine_state`` is the engine watch's state (it decides readiness, not the card).
    ``more_samplers`` is what :func:`known_more_samplers` resolved; it reaches only the
    capabilities, which the runners read instead of learning the same refusal again.
    """
    threads, context, vision = _model_config(engine, settings)
    overrides = overrides_from_settings(settings)
    configured = []
    if type(threads) is int and 1 <= threads <= 64:
        engine = replace(engine, concurrency=threads)
        configured.append("threads")
    if type(context) is int and context > 0:
        engine = replace(engine, n_ctx=context)
        configured.append("max_context_length")
    if (
        type(vision) in (bool, int)
        or isinstance(vision, str)
        and vision.lower() in ("off", "no", "cpu", "dynamic", "on")
    ):
        enabled = vision if isinstance(vision, bool) else str(vision).lower() not in ("no", "off")
        engine = replace(engine, input_modalities=("text", "image") if enabled else ("text",))
        vision_probe = None
        if overrides.chat_features is not None and enabled:
            overrides.chat_features = (*overrides.chat_features, "vision")
        configured.append("vision")
    card = build_card(engine, horde, overrides, vision_probe)
    for name in configured:
        if name in card.fields:
            card.fields[name] = replace(card.fields[name], source="config")
    ready, reason = readiness(card, engine, engine_state)
    body = (
        build_pop_body(card, worker_name=settings.worker.name)
        if ready
        else preview_body(card, worker_name=settings.worker.name)
    )
    capabilities = Capabilities(
        max_length=int(card.get("max_length") or HORDE_MAX_LENGTH),
        more_samplers=more_samplers,
        engine_keeps_stop=engine_keeps_stop(engine.version),
        vision=bool(card.get("vision")),
        chat_jobs=bool(card.get("chat_jobs")),
        prompt_jobs=bool(card.get("prompt_jobs")),
    )
    return Advertisement(card=card, pop_body=body, capabilities=capabilities, ready=ready, reason=reason)
