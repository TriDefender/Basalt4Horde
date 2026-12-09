"""Sparkline — a one-line bar chart of recent values."""

from __future__ import annotations

from collections.abc import Sequence

from textual.reactive import reactive
from textual.widgets import Static

__all__ = ["Sparkline"]


class Sparkline(Static):
    """A one-line bar chart rendering the last ``width`` values of a series.

    Bars are scaled to the tallest value: the peak becomes the tallest bar, a
    flat non-zero series renders mid-height, an all-zero (or all-negative)
    series renders the lowest bar, and an empty series renders a dot placeholder.
    Not focusable.
    """

    BARS = "▁▂▃▄▅▆▇█"

    series: reactive[Sequence[float]] = reactive((), layout=True)

    def __init__(
        self,
        series: Sequence[float] = (),
        width: int = 20,
        *,
        id: str | None = None,  # noqa: A002 - Textual's widget signature
    ) -> None:
        """Create a sparkline.

        Args:
            series: The values to chart; only the last ``width`` are rendered.
            width: Maximum number of bars to render.
            id: Optional DOM id.
        """
        super().__init__("", id=id)
        self._width = width
        self.series = tuple(series)

    def watch_disabled(self, disabled: bool) -> None:
        """Mirror the disabled state onto the ``-disabled`` class for the sheet."""
        super().watch_disabled(disabled)
        self.set_class(disabled, "-disabled")

    def render(self) -> str:
        """Render the last ``width`` values as bar characters.

        Returns:
            The bar string, or ``"·"`` repeated for an empty series.
        """
        values = list(self.series)[-self._width :] if self._width > 0 else []
        if not values:
            return "·" * min(self._width, 3)
        peak = max(values)
        if peak <= 0:  # all-zero (or all-negative) series
            return self.BARS[0] * len(values)
        if all(value == peak for value in values):  # flat non-zero series
            return self.BARS[len(self.BARS) // 2] * len(values)
        top = len(self.BARS) - 1
        return "".join(self.BARS[max(0, min(top, round(value / peak * top)))] for value in values)
