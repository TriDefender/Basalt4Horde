"""Layout assertion helper shared by every pane test.

Three rules, each checked at 80×24 and at 200×60:

1. **Reachable.** A widget is *interactive* when it can take focus (``can_focus`` and not
   ``disabled``) — which covers every clickable HotZone and Button. An interactive widget
   must either lie entirely inside the screen, or lie outside it while some ancestor widget
   scrolls on the offending axis (``overflow`` ``auto`` or ``scroll``). The ``Screen`` itself
   never counts as that ancestor: it owns the shell's header and footer, so panes must carry
   their own scroll container instead of relying on the screen's scrollbar.
2. **Visible.** The cell in the middle of an interactive widget's visible part must show
   that widget or one of its descendants. A button under another widget passes rule 1 and
   still cannot be clicked.
3. **Unobstructed docks.** Docked children of one parent on *different* edges must not
   overlap. In Textual 8 a dock does not stack with the other docks: each is anchored to a
   corner of its parent's whole region (``top`` and ``left`` both start at the top-left
   corner) and only the undocked children get the space the docks leave. A ``dock: left``
   sidebar beside a ``dock: top`` header therefore covers the header.

Verified Textual 8.2.8 facts this helper relies on:

- ``widget.region`` is the widget's region relative to the Screen and is NOT clipped by
  scrollable ancestors: a widget scrolled out of view keeps its true (possibly negative or
  beyond-screen) coordinates.
- ``app.size`` is the screen size.
- ``widget.ancestors_with_self`` lists the node itself first, then its DOM ancestors
  (widgets and the App); ``widget.ancestors`` is that list without the widget.
- ``styles.overflow_x`` / ``styles.overflow_y`` are the strings ``"auto"``, ``"scroll"``
  or ``"hidden"``; ``styles.is_docked`` tells a docked widget and ``styles.dock`` is the
  edge (``"top"``, ``"right"``, ``"bottom"``, ``"left"``; ``"none"`` when not docked).
- ``app.screen.walk_children(Widget)`` walks every widget below the Screen.
- ``app.screen._compositor.visible_widgets`` maps each widget that has a part on screen to
  ``(region, clip)``, in render order (the widget painted last comes first); ``clip`` is the
  part of the screen its ancestors leave visible. ``Region.intersection`` gives the visible
  part; an empty ``Region`` is false.
- ``app.screen.get_widget_at(x, y)`` returns ``(widget, region)`` of the widget *shown* at
  that cell — the topmost one whose visible part contains it.
- Scrollbars are not in a widget's ``children``, so rule 3 never sees the corner where a
  vertical and a horizontal scrollbar of one container meet.
"""

from __future__ import annotations

from itertools import combinations

from textual.app import App
from textual.geometry import NULL_REGION, Region
from textual.widget import Widget

__all__ = [
    "INTERACTIVE_NOTE",
    "LAYOUT_NOTE",
    "assert_layout",
    "covered_interactive",
    "offscreen_interactive",
    "overlapping_docks",
]

INTERACTIVE_NOTE = "interactive widgets must be on screen or inside a scrollable ancestor"
LAYOUT_NOTE = "every interactive widget must be reachable and visible, and docks on different edges must not overlap"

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


def _interactive(widget: Widget) -> bool:
    """Whether the widget can take focus right now (and so can be clicked or activated)."""
    return bool(widget.can_focus and not widget.disabled)


def _visible_region(widget: Widget, app: App) -> Region:
    """The part of ``widget`` that is on screen and not clipped by its ancestors."""
    placed = app.screen._compositor.visible_widgets.get(widget)
    if placed is None:
        return NULL_REGION
    region, clip = placed
    return region.intersection(clip)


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
        if not _interactive(widget):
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


def covered_interactive(app: App) -> list[str]:
    """List the interactive widgets that are hidden behind another widget, one line each.

    A widget is hidden when the cell in the middle of its visible part shows something
    else: the widget on top there is neither the widget itself nor one of its descendants
    (a row's cells, a card's button). Only the visible part counts, so a row half scrolled
    out of a scroll container is judged by the rows of it that are still shown.

    Args:
        app: The running application.

    Returns:
        One ``"<Type#id.classes> ... hidden: cell (x, y) shows <Type#id>"`` line per offender.
    """
    screen = app.screen
    offenders: list[str] = []
    for widget in screen.walk_children(Widget):
        if not _interactive(widget):
            continue
        shown = _visible_region(widget, app)
        if not shown:
            continue
        x = shown.x + shown.width // 2
        y = shown.y + shown.height // 2
        shown_here, _ = screen.get_widget_at(x, y)
        if shown_here is not widget and widget not in shown_here.ancestors:
            offenders.append(f"{_describe(widget)} hidden: cell ({x}, {y}) shows {_describe(shown_here)}")
    return offenders


def overlapping_docks(app: App) -> list[str]:
    """List the pairs of docked widgets that cover each other, one line each.

    Every container is examined, the Screen included. Two of its docked children on
    different edges must not overlap (rule 3 in the module docstring). Two docks on the
    same edge may share their corner, and a widget on a named ``layer`` is left alone:
    an overlay is what layers are for.

    Args:
        app: The running application.

    Returns:
        One ``"<edge> <Type#id> overlaps <edge> <Type#id> ..."`` line per pair.
    """
    screen = app.screen
    offenders: list[str] = []
    for parent in (screen, *screen.walk_children(Widget)):
        docks: list[tuple[Widget, str]] = []
        for child in parent.children:
            if not isinstance(child, Widget):
                continue
            styles = child.styles
            if not styles.is_docked or styles.layer or not child.display:
                continue
            if not child.region:
                continue
            docks.append((child, str(styles.dock)))
        for (first, first_edge), (second, second_edge) in combinations(docks, 2):
            if first_edge != second_edge and first.region.overlaps(second.region):
                offenders.append(
                    f"<{first_edge}> {_describe(first)} overlaps <{second_edge}> {_describe(second)}"
                    " — docks on different edges are anchored to the same corners"
                )
    return offenders


def assert_layout(app: App) -> None:
    """Assert the app obeys all three layout rules.

    Args:
        app: The running application.

    Raises:
        AssertionError: At least one rule is broken; the message lists every offender,
            prefixed with :data:`LAYOUT_NOTE`.
    """
    problems = [
        *offscreen_interactive(app),
        *covered_interactive(app),
        *overlapping_docks(app),
    ]
    if problems:
        raise AssertionError(LAYOUT_NOTE + ":\n  " + "\n  ".join(problems))
