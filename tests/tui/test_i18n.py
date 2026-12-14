"""Exercise localized rendering without changing the machine-readable routes."""

import pytest
from textual.widgets import Button

from basalt_worker.engine.events import WorkerEvent
from basalt_worker.i18n import tr, use_language
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.demo import demo_store
from basalt_worker.tui.messages import PANE_NAMES, PaneOpen
from basalt_worker.tui.modals import Confirm
from basalt_worker.tui.panes import Pane
from basalt_worker.tui.store import Store, UiState
from tests.tui.layout import assert_layout
from tests.tui.test_app import demo_settings, plain_text
from tests.tui.test_modals import DialogApp


@pytest.mark.parametrize("code", ["en", "zh", "fr", "ru"])
async def test_first_run_credentials_and_quit_dialog_fit_at_minimum_size(code: str) -> None:
    with use_language(code):
        app = BridgeApp(store=Store(demo_settings()), first_run=True)
        async with app.run_test(size=(80, 24)) as pilot:
            assert app.current_pane == "settings"
            assert plain_text(app.query_one("#first-run")) == tr("settings.status.first_run")
            assert_layout(app)
            await pilot.press("q")
            await pilot.pause()
            assert isinstance(app.screen, Confirm)
            assert_layout(app)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, Confirm)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
@pytest.mark.parametrize(("code", "settings"), [("zh", "设置"), ("fr", "Paramètres"), ("ru", "Настройки")])
async def test_translated_navigation_and_all_pane_layouts(size: tuple[int, int], code: str, settings: str) -> None:
    with use_language(code):
        app = BridgeApp(store=demo_store())
        async with app.run_test(size=size) as pilot:
            assert plain_text(app.query_one("#nav-settings")) == settings
            await pilot.click("#nav-settings")
            await pilot.pause()
            assert app.current_pane == "settings"
            for pane in PANE_NAMES:
                app.post_message(PaneOpen(pane))
                await pilot.pause()
                await pilot.pause()
                assert app.current_pane == pane
                assert plain_text(app.query_one("#pane-title")) == tr(f"nav.{pane}")
                if pane == "jobs":
                    counts = plain_text(app.query_one("#job-count"))
                    assert "4" in counts and "1" in counts and "running" not in counts
                assert_layout(app)


@pytest.mark.parametrize("code", ["zh", "fr", "ru"])
async def test_confirmation_still_requires_exact_user_data(code: str) -> None:
    with use_language(code):
        app = DialogApp(Confirm("Basalt", "worker-1", require_text="worker-1"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("p")
            await pilot.pause()
            assert str(app.screen.query_one("#cancel", Button).label) != "Cancel"
            assert app.screen.query_one("#confirm", Button).disabled
            await pilot.press(*"worker-1", "enter")
            await pilot.pause()
            assert app.results == [True]


async def test_worker_refresh_and_alert_identity_are_independent_of_display_language() -> None:
    with use_language("zh"):
        store = demo_store()
        app = BridgeApp(store=store)
        async with app.run_test(size=(80, 24)) as pilot:
            store.apply(WorkerEvent(state="stopped"))
            app._refresh_ui()
            await pilot.pause()
            assert plain_text(app.query_one("#worker-pill")) == "已停止"
            assert store.state.worker_state == "stopped"
            await pilot.press("s")
            await pilot.pause()
            assert plain_text(app.screen.query_one("#title")) == "未连接"
            app._show_not_connected()
            app._show_not_connected()
            assert [alert.key for alert in store.state.alerts if alert.key.startswith("action-error:")] == [
                "action-error:Not connected"
            ]


@pytest.mark.parametrize("code", ["zh", "fr", "ru"])
def test_loading_notice_keeps_the_original_trigger_and_fires_once(code: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pane = Pane()
    titles: list[str] = []
    monkeypatch.setattr(pane, "notify", lambda message, *, title, timeout: titles.append(title))
    detail = "Engine is loading, wait for the model"
    state = UiState(worker_state="stopped", worker_error=detail)
    with use_language(code):
        pane.notify_engine_loading(state)
        pane.notify_engine_loading(state)
        assert len(titles) == 1
        assert titles[0] and titles[0] != "Starting worker"
        assert state.worker_error == detail
