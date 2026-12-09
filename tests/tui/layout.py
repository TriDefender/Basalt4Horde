"""Layout assertion helper shared by every pane test.

A widget is *interactive* when it can take focus (``can_focus`` and not
``disabled``) — which covers every clickable HotZone and Button. An interactive
widget must either lie entirely inside the screen, or lie outside it while some
ancestor widget scrolls on the offending axis (``overflow`` ``auto`` or
``scroll``). The ``Screen`` itself never counts as that ancestor: it owns the
shell's header and footer, so panes must carry their own scroll container
instead of relying on the screen's scrollbar.

Verified Textual 8.2.8 facts this helper relies on:

- ``widget.region`` is the widget's region relative to the Screen and is NOT
  clipped by scrollable ancestors: a widget scrolled out of view keeps its true
  (possibly negative or beyond-screen) coordinates.
- ``app.size`` is the screen size.
- ``widget.ancestors_with_self`` lists the node itself first, then its DOM
  ancestors (widgets and the App); ``styles.overflow_x`` / ``styles.overflow_y``
  are the strings ``"auto"``, ``"scroll"`` or ``"hidden"``.
- ``app.screen.walk_children(Widget)`` walks every widget below the Screen.
"""

from __future__ import annotations

from textual.app import App
from textual.widget import Widget

__all__ = ["INTERACTIVE_NOTE", "assert_layout", "offscreen_interactive"]

INTERACTIVE_NOTE = "interactive widgets must be on screen or inside a scrollable ancestor"

_SCROLL_OVERFLOW = ("auto", "scroll")


def _describe(widget: Widget) -> str:
    """Build one offender line: ``<Type#id.classes> region=(x, y, w, h)``."""
    label = type(widget).__name__
    if widget.id is not None:
        label = f"{label}#{widget.id}"
    classes = sorted(widget.classes)
    if classes:
        label = f"{label}.{'.'.join(classes)}"
    region = widget.region
    return f"<{label}> region=({region.x}, {region.y}, {region.width}, {region.height})"


def offscreen_interactive(app: App) -> list[str]:
    """List the interactive widgets that are unreachable, one line each.

    A widget is unreachable when it is focusable (``can_focus`` and not
    ``disabled``) and its region lies (partly) outside the screen with no
    ancestor widget scrolling on the offending axis. Widgets with an empty
    region (not laid out, e.g. ``display: none``) are skipped: they cannot be
    clicked or focused.

    Args:
        app: The running application.

    Returns:
        One ``"<Type#id.classes> region=(x, y, w, h)"`` line per offender.
    """
    screen = app.screen
    width, height = app.size.width, app.size.height
    offenders: list[str] = []
    for widget in screen.walk_children(Widget):
        if not (widget.can_focus and not widget.disabled):
            continue
        region = widget.region
        if region.width <= 0 or region.height <= 0:
            continue
        inside_x = region.x >= 0 and region.x + region.width <= width
        inside_y = region.y >= 0 and region.y + region.height <= height
        if not (inside_x and inside_y):
            # Walk the ancestors (skipping self, non-widgets and the Screen,
            # which must not be the pane's excuse for scrolling).
            for node in widget.ancestors_with_self[1:]:
                if not isinstance(node, Widget) or node is screen:
                    continue
                if not inside_x and node.styles.overflow_x in _SCROLL_OVERFLOW:
                    inside_x = True
                if not inside_y and node.styles.overflow_y in _SCROLL_OVERFLOW:
                    inside_y = True
        if not (inside_x and inside_y):
            offenders.append(_describe(widget))
    return offenders


def assert_layout(app: App) -> None:
    """Assert the app has no unreachable interactive widgets.

    Args:
        app: The running application.

    Raises:
        AssertionError: At least one interactive widget is unreachable; the
            message lists them, prefixed with :data:`INTERACTIVE_NOTE`.
    """
    offenders = offscreen_interactive(app)
    if offenders:
        raise AssertionError(INTERACTIVE_NOTE + ":\n  " + "\n  ".join(offenders))
