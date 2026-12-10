"""Focused checks for the Settings pane's first-run surface."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import Button, Input, Static

from basalt_worker.adapters.horde_client import HordeClient
from basalt_worker.config.paths import CONFIG_DIR_ENV
from basalt_worker.engine.ports import WorkerRefused
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.messages import SettingsSave
from basalt_worker.tui.panes.settings import SettingsPane
from basalt_worker.tui.store import Store
from tests.tui.layout import assert_layout


class SettingsApp(App[None]):
    """Mount SettingsPane with the real UI layout checker."""

    def __init__(self) -> None:
        super().__init__()
        self.saved: list[SettingsSave] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="main"):
            yield SettingsPane(id="settings-pane")

    def on_settings_save(self, message: SettingsSave) -> None:
        self.saved.append(message)


async def test_settings_is_editable_masked_and_scrollable_at_supported_sizes() -> None:
    for size in ((80, 24), (200, 60)):
        app = SettingsApp()
        async with app.run_test(size=size):
            pane = app.query_one(SettingsPane)
            pane.render_state(Store().state)
            assert pane.query_one("#horde-key", Input).password
            assert pane.query_one("#basalt-key", Input).password
            assert pane.query_one("#horde-url", Input)
            assert pane.query_one("#worker-name", Input)
            attached = pane.query_one("#mode-attached", Button)
            managed = pane.query_one("#mode-managed", Button)
            assert attached.region.y == managed.region.y
            assert attached.region.right <= managed.region.x
            assert "First run" in pane.query_one("#first-run", Static).render().plain
            assert "Configuration is active" not in pane.query_one("#first-run", Static).render().plain
            assert all("masked; checked before saving" not in widget.render().plain for widget in pane.query(Static))
            actions = pane.query_one("#key-actions")
            validate = pane.query_one("#validate-key", Button)
            key_result = pane.query_one("#key-result", Static)
            basalt_label = next(
                widget for widget in pane.query("Static") if widget.render().plain.startswith("Basalt API key")
            )
            assert actions.region.height == validate.region.height
            assert key_result.region.y == actions.region.bottom
            basalt_input = pane.query_one("#basalt-key", Input)
            assert basalt_label.region.y < basalt_input.region.y
            assert pane.query_one("#save-basalt-key", Button).region.y > basalt_input.region.y
            assert pane.query_one("#settings-result", Static).region.bottom <= app.screen.region.bottom
            assert_layout(app)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_settings_save_and_cancel_preserve_drafts_without_exposing_secret(size: tuple[int, int]) -> None:
    app = SettingsApp()
    async with app.run_test(size=size) as pilot:
        pane = app.query_one(SettingsPane)
        state = Store().state
        state.worker_state = "idle"
        pane.render_state(state)
        name = pane.query_one("#worker-name", Input)
        original = name.value
        name.value = "BasaltWorker-Draft"
        selected = next(button for button in pane.query("#engine-mode Button") if button.variant == "primary")
        other = next(button for button in pane.query("#engine-mode Button") if button is not selected)
        other.focus()
        await pilot.press("enter")
        pane.query_one("#save-settings", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.saved[-1].settings.worker.name == "BasaltWorker-Draft"
        assert other.id == f"mode-{app.saved[-1].settings.engine.mode}"
        name.value = "BasaltWorker-Unsaved"
        await pilot.click("#cancel-edits")
        await pilot.pause()
        assert name.value == original
        assert selected.variant == "primary"
        assert pane.query_one("#horde-key", Input).password
        assert pane.query_one("#basalt-key", Input).password


async def test_successful_save_reports_completion_even_without_changes(tmp_path: Path) -> None:
    store = Store()
    store.state.worker_state = "idle"
    saved = tmp_path / "settings.json"
    app = BridgeApp(store=store, save_settings=lambda settings: saved.write_text(settings.model_dump_json()))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("5")
        await pilot.pause()
        pane = app.query_one(SettingsPane)
        pane.query_one("#worker-name", Input).value = "Test-Worker"
        for _ in range(2):
            pane.query_one("#settings-result", Static).update("")
            await pilot.click("#save-settings")
            await pilot.pause(0.4)
            assert "Test-Worker" in saved.read_text()
            assert pane.query_one("#settings-result", Static).render().plain == "Settings saved."


async def test_runtime_refusal_is_visible_and_keeps_first_run_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"username": "operator"})

    async def refuse(url: str, key: str) -> None:
        raise WorkerRefused("stop the worker and let its jobs finish before changing Horde credentials")

    app = BridgeApp(
        store=Store(),
        first_run=True,
        horde_factory=lambda url, key: HordeClient(url, key, transport=httpx.MockTransport(respond)),
        install_horde_credentials=refuse,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        key_field = app.query_one("#horde-key", Input)
        url_field = app.query_one("#horde-url", Input)
        key_field.value = "first-run-fake-key-0000"
        url_field.value = "https://selected-horde.test"
        app.query_one("#validate-key", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()

        message = app.query_one("#key-result", Static).render().plain
        assert "Key not saved:" in message
        assert "stop the worker" in message
        assert key_field.value == "first-run-fake-key-0000"
        assert url_field.value == "https://selected-horde.test"

    assert not (tmp_path / "secrets.toml").exists()
    assert not (tmp_path / "settings.toml").exists()


async def test_cancel_during_find_user_never_installs_or_persists_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    started = asyncio.Event()
    release = asyncio.Event()
    installed: list[str] = []

    async def delayed_response(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(200, json={"username": "operator"})

    async def install(url: str, key: str) -> None:
        installed.append(key)

    app = BridgeApp(
        store=Store(),
        first_run=True,
        horde_factory=lambda url, key: HordeClient(url, key, transport=httpx.MockTransport(delayed_response)),
        install_horde_credentials=install,
    )
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            app.query_one("#horde-key", Input).value = "cancel-fake-key-0000"
            app.query_one("#horde-url", Input).value = "https://selected-horde.test"
            app.query_one("#validate-key", Button).focus()
            await pilot.press("enter")
            await asyncio.wait_for(started.wait(), timeout=3)
            app.query_one("#cancel-key", Button).focus()
            await pilot.press("enter")
            release.set()
            await pilot.pause()
            await pilot.pause()

            assert app.query_one("#key-result", Static).render().plain == "Cancelled; key was not saved."
            assert app.query_one("#horde-key", Input).value == ""
    finally:
        release.set()

    assert installed == []
    assert not (tmp_path / "secrets.toml").exists()
