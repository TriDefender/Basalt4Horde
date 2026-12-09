"""What a Horde prompt job needs to run on the served model's own chat template.

The served model's format is not guessed from its name: three ``/apply-template`` probe renders
give its turn markers (:func:`markers_from_renders`). A job's prompt is taken apart only when it
really is an instruct format - a marker quoted inside a long roleplay is not one
(:func:`classify_incoming`) - and its parsed turns become the probe's messages
(:func:`messages_for_template`). Thinking is controlled by chat-template kwargs
(:func:`thinking_kwargs`), the client's stop strings are translated onto the model's markers
(:func:`engine_stops`), and model markers that leak into the kept continuation are written back as
the client's own (:func:`rewrite_continuation`). The worker never runs Jinja and never renders the
transcript in a local target format.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .adapter import AdapterTable, detect, parse

#: The probe sentences the template renders: unusual enough that a template cannot produce them
#: by accident, so each one locates exactly one place in a render.
PROBE_USER = "⟦BASALT_PROBE_USER⟧"
PROBE_ASST = "⟦BASALT_PROBE_ASST⟧"
PROBE_USER2 = "⟦BASALT_PROBE_USER2⟧"

#: A last assistant turn longer than this (or holding a blank line) is a plain text that merely
#: quotes a marker, not a prefill - the same bar adapt() uses.
_MAX_PREFILL = 2000

__all__ = [
    "PROBE_ASST",
    "PROBE_USER",
    "PROBE_USER2",
    "Incoming",
    "ModelMarkers",
    "classify_incoming",
    "engine_stops",
    "markers_from_renders",
    "messages_for_template",
    "rewrite_continuation",
    "thinking_kwargs",
]


@dataclass(frozen=True)
class ModelMarkers:
    """The served template's turn markers, as derived from its probe renders.

    ``user_end`` and ``assistant_end`` may be empty for a format without closing markers;
    ``user_start`` and ``assistant_start`` must not be (a template without them cannot be used).
    """

    user_start: str
    user_end: str
    assistant_start: str
    assistant_end: str


@dataclass(frozen=True)
class Incoming:
    """A prompt job's prompt, read: either a recognized instruct format with its parsed turns,
    or a passthrough with the reason it was not taken apart."""

    action: str  # "adapt" or "passthrough"
    source_name: str | None
    turns: tuple[tuple[str, str], ...]
    reason: str


def classify_incoming(prompt: str, candidates: Sequence[AdapterTable]) -> Incoming:
    """Read ``prompt`` with the adapter tables: ``adapt`` when it really is an instruct format,
    ``passthrough`` otherwise.

    The confidence bar is adapt()'s: a detected table alone is not enough. The prompt must parse
    into turns, the last turn must be an assistant prefill, and that prefill must be short and
    single-paragraph - so a roleplay that merely quotes a marker stays a roleplay.
    """
    source = detect(prompt, candidates)
    if source is None:
        return Incoming("passthrough", None, (), "no adapter table matched")
    turns, ok = parse(prompt, source)
    if not ok:
        return Incoming("passthrough", source.name, (), "the turns could not be parsed")
    if not turns:
        return Incoming("passthrough", source.name, (), "the prompt has no turns")
    if turns[-1][0] != "assistant":
        return Incoming("passthrough", source.name, (), "the last turn is not an assistant prefill")
    prefill = turns[-1][1]
    if "\n\n" in prefill:
        return Incoming("passthrough", source.name, (), "the assistant prefill contains a blank line")
    if len(prefill) > _MAX_PREFILL:
        return Incoming(
            "passthrough", source.name, (), f"the assistant prefill is longer than {_MAX_PREFILL} characters"
        )
    return Incoming("adapt", source.name, tuple(turns), "the prompt ends in a short assistant prefill")


def messages_for_template(turns: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    """The parsed turns as ``/apply-template`` messages, in order.

    No message is added: the template call opens the generation turn itself. A trailing assistant
    turn is the prefill and keeps its text (which may be empty when the prompt ends at its header).
    """
    return [{"role": role, "content": text} for role, text in turns]


def thinking_kwargs(budget: int | None, payload: Mapping[str, Any]) -> dict[str, Any]:
    """The ``chat_template_kwargs`` for ``/apply-template``.

    A zero budget (thinking off) and a request that names ``none`` both switch thinking off in the
    template. Any other named effort passes through as the template's own level. Otherwise the
    template is called without a thinking kwarg. The numeric budget never enters the kwargs; the
    runner still caps generation itself.
    """
    effort = payload.get("reasoning_effort")
    named = effort.strip() if isinstance(effort, str) else ""
    if budget == 0 or named.lower() == "none":
        return {"enable_thinking": False}
    if named:
        return {"reasoning_effort": named}
    return {}


def _probe_index(render: str, probe: str) -> int | None:
    """Where ``probe`` sits in ``render``, or ``None`` when it is missing or repeated (an
    ambiguous split)."""
    first = render.find(probe)
    if first < 0 or render.find(probe, first + len(probe)) >= 0:
        return None
    return first


def markers_from_renders(user_only: str, user_then_asst: str, user_asst_user: str) -> ModelMarkers | None:
    """The served template's markers, read off three probe renders made with thinking off.

    ``user_only`` is a single user probe and ends at the generation-time assistant opening;
    ``user_then_asst`` adds an assistant probe, so the span between the two probes is
    ``user_end + assistant_start`` and the text after the assistant probe is
    ``assistant_end`` plus, when the template adds it, the generation opening;
    ``user_asst_user`` adds a second user probe, so the span between the assistant probe and it is
    ``assistant_end + user_start``. ``None`` when a probe is missing or the spans cannot be split
    into markers unambiguously (or a required marker would be empty). Pure: no I/O, no model-name
    guessing.
    """
    user_at = _probe_index(user_only, PROBE_USER)
    user1_at = _probe_index(user_then_asst, PROBE_USER)
    asst1_at = _probe_index(user_then_asst, PROBE_ASST)
    user2_at = _probe_index(user_asst_user, PROBE_USER)
    asst2_at = _probe_index(user_asst_user, PROBE_ASST)
    user3_at = _probe_index(user_asst_user, PROBE_USER2)
    if None in (user_at, user1_at, asst1_at, user2_at, asst2_at, user3_at):
        return None
    if not user1_at < asst1_at or not user2_at < asst2_at < user3_at:
        return None
    user_start = user_only[:user_at]
    if not user_start:
        return None
    between_asst_user = user_asst_user[asst2_at + len(PROBE_ASST) : user3_at]
    if not between_asst_user.endswith(user_start):
        return None
    assistant_end = between_asst_user[: -len(user_start)]
    after_asst = user_then_asst[asst1_at + len(PROBE_ASST) :]
    if not after_asst.startswith(assistant_end):
        return None
    assistant_start = after_asst[len(assistant_end) :]
    if not assistant_start:
        return None
    between_user_asst = user_then_asst[user1_at + len(PROBE_USER) : asst1_at]
    if not between_user_asst.endswith(assistant_start):
        return None
    user_end = between_user_asst[: -len(assistant_start)]
    return ModelMarkers(
        user_start=user_start,
        user_end=user_end,
        assistant_start=assistant_start,
        assistant_end=assistant_end,
    )


def engine_stops(
    client_stops: Sequence[str],
    source: AdapterTable,
    markers: ModelMarkers,
) -> tuple[list[str], dict[str, str]]:
    """The stop strings to send the engine, and how to backfill them into the client's own.

    A client stop that names one of the source format's role markers (with or without the marker's
    trailing whitespace) is translated onto the model's corresponding marker; other stops are kept
    as sent. The model's ``user_start`` is always added as a final stop so a new user turn is cut -
    that added stop is not in the backfill map unless the client actually sent it. Empties are
    dropped and order is preserved. ``backfill_map`` maps a translated engine stop back to the
    exact stop string the client sent.
    """
    translation: dict[str, str] = {}
    for client, model in (
        (source.user_start, markers.user_start),
        (source.user_end, markers.user_end),
        (source.assistant_start, markers.assistant_start),
        (source.assistant_end, markers.assistant_end),
    ):
        if not client:
            continue
        for key in (client, client.strip()):
            if key:
                translation.setdefault(key, model)
    stops: list[str] = []
    seen: set[str] = set()
    backfill: dict[str, str] = {}
    for stop in client_stops:
        if stop in translation:
            engine_stop, translated = translation[stop], True
        elif stop.strip() in translation:
            engine_stop, translated = translation[stop.strip()], True
        else:
            engine_stop, translated = stop, False
        if not engine_stop or engine_stop in seen:  # a marker the model does not have is dropped
            continue
        seen.add(engine_stop)
        stops.append(engine_stop)
        if translated:
            backfill.setdefault(engine_stop, stop)
    if markers.user_start and markers.user_start not in seen:
        stops.append(markers.user_start)
    return stops, backfill


def rewrite_continuation(text: str, source: AdapterTable, markers: ModelMarkers) -> str:
    """The model's continuation with leaked model markers replaced by the client's markers.

    Only whole markers are replaced, longest first (so a marker that is a prefix of a longer one
    never eats it). A marker the source format does not have is left as the model wrote it - the
    client's format is never completed with headers it did not send. The text is not wrapped, no
    role header is added, and everything else (think-block text included) is kept as it is.
    """
    pairs = (
        (markers.user_start, source.user_start),
        (markers.assistant_start, source.assistant_start),
        (markers.assistant_end, source.assistant_end),
        (markers.user_end, source.user_end),
    )
    replacements: dict[str, str] = {}
    for model, client in pairs:
        if model and client:
            replacements.setdefault(model, client)
    if not replacements:
        return text
    pattern = "|".join(re.escape(marker) for marker in sorted(replacements, key=len, reverse=True))
    return re.sub(pattern, lambda match: replacements[match.group(0)], text)
