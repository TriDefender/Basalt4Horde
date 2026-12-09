"""Basalt's sampler gate and the KoboldAI output flags, ported from the legacy bridge.

Pure dict/string logic so the engine runtime and the tests need no I/O: which optional
samplers a raw request switches on (`more_sampler_keys`), the KoboldAI output formatting
(`apply_output_flags`), the legacy stop-sequence backfill (`backfill_stop`) and the
human-readable notes for samplers Basalt has no equivalent for (`unsupported_sampler_notes`).
"""

from __future__ import annotations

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
