"""Tests for the two modal dialogs (Confirm, TextInput).

A sample app with its own ``BINDINGS = []`` pushes the dialog under test and
records the callback's result; the default ``ctrl+q``/``ctrl+c`` quit bindings
must not exist in a dialog test.
"""

from __future__ import annotations

from typing import Any

from textual.app import App, ComposeResult
from textual.screen import ModalScreen
from textual.visual import visualize
from textual.widgets import Button, Input, Static

from basalt_worker.tui.modals import Confirm, TextInput
from tests.tui.layout import assert_layout

THEME_PATH = "../../basalt_worker/tui/theme.tcss"


class DialogApp(App[Any]):
    """Pushes one dialog on ``p`` and records what its dismiss callback received."""

    AUTO_FOCUS = None
    BINDINGS: list = []
    CSS_PATH = THEME_PATH

    def __init__(self, dialog: ModalScreen) -> None:
        super().__init__()
        self.dialog = dialog
        self.results: list[Any] = []

    def compose(self) -> ComposeResult:
        yield Static("shell")

    def key_p(self) -> None:
        self.push_screen(self.dialog, self.results.append)


def plain(widget: Static) -> str:
    """The widget's rendered plain text (styles stripped)."""
    return visualize(widget, widget.render()).plain


# --------------------------------------------------------------------------- #
# Confirm — mouse
# --------------------------------------------------------------------------- #


async def test_confirm_by_mouse_gives_true_and_cancel_by_mouse_gives_false() -> None:
    """Clicking #confirm dismisses True, clicking #cancel dismisses False."""
    app = DialogApp(Confirm("Delete worker?", "This cannot be undone."))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        await pilot.click("#confirm")
        await pilot.pause()
        assert app.results == [True]
        await pilot.press("p")
        await pilot.pause()
        await pilot.click("#cancel")
        await pilot.pause()
        assert app.results == [True, False]


# --------------------------------------------------------------------------- #
# Confirm — keyboard
# --------------------------------------------------------------------------- #


async def test_escape_cancels_confirm() -> None:
    """The escape binding dismisses False."""
    app = DialogApp(Confirm("Sure?", "Last chance."))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.results == [False]


async def test_enter_confirms_plain_dialog() -> None:
    """With no require_text, enter (on the focused confirm button) dismisses True."""
    app = DialogApp(Confirm("Sure?", "Last chance."))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        assert app.focused is app.screen.query_one("#confirm", Button)
        await pilot.press("enter")
        await pilot.pause()
        assert app.results == [True]


async def test_tab_moves_between_the_controls() -> None:
    """Tab walks the dialog's controls in order."""
    app = DialogApp(Confirm("Sure?", "Last chance."))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        first = app.focused
        await pilot.press("tab")
        await pilot.pause()
        second = app.focused
        assert first is not second
        await pilot.press("tab")
        await pilot.pause()
        assert app.focused is first  # the cycle wraps


async def test_require_text_gates_the_confirm_button() -> None:
    """The confirm button starts disabled, typing the exact text enables it, deleting disables it again."""
    app = DialogApp(Confirm("Delete worker?", "Type the worker's name to confirm.", require_text="goodbye"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        confirm = app.screen.query_one("#confirm", Button)
        field = app.screen.query_one("#required", Input)
        assert app.focused is field, "the typed confirmation takes focus immediately"
        assert confirm.disabled, "confirm starts disabled"
        assert field.value == ""
        for character in "goodbyX":  # a wrong text leaves the button disabled
            await pilot.press(character)
        await pilot.pause()
        assert field.value == "goodbyX"
        assert confirm.disabled
        await pilot.press("backspace")  # deletion counts as leaving the field…
        await pilot.pause()
        assert field.value == "goodby"
        assert confirm.disabled  # …and still not matching
        await pilot.press("e")
        await pilot.pause()
        assert field.value == "goodbye"
        assert not confirm.disabled
        await pilot.press("enter")  # submits from the input itself
        await pilot.pause()
        assert app.results == [True]


async def test_require_text_blocks_enter_until_the_text_matches() -> None:
    """Enter on an unfinished typed confirmation must not confirm."""
    app = DialogApp(Confirm("Delete worker?", "Type it.", require_text="goodbye"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        await pilot.press("g", "o")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert app.results == [], "enter with a non-matching text does nothing"


async def test_require_text_hint_quotes_the_required_text() -> None:
    """The hint line names the text that unlocks the confirm button."""
    app = DialogApp(Confirm("Delete worker?", "Type it.", require_text="goodbye"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        hint = app.screen.query_one("#hint", Static)
        assert "goodbye" in plain(hint)


# --------------------------------------------------------------------------- #
# Confirm — variants, markup, geometry
# --------------------------------------------------------------------------- #


async def test_danger_gives_the_error_variant() -> None:
    """danger=True styles the confirm button with the error variant, danger=False does not."""
    app = DialogApp(Confirm("Delete worker?", "Sure?", danger=True))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        assert app.screen.query_one("#confirm", Button).variant == "error"
    app2 = DialogApp(Confirm("Refresh?", "Sure?"))
    async with app2.run_test(size=(80, 24)) as pilot2:
        await pilot2.press("p")
        await pilot2.pause()
        assert app2.screen.query_one("#confirm", Button).variant == "default"


async def test_markup_in_title_and_body_shows_literally() -> None:
    """Title and body are data: their markup shows as text, styling nothing."""
    app = DialogApp(Confirm("Delete [i]worker[/i]?", "This [b]cannot[/b] be undone."))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        assert plain(app.screen.query_one("#title", Static)) == "Delete [i]worker[/i]?"
        assert plain(app.screen.query_one("#body", Static)) == "This [b]cannot[/b] be undone."


async def test_confirm_lies_inside_an_80x24_screen() -> None:
    """The dialog's interactive controls are reachable on a small screen."""
    app = DialogApp(Confirm("Delete worker?", "This cannot be undone.", require_text="worker"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        assert_layout(app)
        box = app.screen.query_one("#dialog")
        region = box.region
        assert region.width >= 20, "the dialog is at least 20 columns wide"


# --------------------------------------------------------------------------- #
# TextInput
# --------------------------------------------------------------------------- #


async def test_text_input_returns_typed_text_on_enter() -> None:
    """Enter in the field submits the typed value."""
    app = DialogApp(TextInput("Worker name", "Name"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        for character in "north-ridge":
            await pilot.press(character)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert app.results == ["north-ridge"]


async def test_text_input_ok_button_returns_the_value() -> None:
    """The OK button submits the field's current value; Cancel gives None."""
    app = DialogApp(TextInput("Worker name", "Name"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        for character in "north":
            await pilot.press(character)
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause()
        assert app.results == ["north"]
        await pilot.press("p")
        await pilot.pause()
        await pilot.click("#cancel")
        await pilot.pause()
        assert app.results == ["north", None]


async def test_text_input_escape_gives_none() -> None:
    """Escape cancels: the callback receives None."""
    app = DialogApp(TextInput("Worker name", "Name"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.results == [None]


async def test_text_input_secret_masks_and_placeholder_never_returns() -> None:
    """secret=True masks the field; a placeholder shows but is not a value."""
    app = DialogApp(TextInput("API key", "Key", placeholder="paste the key", secret=True))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        field = app.screen.query_one("#value", Input)
        assert field.password, "the field masks its text"
        assert field.placeholder == "paste the key"
        for character in "hunter2":
            await pilot.press(character)
        await pilot.pause()
        assert field.value == "hunter2"
        await pilot.press("enter")
        await pilot.pause()
        assert app.results == ["hunter2"]


async def test_text_input_initial_value_returned_untouched() -> None:
    """An initial value is submitted exactly as it was given."""
    app = DialogApp(TextInput("Worker name", "Name", value="north-ridge"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        assert app.screen.query_one("#value", Input).value == "north-ridge"
        await pilot.press("enter")  # untouched
        await pilot.pause()
        assert app.results == ["north-ridge"]


async def test_text_input_lies_inside_an_80x24_screen() -> None:
    """The input dialog's controls are reachable on a small screen."""
    app = DialogApp(TextInput("Worker name", "Name"))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("p")
        await pilot.pause()
        assert_layout(app)
        assert app.screen.query_one("#dialog").region.width >= 20
