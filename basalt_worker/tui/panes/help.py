"""Help pane — the keys table, the mouse sentence, a live legend and the program's identity.

Everything shown is read-only documentation; the legend widgets are real shared
widgets but disabled, so pointing the user at them cannot post anything.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.markup import escape
from textual.widgets import Static

from basalt_worker.constants import BRIDGE_AGENT, __version__
from basalt_worker.tui import panes
from basalt_worker.tui.messages import PANE_NAMES
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill, Sparkline, StatusCard

__all__ = ["HelpPane"]

#: The sidebar key of each pane, in ``PANE_NAMES`` order: ``1``…``9`` for the first nine, ``0`` for the tenth.
PANE_KEYS: tuple[str, ...] = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "0")

#: The sentence the dialect's promise is made of (shown verbatim).
MOUSE_SENTENCE = (
    "Everything that highlights when you point at it is clickable — list rows tint, cards and buttons carry a border."
)


class HelpPane(Pane):
    """Help pane: keys, mouse, legend, identity."""

    NAME = "help"
    TITLE = "Help"

    DEFAULT_CSS = """
    /* The legend widgets are content-sized; the row scrolls horizontally on narrow screens. */
    #legend-button, #legend-card, #legend-row {
        width: auto;
    }
    #legend Pill, #legend Sparkline {
        width: auto;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        with VerticalScroll(classes="grow"):
            yield Static(self._keys_text(), id="keys")
            yield Static(MOUSE_SENTENCE, id="mouse-sentence", classes="muted gap")
            with Horizontal(classes="row gap scroll", id="legend"):
                yield HotZone("button", disabled=True, id="legend-button")
                yield StatusCard("Card", "value", "hint", disabled=True, id="legend-card")
                yield ClickableRow(("row", "cells"), disabled=True, id="legend-row")
                for level in Pill.LEVELS:
                    pill = Pill(level, level)
                    pill.disabled = True
                    yield pill
                sparkline = Sparkline((1, 3, 2, 5, 4, 7))
                sparkline.disabled = True
                yield sparkline
            yield Static(self._identity_text(), id="identity", classes="muted")

    def _keys_text(self) -> str:
        """The keys table, one line per key; every word of it escaped (it is data)."""
        # The pane keys are read from the registry, so the help shows the titles the sidebar shows.
        rows = [
            f"{key}  open the {panes.pane_class(name).TITLE} pane"
            for key, name in zip(PANE_KEYS, PANE_NAMES, strict=True)
        ]
        rows += [
            "s  start/stop the worker",
            "r  refresh",
            "?  this help",
            "q  quit (asks first)",
            "tab / shift+tab  move the focus",
            "enter / space  activate",
        ]
        return "\n".join(escape(row) for row in rows)

    def _identity_text(self) -> str:
        """The identity line: version and bridge agent from the frozen constants, plus the caveat."""
        return escape(
            f"BasaltWorker v{__version__} · bridge agent {BRIDGE_AGENT}\n"
            "The bridge agent is fixed in the program and cannot be changed."
        )

    def render_state(self, state: UiState) -> None:
        """Nothing to do: the help pane is static documentation."""
