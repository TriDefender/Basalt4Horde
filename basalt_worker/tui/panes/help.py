"""Operator shortcuts and links to common tasks."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.markup import escape
from textual.widgets import Static

from basalt_worker.constants import BRIDGE_AGENT, __version__
from basalt_worker.tui.messages import PaneOpen
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import HotZone

__all__ = ["HelpPane"]

#: Number keys jump to the six primary destinations shown in the sidebar.
PANE_KEYS: tuple[tuple[str, str], ...] = (
    ("1", "Dashboard"),
    ("2", "Jobs"),
    ("3", "Models"),
    ("4", "Engine"),
    ("5", "Settings"),
    ("6", "Logs"),
)


class HelpPane(Pane):
    """Help pane: keys, mouse, legend, identity."""

    NAME = "help"
    TITLE = "Help"

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        with VerticalScroll(classes="grow"):
            yield Static(self._keys_text(), id="keys")
            for target, label in (
                ("dashboard", "Check why jobs are not starting"),
                ("worker", "Pause or resume this worker"),
                ("model_card", "Change capabilities advertised to Horde"),
            ):
                yield HotZone(label, id=f"nav-help-{target}", message=lambda target=target: PaneOpen(target))
            yield Static(self._identity_text(), id="identity", classes="muted")

    def _keys_text(self) -> str:
        """The keys table, one line per key; every word of it escaped (it is data)."""
        rows = [f"{key}  {title}" for key, title in PANE_KEYS]
        rows += [
            "Dashboard links  Horde and worker",
            "Engine link  Config files",
            "s  start/stop the worker",
            "r  refresh",
            "?  help",
            "q  quit (asks first)",
            "ctrl+c / ctrl+q  quit",
            "tab / shift+tab  move the focus",
            "enter / space  activate",
        ]
        return "\n".join(escape(row) for row in rows)

    def _identity_text(self) -> str:
        """The identity line: version and bridge agent from the frozen constants, plus the caveat."""
        return escape(f"BasaltWorker v{__version__} · bridge agent {BRIDGE_AGENT}")

    def render_state(self, state: UiState) -> None:
        """Nothing to do: the help pane is static documentation."""
