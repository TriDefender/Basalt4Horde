"""Tests for the shared layout-assertion helper (tests.tui.layout)."""

from __future__ import annotations

import re

import pytest
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button

from basalt_worker.tui.widgets import ClickableRow, HotZone, StatusCard
from tests.tui.layout import (
    LAYOUT_NOTE,
    assert_layout,
    covered_interactive,
    offscreen_interactive,
    overlapping_docks,
)


class OnscreenApp(App[None]):
    """A single zone, comfortably inside the screen."""

    def compose(self) -> ComposeResult:
        yield HotZone("fine", id="fine")


class OffscreenApp(App[None]):
    """A plain (non-scrolling) column taller than the screen, with a button at its end."""

    def compose(self) -> ComposeResult:
        with Vertical():
            for index in range(30):
                yield HotZone(f"filler {index}", id=f"filler{index}")
            yield Button("below", id="btn")


class ScrollableApp(App[None]):
    """The same column inside a scroll container, with a button at its end."""

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            for index in range(30):
                yield HotZone(f"r{index}", id=f"r{index}")
            yield Button("below", id="btn")


async def test_widget_inside_the_screen_passes() -> None:
    """No offenders when everything is on screen."""
    app = OnscreenApp()
    async with app.run_test(size=(80, 24)):
        assert offscreen_interactive(app) == []
        assert_layout(app)  # does not raise


async def test_offscreen_widget_without_scroll_is_reported_by_name() -> None:
    """A focusable widget pushed below the screen is reported, on-screen ones are not."""
    app = OffscreenApp()
    async with app.run_test(size=(80, 24)):
        offenders = offscreen_interactive(app)
        joined = "\n".join(offenders)
        assert "HotZone#filler24" in joined, joined
        assert "HotZone#filler29" in joined, joined
        assert "Button#btn" in joined, joined  # any focusable widget counts
        assert "HotZone#filler23" not in joined, joined  # last fully visible row


async def test_offscreen_widget_inside_scroller_is_accepted() -> None:
    """The same column inside a scroll container produces no offenders at all."""
    app = ScrollableApp()
    async with app.run_test(size=(80, 24)):
        offenders = offscreen_interactive(app)
        assert offenders == []
        assert_layout(app)  # does not raise


async def test_offscreen_interactive_output_format() -> None:
    """Each offender line matches "<Type#id.classes> region=(x, y, w, h)"."""
    app = OffscreenApp()
    async with app.run_test(size=(80, 24)):
        offenders = offscreen_interactive(app)
        assert offenders, "the off-screen app must produce offenders"
        pattern = re.compile(r"^<\w+(#[\w-]+)?(\.[\w-]+)*> region=\((-?\d+), (-?\d+), (\d+), (\d+)\)$")
        for line in offenders:
            assert pattern.match(line), line
        # A specific line, pinned exactly: the first row below the screen.
        assert "<HotZone#filler24> region=(0, 24, 80, 1)" in offenders


async def test_assert_layout_raises_with_the_note() -> None:
    """assert_layout raises AssertionError listing offenders and the note."""
    app = OffscreenApp()
    async with app.run_test(size=(80, 24)):
        with pytest.raises(AssertionError) as excinfo:
            assert_layout(app)
        message = str(excinfo.value)
        assert message.startswith(LAYOUT_NOTE)
        assert "HotZone#filler24" in message


# --------------------------------------------------------------------------- #
# Rule 2: the centre of an interactive widget must show that widget
# --------------------------------------------------------------------------- #


class CrossingDocksApp(App[None]):
    """A left dock and a top dock holding a button each: both docks start at the same corner.

    The top bar is composed after the side column, so it is painted over it: the side's
    button is on screen, inside the screen, and still not what the user sees.
    """

    CSS = """
    #side { dock: left; width: 20; }
    #bar { dock: top; height: 3; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="side"):
            yield Button("side", id="side-btn")
        with Vertical(id="bar"):
            yield Button("bar", id="bar-btn")


class LayeredCrossingApp(CrossingDocksApp):
    """The same layout, with the bar on its own layer — an overlay is what layers are for."""

    CSS = (
        CrossingDocksApp.CSS
        + """
    #bar { layer: over; }
    """
    )


class RowsAndCardsApp(App[None]):
    """Interactive widgets whose centre cell shows a child of theirs: a row's cells, a card's zone."""

    def compose(self) -> ComposeResult:
        yield ClickableRow(("first", "second"), id="row")
        yield StatusCard("Card", "value", "hint", id="card")


async def test_a_button_behind_another_widget_is_reported_with_the_covering_one() -> None:
    """The side button's middle cell shows the bar's button: reported, naming both."""
    app = CrossingDocksApp()
    async with app.run_test(size=(80, 24)):
        offenders = covered_interactive(app)
        assert len(offenders) == 1, offenders
        assert offenders[0].startswith("<Button#side-btn"), offenders
        assert "hidden: cell (8, 1) shows <Button#bar-btn" in offenders[0], offenders


async def test_a_widget_on_its_own_layer_is_still_a_cover() -> None:
    """Rule 3 forgives a layered overlay; rule 2 does not: the hidden button stays reported."""
    app = LayeredCrossingApp()
    async with app.run_test(size=(80, 24)):
        assert overlapping_docks(app) == []
        assert [line.split(" hidden:")[0] for line in covered_interactive(app)] == [
            "<Button#side-btn.-style-default> region=(0, 0, 16, 3)"  # Textual's own style class shows
        ]


async def test_children_at_the_centre_cell_are_not_covers() -> None:
    """A row shows its cell, a card shows its zone: neither is hidden by its own child."""
    app = RowsAndCardsApp()
    async with app.run_test(size=(80, 24)):
        assert covered_interactive(app) == []
        assert_layout(app)


# --------------------------------------------------------------------------- #
# Rule 3: docks on different edges must not overlap
# --------------------------------------------------------------------------- #


async def test_docks_on_different_edges_that_meet_are_reported_as_a_pair() -> None:
    """The left dock and the top dock share the top-left corner: one line names both edges."""
    app = CrossingDocksApp()
    async with app.run_test(size=(80, 24)):
        offenders = overlapping_docks(app)
        assert len(offenders) == 1, offenders
        assert offenders[0] == (
            "<left> <Vertical#side> region=(0, 0, 20, 24) overlaps <top> <Vertical#bar> region=(0, 0, 80, 3)"
            " — docks on different edges are anchored to the same corners"
        ), offenders
        with pytest.raises(AssertionError) as excinfo:
            assert_layout(app)
        assert str(excinfo.value).startswith(LAYOUT_NOTE)


class StackedStripsApp(App[None]):
    """Two docks on the same edge (both right) may share their corner, as the header's clock does."""

    CSS = """
    #first { dock: right; width: 10; }
    #second { dock: right; width: 10; }
    """

    def compose(self) -> ComposeResult:
        with Horizontal(id="first"):
            yield Button("a", id="a")
        with Horizontal(id="second"):
            yield Button("b", id="b")


async def test_docks_on_the_same_edge_and_hidden_widgets_are_not_reported() -> None:
    """Same-edge docks are accepted, and a dock that is not displayed has no region and is skipped."""
    app = StackedStripsApp()
    async with app.run_test(size=(80, 24)) as pilot:
        assert overlapping_docks(app) == []
        app.query_one("#first", Horizontal).display = False
        await pilot.pause()
        assert overlapping_docks(app) == []
