"""Logs pane — the redacted session log with its level and text filters.

The pane is a view over ``UiState.logs`` (the store's ring of ``LogEvent``);
its controls (level filter, text filter, autoscroll) are local state. It posts
no message. Every line passes :func:`basalt_worker.logsink.redact` before it is
shown, so a secret that slipped into a log message never reaches the screen.
"""

from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.events import Resize
from textual.widgets import Checkbox, Input, RichLog, Static

from basalt_worker.console import terminal_safe
from basalt_worker.i18n import tr
from basalt_worker.logsink import redact
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import UiState
from basalt_worker.tui.widgets import HotZone

__all__ = ["LogsPane"]

#: Severity levels, low to high; the filter's cycle order starts at INFO.
_LEVELS = ("debug", "info", "warning", "error")
#: Index used for log levels outside :data:`_LEVELS` (treated as info).
_DEFAULT_LEVEL_INDEX = 1
#: At most this many lines are rendered per (re)build.
_MAX_RENDER = 2000

#: The RichLog wraps a line only down to its ``min_width``. Its default, 78, keeps every
#: shorter line on one row whatever the pane's width — in the 56-column main area of an
#: 80×24 terminal the log would scroll sideways instead of wrapping.
_WRAP_MIN_WIDTH = 0


class LogsPane(Pane):
    """The session log: level filter, text filter, autoscroll, and the redacted lines."""

    NAME = "logs"
    TITLE = "Log"

    DEFAULT_CSS = """
    #log-controls {
        width: 1fr;
    }
    #level {
        width: auto;
    }
    #filter {
        width: 1fr;
    }
    #autoscroll {
        width: auto;
    }
    """

    def __init__(self, log_path: Path | None = None, *, id=None) -> None:  # noqa: A002 - Textual's widget signature
        """Create the logs pane.

        Args:
            log_path: The session's log file, named in the hint line; ``None``
                when this session writes no file.
            id: Optional DOM id.
        """
        super().__init__(id=id)
        self.log_path = log_path
        # Local control state (the pane posts no message).
        self._min_level = "info"
        self._filter_text = ""
        self._autoscroll = True
        self._state: UiState | None = None
        self._last_shown: object | None = None  # the newest LogEvent consumed from state.logs
        self._log_width = 0  # the pane's width the view was last written for; 0 before the first layout

    # --- composition ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(tr("nav." + self.NAME), classes="section-title", id="pane-title")
        with Horizontal(classes="row", id="log-controls"):
            yield HotZone(self._level_label(), id="level")
            yield Input(placeholder=tr("activity.logs.filter_placeholder"), id="filter")
            yield Checkbox(tr("activity.logs.follow"), value=True, id="autoscroll")
        yield Static(self._hint_text(), id="log-hint", classes="muted")
        yield RichLog(wrap=True, highlight=False, min_width=_WRAP_MIN_WIDTH, id="log", classes="grow")

    def _level_label(self) -> str:
        """The level zone's label; the level token itself stays a raw severity name."""
        return tr("activity.logs.level", level=self._min_level.upper())

    def _hint_text(self) -> str:
        """The hint line: the log file's path, or the no-file sentence."""
        if self.log_path is None:
            return tr("activity.logs.no_file")
        return tr("activity.logs.file", path=self.log_path)

    def on_resize(self, event: Resize) -> None:
        """Rewrite the view when the pane got wider or narrower.

        A RichLog wraps each line as it is written, at the width it has at that moment:
        after a resize, the lines written before it would keep their old breaks and run past
        the edge. The first size is left to the RichLog itself — it holds the lines written
        before it was laid out and wraps them once it knows its width.
        """
        width = event.size.width
        if not width:
            return
        if self._log_width and width != self._log_width:
            self._rebuild()
        self._log_width = width

    # --- state ---------------------------------------------------------------------

    def render_state(self, state: UiState) -> None:
        """Append the log lines that are new since the last call and pass both filters."""
        self._state = state
        new = self._new_events()
        if new:
            self._last_shown = new[-1]
        log = self.query_one("#log", RichLog)
        for event in new[-_MAX_RENDER:]:
            if self._passes(event):
                self._write(log, self._line(event))

    def _new_events(self) -> list:
        """The events of ``state.logs`` newer than the last one this pane showed.

        The ring may have dropped everything since: then everything left is new.
        """
        if self._state is None:
            return []
        events = list(self._state.logs)
        if self._last_shown is None:
            return events
        for index in range(len(events) - 1, -1, -1):
            if events[index] is self._last_shown:
                return events[index + 1 :]
        return events

    # --- filters -------------------------------------------------------------------

    def _passes(self, event) -> bool:
        """True when the event's level is at or above the chosen one and its message matches the text filter."""
        severity = _LEVELS.index(event.level) if event.level in _LEVELS else _DEFAULT_LEVEL_INDEX
        if severity < _LEVELS.index(self._min_level):
            return False
        return self._filter_text.casefold() in event.message.casefold()

    def _line(self, event) -> str:
        """One rendered line: ``<LEVEL> <message>``, the message redacted.

        The message can carry text that reached the log from outside (an engine or
        horde error, for one); the terminal must not obey control characters in it.
        """
        return terminal_safe(f"{event.level.upper()} {redact(event.message)}")

    def _rebuild(self) -> None:
        """Clear the view and rewrite every stored line that passes both filters."""
        log = self.query_one("#log", RichLog)
        log.clear()
        if self._state is None:
            return
        for event in list(self._state.logs)[-_MAX_RENDER:]:
            if self._passes(event):
                self._write(log, self._line(event))

    def _write(self, log: RichLog, line: str) -> None:
        """Write one line, scrolling to the end only when autoscroll is on."""
        log.write(line, scroll_end=self._autoscroll)

    # --- control handlers (local state; no messages posted) --------------------------

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        """Cycle the level filter (DEBUG → INFO → WARNING → ERROR → DEBUG) and rewrite the view."""
        if event.hot_zone.id != "level":
            return
        index = _LEVELS.index(self._min_level)
        self._min_level = _LEVELS[(index + 1) % len(_LEVELS)]
        event.hot_zone.update(self._level_label())
        self._rebuild()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Track the text filter and rewrite the view."""
        if event.input.id != "filter":
            return
        self._filter_text = event.value
        self._rebuild()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """Track autoscroll; no rewrite (later writes follow the new setting)."""
        if event.checkbox.id != "autoscroll":
            return
        self._autoscroll = event.value
