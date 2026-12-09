"""Pill levels for the runtime's state vocabularies, in one table.

The shell's header pills and the panes read the same mapping, so a state is never one
colour in the header and another in a pane. The levels are those of
:class:`basalt_worker.tui.widgets.Pill`; a state outside the table is neutral.
"""

from __future__ import annotations

__all__ = ["ENGINE_PILL_LEVELS", "WORKER_PILL_LEVELS", "engine_pill_level", "worker_pill_level"]

#: Pill level per worker state (:data:`basalt_worker.engine.ports.WORKER_STATES`).
WORKER_PILL_LEVELS: dict[str, str] = {
    "unconfigured": "muted",
    "stopped": "neutral",
    "starting": "info",
    "online": "ok",
    "draining": "info",
    "maintenance": "warn",
    "blocked": "error",
    "error": "error",
}

#: Pill level per engine state (the states ``adapters.engine_facts`` classifies).
ENGINE_PILL_LEVELS: dict[str, str] = {
    "unknown": "muted",
    "down": "error",
    "starting": "info",
    "loading": "info",
    "ready": "ok",
    "asleep": "neutral",
    "error": "error",
}

#: The level for a state no table names.
NEUTRAL = "neutral"


def worker_pill_level(state: str) -> str:
    """The pill level of a worker state."""
    return WORKER_PILL_LEVELS.get(state, NEUTRAL)


def engine_pill_level(state: str) -> str:
    """The pill level of an engine state."""
    return ENGINE_PILL_LEVELS.get(state, NEUTRAL)
