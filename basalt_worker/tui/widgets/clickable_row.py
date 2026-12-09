"""ClickableRow — a clickable row of text cells, selectable for highlight."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from textual.markup import escape
from textual.reactive import reactive

from basalt_worker.tui.messages import BridgeMessage
from basalt_worker.tui.widgets.hot_zone import HotZone

__all__ = ["ClickableRow"]


class ClickableRow(HotZone):
    """A clickable row rendering its cells joined by two spaces.

    The selection highlight is driven by :meth:`set_selected`, which toggles
    the ``selected`` class styled by the token sheet.
    """

    cells: reactive[Sequence[str]] = reactive((), layout=True)

    def __init__(
        self,
        cells: Sequence[str] = (),
        *,
        id: str | None = None,  # noqa: A002 - Textual's widget signature
        classes: str | None = None,
        disabled: bool = False,
        message: Callable[[], BridgeMessage] | None = None,
    ) -> None:
        """Create a clickable row.

        Args:
            cells: The row's text cells; data text is escaped when rendered.
            id: Optional DOM id.
            classes: Optional space-separated CSS class names.
            disabled: A disabled row cannot be activated and posts nothing.
            message: Optional factory building the bridge message posted on activation.
        """
        super().__init__("", id=id, classes=classes, disabled=disabled, message=message)
        self.cells = tuple(cells)

    def render(self) -> str:
        """Render the cells joined by two spaces.

        Returns:
            The markup string (cells escaped, so markup in data shows literally).
        """
        return "  ".join(escape(str(cell)) for cell in self.cells)

    def set_selected(self, on: bool) -> None:
        """Toggle the ``selected`` highlight class.

        Args:
            on: ``True`` to add the class, ``False`` to remove it.
        """
        self.set_class(on, "selected")
