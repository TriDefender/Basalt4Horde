"""Shared CLI and TUI rendering. Static imports include all catalogs in one-file builds."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from string import Formatter

from . import activity, command, community, configuration, navigation, shell, worker
from .detection import LANGUAGES, detect_language

CATALOGS = (navigation, activity, command, community, configuration, shell, worker)
MESSAGES = {key: row for catalog in CATALOGS for key, row in catalog.MESSAGES.items()}
_default = os.environ.get("BASALT_WORKER_UI_LANGUAGE") or detect_language()
if _default not in LANGUAGES:
    _default = "en"
_override: ContextVar[str | None] = ContextVar("ui_language", default=None)


def language() -> str:
    return _override.get() or _default


@contextmanager
def use_language(code: str) -> Iterator[None]:
    """Scope a preview to one task, including any UI tasks it launches."""
    token = _override.set(code if code in LANGUAGES else "en")
    try:
        yield
    finally:
        _override.reset(token)


@cache
def _fields(template: str) -> frozenset[tuple[str, str, str | None]]:
    return frozenset(
        (field, spec, conversion) for _, field, spec, conversion in Formatter().parse(template) if field is not None
    )


@cache
def _template(key: str, code: str) -> str:
    row = MESSAGES[key]
    english = row[0]
    try:
        translated = row[LANGUAGES.index(code)]
        if translated and translated.strip() and _fields(translated) == _fields(english):
            return translated
    except (IndexError, ValueError):
        # Missing language column or malformed braces in just this message.
        pass
    return english


def tr(key: str, /, **values: object) -> str:
    """Substitute values once. User-supplied text is never itself a template."""
    return _template(key, language()).format(**values)


def state_label(state: str) -> str:
    """Display known engine/worker states; preserve unknown runtime values verbatim."""
    key = f"state.{state}"
    return tr(key) if key in navigation.MESSAGES else state
