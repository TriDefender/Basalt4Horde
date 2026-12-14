"""Operator shortcuts and links to common tasks.

Display text is looked up through :func:`basalt_worker.i18n.tr` at compose time
(never at import), keyed ``community.help.*`` in ``basalt_worker/i18n/community.py``;
the pane title comes from the ``nav.*`` table. The control tokens (``s``, ``r``,
``q``, ``tab``…) stay literal in every language.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.markup import escape
from textual.widgets import Static

from basalt_worker.constants import BRIDGE_AGENT, __version__
from basalt_worker.i18n import tr
from basalt_worker.tui.messages import PaneOpen
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import HotZone

__all__ = ["HelpPane"]

#: Number keys jump to the six primary destinations shown in the sidebar. The second
#: element is the translation key of the destination's name (English baseline: the
#: ``community.help.jump.*`` entries).
PANE_KEYS: tuple[tuple[str, str], ...] = (
    ("1", "community.help.jump.dashboard"),
    ("2", "community.help.jump.jobs"),
    ("3", "community.help.jump.models"),
    ("4", "community.help.jump.engine"),
    ("5", "community.help.jump.settings"),
    ("6", "community.help.jump.logs"),
)

#: The fixed shortcut and link lines, in display order (translation keys whose
#: English column keeps the control tokens literal).
_CONTROL_KEYS: tuple[str, ...] = (
    "community.help.links.dashboard",
    "community.help.links.engine",
    "community.help.row.start",
    "community.help.row.refresh",
    "community.help.row.help",
    "community.help.row.quit",
    "community.help.row.quit_force",
    "community.help.row.focus",
    "community.help.row.activate",
)

#: The task links: the zone's routing target and its label's translation key.
_TASK_KEYS: tuple[tuple[str, str], ...] = (
    ("dashboard", "community.help.task.dashboard"),
    ("worker", "community.help.task.worker"),
    ("model_card", "community.help.task.model_card"),
)


class HelpPane(Pane):
    """Help pane: keys, mouse, legend, identity."""

    NAME = "help"
    TITLE = "Help"

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title")
        with VerticalScroll(classes="grow"):
            yield Static(self._keys_text(), id="keys")
            for target, key in _TASK_KEYS:
                yield HotZone(tr(key), id=f"nav-help-{target}", message=lambda target=target: PaneOpen(target))
            yield Static(self._identity_text(), id="identity", classes="muted")

    def _keys_text(self) -> str:
        """The keys table, one line per key; every word of it escaped (it is data)."""
        rows = [f"{key}  {tr(label_key)}" for key, label_key in PANE_KEYS]
        rows += [tr(key) for key in _CONTROL_KEYS]
        return "\n".join(escape(row) for row in rows)

    def _identity_text(self) -> str:
        """The identity line: version and bridge agent."""
        return escape(tr("community.help.identity", version=__version__, agent=BRIDGE_AGENT))

    def render_state(self, state: UiState) -> None:
        """Nothing to do: the help pane is static documentation."""
