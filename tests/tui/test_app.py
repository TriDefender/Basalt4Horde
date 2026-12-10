"""Tests for the shell: dispatch wiring, the sixteen handlers, chrome, and the demo store.

Everything runs against a :class:`FakeSupervisor` (a ``SupervisorPort`` stub recording
every call and raising on demand), a ``HordeClient`` on ``httpx.MockTransport`` (no
network, G8), ``tmp_path`` for every file (G6), and obviously fake keys only (G2).
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual.containers import VerticalScroll
from textual.visual import visualize
from textual.widgets import Footer, Header, Static

from basalt_worker.adapters.horde_client import HordeClient, HordeError
from basalt_worker.config.paths import CONFIG_DIR_ENV
from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
from basalt_worker.config.store import Secrets, load_secrets, save_secrets
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import AlertEvent, EngineEvent, StatsEvent, WorkerEvent
from basalt_worker.engine.ports import EngineError, WorkerRefused
from basalt_worker.tui.app import BridgeApp, ErrorDialog, bridge_error_text
from basalt_worker.tui.demo import DEMO_WORKER_NAME, demo_store
from basalt_worker.tui.messages import (
    PANE_NAMES,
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
from basalt_worker.tui.modals import Confirm
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import ClickableRow, Pill
from tests.tui.layout import assert_layout

ARTIFACTS_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "panes-shell"

#: The fake horde base URL: MockTransport answers locally, nothing leaves the machine (G8).
HORDE_URL = "http://horde.test"
FAKE_HORDE_KEY = "fake-horde-key-0000"
FAKE_ENGINE_KEY = "fake-basalt-key-0000"


def plain_text(widget: Any) -> str:
    """The widget's rendered plain text (styles stripped)."""
    return visualize(widget, widget.render()).plain


def channels(color: Any) -> tuple[int, int, int]:
    """A colour's RGB values, for either colour class named ``Color``.

    ``get_style_at`` returns rich colours (which keep a ``triplet``); stylesheet values are
    Textual colours (which keep ``r``, ``g``, ``b``). Their equality does not cross the two.
    """
    if hasattr(color, "triplet"):
        triplet = color.triplet
        return (triplet.red, triplet.green, triplet.blue)
    return color.rgb


async def settle(pilot: Any, app: BridgeApp) -> None:
    """Let the shell finish the work a dialog answer kicked off before asserting.

    The shell asks in a worker and carries the answer out in the message pump; a
    plain ``pilot.pause()`` waits for the pump, and the extra loop turns below let
    the worker's follow-up message land in it first.
    """
    await pilot.pause()
    for _ in range(3):
        await asyncio.sleep(0)
    await pilot.pause()


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class FakeSupervisor:
    """A ``SupervisorPort`` stub: records every call; tests arm refusals per call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.start_refusal: WorkerRefused | None = None
        self.reload_refusal: Exception | None = None
        self.shown = False  # whether the runtime keeps jobs' text (the privacy toggle)
        self.payloads: dict[str, dict[str, Any]] = {}  # what the fake runtime "remembers" per job id
        self.engine_refusal: EngineError | None = None
        self.horde_refusal: HordeError | None = None

    @property
    def state(self) -> str:
        return "stopped"

    async def start_worker(self) -> None:
        self.calls.append(("start_worker", {}))
        if self.start_refusal is not None:
            raise self.start_refusal

    async def stop_worker(self, *, maintenance: bool | None = None, message: str | None = None) -> None:
        self.calls.append(("stop_worker", {"maintenance": maintenance, "message": message}))

    async def set_maintenance(self, on: bool, message: str = "") -> None:
        self.calls.append(("set_maintenance", {"on": on, "message": message}))

    async def update_worker_info(
        self, *, info: str | None = None, name: str | None = None, team: str | None = None
    ) -> None:
        self.calls.append(("update_worker_info", {"info": info, "name": name, "team": team}))
        if self.horde_refusal is not None:
            raise self.horde_refusal

    async def delete_worker(self, *, confirm_name: str) -> None:
        self.calls.append(("delete_worker", {"confirm_name": confirm_name}))

    async def set_show_prompts(self, on: bool) -> None:
        self.calls.append(("set_show_prompts", {"on": on}))
        self.shown = on

    async def job_payload(self, job_id: str) -> dict[str, Any] | None:
        self.calls.append(("job_payload", {"job_id": job_id}))
        payload = self.payloads.get(job_id)  # as the real supervisor: None for a job it did not keep
        return dict(payload) if self.shown and payload is not None else None

    async def reload_settings(self, settings: Settings) -> None:
        self.calls.append(("reload_settings", {"settings": settings}))
        if self.reload_refusal is not None:
            raise self.reload_refusal

    async def engine_action(self, action: str, payload: Any = None) -> dict[str, Any]:
        self.calls.append(("engine_action", {"action": action, "payload": payload}))
        if self.engine_refusal is not None:
            raise self.engine_refusal
        return {"status": "ok", "action": action}

    async def request_exit(self) -> None:
        self.calls.append(("request_exit", {}))

    def named(self, name: str) -> list[dict[str, Any]]:
        """Every recorded payload of the call ``name``, in order."""
        return [payload for call, payload in self.calls if call == name]


def mock_horde_factory(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[[str, str], HordeClient]:
    """Build a horde factory answering through ``handler`` on a MockTransport."""
    return lambda url, key: HordeClient(url, key, transport=httpx.MockTransport(handler))


def workers_mine_handler(workers: list[dict[str, Any]] | None = None) -> Callable[[httpx.Request], httpx.Response]:
    """A MockTransport handler for ``GET /api/v2/workers/mine`` returning the given workers."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("type") == "text"
        return httpx.Response(200, json={"count": len(workers or []), "workers": workers or []})

    return handle


def find_user_handler(
    status: int = 200, body: dict[str, Any] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """A MockTransport handler for ``GET /api/v2/find_user``."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body if body is not None else {"username": "demo-owner", "kudos": 5.0})

    return handle


# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #


def demo_settings() -> Settings:
    """Fixed settings (no random worker name) for the app under test."""
    return Settings(worker=WorkerSettings(name=DEMO_WORKER_NAME))


def build_app(
    *,
    supervisor: FakeSupervisor | None = None,
    settings: Settings | None = None,
    bus: EventBus | None = None,
    horde_factory: Callable[[str, str], HordeClient] | None = None,
    horde_key: str | None = None,
    install_horde_credentials: Callable[[str, str], Awaitable[None]] | None = None,
    save_settings: Callable[[Settings], None] | None = None,
    store: Store | None = None,
) -> BridgeApp:
    """A BridgeApp on fixed settings with the given seams."""
    return BridgeApp(
        supervisor=supervisor,
        store=store if store is not None else Store(settings if settings is not None else demo_settings()),
        bus=bus,
        horde_factory=horde_factory,
        horde_key=horde_key,
        install_horde_credentials=install_horde_credentials or _install_credentials,
        save_settings=save_settings,
    )


async def _install_credentials(url: str, key: str) -> None:
    """Test default: consume runtime credentials without exposing them."""


def sample_messages() -> list[BridgeMessage]:
    """One instance of each of the sixteen bridge messages, with valid arguments."""
    settings = demo_settings()
    return [
        PaneOpen("dashboard"),
        WorkerStart(),
        WorkerStop(maintenance=True, message="going down"),
        WorkerMaintenance(on=True, message="ops"),
        WorkerInfoSave(info="hello"),
        WorkerDelete(confirm_name=DEMO_WORKER_NAME),
        Refresh("all"),
        CardOverride("max_length", 512),
        SettingsSave(settings),
        FirstRunDone(settings),
        EngineAction("sleep"),
        EngineConfigSelect("conf.json"),
        EngineConfigSave("conf.json", {"models": []}),
        JobSelect("job-1"),
        PrivacyToggle(show=True),
        AlertDismiss("alert-1"),
    ]


# --------------------------------------------------------------------------- #
# Dispatch registry
# --------------------------------------------------------------------------- #


def test_every_bridge_message_is_bound_to_a_coroutine_and_a_method() -> None:
    """For every subclass: handler_name is a coroutine function on BridgeApp, handler a callable."""
    app = build_app()
    subclasses = BridgeMessage.__subclasses__()
    assert len(subclasses) == len(sample_messages())  # the sixteen of messages.py
    for cls in subclasses:
        bound = getattr(BridgeApp, cls.handler_name)
        assert inspect.iscoroutinefunction(bound), cls.__name__
        assert callable(getattr(app, cls.handler)), cls.__name__


async def test_every_bridge_message_reaches_exactly_its_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Posting each of the sixteen messages reaches exactly its named handler, nothing else."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        for message in sample_messages():
            seen: list[BridgeMessage] = []

            async def recorder(received: BridgeMessage, seen: list[BridgeMessage] = seen) -> None:
                seen.append(received)

            monkeypatch.setattr(app, type(message).handler, recorder)
            app.post_message(message)
            await pilot.pause()
            monkeypatch.setattr(app, type(message).handler, lambda received: None)
            assert seen == [message], type(message).__name__


# --------------------------------------------------------------------------- #
# Sidebar and keys
# --------------------------------------------------------------------------- #


async def test_the_interface_opens_on_settings_on_a_first_run_and_on_the_dashboard_otherwise() -> None:
    """Without a horde key nothing can work: the entry point opens on Settings, where the first run begins."""
    app = build_app()
    async with app.run_test(size=(80, 24)):
        assert app.current_pane == "dashboard"
        assert app.current_pane_widget.NAME == "dashboard"
    first = BridgeApp(store=Store(demo_settings()), first_run=True)
    async with first.run_test(size=(80, 24)):
        assert first.current_pane == "settings"
        assert first.current_pane_widget.NAME == "settings"
        assert first.query_one("#nav-settings", ClickableRow).has_class("selected")
        assert_layout(first)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_clicking_primary_and_secondary_navigation_rows_switches_panes(size: tuple[int, int]) -> None:
    """Primary and nested rows open their pane; secondary routes retain the parent highlight."""
    app = build_app()
    async with app.run_test(size=size) as pilot:
        assert app.current_pane == "dashboard"
        assert_layout(app)
        assert plain_text(app.query_one("#nav-dashboard")) == "Dashboard"  # clickable: no key index beside the name
        primary_rows = {
            "nav-dashboard",
            "nav-jobs",
            "nav-model_card",
            "nav-engine",
            "nav-settings",
            "nav-logs",
        }
        assert plain_text(app.query_one("#nav-logs")) == "Logs"
        visible_nav = {
            row.id
            for row in app.query(ClickableRow)
            if row.id is not None and row.id.startswith("nav-") and row.display
        }
        assert visible_nav == primary_rows | {"nav-horde", "nav-worker"}
        routes = (
            ("dashboard", "dashboard"),
            ("horde", "horde"),
            ("worker", "worker"),
            ("jobs", "jobs"),
            ("model_card", "model_card"),
            ("engine", "engine"),
            ("engine-config", "engine_config"),
            ("settings", "settings"),
            ("logs", "logs"),
        )
        for nav, name in routes:
            await pilot.click(f"#nav-{nav}")
            await pilot.pause()
            await pilot.pause()
            assert app.current_pane == name
            selected = [row for row in app.query(ClickableRow) if row.has_class("selected")]
            expected = "nav-engine-config" if name == "engine_config" else f"nav-{name}"
            assert [row.id for row in selected] == [expected]
            visible_nav = {
                row.id
                for row in app.query(ClickableRow)
                if row.id is not None and row.id.startswith("nav-") and row.display
            }
            contextual = (
                {"nav-horde", "nav-worker"}
                if name in {"dashboard", "horde", "worker"}
                else {"nav-engine-config"}
                if name in {"engine", "engine_config"}
                else set()
            )
            assert visible_nav == primary_rows | contextual
            if name in {"horde", "worker", "engine_config"}:
                parent = "dashboard" if name != "engine_config" else "engine"
                assert app.query_one(f"#nav-{parent}", ClickableRow).has_class("active-parent")
                assert app.query_one("#nav-engine-config", ClickableRow).display is (parent == "engine")


async def test_number_keys_switch_the_six_primary_destinations() -> None:
    """Keys 1–6 jump to the six primary destinations; Help stays on question mark."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        primary = ("dashboard", "jobs", "model_card", "engine", "settings", "logs")
        for name, key in zip(primary, ("1", "2", "3", "4", "5", "6"), strict=True):
            await pilot.press(key)
            await pilot.pause()
            await pilot.pause()
            assert app.current_pane == name
        await pilot.press("?")
        await pilot.pause()
        assert app.current_pane == "help"
        visible_nav = {
            row.id
            for row in app.query(ClickableRow)
            if row.id is not None and row.id.startswith("nav-") and row.display
        }
        assert visible_nav == {
            "nav-dashboard",
            "nav-jobs",
            "nav-model_card",
            "nav-engine",
            "nav-settings",
            "nav-logs",
        }


async def test_dashboard_shell_screenshots_cover_supported_sizes() -> None:
    """Capture the real shell's contextual Dashboard navigation at 80×24 and 200×60."""
    navigation_artifacts = ARTIFACTS_DIR / "navigation"
    navigation_artifacts.mkdir(parents=True, exist_ok=True)
    for size in ((80, 24), (200, 60)):
        app = BridgeApp(store=demo_store())
        async with app.run_test(size=size):
            assert_layout(app)
            width, height = size
            written = app.save_screenshot(
                filename=f"dashboard-{width}x{height}.svg",
                path=str(navigation_artifacts),
            )
            assert Path(written).is_file()
            assert Path(written).read_text(encoding="utf-8").lstrip().startswith("<")


async def test_footer_shows_the_shell_bindings() -> None:
    """The footer's active bindings carry the shell's quit, refresh and help keys."""
    declared = {key: action for key, action, _label in BridgeApp.BINDINGS}
    assert declared["q"] == declared["ctrl+c"] == declared["ctrl+q"] == "request_quit"
    app = build_app()
    async with app.run_test(size=(80, 24)):
        actions = {key: active.binding.action for key, active in app.screen.active_bindings.items()}
        assert actions["q"] == "request_quit"
        # ctrl+c: the Screen declares copy_text (declined with nothing selected, at which
        # point the app binding fires — pinned behaviourally by the quit-keys test).
        assert actions["ctrl+c"] in ("request_quit", "screen.copy_text")
        assert actions["ctrl+q"] == "request_quit"
        assert actions["r"] == "refresh('all')"
        assert actions["question_mark"] == "show('help')"
        assert app.query_one(Footer) is not None


async def test_the_command_palette_is_off() -> None:
    """ctrl+p is not bound: the palette offers Textual's own quit, which skips the confirm."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        assert "ctrl+p" not in app.screen.active_bindings
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert len(app.screen_stack) == 1


# --------------------------------------------------------------------------- #
# Start/stop, maintenance, quit
# --------------------------------------------------------------------------- #


async def test_s_starts_the_worker_when_stopped() -> None:
    """With the worker stopped, ``s`` calls start_worker without asking."""
    fake = FakeSupervisor()
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="stopped"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("s")
        await pilot.pause()
        assert fake.named("start_worker") == [{}]
        assert fake.named("stop_worker") == []


async def test_readonly_second_session_blocks_actions_and_exit_leaves_owner_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second shell hides start/stop, blocks remote edits, and exits without stopping its owner."""

    async def keep_runtime_open(runtime: Any) -> None:
        await asyncio.Future()

    monkeypatch.setattr("basalt_worker.runtime.run_runtime", keep_runtime_open)
    fake = FakeSupervisor()
    saved: list[Settings] = []
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="stopped"))
    runtime = type("ReadOnlyRuntime", (), {"owns_instance": False})()
    app = BridgeApp(supervisor=fake, store=store, runtime=runtime, save_settings=saved.append)
    async with app.run_test(size=(80, 24)) as pilot:
        assert app.read_only
        assert "s" not in app.screen.active_bindings
        assert app.query_one("#first-run").display
        assert "another instance" in plain_text(app.query_one("#first-run")).lower()
        app.query_one("#first-run").scroll_visible(animate=False)
        await pilot.pause()
        assert await pilot.click("#first-run")
        await settle(pilot, app)
        assert app.current_pane == "engine"
        app.post_message(PaneOpen("worker"))
        await settle(pilot, app)
        for selector in ("#start", "#stop", "#maintenance-on", "#maintenance-off", "#save-info", "#delete"):
            assert app.query_one(selector).disabled
        app.query_one("#delete").scroll_visible(animate=False)
        await pilot.pause()
        assert await pilot.click("#delete")
        await pilot.press("s")
        await settle(pilot, app)
        app.post_message(WorkerStart())
        app.post_message(WorkerStop())
        app.post_message(WorkerInfoSave(name="not-owner"))
        app.post_message(WorkerDelete(confirm_name=DEMO_WORKER_NAME))
        app.post_message(WorkerMaintenance(on=True))
        app.post_message(SettingsSave(demo_settings()))
        app.post_message(EngineAction("sleep"))
        await settle(pilot, app)
        assert fake.named("start_worker") == []
        assert fake.named("stop_worker") == []
        assert fake.named("update_worker_info") == []
        assert fake.named("delete_worker") == []
        assert fake.named("set_maintenance") == []
        assert fake.named("engine_action") == []
        assert saved == []
        app.post_message(PaneOpen("settings"))
        await settle(pilot, app)
        assert app.query_one("#save-settings").disabled
        assert app.query_one("#save-basalt-key").disabled
        await pilot.press("q")
        await settle(pilot, app)
        assert fake.named("request_exit") == []


async def test_s_asks_before_stopping_when_online_and_escape_cancels() -> None:
    """With the worker online, ``s`` asks first; escape cancels, confirming stops."""
    fake = FakeSupervisor()
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="online"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("escape")
        await settle(pilot, app)
        assert fake.named("stop_worker") == []
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("enter")  # the confirm button holds focus
        await settle(pilot, app)
        assert fake.named("stop_worker") == [{"maintenance": None, "message": None}]


@pytest.mark.parametrize("key", ["q", "ctrl+c", "ctrl+q"])
async def test_quit_keys_ask_first_and_request_exit_exactly_once(key: str) -> None:
    """Every quit key asks; confirming awaits request_exit once; a second ask is refused."""
    fake = FakeSupervisor()
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="online"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press(key)
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        assert "Running jobs finish first" in app.screen.body_text
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("request_exit") == [{}]
        await pilot.press(key)
        await pilot.pause()
        assert not isinstance(app.screen, Confirm)
        assert fake.named("request_exit") == [{}]


async def test_quitting_a_stopped_worker_does_not_warn_about_maintenance() -> None:
    """A stopped worker's quit confirmation does not claim that the horde will be notified."""
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="stopped"))
    fake = FakeSupervisor()
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("q")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        assert app.screen.body_text == "BasaltWorker will close."


async def test_maintenance_on_asks_and_off_applies_directly() -> None:
    """Maintenance on confirms with the settings message; off calls set_maintenance at once."""
    fake = FakeSupervisor()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerMaintenance(on=True))
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        screen = app.screen
        assert isinstance(screen, Confirm)
        assert "Stopped by its operator" in screen.body_text
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("set_maintenance") == [{"on": True, "message": ""}]
        app.post_message(WorkerMaintenance(on=False))
        await pilot.pause()
        await settle(pilot, app)
        assert not isinstance(app.screen, Confirm)
        assert fake.named("set_maintenance")[-1] == {"on": False, "message": ""}


# --------------------------------------------------------------------------- #
# Refresh and the horde factory
# --------------------------------------------------------------------------- #


async def test_r_stamps_the_refresh_and_pulls_the_workers_list() -> None:
    """``r`` marks the refresh and, for ``all``, fetches this key's workers through the factory."""
    record = {"id": "w-1", "name": DEMO_WORKER_NAME}
    app = build_app(
        horde_factory=mock_horde_factory(workers_mine_handler([record])),
        horde_key=FAKE_HORDE_KEY,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("r")
        await pilot.pause()
        assert app._store.state.last_refresh > 0.0
        assert app._store.state.workers == [record]


async def test_horde_refusal_on_refresh_becomes_an_alert() -> None:
    """A HordeError while refreshing becomes a warning alert, not a crash."""

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"rc": "UNAVAILABLE", "message": "later"})

    app = build_app(horde_factory=mock_horde_factory(refuse), horde_key=FAKE_HORDE_KEY)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(Refresh("horde"))
        await pilot.pause()
        alerts = app._store.state.alerts
        assert [alert.key for alert in alerts] == ["horde-refresh"]
        assert alerts[0].level == "warning"
        assert "status 503" in alerts[0].body


# --------------------------------------------------------------------------- #
# Error dialogs
# --------------------------------------------------------------------------- #


async def test_worker_refused_on_start_opens_the_dialog_and_the_app_survives() -> None:
    """A refused start shows the Start-refused dialog; closing it leaves the shell running."""
    fake = FakeSupervisor()
    fake.start_refusal = WorkerRefused("no horde key")
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="stopped"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("s")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "Start refused"
        assert "no horde key" in screen.body_text
        assert screen.body_text == "no horde key"
        await pilot.click("#ok")
        await pilot.pause()
        assert not isinstance(app.screen, ErrorDialog)
        await pilot.press("1")
        await pilot.pause()
        assert app.current_pane == "dashboard"  # the app keeps running


async def test_engine_error_opens_a_dialog_and_the_app_survives() -> None:
    """An EngineError from the fake opens the '<action> refused' dialog; closing it is fine."""
    fake = FakeSupervisor()
    fake.engine_refusal = EngineError("sleep", "engine busy")
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineAction("sleep"))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "sleep refused"
        assert screen.body_text == "engine busy"
        await pilot.click("#ok")
        await pilot.pause()
        assert not isinstance(app.screen, ErrorDialog)


async def test_horde_error_on_info_save_opens_a_dialog_and_the_app_survives() -> None:
    """A HordeError from update_worker_info opens the horde dialog; closing it is fine."""
    fake = FakeSupervisor()
    fake.horde_refusal = HordeError(403, "PERM", "not allowed")
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerInfoSave(info="new info"))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "The horde refused the change"
        assert screen.body_text == "status 403, rc PERM: not allowed"
        await pilot.click("#ok")
        await pilot.pause()
        assert not isinstance(app.screen, ErrorDialog)
        assert fake.named("update_worker_info") == [{"info": "new info", "name": None, "team": None}]


async def test_slow_write_allows_navigation_then_disconnect_does_not_replay_or_rename() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    received: list[str] = []

    class SlowWorker(FakeSupervisor):
        async def update_worker_info(self, *, info=None, name=None, team=None) -> None:
            received.append(name)
            if len(received) == 1:
                started.set()
                await release.wait()
                raise HordeError(0, None, "connection lost after sending")

    app = build_app(supervisor=SlowWorker())
    async with app.run_test(size=(100, 32)) as pilot:
        original = app.settings.worker.name
        app.post_message(WorkerInfoSave(name="unconfirmed-name"))
        await asyncio.wait_for(started.wait(), 2)
        try:
            await asyncio.wait_for(pilot.click("#nav-jobs"), 2)
            assert app.current_pane == "jobs"
            assert received == ["unconfirmed-name"]
        finally:
            release.set()
        await settle(pilot, app)
        assert isinstance(app.screen, ErrorDialog)
        assert app.settings.worker.name == original
        await pilot.click("#ok")
        app.post_message(WorkerInfoSave(name="operator-retry"))
        await settle(pilot, app)
        assert received == ["unconfirmed-name", "operator-retry"]
        assert app.settings.worker.name == "operator-retry"


@pytest.mark.parametrize("quit_while_pending", [True, False])
async def test_queued_writes_keep_order_and_quit_cancels_unsent_work(quit_while_pending: bool) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    class HeldWorker(FakeSupervisor):
        async def update_worker_info(self, *, info=None, name=None, team=None) -> None:
            calls.append(info)
            started.set()
            await release.wait()

    fake = HeldWorker()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(100, 32)) as pilot:
        for value in ("one", "two", "two", "three"):
            app.post_message(WorkerInfoSave(info=value))
        await asyncio.wait_for(started.wait(), 2)
        try:
            await asyncio.wait_for(pilot.pause(), 2)
            assert calls == ["one"]
            if quit_while_pending:
                await asyncio.wait_for(pilot.press("q"), 2)
                assert isinstance(app.screen, Confirm)
                await pilot.press("enter")
                await settle(pilot, app)
                assert fake.named("request_exit") == [{}]
        finally:
            release.set()
        await settle(pilot, app)
        assert calls == (["one"] if quit_while_pending else ["one", "two", "three"])


async def test_runtime_actions_without_a_supervisor_show_not_connected() -> None:
    """Detached shell: a runtime action shows the not-connected error and changes nothing.

    ``s`` from the stopped state maps to start, which needs no confirm; the stop flow
    would ask first (pinned by the stop tests) and its carry-out shows the same error.
    """
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="stopped"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("s")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "Not connected"
        assert screen.body_text == "The runtime is not attached in this session."
        await pilot.click("#ok")
        await pilot.pause()
        app.post_message(EngineAction("sleep"))
        await pilot.pause()
        assert isinstance(app.screen, ErrorDialog)


# --------------------------------------------------------------------------- #
# Engine actions
# --------------------------------------------------------------------------- #


async def test_a_stop_asked_twice_opens_one_dialog_and_stops_once() -> None:
    """Two stop requests in a row give one confirm; confirming stops once and leaves no dialog.

    The second request arrives while the first confirm is still going up — the window a key
    tapped twice quickly hits: the second press is handled before the dialog can swallow it.
    """
    fake = FakeSupervisor()
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="online"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerStop())
        await pilot.pause()  # the first flow has begun: its confirm is mounting
        app.post_message(WorkerStop())
        await settle(pilot, app)
        assert sum(isinstance(screen, Confirm) for screen in app.screen_stack) == 1
        assert isinstance(app.screen, Confirm)
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("stop_worker") == [{"maintenance": None, "message": None}]
        assert len(app.screen_stack) == 1  # no orphaned dialog is left behind


async def test_a_flow_requested_while_a_confirm_is_open_is_dropped() -> None:
    """Stop, then an engine restart, while the stop confirm is up: only the stop is asked and run."""
    fake = FakeSupervisor()
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="online"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerStop())
        app.post_message(EngineAction("restart"))
        await settle(pilot, app)
        confirms = [screen for screen in app.screen_stack if isinstance(screen, Confirm)]
        assert [plain_text(confirm.query_one("#title")) for confirm in confirms] == ["Stop the worker?"]
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("stop_worker") == [{"maintenance": None, "message": None}]
        assert fake.named("engine_action") == []
        assert len(app.screen_stack) == 1
        app.post_message(EngineAction("restart"))  # the slot is free again once the dialog is gone
        await settle(pilot, app)
        assert isinstance(app.screen, Confirm)


async def test_engine_restart_asks_first_and_sleep_does_not() -> None:
    """restart opens a danger confirm; sleep goes straight to the supervisor."""
    fake = FakeSupervisor()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineAction("restart"))
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("escape")
        await settle(pilot, app)
        assert fake.named("engine_action") == []
        app.post_message(EngineAction("restart"))
        await pilot.pause()
        await pilot.press("enter")
        await settle(pilot, app)
        assert [payload["action"] for payload in fake.named("engine_action")] == ["restart"]
        app.post_message(EngineAction("sleep"))
        await settle(pilot, app)
        assert [payload["action"] for payload in fake.named("engine_action")] == ["restart", "sleep"]
        assert not isinstance(app.screen, Confirm)


async def test_rescan_weights_scans_the_model_dirs_without_the_supervisor(tmp_path: Path) -> None:
    """rescan_weights fills app.weights from settings.engine.model_dirs; the fake is untouched."""
    weights_dir = tmp_path / "weights"
    weights_dir.mkdir()
    (weights_dir / "demo.basalt").write_bytes(b"weights")
    settings = Settings(
        worker=WorkerSettings(name=DEMO_WORKER_NAME),
        engine=EngineSettings(mode="managed", model_dirs=[str(weights_dir)]),
    )
    fake = FakeSupervisor()
    app = build_app(supervisor=fake, settings=settings)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineAction("rescan_weights"))
        await pilot.pause()
        assert [weight.path.name for weight in app.weights] == ["demo.basalt"]
        assert fake.named("engine_action") == []


async def test_engine_answer_is_logged() -> None:
    """A successful engine action logs its answer into the store's log ring."""
    fake = FakeSupervisor()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineAction("sleep"))
        await pilot.pause()
        messages = [event.message for event in app._store.state.logs]
        assert any("engine action 'sleep'" in message and "status" in message for message in messages)


# --------------------------------------------------------------------------- #
# Card overrides and settings
# --------------------------------------------------------------------------- #


async def test_card_override_updates_store_settings_and_reaches_runtime_and_disk() -> None:
    """A valid override lands in the store, is persisted, and reloads on the supervisor."""
    fake = FakeSupervisor()
    saved: list[Settings] = []
    app = build_app(supervisor=fake, save_settings=saved.append)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(CardOverride("max_length", 4096))
        await pilot.pause()
        assert app._store.state.settings is not None
        assert app._store.state.settings.card.max_length == 4096
        assert app.settings.card.max_length == 4096
        assert len(saved) == 1 and saved[0].card.max_length == 4096
        reloaded = fake.named("reload_settings")
        assert len(reloaded) == 1 and reloaded[0]["settings"].card.max_length == 4096


async def test_card_override_refuses_an_unknown_field_and_a_bad_value() -> None:
    """An unknown field and an out-of-range value each open a dialog and change nothing."""
    fake = FakeSupervisor()
    saved: list[Settings] = []
    app = build_app(supervisor=fake, save_settings=saved.append)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(CardOverride("not_a_field", 1))
        await pilot.pause()
        assert isinstance(app.screen, ErrorDialog)
        await pilot.click("#ok")
        await pilot.pause()
        app.post_message(CardOverride("max_length", 0))  # below the one-token minimum
        await pilot.pause()
        assert isinstance(app.screen, ErrorDialog)
        await pilot.click("#ok")
        await pilot.pause()
        assert app.settings.card.max_length is None
        assert saved == []
        assert fake.named("reload_settings") == []


async def test_settings_save_stops_at_a_refusing_supervisor() -> None:
    """A WorkerRefused from reload_settings shows a dialog; nothing is persisted."""
    fake = FakeSupervisor()
    fake.reload_refusal = WorkerRefused("name is taken")
    saved: list[Settings] = []
    app = build_app(supervisor=fake, save_settings=saved.append)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(SettingsSave(demo_settings()))
        await pilot.pause()
        assert isinstance(app.screen, ErrorDialog)
        assert app.screen.title_text == "Refused"  # type: ignore[union-attr]
        assert saved == []


# --------------------------------------------------------------------------- #
# Engine config editor round-trip
# --------------------------------------------------------------------------- #


VALID_DOC: dict[str, Any] = {"version": 2, "models": [{"model": "m.basalt"}]}


def write_config(tmp_path: Path, name: str, document: dict[str, Any]) -> Path:
    """Write a config file plus its weights file into ``tmp_path`` and return the config path."""
    path = tmp_path / name
    path.write_text(__import__("json").dumps(document), encoding="utf-8")
    (tmp_path / "m.basalt").write_bytes(b"weights")  # so validate() finds the model file
    return path


async def test_engine_config_select_then_save_round_trip(tmp_path: Path) -> None:
    """Open a config, save a valid document; the file, issues, settings and log follow."""
    fake = FakeSupervisor()
    saved: list[Settings] = []
    path = write_config(tmp_path, "conf.json", VALID_DOC)
    app = build_app(supervisor=fake, save_settings=saved.append)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineConfigSelect(str(path)))
        await pilot.pause()
        assert app.open_config is not None and app.open_config.path == path
        assert app.config_issues == []
        document = {"version": 2, "server": {"port": 8080}, "models": [{"model": "m.basalt"}]}
        app.post_message(EngineConfigSave(str(path), document))
        await pilot.pause()
        assert app.config_issues == []
        assert '"port": 8080' in path.read_text(encoding="utf-8")
        assert app.settings.engine.active_config == str(path)
        assert len(saved) == 1
        assert any("engine config saved" in event.message for event in app._store.state.logs)


async def test_engine_config_save_refuses_an_api_key_and_writes_nothing(tmp_path: Path) -> None:
    """A document carrying an api-key is refused with a dialog and the file stays as it was."""
    fake = FakeSupervisor()
    path = write_config(tmp_path, "conf.json", VALID_DOC)
    before = path.read_bytes()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineConfigSelect(str(path)))
        await pilot.pause()
        bad = {"version": 2, "api-key": FAKE_HORDE_KEY, "models": [{"model": "m.basalt"}]}
        app.post_message(EngineConfigSave(str(path), bad))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "The config was not saved"  # type: ignore[union-attr]
        assert "api-key" in screen.body_text  # type: ignore[union-attr]
        assert path.read_bytes() == before
        assert any("api-key" in issue.path for issue in app.config_issues)


async def test_engine_config_save_refuses_an_external_edit_with_the_reload_hint(tmp_path: Path) -> None:
    """A file edited on disk since load refuses the save with the Reload / Save-as text."""
    fake = FakeSupervisor()
    path = write_config(tmp_path, "conf.json", VALID_DOC)
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineConfigSelect(str(path)))
        await pilot.pause()
        path.write_text('{"version": 2, "models": [{"model": "other.basalt"}]}', encoding="utf-8")  # external edit
        app.post_message(EngineConfigSave(str(path), dict(VALID_DOC)))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "Config changed on disk"  # type: ignore[union-attr]
        assert "Reload, or use Save as." in screen.body_text  # type: ignore[union-attr]


async def test_engine_config_save_as_re_targets_the_open_config(tmp_path: Path) -> None:
    """Save As writes the other file and re-targets open_config.path and the active config."""
    fake = FakeSupervisor()
    saved: list[Settings] = []
    path = write_config(tmp_path, "conf.json", VALID_DOC)
    other = tmp_path / "other.json"
    app = build_app(supervisor=fake, save_settings=saved.append)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineConfigSelect(str(path)))
        await pilot.pause()
        app.post_message(EngineConfigSave(str(other), dict(VALID_DOC), save_as=True))
        await pilot.pause()
        assert other.is_file()
        assert app.open_config is not None and app.open_config.path == other
        assert app.settings.engine.active_config == str(other)
        assert any("engine config saved" in event.message for event in app._store.state.logs)


async def test_engine_config_save_without_an_open_config_is_refused(tmp_path: Path) -> None:
    """Saving while no config is open shows the error dialog."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(EngineConfigSave(str(tmp_path / "x.json"), dict(VALID_DOC)))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ErrorDialog)
        assert screen.title_text == "No config open"  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# Store-reaching handlers
# --------------------------------------------------------------------------- #


async def test_job_select_privacy_toggle_and_alert_dismiss_reach_the_store() -> None:
    """The three simple handlers mutate exactly their store slot."""
    store = Store(demo_settings())
    store.apply(AlertEvent(level="info", title="t", body="b", key="alert-1"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(JobSelect("job-9"))
        await pilot.pause()
        assert app._store.state.selected_job == "job-9"
        app.post_message(PrivacyToggle(show=True))
        await pilot.pause()
        assert app._store.state.privacy_show_prompts is True
        app.post_message(AlertDismiss("alert-1"))
        await pilot.pause()
        assert app._store.state.alerts == []
        app.post_message(JobSelect(None))
        await pilot.pause()
        assert app._store.state.selected_job is None


async def test_prompt_visibility_reaches_the_runtime_and_a_job_s_text_is_read_only_while_shown() -> None:
    """Hidden: ``job_text`` answers None without asking the runtime. Shown: the toggle reaches it and the text comes back.

    The runtime keeps what a job was given only while prompts are shown and forgets it the
    moment they are not, so the interface has nothing to show for a hidden session.
    """
    fake = FakeSupervisor()
    fake.payloads["job-1"] = {"kind": "prompt", "prompt": "a fake prompt"}
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        assert await app.job_text("job-1") is None
        assert fake.named("job_payload") == []  # hidden: the runtime is not even asked
        app.post_message(PrivacyToggle(show=True))
        await settle(pilot, app)
        assert fake.named("set_show_prompts") == [{"on": True}]
        assert await app.job_text("job-1") == {"kind": "prompt", "prompt": "a fake prompt"}
        app.post_message(PrivacyToggle(show=False))
        await settle(pilot, app)
        assert fake.named("set_show_prompts")[-1] == {"on": False}
        assert await app.job_text("job-1") is None
        assert len(fake.named("job_payload")) == 1  # hidden again: not asked again


async def test_no_job_text_without_a_runtime_even_when_prompts_are_shown() -> None:
    """A detached shell answers None whatever the toggle says."""
    store = Store(demo_settings())
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(PrivacyToggle(show=True))
        await settle(pilot, app)
        assert app._store.state.privacy_show_prompts is True
        assert await app.job_text("job-1") is None


async def test_worker_info_save_adopts_a_new_name_into_the_settings() -> None:
    """A successful rename becomes the configured worker name in store and app settings."""
    fake = FakeSupervisor()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerInfoSave(name="BasaltWorker-renamed"))
        await pilot.pause()
        assert app.settings.worker.name == "BasaltWorker-renamed"
        assert app._store.state.settings.worker.name == "BasaltWorker-renamed"


async def test_worker_delete_confirms_by_typing_the_name(tmp_path: Path) -> None:  # noqa: ARG001
    """The delete confirm requires the exact worker name; only then is delete_worker called."""
    fake = FakeSupervisor()
    app = build_app(supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerDelete(confirm_name=DEMO_WORKER_NAME))
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("enter")  # confirm is disabled until the name matches
        await settle(pilot, app)
        assert fake.named("delete_worker") == []
        await pilot.press(*list(DEMO_WORKER_NAME))
        await pilot.pause()
        await pilot.press("enter")  # enter inside the typed confirmation submits
        await settle(pilot, app)
        assert fake.named("delete_worker") == [{"confirm_name": DEMO_WORKER_NAME}]


# --------------------------------------------------------------------------- #
# Chrome: pills, kudos, overlay
# --------------------------------------------------------------------------- #


async def test_pills_follow_worker_and_engine_states_through_the_bus() -> None:
    """Bus events drive the store; the header pills carry the new text and level class."""
    bus = EventBus()
    app = build_app(bus=bus)
    async with app.run_test(size=(80, 24)) as pilot:
        await bus.publish(WorkerEvent(state="online"))
        await bus.publish(EngineEvent(state="ready"))
        await bus.wait_idle()
        await pilot.pause()
        worker_pill = app.query_one("#worker-pill", Pill)
        engine_pill = app.query_one("#engine-pill", Pill)
        assert plain_text(worker_pill) == "online" and worker_pill.has_class("level-ok")
        assert plain_text(engine_pill) == "ready" and engine_pill.has_class("level-ok")
        await bus.publish(WorkerEvent(state="maintenance"))
        await bus.publish(EngineEvent(state="down"))
        await bus.wait_idle()
        await pilot.pause()
        assert plain_text(worker_pill) == "maintenance" and worker_pill.has_class("level-warn")
        assert plain_text(engine_pill) == "down" and engine_pill.has_class("level-error")


async def test_the_two_state_pills_do_not_touch() -> None:
    """A column separates the worker's pill from the engine's: two states, not one blob."""
    app = build_app()
    async with app.run_test(size=(80, 24)):
        worker = app.query_one("#worker-pill", Pill).region
        engine = app.query_one("#engine-pill", Pill).region
        assert worker.x + worker.width < engine.x


async def test_kudos_line_shows_the_session_total_or_a_dash() -> None:
    """With a session snapshot the header shows the total; without one, a dash."""
    store = Store(demo_settings())
    store.apply(StatsEvent(snapshot={"kudos_total": 12.3}))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)):
        assert plain_text(app.query_one("#kudos")) == "kudos 12.3"
    fresh = build_app()
    async with fresh.run_test(size=(80, 24)):
        assert plain_text(fresh.query_one("#kudos")) == "kudos —"


async def test_a_scrollbar_track_takes_the_background_of_its_content() -> None:
    """The Help pane scrolls at 80×24: its scrollbar column is the thumb on the content's background.

    Unstyled, the track is painted black — a black column beside the pane wherever a
    scroll container shows a scrollbar.
    """
    app = BridgeApp(store=demo_store())
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(PaneOpen("help"))
        await pilot.pause()
        await pilot.pause()
        scroller = app.current_pane_widget.query_one(VerticalScroll)
        assert scroller.show_vertical_scrollbar
        column = scroller.region.right - 1
        content = channels(app.screen.get_style_at(column - 3, scroller.region.y + 1).bgcolor)
        thumb = channels(scroller.styles.scrollbar_color)  # opaque over the track, as Textual composites it
        for row in range(scroller.region.y, scroller.region.bottom):
            style = app.screen.get_style_at(column, row)
            shown = style.color if style.reverse else style.bgcolor  # a thumb cell is reverse video
            assert channels(shown) in (content, thumb), (column, row, shown)


async def test_nothing_paints_over_the_header_or_the_footer() -> None:
    """Every cell of the header row and of the footer row shows the header or the footer.

    Docked widgets do not stack in Textual: a sidebar docked to the left covers the header's
    left part while every interactive widget stays on screen and nothing looks off to a
    reachability check. The header and the footer are the app's own furniture; this is where
    their wholeness is pinned.
    """
    app = BridgeApp(store=demo_store())
    async with app.run_test(size=(80, 24)):
        screen = app.screen
        header = app.query_one("#header", Header)
        footer = app.query_one(Footer)
        for row, owner in ((0, header), (app.size.height - 1, footer)):
            for column in range(app.size.width):
                shown, _ = screen.get_widget_at(column, row)
                assert shown is owner or owner in shown.ancestors, (column, row, shown)


async def test_demo_store_kudos_reach_the_header() -> None:
    """The demo store's session drives the header's kudos line."""
    app = BridgeApp(store=demo_store())
    async with app.run_test(size=(80, 24)):
        assert plain_text(app.query_one("#kudos")) == "kudos 37.5"


@pytest.mark.parametrize(
    ("width", "height", "visible"),
    [(60, 15, True), (80, 24, False), (100, 32, False)],
)
async def test_overlay_applies_only_when_the_terminal_is_too_small(width: int, height: int, visible: bool) -> None:
    """The overlay is displayed exactly while the terminal is below 80×24."""
    from textual.widgets import Static

    app = build_app()
    async with app.run_test(size=(width, height)):
        overlay = app.query_one("#overlay", Static)
        assert overlay.display is visible
        if visible:
            assert f"{width}×{height}" in plain_text(overlay)
            assert "80×24" in plain_text(overlay)


async def test_overlay_follows_the_terminal_across_resizes() -> None:
    """Shrinking shows the overlay with the new size; growing hides it; twice in a row.

    Textual runs the app's ``on_resize`` before its own handler that updates ``App.size``:
    an overlay decided from ``self.size`` would stay one resize behind — missing the small
    terminal and then covering the restored one.
    """
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        overlay = app.query_one("#overlay", Static)
        for size in ((60, 15), (100, 30), (79, 24), (80, 23), (80, 24)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            await pilot.pause()
            too_small = size[0] < 80 or size[1] < 24
            assert overlay.display is too_small, size
            if too_small:
                assert f"this terminal is {size[0]}×{size[1]}" in plain_text(overlay)


async def test_only_the_overlay_is_laid_out_while_the_terminal_is_too_small() -> None:
    """Header, body and footer are not displayed and the Screen grows no scrollbar of its own."""
    app = build_app()
    async with app.run_test(size=(60, 15)) as pilot:
        screen = app.screen
        overlay = app.query_one("#overlay", Static)
        assert app.query_one("#header", Header).display is False
        assert app.query_one("#body").display is False
        assert app.query_one(Footer).display is False
        assert screen.show_vertical_scrollbar is False
        assert screen.show_horizontal_scrollbar is False
        for y in range(screen.size.height):
            for x in range(screen.size.width):
                assert screen.get_widget_at(x, y)[0] is overlay, (x, y)
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        await pilot.pause()
        assert overlay.display is False
        assert app.query_one("#header", Header).display is True
        assert app.query_one("#body").display is True
        assert_layout(app)


async def test_resizing_under_an_open_dialog_moves_the_overlay_and_keeps_the_dialog() -> None:
    """The overlay is found on its own screen while a modal is the current one."""
    fake = FakeSupervisor()
    store = Store(demo_settings())
    store.apply(WorkerEvent(state="online"))
    app = build_app(supervisor=fake, store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(WorkerStop())
        await settle(pilot, app)
        assert isinstance(app.screen, Confirm)
        overlay = app.screen_stack[0].query_one("#overlay", Static)
        await pilot.resize_terminal(60, 15)
        await pilot.pause()
        await pilot.pause()
        assert overlay.display is True
        assert isinstance(app.screen, Confirm)
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        await pilot.pause()
        assert overlay.display is False
        assert isinstance(app.screen, Confirm)


# --------------------------------------------------------------------------- #
# bridge_error_text
# --------------------------------------------------------------------------- #


def test_bridge_error_text_table() -> None:
    """Every bridge failure maps to its dialog title and body; nothing raises."""
    import json

    from pydantic import ValidationError

    from basalt_worker.adapters.basalt_config import ConfigConflictError
    from basalt_worker.config.store import SettingsError

    assert bridge_error_text(WorkerRefused("no key")) == ("Refused", "no key")
    assert bridge_error_text(EngineError("stop", "busy")) == ("stop refused", "busy")
    refused = bridge_error_text(HordeError(403, "BAD", "nope"))
    assert refused == ("The horde refused", "status 403, rc BAD: nope")
    assert "result is unknown" in bridge_error_text(HordeError(0, None, "unreachable"))[1]
    conflict = bridge_error_text(ConfigConflictError("conf.json changed on disk"))
    assert conflict == ("Config changed on disk", "conf.json changed on disk — Reload, or use Save as.")
    assert bridge_error_text(SettingsError("bad key"))[0] == "Invalid settings"
    with pytest.raises(ValidationError) as excinfo:
        Settings.model_validate({"worker": {"name": "abc"}})
    assert bridge_error_text(excinfo.value) == ("Invalid settings", str(excinfo.value))
    assert bridge_error_text(OSError("disk full")) == ("File error", "OSError: disk full")
    assert bridge_error_text(ValueError("boom")) == ("ValueError", "boom")
    assert bridge_error_text(Exception()) == ("Exception", "no details")
    assert json is not None  # keep the local import honest


# --------------------------------------------------------------------------- #
# The demo store
# --------------------------------------------------------------------------- #


def test_demo_store_is_deterministic_and_populated() -> None:
    """Two calls build equal stores holding a submitted and a faulted job, alerts, engine lines."""
    first, second = demo_store().state, demo_store().state
    store_a, store_b = demo_store(), demo_store()
    assert store_a.version == store_b.version
    assert list(store_a.state.jobs) == list(store_b.state.jobs)
    assert (store_a.state.worker_state, store_a.state.engine_state) == (
        store_b.state.worker_state,
        store_b.state.engine_state,
    )
    assert store_a.state.session == store_b.state.session
    states = (first, second)
    jobs = list(first.jobs)
    assert [row.state for row in jobs] == ["submitted", "submitted", "faulted", "running"]
    assert [row.kind for row in jobs] == ["prompt", "chat", "chat", "chat"]
    assert jobs[0].reward == 12.5 and jobs[1].reward == 25.0
    assert jobs[2].fault_reason == "generation_error"
    assert first.session["kudos_total"] == 37.5
    assert first.worker_state == "online" and first.engine_state == "ready"
    assert len(first.alerts) == 2
    assert len(first.logs) == 12
    assert len(first.engine_log_tail) == 3
    assert all(states)  # both snapshots are populated


# --------------------------------------------------------------------------- #
# save_horde_key
# --------------------------------------------------------------------------- #


async def test_save_horde_key_refuses_a_rejected_key_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key the horde rejects raises ValueError; no secrets file is written."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    app = build_app(horde_factory=mock_horde_factory(find_user_handler(403, {"rc": "BADKEY", "message": "rejected"})))
    async with app.run_test(size=(80, 24)):
        with pytest.raises(ValueError, match="rejected the key"):
            await app.save_horde_key(FAKE_HORDE_KEY, url=HORDE_URL)
    assert not (tmp_path / "secrets.toml").exists()


async def test_save_horde_key_persists_an_accepted_key_and_keeps_the_basalt_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An accepted key lands in secrets.toml under the redirected config dir, basalt key intact."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    save_secrets(Secrets(basalt_api_key=FAKE_ENGINE_KEY))
    account = {"username": "demo-owner", "kudos": 5.0, "trusted": False}
    app = build_app(horde_factory=mock_horde_factory(find_user_handler(200, account)))
    async with app.run_test(size=(80, 24)) as pilot:
        returned = await app.save_horde_key(FAKE_HORDE_KEY, url=HORDE_URL)
        assert returned == account
        secrets = load_secrets()
        assert secrets.horde_api_key == FAKE_HORDE_KEY
        assert secrets.basalt_api_key == FAKE_ENGINE_KEY
        await pilot.pause()
        assert any("horde API key saved" in event.message for event in app._store.state.logs)


async def test_save_horde_key_validates_selected_endpoint_before_runtime_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entered Horde URL is used for account validation and runtime installation."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    requested: list[str] = []
    installed: list[tuple[str, str]] = []
    selected_url = "https://selected-horde.test/"

    def handle(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, json={"username": "selected-owner"})

    async def install(url: str, key: str) -> None:
        installed.append((url, key))

    app = build_app(
        horde_factory=lambda url, key: HordeClient(url, key, transport=httpx.MockTransport(handle)),
        install_horde_credentials=install,
    )
    async with app.run_test(size=(80, 24)):
        account = await app.save_horde_key(FAKE_HORDE_KEY, url=selected_url)

    assert requested == ["https://selected-horde.test/api/v2/find_user"]
    assert account["username"] == "selected-owner"
    assert installed == [("https://selected-horde.test", FAKE_HORDE_KEY)]
    assert load_secrets().horde_api_key == FAKE_HORDE_KEY


async def test_cancel_after_account_validation_prevents_runtime_install_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late cancellation after find_user completes leaves runtime and secrets untouched."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    cancelled = False
    installed: list[tuple[str, str]] = []

    def response(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled
        cancelled = True
        return httpx.Response(200, json={"username": "late-owner"})

    async def install(url: str, key: str) -> None:
        installed.append((url, key))

    app = build_app(
        horde_factory=mock_horde_factory(response),
        install_horde_credentials=install,
    )
    async with app.run_test(size=(80, 24)):
        with pytest.raises(asyncio.CancelledError):
            await app.save_horde_key(FAKE_HORDE_KEY, url=HORDE_URL, cancelled=lambda: cancelled)

    assert installed == []
    assert load_secrets().horde_api_key is None


async def test_runtime_refusal_does_not_replace_saved_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runtime refusal after account validation leaves persisted Horde credentials unchanged."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    save_secrets(Secrets(horde_api_key="old-fake-key-0000", basalt_api_key=FAKE_ENGINE_KEY))

    async def refuse_install(url: str, key: str) -> None:
        raise WorkerRefused("stop the worker and let its jobs finish before changing Horde credentials")

    app = build_app(
        horde_factory=mock_horde_factory(find_user_handler()),
        install_horde_credentials=refuse_install,
    )
    async with app.run_test(size=(80, 24)):
        with pytest.raises(WorkerRefused, match="stop the worker"):
            await app.save_horde_key(FAKE_HORDE_KEY, url="https://replacement-horde.test")

    assert load_secrets() == Secrets(horde_api_key="old-fake-key-0000", basalt_api_key=FAKE_ENGINE_KEY)


async def test_cancellation_during_runtime_install_restores_prior_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during the runtime handoff rolls the staged secrets file back."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    previous = Secrets(horde_api_key="old-fake-key-0000", basalt_api_key=FAKE_ENGINE_KEY)
    save_secrets(previous)

    async def cancel_install(url: str, key: str) -> None:
        raise asyncio.CancelledError

    app = build_app(
        horde_factory=mock_horde_factory(find_user_handler()),
        install_horde_credentials=cancel_install,
    )
    async with app.run_test(size=(80, 24)):
        with pytest.raises(asyncio.CancelledError):
            await app.save_horde_key(FAKE_HORDE_KEY, url="https://replacement-horde.test")

    assert load_secrets() == previous


async def test_secrets_write_failure_never_calls_runtime_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An atomic secrets-write error occurs before runtime installation and preserves existing credentials."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    previous = Secrets(horde_api_key="old-fake-key-0000", basalt_api_key=FAKE_ENGINE_KEY)
    save_secrets(previous)
    installed: list[tuple[str, str]] = []
    states: list[bool] = []

    async def install(url: str, key: str) -> None:
        installed.append((url, key))

    def fail_write(secrets: Secrets) -> None:
        raise OSError("simulated secrets write failure")

    monkeypatch.setattr("basalt_worker.tui.app.save_secrets", fail_write)
    app = build_app(
        horde_factory=mock_horde_factory(find_user_handler()),
        install_horde_credentials=install,
    )
    async with app.run_test(size=(80, 24)):
        with pytest.raises(OSError, match="simulated secrets write failure"):
            await app.save_horde_key(
                FAKE_HORDE_KEY,
                url=HORDE_URL,
                commit_state=states.append,
            )

    assert installed == []
    assert states == [True, False]
    assert load_secrets() == previous


# --------------------------------------------------------------------------- #
# Layout and screenshots
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("pane", PANE_NAMES)
@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_shell_layout_holds_for_every_pane(pane: str, size: tuple[int, int]) -> None:
    """No unreachable interactive widgets, at both terminal sizes, on every pane."""
    app = BridgeApp(store=demo_store())
    async with app.run_test(size=size) as pilot:
        app.post_message(PaneOpen(pane))
        await pilot.pause()
        await pilot.pause()
        assert app.current_pane == pane
        assert_layout(app)


@pytest.mark.parametrize("pane", PANE_NAMES)
async def test_shell_screenshot_per_pane_is_written(pane: str) -> None:
    """One SVG of the whole shell per pane lands in tests/artifacts/panes-shell/."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    app = BridgeApp(store=demo_store())
    async with app.run_test(size=(80, 24)) as pilot:
        app.post_message(PaneOpen(pane))
        await pilot.pause()
        await pilot.pause()
        written = app.save_screenshot(filename=f"shell-{pane}.svg", path=str(ARTIFACTS_DIR))
        assert Path(written).is_file()
