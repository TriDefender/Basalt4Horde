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
from basalt_worker.tui.panes.settings import SettingsPane
from basalt_worker.tui.store import Store
from tests.tui.layout import assert_layout


class SettingsApp(App[None]):
    """Mount SettingsPane with the real UI layout checker."""

    def compose(self) -> ComposeResult:
        with Vertical(id="main"):
            yield SettingsPane(id="settings-pane")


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
            assert pane.query_one("#engine-mode", Input)
            assert "First run" in pane.query_one("#first-run", Static).render().plain
            assert_layout(app)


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
