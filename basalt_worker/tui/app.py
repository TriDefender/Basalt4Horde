"""The shell: the :class:`BridgeApp` every pane runs in.

The shell owns the chrome — header (title, worker name, the two state pills, the kudos
line), the sidebar of pane entries, the footer of key bindings, and the too-small
overlay — and the sixteen message handlers the interface's widgets talk to. It never
touches the runtime directly: everything goes through :class:`~basalt_worker.engine.ports.SupervisorPort`
(so tests run a fake) and through the :class:`~basalt_worker.tui.store.Store`, whose
reduced :class:`~basalt_worker.tui.store.UiState` is the only thing the panes see.

Dispatch wiring: every :class:`~basalt_worker.tui.messages.BridgeMessage` subclass names
its App method in its ``handler`` attribute; at import time this module binds each
message class's Textual ``handler_name`` (``on_<message_name>``) to a tiny dispatcher
that awaits that method, so no ``on_…`` name is ever written by hand. The store is
mutated only by handlers here; every mutation ends in :meth:`BridgeApp._refresh_ui`,
which repaints the chrome and hands the new state to the current pane.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import Any, TypeVar

from pydantic import ValidationError
from textual import events, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.geometry import Size
from textual.markup import escape
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Static

from basalt_worker.adapters import basalt_config
from basalt_worker.adapters.basalt_client import BasaltError
from basalt_worker.adapters.basalt_config import BasaltConfig, ConfigConflictError, ConfigIssue, WeightFile
from basalt_worker.adapters.horde_client import HordeClient, HordeError
from basalt_worker.config import paths
from basalt_worker.config.settings import CardOverrideSettings, HordeSettings, Settings
from basalt_worker.config.store import Secrets, SettingsError, load_secrets, save_secrets
from basalt_worker.engine.events import AlertEvent, Event, LogEvent
from basalt_worker.engine.ports import EngineError, SupervisorPort, WorkerRefused
from basalt_worker.i18n import state_label, tr, use_language
from basalt_worker.tui.levels import engine_pill_level, worker_pill_level
from basalt_worker.tui.messages import (
    AlertDismiss,
    BridgeMessage,
    CardOverride,
    EngineAction,
    EngineConfigSave,
    EngineConfigSelect,
    FirstRunDone,
    JobSelect,
    PaneOpen,
    PrivacyToggle,
    Refresh,
    SettingsSave,
    WorkerDelete,
    WorkerInfoSave,
    WorkerMaintenance,
    WorkerStart,
    WorkerStop,
)
from basalt_worker.tui.modals import Confirm, TextInput
from basalt_worker.tui.panes import Pane, pane_class
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill
from basalt_worker.tui.widgets.hot_zone import localized_bindings

__all__ = ["BridgeApp", "ErrorDialog", "bridge_error_text"]

ResultT = TypeVar("ResultT")
CommandT = TypeVar("CommandT", bound=Message)
_CREDENTIAL_INSTALL_TIMEOUT_S = 45.0

#: The smallest terminal the interface is laid out for; below it the overlay takes over.
MIN_SIZE = (80, 24)

#: The engine actions that ask before they run: the translation keys of the dialog title and the sentence saying what happens.
_ENGINE_ACTION_CONFIRMATIONS: dict[str, tuple[str, str]] = {
    "stop": ("shell.confirm.engine.stop.title", "shell.confirm.engine.stop.body"),
    "restart": ("shell.confirm.engine.restart.title", "shell.confirm.engine.restart.body"),
    "switch_model": ("shell.confirm.engine.switch_model.title", "shell.confirm.engine.switch_model.body"),
}


def bridge_error_text(exc: BaseException) -> tuple[str, str]:
    """Turn a bridge failure into the ``(title, body)`` of an error dialog.

    Pure and total: every input produces a pair, nothing raises.

    Args:
        exc: Whatever a port call or a file operation raised.

    Returns:
        A short dialog title and a body naming what was refused and why.
    """
    try:
        if isinstance(exc, WorkerRefused):
            return (tr("shell.error.refused"), exc.reason)
        if isinstance(exc, EngineError):
            return (tr("shell.error.action_refused", action=exc.action), exc.message)
        if isinstance(exc, HordeError):
            if exc.status == 0:
                return (tr("shell.error.horde_no_reply.title"), tr("shell.error.horde_no_reply.body"))
            return (
                tr("shell.error.horde_refused.title"),
                tr("shell.error.horde_refused.body", status=exc.status, rc=exc.rc, message=exc.message),
            )
        if isinstance(exc, ConfigConflictError):
            return (tr("shell.error.config_changed.title"), tr("shell.error.config_changed.body", detail=exc))
        if isinstance(exc, (SettingsError, ValidationError)):
            return (tr("shell.error.invalid_settings.title"), str(exc))
        if isinstance(exc, OSError):
            return (tr("shell.error.file_error.title"), f"{type(exc).__name__}: {exc}")
        return (type(exc).__name__, str(exc) or tr("shell.error.no_details"))
    except Exception as fallback:  # noqa: BLE001 - this function never raises
        return (type(fallback).__name__, tr("shell.error.no_details"))


def _error_alert_key(key: str, **values: object) -> str:
    """The alert dedup key of an error dialog: the English copy, whatever the display language."""
    with use_language("en"):
        return f"action-error:{tr(key, **values)}"


class ErrorDialog(ModalScreen[None]):
    """A one-button dialog: an error title, its body, and an OK button.

    Args:
        title: The dialog's title (plain text; rendered escaped).
        body: The error's body (plain text; rendered escaped).
    """

    AUTO_FOCUS = "#ok"
    BINDINGS = [("escape", "close", "Close")]
    #: English binding descriptions → translation keys, resolved when the dialog is built.
    BINDING_TEXT_KEYS = {"Close": "shell.key.close"}
    CSS = """
    ErrorDialog {
        align: center middle;
    }
    #dialog {
        border: round $border;
        background: $surface;
        padding: 1 2;
        width: auto;
        min-width: 20;
        max-width: 60;
        max-height: 20;
        margin: 1;
    }
    #body {
        margin-bottom: 1;
        max-height: 14;
    }
    """

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._bindings = localized_bindings(self._bindings, self.BINDING_TEXT_KEYS)
        self.title_text = title
        self.body_text = body

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(escape(self.title_text), id="title", classes="section-title")
            yield Static(escape(self.body_text), shrink=True, id="body")
            yield Button(escape(tr("shell.modal.ok")), id="ok")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Close on the OK button."""
        self.dismiss(None)

    def action_close(self) -> None:
        """Close (the ``escape`` binding)."""
        self.dismiss(None)


class UiChanged(Message):
    """Internal: the :class:`~basalt_worker.tui.store.UiState` changed; the shell repaints its chrome."""


class StopRequested(Message):
    """Internal: the stop confirm was answered with yes; carry the stop out."""

    def __init__(self, maintenance: bool | None, message: str | None) -> None:
        super().__init__()
        self.maintenance = maintenance
        self.message = message


class MaintenanceRequested(Message):
    """Internal: the maintenance-on confirm was answered with yes; carry it out."""

    def __init__(self, on: bool, message: str) -> None:
        super().__init__()
        self.on = on
        self.message = message


class DeleteRequested(Message):
    """Internal: the delete confirm was answered with yes; carry the deletion out."""

    def __init__(self, confirm_name: str) -> None:
        super().__init__()
        self.confirm_name = confirm_name


class EngineActionRequested(Message):
    """Internal: an engine action (confirmed or not) should run now."""

    def __init__(self, action: str, payload: object) -> None:
        super().__init__()
        self.action = action
        self.payload = payload


class QuitRequested(Message):
    """Internal: the quit confirm was answered with yes; exit once."""


def _background_write(
    action: Callable[[BridgeApp, CommandT], Awaitable[None]],
) -> Callable[[BridgeApp, CommandT], Awaitable[None]]:
    """Return to the message pump immediately. Serialize mutations, never replay them."""

    @wraps(action)
    async def schedule(app: BridgeApp, message: CommandT) -> None:
        if app._quit_requested:
            return
        previous = app._last_write
        if type(previous) is type(message) and previous is not None and vars(previous) == vars(message):
            return
        if app._pending_writes >= 32:
            app.add_alert(
                "warning",
                tr("shell.alert.queue_full.title"),
                tr("shell.alert.queue_full.body"),
                "command-queue",
            )
            return
        app._pending_writes += 1
        app._last_write = message
        app._update_request_status()

        async def run() -> None:
            try:
                async with app._write_lock:
                    if not app._quit_requested:
                        await action(app, message)
            except (HordeError, BasaltError, EngineError, WorkerRefused, OSError) as exc:
                if not app._quit_requested:
                    app._show_exception(exc)
            finally:
                app._pending_writes -= 1
                if app._last_write is message:
                    app._last_write = None
                app._update_request_status()

        app.run_worker(run(), group="operator-writes")

    return schedule


class BridgeApp(App[None]):
    """The BasaltWorker shell: header, sidebar, footer, the current pane, and the sixteen actions.

    Args:
        supervisor: The runtime seam; ``None`` runs the shell detached (every runtime
            action then shows the not-connected error and changes nothing).
        store: The state store; a fresh one on default settings when omitted.
        bus: The runtime event bus; given, the shell reduces its events into ``store``.
        horde_factory: Builds a horde client for one key (the shell closes what it builds).
        horde_key: The key the horde actions use.
        save_settings: Persists settings; ``None`` leaves changes session-only.
        log_path: The session's log file, shown by the Logs pane's hint line.
        runtime: A composed runtime; given, :func:`~basalt_worker.runtime.run_runtime`
            runs it in a worker and the app exits when it returns.
        first_run: Open on the Settings pane instead of the Dashboard — the entry point
            sets it when no horde key resolved: nothing can work until one is given.
    """

    CSS_PATH = "theme.tcss"

    #: No command palette: it offers Textual's own quit (which would skip the confirm and the
    #: drain) and theme switching; the Help pane lists every key this app answers, and that
    #: list is the whole truth.
    ENABLE_COMMAND_PALETTE = False

    CSS = """
    /* Yielded last, so that — once displayed — it covers the header and the footer as well. */
    #overlay {
        display: none;
        dock: top;
        width: 100%;
        height: 100%;
        background: $surface;
        padding: 1 2;
        content-align: center middle;
        text-align: center;
    }
    /* Docked widgets do not stack in Textual: every dock is anchored to a corner of its
       parent and only the undocked children get the space left over. A docked sidebar would
       therefore cover the header. The body is that undocked child: it fills the rows between
       the header and the footer and holds the sidebar and the main area side by side. */
    #body {
        height: 1fr;
    }
    #sidebar {
        width: 24;
        height: 1fr;
    }
    #sidebar .active-parent {
        color: $primary;
        text-style: bold;
    }
    #main {
        width: 1fr;
        height: 1fr;
    }
    #worker-name {
        width: auto;
        padding: 0 1;
    }
    #header-status {
        dock: right;
        width: auto;
        height: 1;
    }
    #worker-pill {
        width: auto;
    }
    #engine-pill {
        width: auto;
        margin-left: 1; /* two states: the worker's pill and the engine's must not read as one */
    }
    /* Only the overlay is laid out while the terminal is too small. */
    Screen.-too-small #header,
    Screen.-too-small #body,
    Screen.-too-small Footer {
        display: none;
    }
    /* Scrollbars, everywhere. The scrollbar colours are not inherited, so the rule must
       match the scroll containers themselves: the track is the background of the content
       it scrolls — never a black column beside it — and the thumb is the muted blue,
       brighter under the pointer and while it is dragged. */
    Widget {
        scrollbar-background: $background;
        scrollbar-background-hover: $background;
        scrollbar-background-active: $background;
        scrollbar-color: $secondary;
        scrollbar-color-hover: $primary;
        scrollbar-color-active: $primary;
        scrollbar-corner-color: $background;
    }
    #kudos {
        width: auto;
        padding: 0 1;
    }
    #request-status { width: auto; }
    """

    MIN_SIZE = MIN_SIZE

    BINDINGS = [  # Six primary destinations; secondary panes remain mouse/focus navigable.
        ("1", "show('dashboard')", "Dashboard"),
        ("2", "show('jobs')", "Jobs"),
        ("3", "show('model_card')", "Models"),
        ("4", "show('engine')", "Engine"),
        ("5", "show('settings')", "Settings"),
        ("6", "show('logs')", "Logs"),
        ("s", "toggle_worker", "Start/stop"),
        ("r", "refresh('all')", "Refresh"),
        ("?", "show('help')", "Help"),
        ("q", "request_quit", "Quit/exit"),
        ("ctrl+c", "request_quit", "Quit/exit"),
        ("ctrl+q", "request_quit", "Quit/exit"),
    ]

    #: English binding descriptions → translation keys, resolved when the app is built
    #: (the class-level ``BINDINGS`` stays English so importing never locks a language).
    BINDING_TEXT_KEYS = {
        "Dashboard": "shell.key.dashboard",
        "Jobs": "nav.jobs",
        "Models": "shell.nav.model_card",
        "Engine": "nav.engine",
        "Settings": "shell.key.settings",
        "Logs": "shell.key.logs",
        "Start/stop": "shell.key.toggle_worker",
        "Refresh": "shell.key.refresh",
        "Help": "nav.help",
        "Quit/exit": "shell.key.quit",
    }

    #: Parent destinations for panes that remain available as secondary screens.
    PANE_PARENT = {
        "dashboard": "dashboard",
        "horde": "dashboard",
        "worker": "dashboard",
        "jobs": "jobs",
        "model_card": "model_card",
        "engine": "engine",
        "engine_config": "engine",
        "settings": "settings",
        "logs": "logs",
        "help": "help",
    }

    PRIMARY_PANES = ("dashboard", "jobs", "model_card", "engine", "settings", "logs")
    SECONDARY_NAV = (("horde", "horde"), ("worker", "worker"), ("engine_config", "engine-config"))

    def __init__(
        self,
        *,
        supervisor: SupervisorPort | None = None,
        store: Store | None = None,
        bus: Any = None,
        horde_factory: Callable[[str, str], HordeClient] | None = None,
        horde_key: str | None = None,
        install_horde_credentials: Callable[[str, str], Awaitable[None]] | None = None,
        save_settings: Callable[[Settings], None] | None = None,
        log_path: Path | None = None,
        runtime: Any = None,
        first_run: bool = False,
    ) -> None:
        super().__init__()
        self._bindings = localized_bindings(self._bindings, self.BINDING_TEXT_KEYS)
        self.title = "BasaltWorker"
        self._supervisor_ref = supervisor
        self._store = store if store is not None else Store(Settings())
        self._bus = bus
        self._horde_factory = horde_factory
        self._horde_key = horde_key
        self._install_horde_credentials = install_horde_credentials
        self._save_settings = save_settings
        self._log_path = log_path
        self._runtime = runtime
        self._unsubscribe_bus: Callable[[], None] | None = None
        self._current_pane_name = "settings" if first_run else "dashboard"
        self._pane_widget: Pane | None = None
        self._quit_requested = False
        self._write_lock = asyncio.Lock()
        self._pending_writes = 0
        self._last_write: Message | None = None
        self._refresh_pending = False
        self._flow_busy = False
        self._open_config: BasaltConfig | None = None
        self._config_issues: list[ConfigIssue] = []
        self._weights: list[WeightFile] = []

    # --- public surface ---------------------------------------------------------------

    @property
    def settings(self) -> Settings:
        """The app's current settings (the store's, or the defaults before the first apply)."""
        return self._store.state.settings or Settings()

    @property
    def supervisor(self) -> SupervisorPort | None:
        """The attached runtime seam, or ``None`` while the shell runs detached."""
        return self._supervisor_ref

    @property
    def read_only(self) -> bool:
        """Whether this runtime is attached without owning the worker instance."""
        return self._runtime is not None and not self._runtime.owns_instance

    @property
    def current_pane(self) -> str:
        """The name of the pane currently shown in ``#main``."""
        return self._current_pane_name

    @property
    def current_pane_widget(self) -> Pane | None:
        """The pane widget currently shown in ``#main``, or ``None`` before the first mount."""
        return self._pane_widget

    @property
    def open_config(self) -> BasaltConfig | None:
        """The engine config the editor pane works on, or ``None`` while none is open."""
        return self._open_config

    @property
    def config_issues(self) -> list[ConfigIssue]:
        """The validation findings for :attr:`open_config` (``[]`` after a clean save)."""
        return self._config_issues

    @property
    def weights(self) -> list[WeightFile]:
        """The result of the last weights scan (``EngineAction("rescan_weights")``)."""
        return self._weights

    # --- composition -----------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(id="header")
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                for name in self.PRIMARY_PANES:
                    # The sidebar's short labels ("Models", "Logs") differ from the pane
                    # titles ("Model card", "Log"); those carry their own shell.nav keys.
                    label = tr(f"shell.nav.{name}") if name in ("model_card", "logs") else tr(f"nav.{name}")
                    yield ClickableRow((label,), id=f"nav-{name}", message=lambda name=name: PaneOpen(name))
                    if name == "dashboard":
                        for child in ("horde", "worker"):
                            child_row = ClickableRow(
                                ("  " + tr(f"nav.{child}"),),
                                id=f"nav-{child}",
                                message=lambda child=child: PaneOpen(child),
                            )
                            child_row.display = self.PANE_PARENT[self._current_pane_name] == self.PANE_PARENT[child]
                            yield child_row
                    elif name == "engine":
                        child_row = ClickableRow(
                            (f"  {tr('shell.nav.engine_config')}",),
                            id="nav-engine-config",
                            message=lambda: PaneOpen("engine_config"),
                        )
                        child_row.display = (
                            self.PANE_PARENT[self._current_pane_name] == self.PANE_PARENT["engine_config"]
                        )
                        yield child_row
            with Vertical(id="main"):
                pass
        yield Footer()
        yield Static("", id="overlay")  # shown over everything when the terminal is too small

    async def on_mount(self) -> None:
        """Build the header's status strip, open the first pane, wire the bus, start the runtime."""
        header = self.query_one("#header", Header)
        await header.mount(
            Horizontal(
                Static("", id="worker-name"),
                Pill("", "muted", id="worker-pill"),
                Pill("", "muted", id="engine-pill"),
                Static("", id="kudos"),
                Static("", id="request-status"),
                id="header-status",
            )
        )
        await self._open_pane(self._current_pane_name)
        self._update_overlay()
        if self._bus is not None:
            self._unsubscribe_bus = self._bus.subscribe(self._on_bus_event)
        self._refresh_ui()
        if self._runtime is not None:
            self._run_runtime_worker()

    def on_unmount(self) -> None:
        """Detach the bus subscription taken in :meth:`on_mount`."""
        unsubscribe, self._unsubscribe_bus = self._unsubscribe_bus, None
        if unsubscribe is not None:
            unsubscribe()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Hide the worker-mutation shortcut in a second, read-only instance."""
        return action != "toggle_worker" or not self.read_only

    def on_resize(self, event: events.Resize) -> None:
        """Show the overlay exactly while the terminal is smaller than :data:`MIN_SIZE`.

        The size comes from the event, not from ``self.size``: Textual dispatches this
        handler before its own ``App._on_resize``, which is what updates ``App.size`` — read
        here, ``self.size`` is still the *previous* terminal size, and the overlay would
        stay one resize behind.
        """
        self._update_overlay(event.size)

    @work(exclusive=True)
    async def _run_runtime_worker(self) -> None:
        """Run the composed runtime until it returns, then exit the app."""
        runtime = self._runtime
        if runtime is None:
            return
        run_runtime = import_module("basalt_worker.runtime").run_runtime
        await run_runtime(runtime)
        self.exit()

    def _on_bus_event(self, event: Event) -> None:
        """Reduce one bus event into the store; post :class:`UiChanged` when something changed."""
        if self._store.apply(event):
            self.post_message(UiChanged())

    def on_ui_changed(self, message: UiChanged) -> None:
        """Repaint the chrome and the current pane after a bus-driven store change."""
        self._refresh_ui()

    # --- rendering -------------------------------------------------------------------

    def _update_request_status(self) -> None:
        if self.is_mounted:
            for status in self.query("#request-status"):
                status.update(tr("shell.header.pending", count=self._pending_writes) if self._pending_writes else "")

    def _refresh_ui(self) -> None:
        """Bring the header (name, pills, kudos), the sidebar selection and the pane up to date."""
        state = self._store.state
        self.query_one("#worker-name", Static).update(escape(self.settings.worker.name))
        self.query_one("#worker-pill", Pill).set(state_label(state.worker_state), worker_pill_level(state.worker_state))
        self.query_one("#engine-pill", Pill).set(state_label(state.engine_state), engine_pill_level(state.engine_state))
        self.query_one("#kudos", Static).update(_kudos_text(state.session))
        self._mark_sidebar()
        if self._pane_widget is not None and self._pane_widget.is_mounted:
            self._pane_widget.render_state(state)
        if self.read_only:
            self._disable_read_only_actions()

    def _disable_read_only_actions(self) -> None:
        """Leave inspection/navigation usable while disabling mutation zones in a second instance."""
        for button in self.query(Button):
            button.disabled = True
        for zone in self.query(HotZone):
            zone_id = zone.id or ""
            local_action = (
                isinstance(zone, ClickableRow)
                or zone_id.startswith(("nav-", "card-", "dismiss-"))
                or zone_id in {"first-run", "filter"}
            )
            if not local_action:
                zone.disabled = True

    async def _open_pane(self, name: str) -> None:
        """Swap ``#main``'s content for the pane ``name`` and render it with the current state.

        An unknown name is ignored: :class:`~basalt_worker.tui.messages.PaneOpen` already
        refuses one, so reaching this guard means a caller bypassed the message class.
        """
        try:
            cls = pane_class(name)
        except (KeyError, ValueError):
            return
        main = self.query_one("#main", Vertical)
        widget = cls(self._log_path) if name == "logs" else cls()
        self._current_pane_name = name
        self._pane_widget = widget
        await main.remove_children()
        await main.mount(widget)
        widget.render_state(self._store.state)
        self._mark_sidebar()
        if self.read_only:
            self._disable_read_only_actions()

    def _mark_sidebar(self) -> None:
        """Select the current route and retain an active-parent mark for nested routes."""
        for name in self.PRIMARY_PANES:
            self.query_one(f"#nav-{name}", ClickableRow).set_selected(name == self._current_pane_name)
            self.query_one(f"#nav-{name}", ClickableRow).remove_class("active-parent")
        parent = self.PANE_PARENT.get(self._current_pane_name)
        if parent is not None and parent != self._current_pane_name:
            self.query_one(f"#nav-{parent}", ClickableRow).add_class("active-parent")
        for pane, nav_id in self.SECONDARY_NAV:
            row = self.query_one(f"#nav-{nav_id}", ClickableRow)
            row.display = self.PANE_PARENT[pane] == self.PANE_PARENT[self._current_pane_name]
            row.set_selected(pane == self._current_pane_name)

    def _update_overlay(self, size: Size | None = None) -> None:
        """Show ``#overlay`` with the minimum and the current size exactly while too small.

        While the overlay is up the header, the body and the footer are not laid out
        (the screen's ``-too-small`` class): squeezed under a full-height dock they would
        land one row below the screen, and the Screen would grow a scrollbar of its own.

        Args:
            size: The terminal size; ``None`` for the app's current size (at mount).
        """
        if size is None:
            size = self.size
        too_small = size.width < MIN_SIZE[0] or size.height < MIN_SIZE[1]
        overlay = self.query_one("#overlay", Static)
        overlay.display = too_small
        overlay.screen.set_class(too_small, "-too-small")
        if too_small:
            overlay.update(
                tr(
                    "shell.overlay.too_small",
                    need_w=MIN_SIZE[0],
                    need_h=MIN_SIZE[1],
                    have_w=size.width,
                    have_h=size.height,
                )
            )

    # --- dialogs ---------------------------------------------------------------------

    async def _wait_for_screen(self, screen: Screen[ResultT]) -> ResultT:
        """Push ``screen`` and await its dismiss value.

        ``push_screen`` only reports the result through its callback (its
        ``wait_for_dismiss`` form must run inside a worker), so the callback resolves a
        future this coroutine awaits.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ResultT] = loop.create_future()

        def _set_result(value: ResultT | None) -> None:
            if not future.done():
                future.set_result(value)  # type: ignore[arg-type]

        self.push_screen(screen, _set_result)
        return await future

    @contextmanager
    def _dialog_flow(self) -> Iterator[bool]:
        """Run the body only when no other dialog flow is waiting for an answer.

        Yields whether this flow got the slot. A request that arrives while a confirm is on
        screen — a key pressed twice, a message queued behind it — is dropped rather than
        pushing a second dialog: stacked dialogs each need an answer, and a second "yes"
        would repeat an action that already ran.
        """
        if self._flow_busy:
            yield False
            return
        self._flow_busy = True
        try:
            yield True
        finally:
            self._flow_busy = False

    async def ask(self, title: str, body: str, **kwargs: Any) -> bool:
        """Ask a yes/no question through :class:`~basalt_worker.tui.modals.Confirm`; awaited."""
        return bool(await self._wait_for_screen(Confirm(title, body, **kwargs)))

    async def ask_text(self, title: str, label: str, **kwargs: Any) -> str | None:
        """Ask for one line through :class:`~basalt_worker.tui.modals.TextInput`; awaited."""
        return await self._wait_for_screen(TextInput(title, label, **kwargs))

    def show_error(self, title: str, body: str, *, dedup_key: str | None = None) -> None:
        """Show a one-button error dialog; the shell keeps running behind it.

        While a modal screen is up the error becomes an alert instead, replacing
        alerts that share the same key. ``dedup_key`` pins that identity; internal
        callers pass :func:`_error_alert_key` (the English copy) so alert identity
        is independent of the display language. The default keys on the title.
        """
        if self._quit_requested:
            return
        if isinstance(self.screen, ModalScreen):
            self.add_alert("error", title, body, key=dedup_key or f"action-error:{title}")
            return
        self.push_screen(ErrorDialog(title, body))

    def bridge_error(self, exc: BaseException) -> tuple[str, str]:
        """The ``(title, body)`` for an error dialog about ``exc`` (see :func:`bridge_error_text`)."""
        return bridge_error_text(exc)

    def _show_exception(self, exc: BaseException) -> None:
        """Show the error dialog for ``exc``."""
        title, body = self.bridge_error(exc)
        with use_language("en"):
            english_title, _ = self.bridge_error(exc)
        self.show_error(title, body, dedup_key=f"action-error:{english_title}")

    def _show_not_connected(self) -> None:
        """The detached-shell error every runtime action shows."""
        self.show_error(
            tr("shell.error.not_connected.title"),
            tr("shell.error.not_connected.body"),
            dedup_key=_error_alert_key("shell.error.not_connected.title"),
        )

    # --- alerts and log lines ----------------------------------------------------------

    def add_alert(self, level: str, title: str, body: str, key: str) -> None:
        """Add (or replace) an alert in the store and repaint."""
        self._store.apply(AlertEvent(level=level, title=title, body=body, key=key))
        self._refresh_ui()

    def add_log(self, level: str, message: str) -> None:
        """Append one log line to the store and repaint."""
        self._store.apply(LogEvent(level=level, message=message))
        self._refresh_ui()

    async def save_horde_key(
        self,
        key: str,
        *,
        url: str,
        cancelled: Callable[[], bool] | None = None,
        commit_state: Callable[[bool], None] | None = None,
    ) -> dict[str, Any]:
        """Validate then transactionally persist and install Horde credentials.

        Args:
            key: The horde API key to store.
            url: The selected Horde endpoint to validate and configure.
            commit_state: Optional UI notification that the bounded install commit began or ended.

        Returns:
            The owner account the horde answered with for the new key.

        Raises:
            ValueError: No horde factory is configured, or the horde rejected the key.
        """
        async with self._write_lock:
            if self._quit_requested or (cancelled is not None and cancelled()):
                raise asyncio.CancelledError
            return await self._install_validated_key(key, url, cancelled, commit_state)

    async def _install_validated_key(
        self,
        key: str,
        url: str,
        cancelled: Callable[[], bool] | None,
        commit_state: Callable[[bool], None] | None,
    ) -> dict[str, Any]:
        if self.read_only:
            raise WorkerRefused("another instance owns this worker; credentials cannot be changed here")
        if self._horde_factory is None:
            raise ValueError("no horde client available")
        if self._install_horde_credentials is None:
            raise ValueError("runtime credential installation is unavailable")
        selected_url = HordeSettings(url=url).url
        client = self._horde_factory(selected_url, key)
        try:
            account = await client.find_user()
        except HordeError as exc:
            raise ValueError(tr("shell.error.horde_rejected_key", status=exc.status, rc=exc.rc)) from exc
        finally:
            await client.aclose()
        # A transport may complete after the user presses Cancel. Never let a late
        # successful response turn cancelled input into a persisted credential.
        if cancelled is not None and cancelled():
            raise asyncio.CancelledError
        secrets = load_secrets()
        secrets_file = paths.secrets_path(paths.config_dir())
        had_secrets_file = secrets_file.exists()
        if commit_state is not None:
            commit_state(True)
        staged = False
        try:
            # Persist first: a failed disk write must never activate a key or start a local pop.
            save_secrets(Secrets(horde_api_key=key, basalt_api_key=secrets.basalt_api_key))
            staged = True
            await asyncio.wait_for(
                self._install_horde_credentials(selected_url, key),
                timeout=_CREDENTIAL_INSTALL_TIMEOUT_S,
            )
        except (
            asyncio.CancelledError,
            HordeError,
            OSError,
            SettingsError,
            TimeoutError,
            ValidationError,
            ValueError,
            WorkerRefused,
        ):
            if staged:
                if had_secrets_file:
                    save_secrets(secrets)
                else:
                    secrets_file.unlink(missing_ok=True)
            raise
        finally:
            if commit_state is not None:
                commit_state(False)
        self._horde_key = key
        self.add_log("info", tr("shell.log.horde_key_saved"))
        return account

    # --- actions ---------------------------------------------------------------------

    def action_show(self, name: str) -> None:
        """Open the pane ``name`` (the sidebar keys and ``?``)."""
        self.post_message(PaneOpen(name))

    def action_refresh(self, section: str = "all") -> None:
        """Refresh one section (the ``r`` binding refreshes everything)."""
        self.post_message(Refresh(section))

    def action_toggle_worker(self) -> None:
        """Start the worker when it is stopped-ish, stop it otherwise (the ``s`` binding)."""
        if self.read_only:
            return
        if self._store.state.worker_state in ("stopped", "maintenance", "error", "blocked"):
            self.post_message(WorkerStart())
        else:
            self.post_message(WorkerStop())

    def action_request_quit(self) -> None:
        """Ask before quitting; then exit once — through the runtime, or directly without one.

        The asking runs in a worker, so the message pump stays free while the dialog
        waits for an answer; the exit itself runs in the pump (``on_quit_requested``).
        """
        self._quit_flow()

    @work(group="quit")
    async def _quit_flow(self) -> None:
        """The quit flow: one confirm, then the internal ``QuitRequested``."""
        if self._quit_requested:
            return
        if self.read_only:
            self.exit()
            return
        with self._dialog_flow() as claimed:
            if not claimed:
                return
            drain = self.settings.worker.exit_drain_timeout_s
            if self._store.state.worker_state in ("online", "starting", "draining"):
                body = tr("shell.confirm.quit.body.draining", drain=f"{drain:g}")
            elif self._store.state.worker_state in ("stopped", "unconfigured"):
                body = tr("shell.confirm.quit.body.stopped")
            else:
                body = tr("shell.confirm.quit.body.default")
            if not await self.ask(
                tr("shell.confirm.quit.title"), body, confirm_label=tr("shell.action.quit"), danger=True
            ):
                return
            self.post_message(QuitRequested())

    async def on_quit_requested(self, message: QuitRequested) -> None:
        """Carry the confirmed quit out: exactly one ``request_exit`` (or a direct exit)."""
        if self._quit_requested:
            return
        self._quit_requested = True
        self.workers.cancel_group(self, "operator-writes")
        self.workers.cancel_group(self, "horde-refresh")
        if self.read_only:
            self.exit()
            return
        supervisor = self._supervisor_ref
        if supervisor is not None:
            await supervisor.request_exit()
        else:
            self.exit()

    # --- the sixteen handlers ---------------------------------------------------------

    async def show_pane(self, message: PaneOpen) -> None:
        """``PaneOpen``: switch ``#main`` to the message's pane."""
        await self._open_pane(message.pane)

    @_background_write
    async def worker_start(self, message: WorkerStart) -> None:
        """``WorkerStart``: bring the pop loop up; a refusal becomes the error dialog."""
        if self.read_only:
            return
        supervisor = self._supervisor_ref
        if supervisor is None:
            self._show_not_connected()
            return
        try:
            await supervisor.start_worker()
        except WorkerRefused as exc:
            self.show_error(
                tr("shell.error.start_refused"), exc.reason, dedup_key=_error_alert_key("shell.error.start_refused")
            )

    async def worker_stop(self, message: WorkerStop) -> None:
        """``WorkerStop``: confirm first, then stop (optionally into maintenance).

        The asking runs in a worker, so the message pump stays free while the dialog
        waits for an answer; the stop itself runs in the pump
        (``on_stop_requested``), where ``pilot.pause()`` can wait for it.
        """
        if self.read_only:
            return
        self._stop_flow(message)

    @work(group="stop-worker")
    async def _stop_flow(self, message: WorkerStop) -> None:
        """The stop flow: confirm, then the internal ``StopRequested``."""
        with self._dialog_flow() as claimed:
            if not claimed:
                return
            drain = self.settings.worker.stop_drain_timeout_s
            body = tr("shell.confirm.stop.body", drain=f"{drain:g}")
            if not await self.ask(
                tr("shell.confirm.stop.title"), body, confirm_label=tr("shell.action.stop"), danger=True
            ):
                return
            self.post_message(StopRequested(maintenance=message.maintenance, message=message.message))

    @_background_write
    async def on_stop_requested(self, message: StopRequested) -> None:
        """Carry the confirmed stop out on the attached supervisor."""
        if self.read_only:
            return
        supervisor = self._supervisor_ref
        if supervisor is None:
            self._show_not_connected()
            return
        try:
            await supervisor.stop_worker(maintenance=message.maintenance, message=message.message)
        except (WorkerRefused, HordeError) as exc:
            self._show_exception(exc)

    async def worker_maintenance(self, message: WorkerMaintenance) -> None:
        """``WorkerMaintenance``: on asks first; off applies directly.

        The asking runs in a worker (see :meth:`worker_stop`); the carry-out runs in
        the pump.
        """
        if self.read_only:
            return
        if message.on:
            self._maintenance_flow(message)
        else:
            await self.on_maintenance_requested(MaintenanceRequested(on=False, message=message.message))

    @work(group="maintenance")
    async def _maintenance_flow(self, message: WorkerMaintenance) -> None:
        """The maintenance-on flow: confirm, then the internal ``MaintenanceRequested``."""
        with self._dialog_flow() as claimed:
            if not claimed:
                return
            text = message.message or self.settings.worker.maintenance_message
            question = tr("shell.confirm.maintenance.body", text=text)
            if not await self.ask(tr("shell.confirm.maintenance.title"), question, danger=True):
                return
            self.post_message(MaintenanceRequested(on=True, message=message.message))

    @_background_write
    async def on_maintenance_requested(self, message: MaintenanceRequested) -> None:
        """Carry the maintenance change out on the attached supervisor."""
        if self.read_only:
            return
        supervisor = self._supervisor_ref
        if supervisor is None:
            self._show_not_connected()
            return
        try:
            await supervisor.set_maintenance(message.on, message.message)
        except (WorkerRefused, HordeError) as exc:
            self._show_exception(exc)

    @_background_write
    async def worker_info_save(self, message: WorkerInfoSave) -> None:
        """``WorkerInfoSave``: edit the horde record; adopt a new name into the settings."""
        if self.read_only:
            return
        supervisor = self._supervisor_ref
        if supervisor is None:
            self._show_not_connected()
            return
        try:
            await supervisor.update_worker_info(info=message.info, name=message.name, team=message.team)
        except HordeError as exc:
            if exc.status == 0:
                self._show_exception(exc)
            else:
                self.show_error(
                    tr("shell.error.horde_change_refused.title"),
                    tr("shell.error.horde_refused.body", status=exc.status, rc=exc.rc, message=exc.message),
                    dedup_key=_error_alert_key("shell.error.horde_change_refused.title"),
                )
            return
        except WorkerRefused as exc:
            self._show_exception(exc)
            return
        if message.name is not None and message.name != self.settings.worker.name:
            dump = self.settings.model_dump()
            dump["worker"]["name"] = message.name
            settings = Settings.model_validate(dump)
            self._store.set_settings(settings)
            self._refresh_ui()

    async def worker_delete(self, message: WorkerDelete) -> None:
        """``WorkerDelete``: confirm by typing the worker's name, then delete on the horde.

        The asking runs in a worker (see :meth:`worker_stop`); the carry-out runs in
        the pump.
        """
        if self.read_only:
            return
        self._delete_flow(message)

    @work(group="delete-worker")
    async def _delete_flow(self, message: WorkerDelete) -> None:
        """The delete flow: confirm by typing the name, then the internal ``DeleteRequested``."""
        with self._dialog_flow() as claimed:
            if not claimed:
                return
            name = self.settings.worker.name
            question = tr("shell.confirm.delete.body", name=name)
            if not await self.ask(
                tr("shell.confirm.delete.title"),
                question,
                confirm_label=tr("shell.action.delete"),
                danger=True,
                require_text=name,
            ):
                return
            self.post_message(DeleteRequested(confirm_name=message.confirm_name))

    @_background_write
    async def on_delete_requested(self, message: DeleteRequested) -> None:
        """Carry the confirmed deletion out on the attached supervisor."""
        if self.read_only:
            return
        supervisor = self._supervisor_ref
        if supervisor is None:
            self._show_not_connected()
            return
        try:
            await supervisor.delete_worker(confirm_name=message.confirm_name)
        except (WorkerRefused, HordeError) as exc:
            self._show_exception(exc)

    async def refresh_sections(self, message: Refresh) -> None:
        """``Refresh``: stamp the refresh; for the horde sections, pull this key's workers."""
        self._store.mark_refresh()
        if (
            message.section in ("horde", "all")
            and self._horde_factory
            and self._horde_key
            and not self._refresh_pending
        ):
            self._refresh_pending = True
            self.run_worker(self._refresh_workers(self.settings.horde.url, self._horde_key), group="horde-refresh")
        self._refresh_ui()

    async def _refresh_workers(self, url: str, key: str) -> None:
        try:
            assert self._horde_factory is not None
            async with self._horde_factory(url, key) as client:
                body = await client.workers_mine(type="text")
            if (url, key) == (self.settings.horde.url, self._horde_key):
                self._store.set_workers(body.get("workers") or [])
                self._store.dismiss_alert("horde-refresh")
                self._refresh_ui()
        except HordeError as exc:
            if (url, key) == (self.settings.horde.url, self._horde_key):
                self.add_alert(
                    "warning",
                    tr("shell.alert.horde_unreachable.title"),
                    tr("shell.error.horde_refused.status", status=exc.status, rc=exc.rc),
                    key="horde-refresh",
                )
        finally:
            self._refresh_pending = False

    @_background_write
    async def card_override(self, message: CardOverride) -> None:
        """``CardOverride``: change one card override field, then run the settings-save steps."""
        if self.read_only:
            return
        if message.field not in CardOverrideSettings.model_fields:
            self.show_error(
                tr("shell.error.unknown_card_field.title"),
                tr("shell.error.unknown_card_field.body", field=message.field),
                dedup_key=_error_alert_key("shell.error.unknown_card_field.title"),
            )
            return
        dump = self.settings.model_dump()
        dump["card"][message.field] = message.value
        try:
            settings = Settings.model_validate(dump)
        except ValidationError as exc:
            self._show_exception(exc)
            return
        await self._apply_settings(settings)

    @_background_write
    async def settings_save(self, message: SettingsSave) -> None:
        """``SettingsSave``: apply the message's settings through the shared save steps."""
        if self.read_only:
            return
        await self._apply_settings(message.settings)

    @_background_write
    async def first_run_done(self, message: FirstRunDone) -> None:
        """``FirstRunDone``: identical to :meth:`settings_save`."""
        if self.read_only:
            return
        await self._apply_settings(message.settings)

    async def engine_action(self, message: EngineAction) -> None:
        """``EngineAction``: run one engine action; ``rescan_weights`` never reaches the runtime.

        A confirming action asks in a worker (see :meth:`worker_stop`) and runs in the
        pump (``on_engine_action_requested``); the others run in the pump directly.
        """
        if self.read_only and message.action != "rescan_weights":
            return
        if message.action == "rescan_weights":
            self._weights = basalt_config.scan_weights(
                [Path(directory) for directory in self.settings.engine.model_dirs]
            )
            self._store.mark_refresh()
            self._refresh_ui()
            return
        if message.action in _ENGINE_ACTION_CONFIRMATIONS:
            self._engine_action_flow(message)
            return
        await self.on_engine_action_requested(EngineActionRequested(message.action, message.payload))

    @work(group="engine-action")
    async def _engine_action_flow(self, message: EngineAction) -> None:
        """The confirming engine-action flow: ask first, then the internal ``EngineActionRequested``."""
        with self._dialog_flow() as claimed:
            if not claimed:
                return
            title_key, body_key = _ENGINE_ACTION_CONFIRMATIONS[message.action]
            if not await self.ask(tr(title_key), tr(body_key), danger=True):
                return
            self.post_message(EngineActionRequested(message.action, message.payload))

    @_background_write
    async def on_engine_action_requested(self, message: EngineActionRequested) -> None:
        """Run the action on the attached supervisor; a refusal opens the error dialog."""
        if self.read_only:
            return
        supervisor = self._supervisor_ref
        if supervisor is None:
            self._show_not_connected()
            return
        try:
            answer = await supervisor.engine_action(message.action, message.payload)
        except EngineError as exc:
            self.show_error(
                tr("shell.error.action_refused", action=message.action),
                exc.message,
                dedup_key=_error_alert_key("shell.error.action_refused", action=message.action),
            )
            return
        self.add_log("info", tr("shell.log.engine_action", action=message.action, answer=answer))

    async def engine_config_select(self, message: EngineConfigSelect) -> None:
        """``EngineConfigSelect``: load the config at the message's path into the editor."""
        try:
            config = basalt_config.load(Path(message.path))
        except OSError as exc:
            self._show_exception(exc)
            return
        self._open_config = config
        self._config_issues = list(config.issues)
        self._store.mark_refresh()
        self._refresh_ui()

    @_background_write
    async def engine_config_save(self, message: EngineConfigSave) -> None:
        """``EngineConfigSave``: validate the document, save it safely, and re-target the editor."""
        if self.read_only:
            return
        if message.save_as:
            await self._save_config_destination(message)
            return
        config = self._open_config
        if config is None:
            self.show_error(
                tr("shell.error.no_config.title"),
                tr("shell.error.no_config.body"),
                dedup_key=_error_alert_key("shell.error.no_config.title"),
            )
            return
        path = Path(message.path)
        if path != config.path:
            self.show_error(
                tr("shell.error.wrong_file.title"),
                tr("shell.error.wrong_file.body", open_path=config.path, path=path),
                dedup_key=_error_alert_key("shell.error.wrong_file.title"),
            )
            return
        issues = basalt_config.validate_for_save(message.document)
        errors = [issue for issue in issues if issue.level == "error"]
        if errors:
            self._config_issues = issues
            listing = "; ".join(f"{issue.path}: {issue.message}" for issue in errors)
            self.show_error(
                tr("shell.error.config_unsaved.title"),
                listing,
                dedup_key=_error_alert_key("shell.error.config_unsaved.title"),
            )
            return
        try:
            config.data = dict(message.document)
            written = basalt_config.save(config)
        except ConfigConflictError as exc:
            self.show_error(
                tr("shell.error.config_changed.title"),
                tr("shell.error.config_changed.body", detail=exc),
                dedup_key=_error_alert_key("shell.error.config_changed.title"),
            )
            return
        except OSError as exc:
            self._show_exception(exc)
            return
        self._config_issues = []
        dump = self.settings.model_dump()
        dump["engine"]["active_config"] = str(config.path)
        await self._apply_settings(Settings.model_validate(dump))
        self.add_log("info", tr("shell.log.config_saved", path=written))

    async def _save_config_destination(self, message: EngineConfigSave) -> None:
        with self._dialog_flow() as claimed:
            if not claimed or self.read_only:
                return
            path = Path(message.path).absolute()
            if path.suffix.lower() != ".json":
                self.show_error(
                    tr("shell.error.config_not_saved.title"),
                    tr("shell.error.config_not_saved.body_json"),
                    dedup_key=_error_alert_key("shell.error.config_not_saved.title"),
                )
                return
            issues = basalt_config.validate_for_save(message.document)
            errors = [f"{issue.path}: {issue.message}" for issue in issues]
            if errors:
                self.show_error(
                    tr("shell.error.config_not_saved.title"),
                    "; ".join(errors),
                    dedup_key=_error_alert_key("shell.error.config_not_saved.title"),
                )
                return
            source = self._open_config
            try:
                try:
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                except FileNotFoundError:
                    digest = None
                if source and source.path.resolve() == path.resolve() and source.loaded_hash != digest:
                    self.show_error(
                        tr("shell.error.config_changed.title"),
                        tr("shell.error.config_disk_changed.body"),
                        dedup_key=_error_alert_key("shell.error.config_changed.title"),
                    )
                    return
                if digest is not None and not await self.ask(
                    tr("shell.confirm.overwrite.title"),
                    str(path),
                    confirm_label=tr("shell.action.overwrite"),
                    danger=True,
                ):
                    return
                if self.read_only:
                    return
                self._open_config = basalt_config.save_destination(
                    path, message.document, source.path if source else None, digest
                )
            except (ConfigConflictError, OSError, ValueError) as exc:
                self._show_exception(exc)
                return
            self._config_issues = []
            dump = self.settings.model_dump()
            dump["engine"]["active_config"] = str(path)
            await self._apply_settings(Settings.model_validate(dump))
            self._refresh_ui()
            self.add_log("info", tr("shell.log.config_saved", path=path))

    async def job_select(self, message: JobSelect) -> None:
        """``JobSelect``: select (or clear) the job row in the store."""
        self._store.select_job(message.job_id)
        self._refresh_ui()

    async def privacy_toggle(self, message: PrivacyToggle) -> None:
        """``PrivacyToggle``: show, hide or flip prompt visibility — in the store and in the runtime.

        The runtime keeps what a job was given only while prompts are shown, and forgets it
        the moment they are not.
        """
        if self.read_only:
            return
        show = self._store.toggle_privacy(message.show)
        if self._supervisor_ref is not None:
            await self._supervisor_ref.set_show_prompts(show)
        self._refresh_ui()

    async def job_text(self, job_id: str) -> dict[str, Any] | None:
        """What job ``job_id`` was given — only while prompts are shown; ``None`` otherwise.

        The one way a pane may read a job's text. Off, nothing is kept to answer with.
        """
        supervisor = self._supervisor_ref
        if supervisor is None or not self._store.state.privacy_show_prompts:
            return None
        return await supervisor.job_payload(job_id)

    async def alert_dismiss(self, message: AlertDismiss) -> None:
        """``AlertDismiss``: drop the alert with the message's key from the store."""
        self._store.dismiss_alert(message.key)
        self._refresh_ui()

    # --- internals -------------------------------------------------------------------

    async def _apply_settings(self, settings: Settings) -> bool:
        """The shared settings-save steps: reload on the runtime, persist, adopt.

        Returns:
            True when the settings were adopted; False when a step was refused (its
            dialog is already on screen) and the previous settings stand.
        """
        if self.read_only:
            return False
        supervisor = self._supervisor_ref
        if supervisor is not None:
            try:
                await supervisor.reload_settings(settings)
            except (WorkerRefused, HordeError) as exc:
                self._show_exception(exc)
                return False
        if self._save_settings is not None:
            try:
                self._save_settings(settings)
            except (SettingsError, OSError) as exc:
                self._show_exception(exc)
                return False
        self._store.set_settings(settings)
        self._refresh_ui()
        return True


def _kudos_text(session: dict[str, Any]) -> str:
    """The header's kudos line: ``kudos 12.3`` from the session snapshot, ``kudos —`` without one."""
    total = session.get("kudos_total") if isinstance(session, dict) else None
    if isinstance(total, int | float) and not isinstance(total, bool):
        return f"kudos {total:.1f}"
    return "kudos —"


def _bind_bridge_messages() -> None:
    """Bind every :class:`BridgeMessage` subclass's ``handler_name`` to its ``handler`` method.

    For each subclass, the Textual handler ``on_<message_name>`` becomes a coroutine that
    awaits the App method named by the class's ``handler`` attribute — so the sixteen
    ``on_…`` names never appear in this file.
    """
    for cls in BridgeMessage.__subclasses__():
        handler_name = cls.handler
        if not handler_name:
            continue

        async def _dispatch(self: BridgeApp, message: Any, _handler: str = handler_name) -> None:
            await getattr(self, _handler)(message)

        setattr(BridgeApp, cls.handler_name, _dispatch)


_bind_bridge_messages()
