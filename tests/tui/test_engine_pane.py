"""Real-shell tests for engine status and operator controls."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from basalt_worker.config.settings import EngineSettings, Settings
from basalt_worker.core.model_card import EngineFacts
from basalt_worker.engine.events import EngineEvent, LogEvent
from basalt_worker.engine.ports import EngineError
from basalt_worker.tui.app import ErrorDialog
from basalt_worker.tui.modals import Confirm
from basalt_worker.tui.panes import EnginePane
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import HotZone, Pill
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, build_app, plain_text, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "W4E1"


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_managed_controls_post_actions_and_status_is_observed(size: tuple[int, int]) -> None:
    """Managed mode exposes launch/restart and reports load progress, not optimistic success."""
    windows = sys.platform == "win32"
    binary = r"C:\Program Files\Basalt\basalt.exe" if windows else "/opt/Basalt Engine/basalt"
    store = Store(Settings(engine=EngineSettings(mode="managed")))
    store.apply(
        EngineEvent(
            state="loading",
            facts=EngineFacts(
                reachable=True,
                loading=True,
                load_percent=42.5,
                model_id="active",
                launch_argv=(
                    binary,
                    "serve",
                    "--api-key-file",
                    "private-key-file",
                    "--api-key",
                    "fake-secret-value",
                ),
                slots=(
                    {"id": 0, "state": "processing", "processing": {"model": "active", "prompt": "private prompt"}},
                    {"id": 1, "state": "idle"},
                ),
                model_status={"value": "loaded", "progress": 100, "secret": "must-not-display"},
            ),
        )
    )
    supervisor = FakeSupervisor()
    app = build_app(store=store, supervisor=supervisor)
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        assert not app.query_one("#load-engine", HotZone).display
        assert plain_text(app.query_one("#engine-health")) == "Health: loading (42.5%)"
        assert app.query_one("#launch", HotZone).disabled
        quoted_binary = f'"{binary}"' if windows else f"'{binary}'"
        assert quoted_binary in plain_text(app.query_one("#engine-restart-command"))
        assert "private-key-file" in plain_text(app.query_one("#engine-restart-command"))
        assert "fake-secret-value" not in plain_text(app.query_one("#engine-restart-command"))
        assert "processing" in plain_text(app.query_one("#engine-slots"))
        assert "private prompt" not in plain_text(app.query_one("#engine-slots"))
        assert "active" in plain_text(app.query_one("#engine-model-status"))
        assert "value=loaded" in plain_text(app.query_one("#engine-model-status"))
        assert "must-not-display" not in plain_text(app.query_one("#engine-model-status"))
        assert "must-not-display" not in plain_text(app.query_one("#engine-restart-command"))
        assert isinstance(app.current_pane_widget, EnginePane)
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        width, height = size
        app.save_screenshot(filename=f"managed-loading-{width}x{height}.svg", path=str(ARTIFACTS))


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
@pytest.mark.parametrize("confirm", [False, True])
async def test_attached_engine_model_switch_requires_confirmation(size: tuple[int, int], confirm: bool) -> None:
    """Attached controls permit observed operations but cannot launch or stop a managed process."""
    store = Store()
    store.apply(EngineEvent(state="ready", facts=EngineFacts(reachable=True, model_ids=("alpha",), concurrency=8)))
    supervisor = FakeSupervisor()
    app = build_app(store=store, supervisor=supervisor)
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        pane = app.current_pane_widget
        assert isinstance(pane, EnginePane)
        pane.query_one("#model-choice").value = "beta"
        await pilot.click(pane.query_one("#switch-model"))
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        width, height = size
        app.save_screenshot(filename=f"switch-confirm-{width}x{height}.svg", path=str(ARTIFACTS))
        await pilot.press("enter" if confirm else "escape")
        await settle(pilot, app)
        assert app.query_one("#launch", HotZone).disabled
        assert app.query_one("#stop-engine", HotZone).disabled
        assert "unavailable in attached mode" in plain_text(app.query_one("#engine-restart-command"))
        assert "Serving: 8" in plain_text(app.query_one("#engine-slots"))
        expected = ("engine_action", {"action": "switch_model", "payload": {"model": "beta"}})
        assert (expected in supervisor.calls) is confirm
        assert_layout(app)
        assert "alpha" in plain_text(app.query_one("#engine-models"))
        assert "Serving: 8" in plain_text(app.query_one("#engine-slots"))
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        width, height = size
        app.save_screenshot(filename=f"switch-result-{confirm}-{width}x{height}.svg", path=str(ARTIFACTS))
        if confirm:
            app.save_screenshot(filename=f"attached-engine-{width}x{height}.svg", path=str(ARTIFACTS))


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_busy_refusal_is_shown_and_controls_remain_observed(size: tuple[int, int]) -> None:
    store = Store()
    store.apply(EngineEvent(state="ready", facts=EngineFacts(reachable=True, is_basalt=True, loaded=False)))
    supervisor = FakeSupervisor()
    supervisor.engine_refusal = EngineError("load", "engine busy (409)")
    app = build_app(store=store, supervisor=supervisor)
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        pane = app.current_pane_widget
        assert isinstance(pane, EnginePane)
        await pilot.click(pane.query_one("#load-engine"))
        await settle(pilot, app)
        assert isinstance(app.screen, ErrorDialog)
        assert app.screen.body_text == "engine busy (409)"
        assert plain_text(pane.query_one("#engine-health")) == "Health: reachable"
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        width, height = size
        app.save_screenshot(filename=f"busy-refusal-{width}x{height}.svg", path=str(ARTIFACTS))


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_control_buttons_are_clickable_when_enabled(size: tuple[int, int]) -> None:
    """Drive every enabled button, including confirmations, through the real shell."""
    for action, state, facts, managed in (
        ("launch", "down", EngineFacts(), True),
        ("stop-engine", "ready", EngineFacts(reachable=True), True),
        ("apply-restart", "ready", EngineFacts(reachable=True), True),
        ("load-engine", "ready", EngineFacts(reachable=True, loaded=False), False),
        ("unload-engine", "ready", EngineFacts(reachable=True, loaded=True), False),
        ("sleep-engine", "ready", EngineFacts(reachable=True, loaded=True), False),
        ("wake-engine", "asleep", EngineFacts(reachable=True, asleep=True), False),
    ):
        store = Store(Settings(engine=EngineSettings(mode="managed" if managed else "attached")))
        store.apply(EngineEvent(state=state, facts=facts))
        supervisor = FakeSupervisor()
        app = build_app(store=store, supervisor=supervisor)
        async with app.run_test(size=size) as pilot:
            await settle(pilot, app)
            await pilot.press("4")
            await pilot.pause()
            pane = app.current_pane_widget
            assert isinstance(pane, EnginePane)
            button = pane.query_one(f"#{action}", HotZone)
            assert not button.disabled
            await pilot.click(button)
            await pilot.pause()
            if action in {"stop-engine", "apply-restart"}:
                assert isinstance(app.screen, Confirm)
                await pilot.press("enter")
                await settle(pilot, app)
            call = (
                "engine_action",
                {
                    "action": {"stop-engine": "stop", "apply-restart": "restart"}.get(
                        action, action.replace("-engine", "")
                    ),
                    "payload": None,
                },
            )
            assert call in supervisor.calls
            assert_layout(app)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
@pytest.mark.parametrize("confirm", [False, True])
async def test_managed_restart_confirmation_runs_only_after_enter(size: tuple[int, int], confirm: bool) -> None:
    """Restart asks first; Enter runs exactly one restart and Escape cancels it."""
    store = Store(Settings(engine=EngineSettings(mode="managed")))
    store.apply(EngineEvent(state="ready", facts=EngineFacts(reachable=True, loaded=True)))
    supervisor = FakeSupervisor()
    app = build_app(store=store, supervisor=supervisor)
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        pane = app.current_pane_widget
        assert isinstance(pane, EnginePane)
        await pilot.click(pane.query_one("#apply-restart", HotZone))
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        width, height = size
        app.save_screenshot(filename=f"managed-restart-confirm-{width}x{height}.svg", path=str(ARTIFACTS))
        await pilot.press("enter" if confirm else "escape")
        await settle(pilot, app)
        restart = ("engine_action", {"action": "restart", "payload": None})
        assert (restart in supervisor.calls) is confirm
        if confirm:
            assert any("engine action 'restart' answered" in event.message for event in store.state.logs)
        assert_layout(app)
        app.save_screenshot(filename=f"managed-restart-{confirm}-{width}x{height}.svg", path=str(ARTIFACTS))


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_controls_scroll_and_activate_from_keyboard(size: tuple[int, int]) -> None:
    """The switch remains reachable in the pane's scroll region and works from Enter."""
    store = Store()
    store.apply(EngineEvent(state="ready", facts=EngineFacts(reachable=True, model_ids=("alpha",))))
    supervisor = FakeSupervisor()
    app = build_app(store=store, supervisor=supervisor)
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        pane = app.current_pane_widget
        assert isinstance(pane, EnginePane)
        scroll = pane.query_one("#engine-scroll")
        scroll.scroll_end(animate=False)
        pane.query_one("#model-choice").value = "gamma"
        switch = pane.query_one("#switch-model", HotZone)
        switch.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("escape")
        await settle(pilot, app)
        assert not any(call[1].get("action") == "switch_model" for call in supervisor.calls)
        assert_layout(app)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_down_error_and_log_are_honest(tmp_path: Path, size: tuple[int, int]) -> None:
    """Down state disables server actions and retains the last engine log line."""
    store = Store()
    store.apply(EngineEvent(state="error", facts=EngineFacts(reachable=False)))
    store.apply(LogEvent(level="error", message="[engine] start failed: executable missing"))
    app = build_app(store=store, supervisor=FakeSupervisor())
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        assert plain_text(app.query_one("#engine-state", Pill)) == "error"
        assert plain_text(app.query_one("#engine-health")) == "Health: down"
        assert plain_text(app.query_one("#engine-log")).endswith("start failed: executable missing")
        for selector in (
            "#launch",
            "#stop-engine",
            "#load-engine",
            "#unload-engine",
            "#sleep-engine",
            "#wake-engine",
            "#switch-model",
            "#apply-restart",
        ):
            assert not app.query_one(selector, HotZone).display
        assert_layout(app)
        app.save_screenshot(filename="engine.svg", path=str(tmp_path))
        assert (tmp_path / "engine.svg").is_file()


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_view_updates_when_observed_model_changes(size: tuple[int, int]) -> None:
    store = Store()
    store.apply(EngineEvent(state="ready", facts=EngineFacts(reachable=True)))
    app = build_app(store=store, supervisor=FakeSupervisor())
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        pane = app.current_pane_widget
        assert isinstance(pane, EnginePane)
        app._on_bus_event(EngineEvent(state="ready", facts=EngineFacts(reachable=True, model_ids=("replacement",))))
        await settle(pilot, app)
        assert "replacement" in plain_text(pane.query_one("#engine-models"))
        assert_layout(app)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_engine_error_marks_retained_facts_as_potentially_stale(size: tuple[int, int]) -> None:
    store = Store()
    store.apply(EngineEvent(state="ready", facts=EngineFacts(reachable=True, model_ids=("alpha",), concurrency=3)))
    store.apply(EngineEvent(state="error"))  # an error event without facts retains last-known details
    app = build_app(store=store, supervisor=FakeSupervisor())
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        await pilot.press("4")
        await pilot.pause()
        assert plain_text(app.query_one("#engine-health")) == "Health: down (last facts may be stale)"
        assert "alpha" in plain_text(app.query_one("#engine-models"))
        assert_layout(app)
