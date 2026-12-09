"""Tests for the pane framework: the registry, the ten panes, LogsPane, HelpPane, and screenshots.

A sample app loads the frozen token sheet, mounts one pane into a main
container and subscribes to ``HotZone.Selected`` so tests can prove that
disabled or local widgets post nothing to the shell.
"""

from __future__ import annotations

from pathlib import Path

from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.visual import visualize
from textual.widgets import Input, RichLog, Static

from basalt_worker.constants import BRIDGE_AGENT, __version__
from basalt_worker.engine.events import (
    AlertEvent,
    EngineEvent,
    HordeEvent,
    JobEvent,
    LogEvent,
    StatsEvent,
    WorkerEvent,
)
from basalt_worker.tui.messages import PANE_NAMES, BridgeMessage
from basalt_worker.tui.panes import PANES, LogsPane, Pane, pane_class
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import HotZone
from tests.tui.layout import assert_layout

ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts" / "panes-shell"
THEME_PATH = "../../basalt_worker/tui/theme.tcss"

STUB_NAMES = ("engine", "settings")  # both panes remain intentionally unbuilt

TITLES = {
    "dashboard": "Dashboard",
    "horde": "Horde",
    "jobs": "Jobs",
    "worker": "Worker",
    "engine": "Engine",
    "engine_config": "Engine config & weights",
    "model_card": "Model card",
    "settings": "Settings",
    "logs": "Log",
    "help": "Help",
}


class PaneApp(App[None]):
    """One pane in a main container, with the theme; records every HotZone activation."""

    AUTO_FOCUS = None
    BINDINGS: list = []
    CSS_PATH = THEME_PATH

    def __init__(self, name: str, *, log_path: Path | None = None) -> None:
        super().__init__()
        self.pane_name = name
        self.selected: list[HotZone.Selected] = []
        self.bridge: list[Message] = []
        cls = pane_class(name)
        if cls is LogsPane:
            self.pane = LogsPane(log_path, id="pane-under-test")  # default: no file, no machine path anywhere (G6)
        elif name == "engine_config":
            self.pane = cls()
        else:
            self.pane = cls(id="pane-under-test")

    def compose(self) -> ComposeResult:
        with Vertical(id="main"):
            yield self.pane

    async def on_event(self, message: Message) -> None:
        """Record every bridge message that reaches the shell; panes must act only through those."""
        if isinstance(message, BridgeMessage):
            self.bridge.append(message)
        await super().on_event(message)

    def on_hot_zone_selected(self, event: HotZone.Selected) -> None:
        self.selected.append(event)


class NarrowLogApp(PaneApp):
    """The Log pane in a 40-column main area: a long line has to wrap."""

    CSS = """
    #main {
        width: 40;
    }
    """


def plain(widget: Static) -> str:
    """The widget's rendered plain text (styles stripped)."""
    return visualize(widget, widget.render()).plain


def populated_store() -> Store:
    """A store carrying a handful of applied events (a populated UiState for screenshots)."""
    store = Store()
    store.apply(WorkerEvent(state="online", detail=""))
    store.apply(EngineEvent(state="ready"))
    store.apply(HordeEvent(kind="worker", payload={"id": "w-1", "name": "north-ridge", "kudos": 12.5}))
    store.apply(StatsEvent(snapshot={"kudos": 12.5, "uptime_s": 3600}))
    store.apply(JobEvent(kind="started", job_id="j-1", job_kind="prompt", model="Basalt-13B", detail="warming up"))
    store.apply(JobEvent(kind="submitted", job_id="j-1", detail="done", kudos=1.5))
    store.apply(AlertEvent(level="info", title="Welcome", body="The bridge is running.", key="welcome"))
    store.apply(LogEvent(level="info", message="worker online"))
    store.apply(LogEvent(level="warning", message="engine answered slowly"))
    store.apply(LogEvent(level="error", message="pop refused: engine not ready"))
    return store


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #


def test_registry_has_exactly_the_pane_names_in_order() -> None:
    """PANES maps exactly the PANE_NAMES keys, in display order."""
    assert list(PANES) == list(PANE_NAMES)


def test_every_pane_is_a_pane_subclass_with_name_and_title() -> None:
    """Every registered class subclasses Pane and carries its NAME and TITLE."""
    for name in PANE_NAMES:
        cls = pane_class(name)
        assert issubclass(cls, Pane)
        assert name == cls.NAME
        assert TITLES[name] == cls.TITLE


def test_pane_class_unknown_name_raises_key_error() -> None:
    """An unknown name raises KeyError."""
    try:
        pane_class("not-a-pane")
    except KeyError:
        pass  # expected
    else:
        raise AssertionError("pane_class('not-a-pane') must raise KeyError")


def test_importing_the_package_imports_all_ten_modules() -> None:
    """Importing basalt_worker.tui.panes imports all ten pane modules."""
    import sys

    import basalt_worker.tui.panes  # noqa: F401 - the import is the point

    for name in PANE_NAMES:
        assert f"basalt_worker.tui.panes.{name}" in sys.modules


# --------------------------------------------------------------------------- #
# Mounting and stubs
# --------------------------------------------------------------------------- #


async def test_every_pane_mounts_with_its_title_line() -> None:
    """The pane's first line is the section title carrying the pane's TITLE."""
    for name in PANE_NAMES:
        app = PaneApp(name)
        async with app.run_test(size=(80, 24)):
            title = app.pane.query_one("#pane-title", Static)
            assert plain(title) == TITLES[name]


async def test_stub_render_state_changes_nothing() -> None:
    """A stub's render_state leaves its content untouched."""
    for name in STUB_NAMES:
        app = PaneApp(name)
        async with app.run_test(size=(80, 24)):
            body = app.pane.query_one("Vertical > .muted", Static)
            before = plain(body)
            widget_count = len(app.pane.walk_children())
            app.pane.render_state(populated_store().state)
            assert plain(body) == before
            assert plain(body) == "This pane is not built yet."
            assert len(app.pane.walk_children()) == widget_count


# --------------------------------------------------------------------------- #
# Layout
# --------------------------------------------------------------------------- #


async def test_every_pane_passes_layout_at_both_sizes() -> None:
    """All ten panes keep every interactive widget reachable at 80×24 and 200×60."""
    for name in PANE_NAMES:
        for size in ((80, 24), (200, 60)):
            app = PaneApp(name)
            async with app.run_test(size=size):
                assert_layout(app)


# --------------------------------------------------------------------------- #
# LogsPane
# --------------------------------------------------------------------------- #


def log_lines(app: PaneApp) -> list[str]:
    """The log's rendered lines."""
    return [strip.text for strip in app.pane.query_one("#log", RichLog).lines]


async def test_logs_lines_append_in_order() -> None:
    """render_state appends the stored lines in order, level first."""
    app = PaneApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="debug", message="debug line"))
        store.apply(LogEvent(level="info", message="info line"))
        store.apply(LogEvent(level="warning", message="warning line"))
        store.apply(LogEvent(level="error", message="error line"))
        app.pane.render_state(store.state)
        await pilot.pause()
        assert log_lines(app) == [
            "INFO info line",
            "WARNING warning line",
            "ERROR error line",
        ], "the default INFO level hides the DEBUG line"


async def test_logs_level_filter_cycles_and_filters() -> None:
    """Each activation of #level cycles DEBUG → INFO → WARNING → ERROR → DEBUG and refilters."""
    app = PaneApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="debug", message="debug line"))
        store.apply(LogEvent(level="info", message="info line"))
        store.apply(LogEvent(level="warning", message="warning line"))
        store.apply(LogEvent(level="error", message="error line"))
        pane = app.pane
        pane.render_state(store.state)
        await pilot.pause()
        zone = pane.query_one("#level", HotZone)
        assert plain(zone) == "Level: INFO", "the filter starts at INFO"

        await pilot.click("#level")
        await pilot.pause()
        assert plain(zone) == "Level: WARNING"
        assert log_lines(app) == ["WARNING warning line", "ERROR error line"]

        await pilot.click("#level")
        await pilot.pause()
        assert plain(zone) == "Level: ERROR"
        assert log_lines(app) == ["ERROR error line"]

        await pilot.click("#level")
        await pilot.pause()
        assert plain(zone) == "Level: DEBUG"
        assert len(log_lines(app)) == 4, "DEBUG shows everything"

        await pilot.click("#level")
        await pilot.pause()
        assert plain(zone) == "Level: INFO"
        assert log_lines(app) == ["INFO info line", "WARNING warning line", "ERROR error line"]


async def test_logs_text_filter_is_a_case_insensitive_substring() -> None:
    """The text filter matches case-insensitively and rewrites the view."""
    app = PaneApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="info", message="worker online"))
        store.apply(LogEvent(level="warning", message="WORKER answered slowly"))
        store.apply(LogEvent(level="error", message="pop refused"))
        app.pane.render_state(store.state)
        await pilot.pause()
        assert len(log_lines(app)) == 3
        field = app.pane.query_one("#filter", Input)
        field.focus()
        await pilot.pause()
        for character in "worker":
            await pilot.press(character)
        await pilot.pause()
        assert field.value == "worker"
        assert log_lines(app) == ["INFO worker online", "WARNING WORKER answered slowly"]


async def test_logs_second_render_state_appends_only_new_lines() -> None:
    """A second render_state with no new events changes nothing; a new event appends exactly one line."""
    app = PaneApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="info", message="first"))
        app.pane.render_state(store.state)
        await pilot.pause()
        assert log_lines(app) == ["INFO first"]

        app.pane.render_state(store.state)  # nothing new
        await pilot.pause()
        assert log_lines(app) == ["INFO first"]

        store.apply(LogEvent(level="error", message="second"))
        app.pane.render_state(store.state)
        await pilot.pause()
        assert log_lines(app) == ["INFO first", "ERROR second"]


async def test_logs_secret_is_redacted() -> None:
    """A named secret in a log message is redacted before it is shown (G2)."""
    app = PaneApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="info", message='connected with apikey: "hunter2-not-a-real-key"'))
        app.pane.render_state(store.state)
        await pilot.pause()
        assert log_lines(app) == ['INFO connected with apikey: "***"']


async def test_logs_path_hint_shows_the_given_path(tmp_path: Path) -> None:
    """The hint line names the session's log file, or says there is none."""
    log_path = tmp_path / "session.log"
    app = PaneApp("logs", log_path=log_path)
    async with app.run_test(size=(80, 24)):
        assert plain(app.pane.query_one("#log-hint", Static)) == f"Log file: {log_path}"
    bare = PaneApp("logs")
    async with bare.run_test(size=(80, 24)):
        assert plain(bare.pane.query_one("#log-hint", Static)) == "No log file in this session"


async def test_logs_pane_posts_no_bridge_message() -> None:
    """The controls are local state: using them posts no bridge message to the shell."""
    app = PaneApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.click("#level")
        await pilot.click("#autoscroll")
        await pilot.pause()
        assert app.bridge == []  # widget-local Selected bubbles, but no BridgeMessage is posted


#: A line far wider than any pane: thirty words after the level.
LONG_WORDS = " ".join(["word"] * 30 + ["end"])


def log_words(app: PaneApp) -> list[str]:
    """Every word the log shows, its wrapped lines joined."""
    return " ".join(line.strip() for line in log_lines(app)).split()


async def test_logs_a_line_wider_than_the_pane_wraps_and_never_scrolls_sideways() -> None:
    """A long line wraps at the log's own width: every word shows once, nothing scrolls sideways.

    A RichLog wraps only down to its ``min_width`` — 78 by default, so in a narrow pane a
    line of sixty cells stayed on one row and ran past the edge behind a scrollbar.
    """
    app = NarrowLogApp("logs")
    async with app.run_test(size=(80, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="info", message=LONG_WORDS))
        app.pane.render_state(store.state)
        await pilot.pause()
        await pilot.pause()
        log = app.pane.query_one("#log", RichLog)
        assert log.show_horizontal_scrollbar is False
        assert all(strip.cell_length <= log.scrollable_content_region.width for strip in log.lines)
        assert log_words(app) == ["INFO", *(["word"] * 30), "end"]


async def test_logs_rewraps_when_the_pane_gets_narrower() -> None:
    """Lines written while the pane was wide are rewritten at the new width: none is cut or doubled.

    A RichLog wraps a line as it is written; after a resize it keeps the old breaks unless
    the view is written again.
    """
    app = PaneApp("logs")
    async with app.run_test(size=(100, 24)) as pilot:
        store = Store()
        store.apply(LogEvent(level="info", message=LONG_WORDS))
        app.pane.render_state(store.state)
        await pilot.pause()
        await pilot.pause()
        wide = len(log_lines(app))
        await pilot.resize_terminal(50, 24)
        await pilot.pause()
        await pilot.pause()
        log = app.pane.query_one("#log", RichLog)
        assert len(log_lines(app)) > wide, "a narrower pane takes more wrapped lines"
        assert log.show_horizontal_scrollbar is False
        assert all(strip.cell_length <= log.scrollable_content_region.width for strip in log.lines)
        assert log_words(app) == ["INFO", *(["word"] * 30), "end"]


# --------------------------------------------------------------------------- #
# HelpPane
# --------------------------------------------------------------------------- #


async def test_help_keys_table_lists_the_pane_keys_in_order() -> None:
    """1–9 and 0 map to the pane titles in PANE_NAMES order; a registry name never shows."""
    app = PaneApp("help")
    async with app.run_test(size=(200, 60)):
        keys = plain(app.pane.query_one("#keys", Static))
        digits = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "0")
        for key, name in zip(digits, PANE_NAMES, strict=True):
            assert f"{key}  open the {pane_class(name).TITLE} pane" in keys
        assert "engine_config" not in keys and "model_card" not in keys  # titles, not names
        for row in (
            "s  start/stop the worker",
            "r  refresh",
            "?  this help",
            "q  quit (asks first)",
            "tab / shift+tab  move the focus",
            "enter / space  activate",
        ):
            assert row in keys


async def test_help_mouse_sentence_is_shown() -> None:
    """The dialect's promise appears word for word."""
    app = PaneApp("help")
    async with app.run_test(size=(200, 60)):
        sentence = plain(app.pane.query_one("#mouse-sentence", Static))
        assert sentence == (
            "Everything that highlights when you point at it is clickable — list rows tint, cards and buttons carry a border."
        )


async def test_help_legend_widgets_exist_and_are_disabled() -> None:
    """The legend shows one of each shared widget, all disabled."""
    from basalt_worker.tui.widgets import ClickableRow, Pill, Sparkline, StatusCard

    app = PaneApp("help")
    async with app.run_test(size=(200, 60)):
        legend = app.pane.query_one("#legend")
        assert legend.query_one("#legend-button", HotZone).disabled
        assert legend.query_one("#legend-card", StatusCard).disabled
        assert legend.query_one("#legend-row", ClickableRow).disabled
        pills = legend.query(Pill)
        assert len(pills) == len(Pill.LEVELS) == 6
        assert all(pill.disabled for pill in pills)
        assert legend.query_one(Sparkline).disabled


async def test_help_legend_activation_posts_nothing() -> None:
    """Clicking or pressing enter on a legend widget posts nothing to the shell."""
    app = PaneApp("help")
    async with app.run_test(size=(200, 60)) as pilot:
        await pilot.click("#legend-button")
        await pilot.click("#legend-card")
        await pilot.click("#legend-row")
        await pilot.press("enter")
        await pilot.pause()
        assert app.selected == []


async def test_help_identity_line_shows_version_and_bridge_agent() -> None:
    """The identity line carries the version and the frozen bridge agent, read-only."""
    app = PaneApp("help")
    async with app.run_test(size=(200, 60)):
        identity = plain(app.pane.query_one("#identity", Static))
        assert f"BasaltWorker v{__version__}" in identity
        assert f"bridge agent {BRIDGE_AGENT}" in identity
        assert "cannot be changed" in identity


# --------------------------------------------------------------------------- #
# Screenshots (tests/artifacts/panes-shell/, git-ignored)
# --------------------------------------------------------------------------- #


async def test_one_screenshot_per_pane_is_written() -> None:
    """Every pane is captured with a populated UiState into tests/artifacts/panes-shell/<name>.svg."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    for name in PANE_NAMES:
        app = PaneApp(name)
        async with app.run_test(size=(80, 24)) as pilot:
            app.pane.render_state(populated_store().state)
            await pilot.pause()
            written = app.save_screenshot(filename=f"{name}.svg", path=str(ARTIFACTS_DIR))
            assert Path(written).is_file()
            assert Path(written).read_text(encoding="utf-8").lstrip().startswith("<")


def test_all_ten_screenshots_exist() -> None:
    """The artifact folder holds one SVG per pane (written by the screenshot test)."""
    missing = [name for name in PANE_NAMES if not (ARTIFACTS_DIR / f"{name}.svg").is_file()]
    assert not missing, f"missing screenshots: {missing}"
