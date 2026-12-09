"""Pill — a small non-interactive badge with a severity level."""

from __future__ import annotations

from textual.markup import escape
from textual.widgets import Static

__all__ = ["Pill"]


class Pill(Static):
    """A small badge carrying a severity level through a ``level-*`` class.

    Not focusable, not clickable. Exactly one ``level-*`` class is present at
    a time; the token sheet maps each level to a background colour with a
    readable foreground. Data text is escaped.
    """

    LEVELS = ("ok", "info", "warn", "error", "neutral", "muted")

    def __init__(self, text: str = "", level: str = "neutral", *, id: str | None = None) -> None:
        """Create a pill.

        Args:
            text: The pill's text; data text is escaped.
            level: One of :data:`LEVELS`.
            id: Optional DOM id.

        Raises:
            ValueError: ``level`` is outside :data:`LEVELS`.
        """
        super().__init__("", id=id)
        self.set(text, level)

    def watch_disabled(self, disabled: bool) -> None:
        """Mirror the disabled state onto the ``-disabled`` class for the sheet."""
        super().watch_disabled(disabled)
        self.set_class(disabled, "-disabled")

    def set(self, text: str, level: str) -> None:
        """Set the pill's text and level.

        Args:
            text: The new text; data text is escaped.
            level: One of :data:`LEVELS`.

        Raises:
            ValueError: ``level`` is outside :data:`LEVELS`.
        """
        if level not in self.LEVELS:
            raise ValueError(f"unknown pill level {level!r}; expected one of {self.LEVELS}")
        self.remove_class(*(f"level-{name}" for name in self.LEVELS))
        self.add_class(f"level-{level}")
        self.update(escape(text))
