"""Settings pane (stub): a later task replaces the body."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.widgets import Static

from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState

__all__ = ["SettingsPane"]


class SettingsPane(Pane):
    """Settings pane (stub): a later task replaces the body."""

    NAME = "settings"
    TITLE = "Settings"

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE, classes="section-title", id="pane-title")
        yield Static("This pane is not built yet.", classes="muted")

    def render_state(self, state: UiState) -> None:
        """Nothing to do: the stub has no state-driven content."""
