"""Per-client snapshot of the served chat template and its turn markers.

The engine's ``/props`` reports the template the served model renders with; three tiny
``apply_template`` renders (a user turn, the same plus an assistant turn, and the same plus
a second user turn) are enough for :func:`~basalt_worker.core.prompt_adapter.rewrite.markers_from_renders`
to derive the model's user/assistant markers. The result is cached per client so a job
never pays for the probe again, and a probe that fails is cached too (``markers=None``) so
it is not retried on every job.

One snapshot is stored per ``BasaltClient`` instance (``WeakKeyDictionary``), never as a
module-level singleton: two clients bound to different engines must not share a template.
Nothing here logs the template source or the probe prompts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

from basalt_worker.adapters.basalt_client import BasaltClient
from basalt_worker.core.prompt_adapter.rewrite import (
    PROBE_ASST,
    PROBE_USER,
    PROBE_USER2,
    ModelMarkers,
    markers_from_renders,
)

__all__ = ["TemplateSnapshot", "current", "invalidate", "refresh"]

#: The probe renders always disable thinking, so the markers describe plain turns.
_THINKING_OFF: Mapping[str, Any] = {"enable_thinking": False}

_snapshots: WeakKeyDictionary[BasaltClient, TemplateSnapshot] = WeakKeyDictionary()


@dataclass(frozen=True)
class TemplateSnapshot:
    """The served model's template facts and the markers derived from it (if any)."""

    model_alias: str
    chat_template: str
    caps: Mapping[str, Any]
    markers: ModelMarkers | None


def current(client: BasaltClient) -> TemplateSnapshot | None:
    """The snapshot stored for ``client``, or ``None`` when it has none."""
    return _snapshots.get(client)


def invalidate(client: BasaltClient) -> None:
    """Drop the snapshot stored for ``client`` (the next ``refresh`` probes again)."""
    _snapshots.pop(client, None)


async def _probe(client: BasaltClient) -> ModelMarkers | None:
    """Render the three probe conversations and derive the markers from their text."""
    user_only = await client.apply_template(
        [{"role": "user", "content": PROBE_USER}],
        chat_template_kwargs=_THINKING_OFF,
    )
    user_then_asst = await client.apply_template(
        [
            {"role": "user", "content": PROBE_USER},
            {"role": "assistant", "content": PROBE_ASST},
        ],
        chat_template_kwargs=_THINKING_OFF,
    )
    user_asst_user = await client.apply_template(
        [
            {"role": "user", "content": PROBE_USER},
            {"role": "assistant", "content": PROBE_ASST},
            {"role": "user", "content": PROBE_USER2},
        ],
        chat_template_kwargs=_THINKING_OFF,
    )
    return markers_from_renders(user_only, user_then_asst, user_asst_user)


def _text(value: Any) -> str | None:
    """The value when it is a non-empty string, else ``None``."""
    return value if isinstance(value, str) and value else None


async def refresh(client: BasaltClient) -> TemplateSnapshot | None:
    """Read ``/props`` and cache a fresh snapshot; never raises.

    A failing ``/props`` keeps the previously stored snapshot (or returns ``None``). A
    missing alias/template invalidates the client and returns ``None``. The same alias and
    template as the stored snapshot return it without re-probing. Otherwise the three
    renders are probed; a failed probe still stores the snapshot with ``markers=None`` so
    the next job does not repeat it.
    """
    try:
        props = await client.props()
    except Exception:
        return _snapshots.get(client)
    if not isinstance(props, Mapping):
        invalidate(client)
        return None
    model_alias = _text(props.get("model_alias"))
    chat_template = _text(props.get("chat_template"))
    if model_alias is None or chat_template is None:
        invalidate(client)
        return None
    cached = _snapshots.get(client)
    if cached is not None and cached.model_alias == model_alias and cached.chat_template == chat_template:
        return cached
    raw_caps = props.get("chat_template_caps")
    caps: Mapping[str, Any] = dict(raw_caps) if isinstance(raw_caps, Mapping) else {}
    markers: ModelMarkers | None
    try:
        markers = await _probe(client)
    except Exception:
        markers = None  # props worked, the probe did not: cache the failure
    snapshot = TemplateSnapshot(
        model_alias=model_alias,
        chat_template=chat_template,
        caps=caps,
        markers=markers,
    )
    _snapshots[client] = snapshot
    return snapshot
