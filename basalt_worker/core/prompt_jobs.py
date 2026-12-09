"""Map a horde prompt job's raw KoboldAI payload onto Basalt's raw endpoint body.

Prompt jobs run 1:1 on POST /api/extra/generate/stream: the prompt continues as sent
(no chat template, no instruct wrap) and the payload's samplers pass through where the
engine has an equivalent. `build_raw_request` returns the request body, the stops the
runner needs for the legacy stop backfill, the human-readable notes about dropped or
clamped parameters and the thinking budget - which rides on the build for the runner
and never enters the request.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from basalt_worker.core.samplers import (
    MORE_SAMPLERS_KEYS,
    RAW_PASSTHROUGH,
    STOP_LIMIT,
    clamp_samplers,
    ensure_narrow_top_k,
    more_sampler_keys,
    unsupported_sampler_notes,
)

_MIN_LENGTH = 16  # the engine refuses shorter generations
_SEED_MAX = 2**31 - 1  # the worker reports the seed it chose on submit


@dataclass
class RawBuild:
    """Everything the prompt-job runner needs from the raw mapping.

    Attributes:
        request: the JSON body for POST /api/extra/generate/stream.
        stops: the requested stop strings, at most four; the runner backfills the single
            stop the engine stripped when the engine version does not trim it itself.
        dropped: one human-readable note per dropped or clamped parameter.
        think_budget: the thinking budget for the runner (0 = thinking off, None = no
            cap); never part of the request.
    """

    request: dict[str, Any]
    stops: list[str]
    dropped: list[str]
    think_budget: int | None


def build_raw_request(
    payload: Mapping[str, Any],
    *,
    prompt: str,
    think_budget: int | None,
    seed: int,
    max_length_cap: int,
    more_samplers: bool | None = None,
    engine_keeps_stop: bool = False,
) -> RawBuild:
    """Map a KoboldAI payload onto the raw request body (pure; never mutates `payload`).

    `prompt` is the already-adapted prompt and always wins over `payload["prompt"]`;
    `seed` is the worker's own choice and must land in 1..2**31 - 1 (ValueError
    otherwise); `max_length` is clamped to 16..`max_length_cap` (80 when unset). The
    A value past the engine's range is clipped to that bound (top_k above 64 becomes 64,
    below 1 becomes 1). Optional samplers that stay on and have no top_k get top_k 64,
    because a missing top_k is 0 to the engine and that combination faults. They are
    popped entirely when the backend runs without --more-samplers.
    """
    if not 1 <= seed <= _SEED_MAX:
        raise ValueError(f"seed must be in 1..{_SEED_MAX}, got {seed}")
    request: dict[str, Any] = {
        "prompt": prompt,
        "max_length": max(_MIN_LENGTH, min(int(payload.get("max_length") or 80), max_length_cap)),
        "seed": seed,  # chosen by the worker, reported on submit
    }
    for name in RAW_PASSTHROUGH:
        value = payload.get(name)
        if value is None or value == "" or value == []:
            continue
        if name == "top_p" and value == 1:
            continue  # exactly 1 is off; a value past 1 is clipped to 1 below
        if name == "rep_pen_range" and value == 0:
            continue  # 0: the engine widens the window itself
        request[name] = value
    stops = [s for s in (payload.get("stop_sequence") or []) if s]
    dropped: list[str] = []
    if stops:
        request["stop_sequence"] = stops[:STOP_LIMIT]  # the backend takes at most four
        if len(stops) > STOP_LIMIT:
            dropped.append(f"stop_sequence cut to its first four of {len(stops)}")
    if engine_keeps_stop:
        request["trim_stop"] = False  # the engine then keeps the stop string in the text
    if more_samplers is False:
        for name in MORE_SAMPLERS_KEYS:
            if request.pop(name, None) is not None:
                dropped.append(f"{name} (the backend has no --more-samplers)")
    dropped.extend(clamp_samplers(request))
    if more_samplers is not False:
        # Kept samplers must sit on the narrow path, or the engine refuses the combination.
        note = ensure_narrow_top_k(request, more_sampler_keys(request))
        if note is not None:
            dropped.append(note)
    dropped.extend(unsupported_sampler_notes(payload))
    return RawBuild(request=request, stops=stops[:STOP_LIMIT], dropped=dropped, think_budget=think_budget)
