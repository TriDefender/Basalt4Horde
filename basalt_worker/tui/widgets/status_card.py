"""StatusCard — a clickable card with a title, a value and a hint."""

from __future__ import annotations

from collections.abc import Callable

from textual.content import Content
from textual.markup import escape
from textual.reactive import reactive

from basalt_worker.tui.messages import BridgeMessage
from basalt_worker.tui.widgets.hot_zone import HotZone

__all__ = ["StatusCard"]


class StatusCard(HotZone):
    """A clickable card rendering three stacked lines: title, value, hint.

    The three lines come from the :attr:`title`, :attr:`value` and :attr:`hint`
    reactives; changing any of them re-renders the card. Data text is escaped,
    so markup in values shows literally. The title line is styled through the
    sheet's ``$card-title`` token (bold, like the ``.section-title`` helper).
    """

    title: reactive[str] = reactive("", layout=True)
    value: reactive[str] = reactive("", layout=True)
    hint: reactive[str] = reactive("", layout=True)

    def __init__(
        self,
        title: str,
        value: str = "",
        hint: str = "",
        *,
        id: str | None = None,  # noqa: A002 - Textual's widget signature
        classes: str | None = None,
        disabled: bool = False,
        message: Callable[[], BridgeMessage] | None = None,
    ) -> None:
        """Create a status card.

        Args:
            title: First line, styled by the sheet's ``$card-title`` token.
            value: Second line, the card's payload.
            hint: Third line, de-emphasised context.
            id: Optional DOM id.
            classes: Optional space-separated CSS class names.
            disabled: A disabled card cannot be activated and posts nothing.
            message: Optional factory building the bridge message posted on activation.
        """
        super().__init__("", id=id, classes=classes, disabled=disabled, message=message)
        self.title = title
        self.value = value
        self.hint = hint

    def render(self) -> Content:
        """Render the three lines; the title carries the bold ``$card-title`` style.

        Returns:
            The markup content (data escaped, so markup in data shows literally).
        """
        return Content.from_markup(
            f"[bold $card-title]{escape(self.title)}[/]\n{escape(self.value)}\n{escape(self.hint)}"
        )
