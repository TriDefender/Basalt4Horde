"""The model card: everything the bridge advertises about itself on every AI-Horde pop.

Each advertised value carries its provenance (engine | probe | horde | user | default) so the
Model card pane can show where it came from. Every chat capability is gated on what the engine
was actually observed to support, because the horde routes strictly by these declarations and a
wrong declaration turns into faults and lost kudos (plan §3.2, decision D6).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

KNOWN_CHAT_FEATURES: frozenset[str] = frozenset(
    {
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "vision",
        "tools",
        "json_object",
        "json_schema",
        "tools_with_response_format",
        "reasoning_effort",
        "tool_choice_enforced",
        "single_tool_call_enforced",
        "structured_output_enforced",
        "prompt_overflow_refused",
    }
)
BRIDGE_BACKED_FEATURES: frozenset[str] = frozenset(
    {
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "reasoning_effort",
        "tool_choice_enforced",
        "structured_output_enforced",
    }
)
GRAMMAR_GATED_FEATURES: frozenset[str] = frozenset(
    {"tools", "json_object", "json_schema", "tools_with_response_format"}
)

HORDE_MIN_LENGTH = 16
HORDE_MAX_LENGTH = 16384
HORDE_MAX_THREADS = 50
HORDE_MIN_CONTEXT = 80
HORDE_MAX_CONTEXT = 1_048_576
CONTEXT_HEADROOM = 256
UNKNOWN_N_CTX = 8192
AUTO_LENGTH_CAP = 16384
ADVERTISED_CONTEXT_CAP = 262_144

DEFAULT_IMAGE_TRANSPORTS: tuple[str, ...] = ("url", "base64", "messages_url")

_NOTE_MODEL_LISTED = "listed in the horde's model reference"
_NOTE_MODEL_UNKNOWN = "unknown to the horde: uptime kudos x0.5, priced as a 2.7B model"
_NOTE_CONTEXT_UNKNOWN = "engine reports no context; using 8192"
_NOTE_THREADS_UNKNOWN = "engine reports no slot count; using 1"
_NOTE_NOT_BASALT = "engine is not Basalt"
_NOTE_FIT_MAX_TOKENS = "engine clamps instead of refusing (fit-max-tokens)"

_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass
class EngineFacts:
    """Observed engine state the card derives from; refreshed by the adapters layer every 2 s."""

    reachable: bool = False
    is_basalt: bool = False
    model_id: str | None = None  # the id Basalt reports in /v1/models
    model_ids: tuple[str, ...] = ()
    n_ctx: int | None = None
    input_modalities: tuple[str, ...] = ("text",)
    loaded: bool = False
    loading: bool = False
    load_percent: float | None = None
    concurrency: int | None = None  # engine's reported serving slots
    vision_enabled: bool | None = None
    constrained_decoding: bool | None = None  # None = unknown; False = grammar off
    asleep: bool = False
    external_sleep: bool = False  # asleep after an explicit POST /sleep: inference answers 503 until /wake
    managed: bool = False
    more_samplers: bool | None = None
    fit_max_tokens: bool | None = None  # None = unknown (assume off)
    version: str | None = None


@dataclass
class HordeFacts:
    """What the horde knows about this worker and its model reference; refreshed every 5 min."""

    known_models: frozenset[str] = frozenset()
    owner_trusted: bool | None = None
    worker_maintenance: bool | None = None
    worker_paused: bool | None = None
    worker_flagged: bool | None = None


@dataclass
class CardOverrides:
    """User overrides; a field left None (or a tuple left None) means "derive automatically"."""

    model_name: str | None = None
    max_length: int | None = None
    max_context_length: int | None = None
    threads: int | None = None
    nsfw: bool = False
    require_upfront_kudos: bool = False
    prompt_jobs: bool = True
    chat_jobs: bool = True
    chat_features: tuple[str, ...] | None = None
    image_transports: tuple[str, ...] | None = None
    tools_max_temperature: float | None = None
    priority_usernames: tuple[str, ...] = ()
    vision: str = "auto"  # auto | on | off
    prompt_overflow_refused: str = "auto"  # auto | on | off


@dataclass(frozen=True)
class CardField:
    """One advertised value with its provenance, shown as field/value/source/note in the UI."""

    name: str
    value: Any
    source: str  # engine | probe | horde | user | default
    note: str = ""


@dataclass
class ModelCard:
    """The derived advertisement: one CardField per advertised value plus the engine-facing id."""

    fields: dict[str, CardField]
    engine_model_id: str | None = None  # what the bridge sends Basalt as "model"

    def get(self, name: str, default: Any = None) -> Any:
        """The value of a card field by name, or default when the field is absent."""
        found = self.fields.get(name)
        return found.value if found is not None else default

    def features(self) -> tuple[str, ...]:
        """The advertised chat features in sorted order; empty when chat jobs are off."""
        chat = self.fields.get("chat_features")
        return tuple(chat.value) if chat is not None else ()

    def is_ready(self) -> bool:
        """True when the worker may pop: engine reachable, a model loaded and a name advertised."""
        models = self.fields.get("models")
        reachable = self.fields.get("reachable")
        loaded = self.fields.get("loaded")
        if models is None or reachable is None or loaded is None:
            return False
        return bool(reachable.value and loaded.value and models.value)


def build_card(
    engine: EngineFacts, horde: HordeFacts, overrides: CardOverrides, vision_probe: bool | None = None
) -> ModelCard:
    """Derive the card from engine facts, horde facts and user overrides.

    Overrides may lower declarations but never add a chat capability the engine facts
    contradict: the engine gates are applied to user-chosen feature sets too.
    """
    fields: dict[str, CardField] = {}

    name = overrides.model_name or engine.model_id
    models_source = "user" if overrides.model_name else "engine"
    fields["models"] = CardField(
        "models", [name] if name else [], models_source, note=_models_note(name, engine.model_id, horde.known_models)
    )
    fields["reachable"] = CardField("reachable", engine.reachable, "engine")
    fields["loaded"] = CardField("loaded", engine.loaded, "engine")

    if overrides.max_context_length is not None:
        raw_context, context_source, context_note = overrides.max_context_length, "user", ""
    elif engine.n_ctx is not None:
        raw_context, context_source, context_note = engine.n_ctx - CONTEXT_HEADROOM, "engine", ""
    else:
        raw_context, context_source, context_note = UNKNOWN_N_CTX, "engine", _NOTE_CONTEXT_UNKNOWN
    context = _clamp(raw_context, HORDE_MIN_CONTEXT, ADVERTISED_CONTEXT_CAP)
    fields["max_context_length"] = CardField("max_context_length", context, context_source, note=context_note)

    if overrides.max_length is not None:
        raw_length, length_source = overrides.max_length, "user"
    else:
        raw_length, length_source = min(AUTO_LENGTH_CAP, context // 2), "default"
    length = _clamp(raw_length, HORDE_MIN_LENGTH, HORDE_MAX_LENGTH)
    fields["max_length"] = CardField("max_length", length, length_source)

    if overrides.threads:
        raw_threads, threads_source, threads_note = overrides.threads, "user", ""
    else:
        raw_threads, threads_source = engine.concurrency or 1, "engine"
        threads_note = "" if engine.concurrency else _NOTE_THREADS_UNKNOWN
    fields["threads"] = CardField(
        "threads", _clamp(raw_threads, 1, HORDE_MAX_THREADS), threads_source, note=threads_note
    )

    fields["prompt_jobs"] = CardField("prompt_jobs", overrides.prompt_jobs, "user")

    chat_enabled = overrides.chat_jobs and engine.is_basalt
    chat_source = "user" if not overrides.chat_jobs else "engine"
    chat_note = _NOTE_NOT_BASALT if overrides.chat_jobs and not engine.is_basalt else ""
    fields["chat_jobs"] = CardField("chat_jobs", chat_enabled, chat_source, note=chat_note)

    fields["nsfw"] = CardField("nsfw", overrides.nsfw, "user")
    fields["require_upfront_kudos"] = CardField("require_upfront_kudos", overrides.require_upfront_kudos, "user")
    fields["priority_usernames"] = CardField("priority_usernames", list(overrides.priority_usernames), "user")

    if chat_enabled:
        if name:
            fields["model_id"] = CardField("model_id", name, models_source)
        features, feature_sources, feature_note = _chat_feature_set(engine, overrides, vision_probe)
        feature_set_source = "user" if isinstance(overrides.chat_features, tuple) else "engine"
        fields["chat_features"] = CardField("chat_features", features, feature_set_source, note=feature_note)
        for feature in features:
            fields[feature] = CardField(feature, True, feature_sources[feature])
        limits: dict[str, Any] = {"max_context_length": context, "max_length": length}
        if overrides.tools_max_temperature is not None:
            limits["tools_max_temperature"] = overrides.tools_max_temperature
        fields["chat_limits"] = CardField("chat_limits", limits, "default")
        if "vision" in features:
            given = overrides.image_transports is not None
            value = tuple(overrides.image_transports) if given else DEFAULT_IMAGE_TRANSPORTS
            fields["image_transports"] = CardField("image_transports", value, "user" if given else "default")

    return ModelCard(fields=fields, engine_model_id=engine.model_id)


def suggest_model_names(engine_id: str | None, known_models: Iterable[str], limit: int = 5) -> list[str]:
    """Known horde model names closest to the engine id, best first.

    Names are scored by the summed length of shared lower-case alphanumeric tokens, plus a
    bonus when one normalised name contains the other; ties prefer the shorter name. A horde
    reference name close to the engine's own id is the easiest honest fix for the unknown-name
    kudos penalty.
    """
    if not engine_id or limit <= 0:
        return []
    engine_tokens = frozenset(_tokens(engine_id))
    engine_norm = "".join(_tokens(engine_id))
    scored: list[tuple[int, int, str]] = []
    for model in known_models:
        tokens = _tokens(model)
        score = sum(len(token) for token in tokens if token in engine_tokens)
        model_norm = "".join(tokens)
        if engine_norm and model_norm and (engine_norm in model_norm or model_norm in engine_norm):
            score += 3
        if score > 0:
            scored.append((-score, len(model), model))
    scored.sort()
    return [model for _, _, model in scored[:limit]]


def _clamp(value: int, low: int, high: int) -> int:
    """Value forced into [low, high]; free-form numbers must fit the horde's validated ranges."""
    return max(low, min(high, value))


def _tokens(name: str) -> list[str]:
    """Lower-case alphanumeric runs of a name; punctuation and case never block a match."""
    return _TOKEN_RE.findall(name.lower())


def _models_note(name: str | None, engine_id: str | None, known_models: frozenset[str]) -> str:
    """The routing note for the advertised name: horde-known, horde-unknown, or nothing to say."""
    if not name:
        return ""
    if name in known_models:
        return _NOTE_MODEL_LISTED
    if not known_models:
        return ""
    suggestions = suggest_model_names(engine_id, known_models)
    if suggestions:
        return f"{_NOTE_MODEL_UNKNOWN}; suggestions: {', '.join(suggestions)}"
    return _NOTE_MODEL_UNKNOWN


def _chat_feature_set(
    engine: EngineFacts, overrides: CardOverrides, vision_probe: bool | None
) -> tuple[tuple[str, ...], dict[str, str], str]:
    """Resolve the advertised chat features after the engine gates.

    Returns the sorted feature tuple, the provenance of each retained feature and a note for
    the case where the user asked for prompt_overflow_refused but the engine clamps instead.
    """
    auto = not isinstance(overrides.chat_features, tuple)
    candidates = (
        set(overrides.chat_features)
        if not auto
        else BRIDGE_BACKED_FEATURES | GRAMMAR_GATED_FEATURES | {"vision", "prompt_overflow_refused"}
    )
    sources: dict[str, str] = {}
    features: list[str] = []
    note = ""
    for feature in sorted(candidates):
        if feature not in KNOWN_CHAT_FEATURES:
            continue
        if feature == "vision":
            if "image" not in engine.input_modalities or vision_probe is False or overrides.vision == "off":
                continue
            sources[feature] = ("probe" if vision_probe is True else "engine") if auto else "user"
        elif feature in GRAMMAR_GATED_FEATURES:
            if engine.constrained_decoding is False:
                continue
            sources[feature] = "engine" if auto else "user"
        elif feature == "prompt_overflow_refused":
            if overrides.prompt_overflow_refused == "off":
                continue
            if engine.fit_max_tokens is True:
                note = _NOTE_FIT_MAX_TOKENS if overrides.prompt_overflow_refused == "on" else note
                continue
            sources[feature] = "default" if auto else "user"
        else:
            sources[feature] = "default" if auto else "user"
        features.append(feature)
    return tuple(features), sources, note
