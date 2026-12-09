"""Shared TUI widgets (token sheet classes).

The interface's frozen visual dialect: every pane is built from these five
widgets plus the dot-class helpers defined in ``basalt_worker/tui/theme.tcss``.
"""

from basalt_worker.tui.widgets.clickable_row import ClickableRow
from basalt_worker.tui.widgets.hot_zone import HotZone
from basalt_worker.tui.widgets.pill import Pill
from basalt_worker.tui.widgets.sparkline import Sparkline
from basalt_worker.tui.widgets.status_card import StatusCard

__all__ = [
    "ClickableRow",
    "HotZone",
    "Pill",
    "Sparkline",
    "StatusCard",
]
