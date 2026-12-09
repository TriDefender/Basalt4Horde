"""Tests for the shared layout-assertion helper (tests.tui.layout)."""

from __future__ import annotations

import re

import pytest
from textual.app import App, ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Button

from basalt_worker.tui.widgets import HotZone
from tests.tui.layout import INTERACTIVE_NOTE, assert_layout, offscreen_interactive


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
        assert message.startswith(INTERACTIVE_NOTE)
        assert "HotZone#filler24" in message
