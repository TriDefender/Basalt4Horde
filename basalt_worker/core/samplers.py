"""Basalt's sampler gate and the KoboldAI output flags, ported from the legacy bridge.

Pure dict/string logic so the engine runtime and the tests need no I/O: which optional
samplers a raw request switches on (`more_sampler_keys`), the KoboldAI output formatting
(`apply_output_flags`), the legacy stop-sequence backfill (`backfill_stop`) and the
human-readable notes for samplers Basalt has no equivalent for (`unsupported_sampler_notes`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

# Params that pass through 1:1 onto POST /api/extra/generate/stream (Basalt implements them
# at the GPU sampler level); everything else a payload may carry is dropped or mapped.
RAW_PASSTHROUGH: tuple[str, ...] = (
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "tfs",
    "typical",
    "top_a",
    "xtc_threshold",
    "xtc_probability",
    "dynatemp_min",
    "dynatemp_max",
    "dynatemp_exponent",
    "dynatemp_range",
    "smoothing_factor",
    "smoothing_curve",
    "rep_pen",
    "rep_pen_range",
)

# The engine's optional samplers. Hard boundary (request_parse): each needs the server
# started with --more-samplers on AND top_k 1..64; they run on the top_k survivors.
MORE_SAMPLERS_KEYS: tuple[str, ...] = (
    "tfs",
    "typical",
    "top_a",
    "xtc_probability",
    "xtc_threshold",
    "dynatemp_min",
    "dynatemp_max",
    "dynatemp_exponent",
    "dynatemp_range",
    "smoothing_factor",
    "smoothing_curve",
)

BASEALT_SAMPLER_ORDER: list[int] = [6, 0, 1, 3, 4, 2, 5]  # Basalt's fixed chain
KOBOLDAI_STOCK_ORDER: list[int] = [6, 0, 1, 2, 3, 4, 5]  # what stock clients send

RMSPCH_CHARS = "#/@%}{+=~|\\^<>"
TRIMINC_ENDINGS = (".", "!", "?", "…", "。", "！", "？", "\u201d", "\u2019", ")")
TOP_K_NARROW = 64
STOP_LIMIT = 4
PENALTY_WINDOW_MAX = 4096  # the engine's penalty window; a wider one is a 400
#: Stand-in for a bound the engine states as exclusive (``0 < top_p``, ``rep_pen > 0``).
EXCLUSIVE_FLOOR = 1e-6


def is_number(value: Any) -> bool:
    """True for a real int/float. JSON booleans are ints in Python but must never count as
    sampler numbers, so they are excluded explicitly."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def more_sampler_keys(req: Mapping[str, Any]) -> list[str]:
    """The optional samplers a request switches ON, in MORE_SAMPLERS_KEYS gate order.

    Mirrors the engine's request_parse tests: `tfs`/`typical` count only strictly between
    0 and 1; `top_a`/`xtc_probability` above 0; dynatemp when min and max are numbers that
    differ or a range above 0; smoothing above 0. A value at the "off" boundary passes
    without the flag, and `xtc_threshold` alone never opens the gate.
    """
    on: list[str] = []
    if is_number(req.get("tfs")) and 0 < req["tfs"] < 1:
        on.append("tfs")
    if is_number(req.get("typical")) and 0 < req["typical"] < 1:
        on.append("typical")
    if is_number(req.get("top_a")) and req["top_a"] > 0:
        on.append("top_a")
    if is_number(req.get("xtc_probability")) and req["xtc_probability"] > 0:
        on.append("xtc_probability")
    lo, hi = req.get("dynatemp_min"), req.get("dynatemp_max")
    if (is_number(lo) and is_number(hi) and lo != hi) or (
        is_number(req.get("dynatemp_range")) and req["dynatemp_range"] > 0
    ):
        on.append("dynatemp")
    if is_number(req.get("smoothing_factor")) and req["smoothing_factor"] > 0:
        on.append("smoothing")
    return on


def fmt_rmblln(text: str) -> str:
    """frmtrmblln: collapse 2+ consecutive newlines into one."""
    return re.sub(r"\n{2,}", "\n", text)


def fmt_rmspch(text: str) -> str:
    """frmtrmspch: remove the RMSPCH_CHARS punctuation set from the output."""
    return "".join(c for c in text if c not in RMSPCH_CHARS)


def fmt_triminc(text: str) -> str:
    """frmttriminc: drop a trailing incomplete sentence (KAI "trim incomplete").

    Keeps everything up to the last sentence-ending character; text without any ending
    at all trims to "" (the legacy behaviour).
    """
    cut = max(text.rfind(e) for e in TRIMINC_ENDINGS)
    if cut < len(text) - 1:
        return text[: cut + 1]
    return text


def apply_output_flags(text: str, payload: Mapping[str, Any]) -> str:
    """Apply the horde payload's output flags in the KoboldAI United order: singleline,
    then frmtrmblln, frmtrmspch and frmttriminc."""
    if payload.get("singleline"):
        text = text.split("\n", 1)[0]
    if payload.get("frmtrmblln"):
        text = fmt_rmblln(text)
    if payload.get("frmtrmspch"):
        text = fmt_rmspch(text)
    if payload.get("frmttriminc"):
        text = fmt_triminc(text)
    return text


def backfill_stop(text: str, stops: Sequence[str], finish_reason: str) -> str:
    """KoboldAI semantics: the returned text WILL contain its stop sequence.

    Basalt strips the stop string from the stream, so when the generation finished on a
    stop and exactly ONE stop was requested, append it; anything else returns the text
    unchanged (with several stops there is no way to know which one matched).
    """
    if finish_reason == "stop" and len(stops) == 1:
        return text + stops[0]
    return text


def _finite(value: Any) -> bool:
    """A real number the engine will accept as finite (booleans are not numbers)."""
    return is_number(value) and math.isfinite(float(value))


def _whole(value: Any) -> bool:
    """A finite number the engine will read as an integer."""
    return _finite(value) and float(value).is_integer()


def _drop(request: dict[str, Any], key: str, why: str, notes: list[str]) -> None:
    """Remove one field the engine would refuse, and say so."""
    if key not in request:
        return
    notes.append(f"{key}={request.pop(key)} ({why})")


#: Closed ranges the engine accepts. ``None`` means that side is open.
_CLOSED_RANGES: dict[str, tuple[float | None, float | None]] = {
    "temperature": (0, None),
    "min_p": (0, 1),
    "tfs": (0, 1),
    "typical": (0, 1),
    "top_a": (0, 1),
    "xtc_probability": (0, 1),
    "xtc_threshold": (0, 0.5),
    "dynatemp_min": (0, None),
    "dynatemp_max": (0, None),
    "dynatemp_exponent": (0, None),
    "smoothing_factor": (0, None),
}
#: ``low < value`` and, when a high is given, ``value <= high``.
_EXCLUSIVE_MIN: dict[str, tuple[float, float | None]] = {
    "top_p": (0.0, 1.0),
    "rep_pen": (0.0, None),
    "repetition_penalty": (0.0, None),
}
#: Integer windows. A non-integer is rounded, then clipped.
_INTEGER_RANGES: dict[str, tuple[int, int]] = {
    "penalty_last_n": (0, PENALTY_WINDOW_MAX),
    "rep_pen_range": (0, PENALTY_WINDOW_MAX),
}


def _clip(value: float, low: float | None, high: float | None, *, exclusive_low: bool = False) -> float:
    """The value pulled onto ``[low, high]``. An exclusive low becomes :data:`EXCLUSIVE_FLOOR` above it."""
    if exclusive_low and low is not None and value <= low:
        value = low + EXCLUSIVE_FLOOR
    elif low is not None and value < low:
        value = low
    if high is not None and value > high:
        value = high
    return value


def clamp_samplers(request: dict[str, Any]) -> list[str]:
    """Pull every out-of-range sampler onto the bound the engine accepts.

    Above the ceiling becomes the ceiling, below the floor becomes the floor — the same
    rule as ``top_k`` (greater than 64 is 64, less than 1 is 1). A value that is not a
    number cannot be clipped, so it is removed. ``dynatemp_min`` above ``dynatemp_max``
    is clipped down to ``dynatemp_max``.
    """
    notes: list[str] = []
    if "top_k" in request:
        if not _whole(request["top_k"]):
            _drop(request, "top_k", "engine accepts an integer", notes)
        else:
            original = request["top_k"]
            clipped = _clip(float(original), 1, TOP_K_NARROW)
            request["top_k"] = int(clipped)
            if int(clipped) != int(original):
                notes.append(f"top_k={original} clamped to {int(clipped)}")
    for key, (low, high) in _CLOSED_RANGES.items():
        if key not in request:
            continue
        if not _finite(request[key]):
            _drop(request, key, "engine accepts a number", notes)
            continue
        original = request[key]
        clipped = _clip(float(original), low, high)
        if clipped != float(original):
            request[key] = clipped
            notes.append(f"{key}={original} clamped to {clipped}")
    for key, (low, high) in _EXCLUSIVE_MIN.items():
        if key not in request:
            continue
        if not _finite(request[key]):
            _drop(request, key, "engine accepts a number", notes)
            continue
        original = request[key]
        clipped = _clip(float(original), low, high, exclusive_low=True)
        if clipped != float(original):
            request[key] = clipped
            notes.append(f"{key}={original} clamped to {clipped}")
    for key, (low, high) in _INTEGER_RANGES.items():
        if key not in request:
            continue
        if not _finite(request[key]):
            _drop(request, key, "engine accepts an integer", notes)
            continue
        original = request[key]
        clipped = int(_clip(round(float(original)), low, high))
        request[key] = clipped
        if not _whole(original) or int(original) != clipped:
            notes.append(f"{key}={original} clamped to {clipped}")
    for key in ("presence_penalty", "frequency_penalty", "smoothing_curve", "dynatemp_range"):
        if key in request and not _finite(request[key]):
            _drop(request, key, "engine accepts a number", notes)
    lo, hi = request.get("dynatemp_min"), request.get("dynatemp_max")
    if _finite(lo) and _finite(hi) and float(lo) > float(hi):
        request["dynatemp_min"] = float(hi)
        notes.append(f"dynatemp_min={lo} clamped to {float(hi)} (min must not exceed max)")
    return notes


def ensure_narrow_top_k(request: dict[str, Any], names: Sequence[str]) -> str | None:
    """Put ``top_k`` on 1..64 when a more-sampler is on, or None when nothing needs it.

    The engine defaults a missing ``top_k`` to 0 (the whole vocabulary) and then refuses
    the list filters, dynatemp and smoothing. Setting 64 keeps the sampler the horde asked
    for instead of faulting the job.
    """
    if not names:
        return None
    top_k = request.get("top_k")
    if _whole(top_k) and 1 <= int(top_k) <= TOP_K_NARROW:
        request["top_k"] = int(top_k)
        return None
    shown = "absent" if top_k is None else top_k
    request["top_k"] = TOP_K_NARROW
    return f"top_k={shown} clamped to {TOP_K_NARROW} (the {', '.join(names)} need top_k 1..{TOP_K_NARROW})"


def unsupported_sampler_notes(payload: Mapping[str, Any]) -> list[str]:
    """Human-readable notes for samplers Basalt has no equivalent for, in the legacy
    style: `mirostat` above 0 (refused by the engine), `rep_pen_slope` at any number
    other than KoboldAI's 0.0/1.0 defaults (ignored by the engine), and a custom
    `sampler_order` (the engine accepts only the stock and Basalt orders)."""
    notes: list[str] = []
    mirostat = payload.get("mirostat")
    if is_number(mirostat) and mirostat > 0:
        notes.append(f"mirostat={mirostat}")
    slope = payload.get("rep_pen_slope")
    if is_number(slope) and slope not in (0.0, 1.0):
        notes.append(f"rep_pen_slope={slope}")
    order = payload.get("sampler_order")
    if isinstance(order, list) and order and order not in (BASEALT_SAMPLER_ORDER, KOBOLDAI_STOCK_ORDER):
        notes.append(f"sampler_order={order}")
    return notes
