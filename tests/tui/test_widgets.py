"""Tests for the interface's visual dialect: the token sheet and the five shared widgets.

Booting an app with ``CSS_PATH`` pointed at ``theme.tcss`` proves the sheet
parses (a stylesheet error fails ``run_test``); every test therefore exercises
the frozen token sheet as a side effect.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.visual import visualize
from textual.widget import Widget

from basalt_worker.tui.messages import AlertDismiss, BridgeMessage, PaneOpen
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill, Sparkline, StatusCard

ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts"
THEME_PATH = Path(__file__).resolve().parent.parent.parent / "basalt_worker" / "tui" / "theme.tcss"

#: Every variable the contract names in the sheet's section (1), without the ``$`` prefix.
THEME_VARIABLES = frozenset(
    {
        "hot-border",
        "hot-background",
        "hot-background-hover",
        "hot-border-focus",
        "card-background",
        "card-title",
        "muted",
        "good",
        "warn",
        "bad",
        "neutral",
    }
)


class Gallery(App[None]):
    """Sample app loading the frozen token sheet, with one of each shared widget."""

    AUTO_FOCUS = "*"
    CSS_PATH = "../../basalt_worker/tui/theme.tcss"

    def __init__(self) -> None:
        super().__init__()
        self.selected: list[HotZone.Selected] = []
        self.bridge: list[BridgeMessage] = []

    def compose(self) -> ComposeResult:
        yield HotZone("zone", id="zone", message=lambda: PaneOpen("dashboard"))
        yield StatusCard("title", "value", "hint", id="card")
        with VerticalScroll(id="scroller"):
            yield ClickableRow(("a", "b"), id="row")
        yield Pill("stopping", "warn", id="pill")
        yield Sparkline((1.0, 2.0, 4.0), width=8, id="spark")

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        self.selected.append(event)

    def on_pane_open(self, event: PaneOpen) -> None:
        self.bridge.append(event)


class FactoryApp(App[None]):
    """A single zone whose message factory takes an argument."""

    AUTO_FOCUS = "*"
    CSS_PATH = "../../basalt_worker/tui/theme.tcss"

    def __init__(self) -> None:
        super().__init__()
        self.dismissed: list[AlertDismiss] = []

    def compose(self) -> ComposeResult:
        yield HotZone("dismiss", id="zone", message=lambda: AlertDismiss("alert-1"))

    def on_alert_dismiss(self, event: AlertDismiss) -> None:
        self.dismissed.append(event)


class DisabledApp(App[None]):
    """A single disabled zone (with a message factory, to prove it never fires)."""

    AUTO_FOCUS = "*"
    CSS_PATH = "../../basalt_worker/tui/theme.tcss"

    def __init__(self) -> None:
        super().__init__()
        self.selected: list[HotZone.Selected] = []
        self.bridge: list[BridgeMessage] = []

    def compose(self) -> ComposeResult:
        yield HotZone(
            "off",
            id="zone",
            disabled=True,
            message=lambda: AlertDismiss("never"),
        )

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        self.selected.append(event)

    def on_alert_dismiss(self, event: AlertDismiss) -> None:
        self.bridge.append(event)


class RestStateApp(App[None]):
    """A zone with no auto-focus, so its styles can be read at rest."""

    AUTO_FOCUS = None
    CSS_PATH = "../../basalt_worker/tui/theme.tcss"

    def compose(self) -> ComposeResult:
        yield HotZone("calm", id="zone")


def plain_text(widget: Widget) -> str:
    """The widget's rendered plain text (styles stripped)."""
    return visualize(widget, widget.render()).plain


# --------------------------------------------------------------------------- #
# HotZone activation
# --------------------------------------------------------------------------- #


async def test_click_posts_selected_and_message() -> None:
    """Clicking a zone posts Selected (with control/hot_zone) and the bridge message."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.click("#zone")
        await pilot.pause()
        zone = app.query_one("#zone", HotZone)
        assert [event.hot_zone for event in app.selected] == [zone]
        assert [event.control for event in app.selected] == [zone]
        assert [message.pane for message in app.bridge] == ["dashboard"]


async def test_enter_and_space_activate() -> None:
    """Both key bindings activate the focused zone like a click does."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        zone = app.query_one("#zone", HotZone)
        assert app.focused is zone  # the app focuses the first focusable on mount
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.selected) == 1
        await pilot.press("space")
        await pilot.pause()
        assert len(app.selected) == 2
        assert [message.pane for message in app.bridge] == ["dashboard", "dashboard"]


async def test_disabled_zone_posts_nothing() -> None:
    """A disabled zone posts nothing: not by click, not by key, not even directly."""
    app = DisabledApp()
    async with app.run_test(size=(80, 24)) as pilot:
        zone = app.query_one("#zone", HotZone)
        await pilot.click("#zone")
        await pilot.pause()
        zone.focus()  # a disabled widget cannot take focus...
        await pilot.pause()
        assert app.focused is not zone
        await pilot.press("enter")
        await pilot.pause()
        zone.action_select()  # ...and the activation guard blocks direct calls
        await pilot.pause()
        assert app.selected == []
        assert app.bridge == []
        assert zone.has_class("-disabled")  # the sheet's -disabled rule can match


async def test_two_activations_give_distinct_instances() -> None:
    """Every activation posts fresh message instances, never a reused one."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.click("#zone")
        await pilot.click("#zone")
        await pilot.pause()
        assert len(app.selected) == 2
        assert app.selected[0] is not app.selected[1]
        assert len(app.bridge) == 2
        assert app.bridge[0] is not app.bridge[1]


async def test_message_factory_with_arguments() -> None:
    """The factory is called on activation and its argument reaches the message."""
    app = FactoryApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.click("#zone")
        await pilot.pause()
        assert [message.key for message in app.dismissed] == ["alert-1"]


# --------------------------------------------------------------------------- #
# StatusCard
# --------------------------------------------------------------------------- #


async def test_status_card_renders_three_lines() -> None:
    """The card renders title, value and hint stacked, with the token-styled title."""
    app = Gallery()
    async with app.run_test(size=(80, 24)):
        card = app.query_one("#card", StatusCard)
        assert plain_text(card) == "title\nvalue\nhint"
        # The sheet's $card-title token styles the title line (bold), like .section-title.
        # Rendering resolves the tag, which would fail loudly if the sheet
        # did not define $card-title.
        assert card.render().spans[0].style == "bold $card-title"


async def test_status_card_rerenders_on_reactive_change() -> None:
    """Changing a reactive re-renders the card."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        card = app.query_one("#card", StatusCard)
        card.value = "replaced"
        await pilot.pause()
        assert plain_text(card) == "title\nreplaced\nhint"
        card.hint = "advised"
        card.title = "renamed"
        await pilot.pause()
        assert plain_text(card) == "renamed\nreplaced\nadvised"


async def test_status_card_escapes_markup() -> None:
    """Markup in data shows literally: no spans, no styling from the value."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        card = app.query_one("#card", StatusCard)
        card.value = "[b]x[/]"
        await pilot.pause()
        content = card.render()
        assert "[b]x[/]" in plain_text(card)
        # Only the title span exists; the markup-looking value produced none.
        assert [span.style for span in content.spans] == ["bold $card-title"]


# --------------------------------------------------------------------------- #
# ClickableRow
# --------------------------------------------------------------------------- #


async def test_clickable_row_renders_cells() -> None:
    """Cells render joined by two spaces and react to reactive changes."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        row = app.query_one("#row", ClickableRow)
        assert plain_text(row) == "a  b"
        row.cells = ("left", "middle", "right")
        await pilot.pause()
        assert plain_text(row) == "left  middle  right"


async def test_clickable_row_escapes_markup() -> None:
    """Markup in cells shows literally."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        row = app.query_one("#row", ClickableRow)
        row.cells = ("[i]tip[/]",)
        await pilot.pause()
        assert plain_text(row) == "[i]tip[/]"


async def test_clickable_row_toggles_selected() -> None:
    """set_selected toggles exactly the 'selected' class, styled by the sheet."""
    app = Gallery()
    async with app.run_test(size=(80, 24)):
        row = app.query_one("#row", ClickableRow)
        assert not row.has_class("selected")
        row.set_selected(True)
        assert row.has_class("selected")
        # The sheet gives the selected look a background different from the rest state.
        assert row.styles.background != app.query_one("#zone", HotZone).styles.background
        row.set_selected(False)
        assert not row.has_class("selected")


async def test_clickable_rows_are_rows_not_boxes() -> None:
    """A list row wears no border at rest and stays one line tall; it highlights where a card is a box."""
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        row = app.query_one("#row", ClickableRow)
        zone = app.query_one("#zone", HotZone)
        assert row.styles.border.top[0] == ""  # no border at rest …
        assert zone.styles.border.top[0] in ("round", "heavy")  # … where a card or button is a box (at rest or focused)
        assert row.size.height == 1  # ten sidebar entries must not turn into a cage
        at_rest = row.styles.background
        row.set_selected(True)
        await pilot.pause()
        assert row.styles.background != at_rest and row.size.height == 1  # highlighted, nothing moved


# --------------------------------------------------------------------------- #
# Pill
# --------------------------------------------------------------------------- #


async def test_pill_starts_on_the_requested_level() -> None:
    """A pill carries exactly its level class and renders its (escaped) text."""
    app = Gallery()
    async with app.run_test(size=(80, 24)):
        pill = app.query_one("#pill", Pill)
        assert pill.has_class("level-warn")
        assert plain_text(pill) == "stopping"


async def test_pill_set_swaps_levels() -> None:
    """set() replaces text and level; exactly one level-* class stays present."""
    pill = Pill("starting", "ok")
    assert pill.has_class("level-ok")
    pill.set("paused", "error")
    assert pill.has_class("level-error")
    present = [name for name in Pill.LEVELS if pill.has_class(f"level-{name}")]
    assert present == ["error"]
    assert plain_text(pill) == "paused"
    pill.set("[b]x[/]", "muted")
    assert plain_text(pill) == "[b]x[/]"


async def test_pill_rejects_unknown_levels() -> None:
    """Both the constructor and set() raise ValueError outside LEVELS."""
    with pytest.raises(ValueError):
        Pill("x", "catastrophic")
    pill = Pill("x")
    with pytest.raises(ValueError):
        pill.set("x", "ok+")
    # A rejected set() leaves the pill untouched.
    assert pill.has_class("level-neutral")


class PillRow(App[None]):
    """One enabled pill per level, side by side, so the sheet's colours can be read."""

    CSS_PATH = "../../basalt_worker/tui/theme.tcss"

    def compose(self) -> ComposeResult:
        with Horizontal():
            for level in Pill.LEVELS:
                yield Pill(level, level, id=f"pill-{level}")


async def test_every_pill_level_has_its_own_look_in_the_default_theme() -> None:
    """Six levels, six distinguishable grounds; the muted pill alone puts dark text on its light ground.

    The theme's own accent is the same orange as its warning: an info pill styled with the accent
    would be indistinguishable from a warning, which on a status pill is the one confusion that matters.
    """
    app = PillRow()
    async with app.run_test(size=(80, 6)):
        looks = {level: app.query_one(f"#pill-{level}", Pill).styles for level in Pill.LEVELS}
    assert len({styles.background for styles in looks.values()}) == len(Pill.LEVELS)  # no two share a ground
    assert len({styles.color for styles in looks.values()}) == 2  # the five coloured pills share a text colour …
    assert sum(styles.color == looks["muted"].color for styles in looks.values()) == 1  # … and the muted one does not


async def test_pill_is_not_focusable() -> None:
    """Pills are not focusable: the gallery's first focusable is the zone."""
    app = Gallery()
    async with app.run_test(size=(80, 24)):
        assert not app.query_one("#pill", Pill).can_focus
        assert isinstance(app.focused, HotZone)


async def test_pill_and_sparkline_mirror_disabled_state() -> None:
    """Setting `disabled` toggles the sheet's `-disabled` class on Pill and Sparkline."""
    pill = Pill("x")
    pill.disabled = True
    assert pill.has_class("-disabled")
    pill.disabled = False
    assert not pill.has_class("-disabled")
    spark = Sparkline()
    spark.disabled = True
    assert spark.has_class("-disabled")
    spark.disabled = False
    assert not spark.has_class("-disabled")


# --------------------------------------------------------------------------- #
# Sparkline
# --------------------------------------------------------------------------- #


async def test_sparkline_scales_to_the_tallest() -> None:
    """Bars scale to the peak: the peak becomes the tallest bar."""
    assert Sparkline((1.0, 2.0, 4.0), width=8).render() == "▃▅█"


async def test_sparkline_truncates_to_width() -> None:
    """Only the last `width` values are rendered."""
    assert Sparkline(range(10), width=3).render() == "▆▇█"  # values 7, 8, 9, peak 9
    assert Sparkline(range(10), width=10).render() == "▁▂▃▃▄▅▆▆▇█"


async def test_sparkline_flat_series_is_mid_height() -> None:
    """A flat non-zero series renders mid-height bars."""
    assert Sparkline((3.0, 3.0, 3.0), width=8).render() == "▅▅▅"


async def test_sparkline_all_zero_series_is_the_lowest_bar() -> None:
    """An all-zero series renders the lowest bar."""
    assert Sparkline((0.0, 0.0, 0.0, 0.0), width=8).render() == "▁▁▁▁"


async def test_sparkline_empty_series_is_dots() -> None:
    """An empty series renders "·" * min(width, 3)."""
    assert Sparkline((), width=20).render() == "···"
    assert Sparkline((), width=2).render() == "··"


async def test_sparkline_reacts_to_series_change() -> None:
    """Assigning a new series re-renders the sparkline."""
    spark = Sparkline((), width=5)
    assert spark.render() == "···"
    spark.series = (5.0, 1.0)
    assert spark.render() == "█▂"


async def test_sparkline_is_not_focusable() -> None:
    """Sparklines are not focusable."""
    assert not Sparkline().can_focus


# --------------------------------------------------------------------------- #
# Token sheet
# --------------------------------------------------------------------------- #


async def test_token_sheet_parses_and_defines_all_variables() -> None:
    """The sheet parses (run_test succeeded) and declares every section-(1) variable.

    A stylesheet error would fail ``run_test``, and an *undefined* variable
    reference would fail at parse time, so reaching this point proves the sheet
    parses and every variable it references resolves. Textual substitutes
    declared variables during parsing (it does not keep them in
    ``app.get_css_variables()``, which holds theme variables only), so the
    declarations are checked against the file itself.
    """
    app = Gallery()
    async with app.run_test(size=(80, 24)):
        source = THEME_PATH.read_text(encoding="utf-8")
        declared = set(re.findall(r"^\$([a-z][a-z0-9-]*)\s*:", source, flags=re.MULTILINE))
        missing = THEME_VARIABLES - declared
        assert not missing, f"theme.tcss is missing variables: {sorted(missing)}"


async def test_sheet_gives_hot_zone_rest_and_focus_borders() -> None:
    """A zone has a visible border at rest and a different one while focused."""
    app = RestStateApp()
    async with app.run_test(size=(80, 24)) as pilot:
        zone = app.query_one("#zone", HotZone)
        rest = zone.styles.border
        assert bool(rest), "a zone must have a visible border at rest"
        assert rest.top[0] == "round"
        zone.focus()
        await pilot.pause()
        focused = zone.styles.border
        assert focused.top[0] == "heavy"
        assert focused.top[1] != rest.top[1], "the focus border must be highlighted"


# --------------------------------------------------------------------------- #
# Gallery screenshot
# --------------------------------------------------------------------------- #


async def test_gallery_screenshot_is_written() -> None:
    """The gallery screenshot lands in tests/artifacts/widgets.svg."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    app = Gallery()
    async with app.run_test(size=(80, 24)) as pilot:
        app.query_one("#zone", HotZone).focus()
        await pilot.pause()
        written = app.save_screenshot(filename="widgets.svg", path=str(ARTIFACTS_DIR))
        assert Path(written) == ARTIFACTS_DIR / "widgets.svg"
        svg = ARTIFACTS_DIR / "widgets.svg"
        assert svg.is_file()
        assert svg.read_text(encoding="utf-8").lstrip().startswith("<")
