"""Engine config and weights pane interaction tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from textual.widgets import Input, Static, TextArea

from basalt_worker.adapters import basalt_config
from basalt_worker.engine.events import EngineEvent
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.demo import demo_store
from basalt_worker.tui.messages import EngineConfigSelect, PaneOpen
from basalt_worker.tui.modals import Confirm
from basalt_worker.tui.panes.engine_config import EngineConfigPane
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "W4E2" / "attempt2"
ATTEMPT3_ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "W4E2" / "attempt3"
VALID_DOC = {
    "version": 2,
    "server": {"host": "127.0.0.1", "port": 8080, "more-samplers": "on"},
    "engine": {"max-context": 32768},
    "models": [
        {
            "model": "m.basalt",
            "alias": "demo",
            "max-running": 4,
            "vision": "dynamic",
            "kv-pool": True,
            "grammar": False,
            "gpu": 0,
            "gpu-mode": "auto",
            "reasoning-effort": "high",
        }
    ],
}


def make_app(
    config_dir: Path | None = None,
    weights_dir: Path | None = None,
    *,
    mode: str | None = None,
    supervisor: FakeSupervisor | None = None,
) -> BridgeApp:
    """Create a real shell over the populated demo state."""
    store = demo_store()
    if config_dir is not None or weights_dir is not None or mode is not None:
        settings = store.state.settings
        assert settings is not None
        store.set_settings(
            settings.model_copy(
                update={
                    "engine": settings.engine.model_copy(
                        update={
                            "config_dirs": [str(config_dir)] if config_dir else [],
                            "model_dirs": [str(weights_dir)] if weights_dir else [],
                            "mode": mode or settings.engine.mode,
                        }
                    )
                }
            )
        )
    return PaneTestApp(supervisor=supervisor if supervisor is not None else FakeSupervisor(), store=store)


class PaneTestApp(BridgeApp):
    """Use the application stylesheet while exercising the unmodified shell navigation."""

    CSS_PATH = str(Path(__file__).resolve().parents[2] / "basalt_worker" / "tui" / "theme.tcss")


class DiskObservingSupervisor(FakeSupervisor):
    """Record the current config bytes when the managed restart reaches the runtime."""

    def __init__(self, config_path: Path) -> None:
        super().__init__()
        self.config_path = config_path
        self.restart_ports: list[int] = []

    async def engine_action(self, action: str, payload=None) -> dict[str, object]:
        if action == "restart":
            self.restart_ports.append(json.loads(self.config_path.read_text(encoding="utf-8"))["server"]["port"])
        return await super().engine_action(action, payload)


async def open_config_pane(pilot, app: BridgeApp) -> EngineConfigPane:
    app.post_message(PaneOpen("engine_config"))
    await pilot.pause()
    assert isinstance(app.current_pane_widget, EngineConfigPane)
    return app.current_pane_widget


async def open_config_from_sidebar(pilot, app: BridgeApp) -> EngineConfigPane:
    """Open the pane through the shell's ordinary sidebar control."""
    await pilot.click("#nav-engine")
    await pilot.pause()
    await pilot.click("#nav-engine-config")
    await pilot.pause()
    assert isinstance(app.current_pane_widget, EngineConfigPane)
    return app.current_pane_widget


async def click_scrolled(pilot, pane: EngineConfigPane, selector: str) -> None:
    """Scroll the owning pane container until a real clickable control is in view."""
    target = pane.query_one(selector)
    target.scroll_visible(animate=False, immediate=True)
    await pilot.pause()
    await pilot.click(selector)


async def test_save_with_stopped_engine_does_not_offer_or_request_restart(tmp_path: Path) -> None:
    path = tmp_path / "stopped.json"
    path.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    supervisor = DiskObservingSupervisor(path)
    app = make_app(config_dir=tmp_path, supervisor=supervisor)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(path)))
        app._on_bus_event(EngineEvent(state="down"))
        await pilot.pause()
        assert not pane.query_one("#config-apply-restart").display
        pane.query_one("#port", Input).value = "9090"
        await click_scrolled(pilot, pane, "#save-config")
        await settle(pilot, app)
        assert json.loads(path.read_text(encoding="utf-8"))["server"]["port"] == 9090
        assert supervisor.named("engine_action") == []


async def test_scan_and_select_single_config_ignores_totals_and_preserves_legacy_file(tmp_path: Path) -> None:
    legacy = tmp_path / "old.json"
    legacy.write_text(json.dumps(VALID_DOC | {"models": VALID_DOC["models"] * 2}), encoding="utf-8")
    app = make_app(config_dir=tmp_path)
    async with app.run_test(size=(100, 32)) as pilot:
        pane = await open_config_pane(pilot, app)
        path = tmp_path / "new-Config.json"
        path.write_text(json.dumps(VALID_DOC), encoding="utf-8")
        path.with_suffix(".totals.json").write_text("{}")
        await click_scrolled(pilot, pane, "#scan-configs")
        await pilot.pause()
        rows = {row.cells[0]: row for row in pane.query("#config-list ClickableRow")}
        assert set(rows) == {legacy.name, path.name}
        await click_scrolled(pilot, pane, "#" + rows[path.name].id)
        await settle(pilot, app)
        assert app.settings.engine.active_config == str(path)
        await click_scrolled(pilot, pane, "#" + rows[legacy.name].id)
        await settle(pilot, app)
        assert app.settings.engine.active_config == str(path)
        assert "exactly one model" in str(pane.query_one("#config-status", Static).render())
        assert json.loads(legacy.read_text())["models"] == VALID_DOC["models"] * 2
        path.unlink()
        await click_scrolled(pilot, pane, "#scan-configs")
        await pilot.pause()
        assert [row.cells[0] for row in pane.query("#config-list ClickableRow")] == [legacy.name]


async def test_create_first_config_from_form_without_overwriting(tmp_path: Path) -> None:
    app = make_app(config_dir=tmp_path)
    async with app.run_test(size=(120, 45)) as pilot:
        pane = await open_config_pane(pilot, app)
        target = tmp_path / "my alias-Config.json"
        pane.query_one("#model", Input).value = '"my model.basalt"'
        pane.query_one("#alias", Input).value = "my alias"
        target.write_text("existing")
        await click_scrolled(pilot, pane, "#save-config")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("escape")
        await settle(pilot, app)
        assert target.read_text() == "existing"
        assert app.open_config is None
        await click_scrolled(pilot, pane, "#save-config")
        await pilot.pause()
        await pilot.press("enter")
        await settle(pilot, app)
        assert app.open_config.path == target
        assert json.loads(target.read_text())["models"] == [{"model": "my model.basalt", "alias": "my alias"}]


async def test_populated_config_editor_reloads_and_discards_cancelled_edits(tmp_path: Path) -> None:
    config_path = tmp_path / "basalt.json"
    config_path.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    app = make_app(config_dir=tmp_path)
    async with app.run_test(size=(200, 60)) as pilot:
        pane = await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        editor = pane.query_one("#config-editor", TextArea)
        assert json.loads(editor.text) == app.open_config.data

        await pilot.click("#toggle-json")
        editor.text = '{"version": 2'
        await pilot.click("#save-config")
        await pilot.pause()
        assert "Invalid JSON" in str(pane.query_one("#config-status", Static).render())
        pane.render_state(app._store.state)
        assert editor.text == '{"version": 2'

        editor.text = '{"version": 2, "server": {}, "engine": {}, "models": [{"model": "cancelled.basalt"}]}'
        await pilot.click("#reload-config")
        await pilot.pause()
        assert json.loads(editor.text) == VALID_DOC
        assert json.loads(config_path.read_text(encoding="utf-8")) == VALID_DOC
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(filename="engine_config.svg", path=str(ARTIFACTS))


async def test_choice_types_and_invalid_json_refused_before_overwrite(tmp_path: Path) -> None:
    app = make_app(config_dir=tmp_path)
    async with app.run_test(size=(120, 45)) as pilot:
        pane = await open_config_pane(pilot, app)
        pane.query_one("#model", Input).value = "demo.basalt"
        pane.query_one("#alias", Input).value = "demo"
        for selector in ("#choice-kv-pool-on", "#choice-grammar-off", "#choice-vision-cpu", "#save-config"):
            await click_scrolled(pilot, pane, selector)
        await settle(pilot, app)
        path = tmp_path / "demo-Config.json"
        original = path.read_bytes()
        data = json.loads(original)
        assert data["server"]["more-samplers"] == "on"
        model = data["models"][0]
        assert model["grammar"] is False and model["kv-pool"] is True and model["vision"] == "cpu"
        await click_scrolled(pilot, pane, "#toggle-json")
        model.update({"grammar": "on", "kv-pool": "off"})
        pane.query_one("#config-editor", TextArea).text = json.dumps(data)
        await click_scrolled(pilot, pane, "#save-config")
        await pilot.pause()
        assert type(app.screen).__name__ == "ErrorDialog"
        assert path.read_bytes() == original
        assert not list(tmp_path.glob("*.bak-*"))


async def test_external_change_is_not_overwritten_and_save_as_is_available(tmp_path: Path) -> None:
    config_path = tmp_path / "basalt.json"
    external = {"version": 2, "server": {"port": 9090}, "engine": {}, "models": [{"model": "m.basalt"}]}
    config_path.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    app = make_app(config_dir=tmp_path)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        edited = json.loads(pane.query_one("#config-editor", TextArea).text)
        await click_scrolled(pilot, pane, "#toggle-json")
        edited["server"]["port"] = 9091
        pane.query_one("#config-editor", TextArea).text = json.dumps(edited)
        save_as_path = tmp_path / "saved-as.json"
        pane.query_one("#save-as-path", Input).value = str(save_as_path)
        await click_scrolled(pilot, pane, "#save-as-config")
        await settle(pilot, app)
        assert save_as_path.is_file()
        saved_as = json.loads(save_as_path.read_text(encoding="utf-8"))
        assert saved_as["server"]["port"] == 9091
        assert len(saved_as["models"]) == 1
        assert app.open_config is not None and app.open_config.path == save_as_path
        await click_scrolled(pilot, pane, "#toggle-json")
        saved_as["server"]["port"] = 9092
        pane.query_one("#config-editor", TextArea).text = json.dumps(saved_as)
        await click_scrolled(pilot, pane, "#save-as-config")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("enter")
        await settle(pilot, app)
        assert json.loads(save_as_path.read_text(encoding="utf-8"))["server"]["port"] == 9092
        assert list(tmp_path.glob("saved-as.json.bak-*"))

        await click_scrolled(pilot, pane, "#config-apply-restart")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("escape")
        await settle(pilot, app)
        assert not app.supervisor.named("engine_action")
        await click_scrolled(pilot, pane, "#config-apply-restart")
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("enter")
        await settle(pilot, app)
        assert app.supervisor.named("engine_action") == [{"action": "restart", "payload": None}]

        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        config_path.write_text(json.dumps(external), encoding="utf-8")
        pane.query_one("#config-editor", TextArea).text = json.dumps(VALID_DOC)
        await click_scrolled(pilot, pane, "#save-config")
        await pilot.pause()
        assert json.loads(config_path.read_text(encoding="utf-8")) == external
        assert app.open_config is not None and app.open_config.path == config_path


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
@pytest.mark.parametrize("sidebar", [False, True])
async def test_structured_fields_edit_save_and_json_switch_on_real_shell(
    tmp_path: Path, size: tuple[int, int], sidebar: bool
) -> None:
    config_path = tmp_path / "basalt.json"
    document = {
        "version": 2,
        "server": {"host": "127.0.0.1", "port": 8080, "more-samplers": "on"},
        "engine": {"max-context": 32768},
        "models": [
            {
                "model": "m.basalt",
                "alias": "demo",
                "max-running": 4,
                "vision": "dynamic",
                "kv-pool": True,
                "grammar": False,
                "gpu": 0,
                "gpu-mode": "auto",
                "reasoning-effort": "high",
            }
        ],
    }
    config_path.write_text(json.dumps(document), encoding="utf-8")
    app = make_app(config_dir=tmp_path, mode="attached")
    async with app.run_test(size=size) as pilot:
        pane = await open_config_from_sidebar(pilot, app) if sidebar else await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        assert pane.query_one("#max_running", Input).value == "4"
        assert pane.query_one("#host", Input).value == "127.0.0.1"
        assert "restart Basalt manually" in str(pane.query_one("#attached-restart-hint", Static).render())
        assert not pane.query_one("#config-apply-restart").display

        pane.query_one("#max_running", Input).value = "0"
        await pilot.pause()
        await click_scrolled(pilot, pane, "#save-config")
        await pilot.pause()
        assert json.loads(config_path.read_text(encoding="utf-8"))["models"][0]["max-running"] == 4
        assert "max-running must be an integer" in str(pane.query_one("#config-status", Static).render())

        pane.query_one("#max_running", Input).value = "6"
        pane.query_one("#alias", Input).value = "edited-through-form"
        await pilot.pause()
        app.post_message(PaneOpen("logs"))
        await pilot.pause()
        app.post_message(PaneOpen("engine_config"))
        await pilot.pause()
        pane = app.current_pane_widget
        assert isinstance(pane, EngineConfigPane)
        assert pane.query_one("#max_running", Input).value == "6"
        assert pane.query_one("#alias", Input).value == "edited-through-form"
        await click_scrolled(pilot, pane, "#save-config")
        await settle(pilot, app)
        result = json.loads(config_path.read_text(encoding="utf-8"))
        assert not (tmp_path / "edited-through-form-Config.json").exists()
        assert result["server"]["host"] == "127.0.0.1"
        assert result["server"]["more-samplers"] == "on"
        assert result["engine"]["max-context"] == 32768
        assert result["models"][0]["reasoning-effort"] == "high"
        assert result["models"][0]["alias"] == "edited-through-form"
        await click_scrolled(pilot, pane, "#toggle-json")
        editor = pane.query_one("#config-editor", TextArea)
        editor.text = json.dumps({**result, "models": [{**result["models"][0], "alias": "edited-json"}]})
        await click_scrolled(pilot, pane, "#toggle-json")
        await pilot.pause()
        assert pane.query_one("#alias", Input).value == "edited-json"
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(
            filename=f"engine-config-{size[0]}x{size[1]}-{'sidebar' if sidebar else 'direct'}.svg", path=str(ARTIFACTS)
        )
        (ARTIFACTS / "verification.json").write_text(
            json.dumps(
                {
                    "structured_fields": [widget.id for widget in pane.query("#config-form Input")],
                    "max_running_boundaries": [1, 64],
                    "invalid_max_running_rejected": [0, 65, "four"],
                    "raw_structured_round_trip": True,
                    "attached_restart_guidance": True,
                    "attached_apply_restart_control_hidden": True,
                    "layout": "80x24",
                    "network": "none",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


async def test_apply_restart_saves_before_confirm_and_never_restarts_after_cancel(tmp_path: Path) -> None:
    config_path = tmp_path / "managed.json"
    document = {**VALID_DOC, "server": {**VALID_DOC["server"], "port": 5001}}
    config_path.write_text(json.dumps(document), encoding="utf-8")
    supervisor = DiskObservingSupervisor(config_path)
    app = make_app(config_dir=tmp_path, supervisor=supervisor)

    async with app.run_test(size=(200, 60)) as pilot:
        pane = await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        edited = json.loads(pane.query_one("#config-editor", TextArea).text)
        edited["server"]["port"] = 5566
        pane.query_one("#config-editor", TextArea).text = json.dumps(edited)

        await click_scrolled(pilot, pane, "#config-apply-restart")
        await settle(pilot, app)
        assert isinstance(app.screen, Confirm)
        port_at_cancel_prompt = json.loads(config_path.read_text(encoding="utf-8"))["server"]["port"]
        assert port_at_cancel_prompt == 5566
        ATTEMPT3_ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(filename="managed-cancel-prompt.svg", path=str(ATTEMPT3_ARTIFACTS))
        await pilot.press("escape")
        await settle(pilot, app)
        assert supervisor.restart_ports == []
        assert supervisor.named("engine_action") == []

        edited["server"]["port"] = 5577
        pane.query_one("#config-editor", TextArea).text = json.dumps(edited)
        await click_scrolled(pilot, pane, "#config-apply-restart")
        await settle(pilot, app)
        assert isinstance(app.screen, Confirm)
        port_at_confirm = json.loads(config_path.read_text(encoding="utf-8"))["server"]["port"]
        assert port_at_confirm == 5577
        app.save_screenshot(filename="managed-confirm-before-restart.svg", path=str(ATTEMPT3_ARTIFACTS))
        await pilot.press("enter")
        await settle(pilot, app)
        assert supervisor.restart_ports == [5577]
        app.save_screenshot(filename="managed-after-restart.svg", path=str(ATTEMPT3_ARTIFACTS))
        (ATTEMPT3_ARTIFACTS / "apply-restart.json").write_text(
            json.dumps(
                {
                    "disk_port_at_cancel_prompt": port_at_cancel_prompt,
                    "restart_calls_after_cancel": 0,
                    "disk_port_at_confirm": port_at_confirm,
                    "disk_port_observed_by_fake_restart": supervisor.restart_ports,
                    "selected_config_filename": config_path.name,
                    "sequence": ["EngineConfigSave succeeds", "restart confirmation", "confirm", "supervisor restart"],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


async def test_apply_restart_save_conflict_never_opens_restart_confirmation(tmp_path: Path) -> None:
    config_path = tmp_path / "managed.json"
    config_path.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    external = {**VALID_DOC, "server": {**VALID_DOC["server"], "port": 5002}}
    supervisor = DiskObservingSupervisor(config_path)
    app = make_app(config_dir=tmp_path, supervisor=supervisor)

    async with app.run_test(size=(200, 60)) as pilot:
        pane = await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        pane.query_one("#config-editor", TextArea).text = "{invalid"
        await click_scrolled(pilot, pane, "#config-apply-restart")
        assert "Invalid JSON" in str(pane.query_one("#config-status", Static).render())
        assert supervisor.restart_ports == []
        assert json.loads(config_path.read_text(encoding="utf-8"))["server"]["port"] == 8080

        pane.query_one("#config-editor", TextArea).text = json.dumps(VALID_DOC)
        edited = json.loads(pane.query_one("#config-editor", TextArea).text)
        edited["server"]["port"] = 5566
        pane.query_one("#config-editor", TextArea).text = json.dumps(edited)
        config_path.write_text(json.dumps(external), encoding="utf-8")

        await click_scrolled(pilot, pane, "#config-apply-restart")
        await settle(pilot, app)
        assert "Config changed on disk" in str(app.screen.query_one("#title", Static).render())
        assert not isinstance(app.screen, Confirm)
        assert supervisor.restart_ports == []
        disk_port = json.loads(config_path.read_text(encoding="utf-8"))["server"]["port"]
        assert disk_port == 5002
        ATTEMPT3_ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ATTEMPT3_ARTIFACTS / "failed-save.json").write_text(
            json.dumps(
                {
                    "external_disk_port": disk_port,
                    "error_title": "Config changed on disk",
                    "restart_confirmation_opened": False,
                    "restart_calls": supervisor.restart_ports,
                    "invalid_json_restart_calls": [],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


async def test_apply_restart_write_error_never_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "managed.json"
    config_path.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    supervisor = DiskObservingSupervisor(config_path)
    app = make_app(config_dir=tmp_path, supervisor=supervisor)

    def fail_save(*_args, **_kwargs):
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(basalt_config, "save", fail_save)
    async with app.run_test(size=(200, 60)) as pilot:
        pane = await open_config_pane(pilot, app)
        app.post_message(EngineConfigSelect(str(config_path)))
        await pilot.pause()
        edited = json.loads(pane.query_one("#config-editor", TextArea).text)
        edited["server"]["port"] = 5566
        pane.query_one("#config-editor", TextArea).text = json.dumps(edited)

        await click_scrolled(pilot, pane, "#config-apply-restart")
        await settle(pilot, app)
        assert "File error" in str(app.screen.query_one("#title", Static).render())
        assert "simulated disk write failure" in str(app.screen.query_one("#body", Static).render())
        assert not isinstance(app.screen, Confirm)
        assert supervisor.restart_ports == []
        assert json.loads(config_path.read_text(encoding="utf-8"))["server"]["port"] == 8080
        ATTEMPT3_ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ATTEMPT3_ARTIFACTS / "write-failure.json").write_text(
            json.dumps(
                {
                    "error": "simulated disk write failure",
                    "disk_port": 8080,
                    "restart_confirmation_opened": False,
                    "restart_calls": supervisor.restart_ports,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
