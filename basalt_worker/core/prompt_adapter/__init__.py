"""Instruct-format adaptation with re-derived adapter tables (plan D9): format detection, turn
splitting, re-rendering in the served model's format, and the thinking budget."""

from __future__ import annotations

from .adapter import (
    DEFAULT_ADAPTERS_DIR,
    EFFORT_SHARE,
    ROLES,
    THINK_OFF,
    AdapterSet,
    AdapterTable,
    adapt,
    budget_of,
    detect,
    load,
    load_table,
    parse,
    prepare,
    render,
    same_markers,
)

__all__ = [
    "DEFAULT_ADAPTERS_DIR",
    "EFFORT_SHARE",
    "ROLES",
    "THINK_OFF",
    "AdapterSet",
    "AdapterTable",
    "adapt",
    "budget_of",
    "detect",
    "load",
    "load_table",
    "parse",
    "prepare",
    "render",
    "same_markers",
]
