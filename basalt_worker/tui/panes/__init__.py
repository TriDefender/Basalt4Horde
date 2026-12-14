"""The pane framework: the :class:`Pane` base every pane is written against, and the registry.

A pane fills the shell's main area, renders from the store's :class:`UiState`
(read-only) and acts only by posting messages (see ``basalt_worker.tui.messages``);
it never mutates the state and never calls the runtime directly. Importing this
package imports all ten pane modules and builds :data:`PANES` — one entry per
``PANE_NAMES`` name, in display order.
"""

from __future__ import annotations

from typing import ClassVar

from textual.containers import Vertical

from basalt_worker.i18n import tr
from basalt_worker.tui.store import UiState

__all__ = ["PANES", "Pane", "pane_class"]


class Pane(Vertical):
    """Base of every pane: fills the main area, renders from the store's state, acts by posting messages.

    Every pane shows its title in the sheet's ``section-title`` style as its
    first widget (``id="pane-title"``) and implements :meth:`render_state`.
    """

    #: One of :data:`basalt_worker.tui.messages.PANE_NAMES` — the shell's registry key.
    NAME: ClassVar[str]
    #: The pane's title, shown by the pane itself in its first line.
    TITLE: ClassVar[str]
    _loading_notice_shown: bool = False

    def notify_engine_loading(self, state: UiState) -> None:
        # The prefix judgment reads the runtime's raw error text, never the display copy.
        pending = state.worker_state == "stopped" and state.worker_error.startswith("Engine is loading,")
        if pending and not self._loading_notice_shown:
            self.notify(state.worker_error, title=tr("shell.notify.starting_worker"), timeout=7)
        self._loading_notice_shown = pending

    def render_state(self, state: UiState) -> None:
        """Bring the pane up to date with ``state``; the shell calls it on mount and after every change.

        The default is a no-op for panes without state-driven content.
        """


# The base class is defined before the pane modules are imported on purpose:
# every pane module imports Pane from this package, which is partially
# initialised at that moment (Python resolves the attribute fine because it
# already exists).
from basalt_worker.tui.panes.dashboard import DashboardPane  # noqa: E402
from basalt_worker.tui.panes.engine import EnginePane  # noqa: E402
from basalt_worker.tui.panes.engine_config import EngineConfigPane  # noqa: E402
from basalt_worker.tui.panes.help import HelpPane  # noqa: E402
from basalt_worker.tui.panes.horde import HordePane  # noqa: E402
from basalt_worker.tui.panes.jobs import JobsPane  # noqa: E402
from basalt_worker.tui.panes.logs import LogsPane  # noqa: E402
from basalt_worker.tui.panes.model_card import ModelCardPane  # noqa: E402
from basalt_worker.tui.panes.settings import SettingsPane  # noqa: E402
from basalt_worker.tui.panes.worker import WorkerPane  # noqa: E402

#: Every ``PANE_NAMES`` entry maps to its pane class, in display order.
PANES: dict[str, type[Pane]] = {
    DashboardPane.NAME: DashboardPane,
    HordePane.NAME: HordePane,
    JobsPane.NAME: JobsPane,
    WorkerPane.NAME: WorkerPane,
    EnginePane.NAME: EnginePane,
    EngineConfigPane.NAME: EngineConfigPane,
    ModelCardPane.NAME: ModelCardPane,
    SettingsPane.NAME: SettingsPane,
    LogsPane.NAME: LogsPane,
    HelpPane.NAME: HelpPane,
}


def pane_class(name: str) -> type[Pane]:
    """The pane class registered under ``name``.

    Raises:
        KeyError: ``name`` is not one of :data:`PANES`' keys.
    """
    return PANES[name]
