"""Model-card pane rendering and interaction regressions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from basalt_worker.config.settings import Settings
from basalt_worker.core.model_card import CardField, EngineFacts, HordeFacts, ModelCard
from basalt_worker.engine.card_builder import derive
from basalt_worker.engine.events import CardEvent
from basalt_worker.tui.app import BridgeApp, ErrorDialog
from basalt_worker.tui.panes.model_card import ModelCardPane
from basalt_worker.tui.store import Store
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "text-worker-toggle-removal"


async def activate(pilot, app: BridgeApp, widget_id: str, *, click: bool = False) -> None:
    """Focus the requested hot zone (scrolling it into view) and activate it."""
    for _ in range(60):
        if app.focused is not None and app.focused.id == widget_id:
            if click:
                await pilot.click(f"#{widget_id}")
            else:
                await pilot.press("enter")
            await pilot.pause()
            return
        await pilot.press("tab")
        await pilot.pause()
    raise AssertionError(f"hot zone not focusable: {widget_id}")


async def focus(pilot, app: BridgeApp, widget_id: str) -> None:
    """Tab to a control, allowing its scroll ancestor to reveal it."""
    for _ in range(80):
        if app.focused is not None and app.focused.id == widget_id:
            return
        await pilot.press("tab")
        await pilot.pause()
    raise AssertionError(f"control not focusable: {widget_id}")


class CardApp(BridgeApp):
    """The actual shell dispatch path, with a fake supervisor and an in-memory settings saver."""

    CSS_PATH = "../../basalt_worker/tui/theme.tcss"

    def __init__(self) -> None:
        self.saved: list[Settings] = []
        self.fake = FakeSupervisor()
        store = Store(Settings())
        store.state.card = ModelCard(
            fields={
                "models": CardField(
                    "models",
                    ["unknown-long-model-name"],
                    "engine",
                    "unknown to the horde: uptime kudos x0.5; suggestions: known-model",
                ),
                "max_length": CardField("max_length", 1024, "default"),
                "max_context_length": CardField("max_context_length", 8192, "engine"),
                "chat_features": CardField("chat_features", ["seed", "tools"], "engine"),
                "threads": CardField("threads", 4, "engine"),
                "prompt_jobs": CardField("prompt_jobs", True, "user"),
                "chat_jobs": CardField("chat_jobs", True, "engine"),
                "priority_usernames": CardField("priority_usernames", [], "user"),
            }
        )
        store.state.card_ready = True
        store.state.card_preview = {"models": ["unknown-long-model-name"], "threads": 4}
        super().__init__(supervisor=self.fake, store=store, save_settings=self.saved.append)

    async def show_card(self, pilot) -> ModelCardPane:
        await pilot.press("3")
        await settle(pilot, self)
        pane = self.current_pane_widget
        assert isinstance(pane, ModelCardPane)
        return pane


async def test_populated_card_shows_provenance_notes_suggestion_and_exact_preview() -> None:
    app = CardApp()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await app.show_card(pilot)
        assert "unknown-long-model-name" in pane.query_one("#card-fields").render().plain
        assert "x0.5" in pane.query_one("#card-fields").render().plain
        labels = " ".join(widget.render().plain for widget in pane.query(".field-label"))
        assert "Maximum output tokens (1–16,384)" in labels
        assert "Current advertised value: 1024 tokens" in pane.query_one("#card-current-max_length").render().plain
        assert "Context length · read-only" in pane.query_one("#card-fields").render().plain
        assert not pane.query("#card-input-max_context_length")
        await pilot.pause()
        suggestion = pane.query_one("#card-suggestion-0")
        assert "known-model" in suggestion.render().plain
        assert json.loads(pane.query_one("#card-preview").render().plain) == app._store.state.card_preview
        await activate(pilot, app, "card-suggestion-0", click=True)
        await settle(pilot, app)
        assert app.settings.card.model_name == "known-model"
        assert app.saved[-1].card.model_name == "known-model"
        assert app.fake.named("reload_settings")[-1]["settings"].card.model_name == "known-model"
        app._on_bus_event(
            CardEvent(
                card=app._store.state.card,
                pop_body={"models": ["known-model"]},
                ready=True,
            )
        )
        await settle(pilot, app)
        assert json.loads(pane.query_one("#card-preview").render().plain) == {"models": ["known-model"]}


async def test_typed_non_preset_override_persists_and_runtime_rebuilds_preview() -> None:
    app = CardApp()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await app.show_card(pilot)
        field = pane.query_one("#card-input-max_length")
        await focus(pilot, app, field.id)
        await pilot.press(*"4096")
        await pilot.press("enter")
        await settle(pilot, app)
        assert app.settings.card.max_length == 4096
        assert app.saved[-1].card.max_length == 4096
        assert app.fake.named("reload_settings")[-1]["settings"].card.max_length == 4096
        rebuilt = derive(
            EngineFacts(
                reachable=True,
                is_basalt=True,
                model_id="qwen-demo",
                n_ctx=8192,
                loaded=True,
                concurrency=4,
            ),
            HordeFacts(known_models=frozenset({"qwen-demo"})),
            app.settings,
            vision_probe=None,
        )
        app._on_bus_event(
            CardEvent(
                card=rebuilt.card,
                pop_body=rebuilt.pop_body,
                ready=rebuilt.ready,
                reason=rebuilt.reason,
            )
        )
        await settle(pilot, app)
        assert pane.query_one("#card-fields").render().plain.count("4096") >= 1
        preview = json.loads(pane.query_one("#card-preview").render().plain)
        assert preview["max_length"] == 4096
        assert preview["chat_limits"]["max_length"] == 4096
        assert pane.query_one("#card-input-max_length").value == "4096"
        assert app.focused.id == "card-input-max_length"
        assert "waiting for runtime card rebuild" not in pane.query_one("#card-status").render().plain

        draft = pane.query_one("#card-input-tools_max_temperature")
        await focus(pilot, app, draft.id)
        await pilot.press("7")
        app._on_bus_event(
            CardEvent(
                card=rebuilt.card,
                pop_body=rebuilt.pop_body,
                ready=rebuilt.ready,
                reason=rebuilt.reason,
            )
        )
        await settle(pilot, app)
        assert draft.value == "7"
        assert app.focused.id == draft.id


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_typed_model_name_list_and_boolean_switch_are_saved(size: tuple[int, int]) -> None:
    app = CardApp()
    async with app.run_test(size=size) as pilot:
        pane = await app.show_card(pilot)
        model_name = pane.query_one("#card-input-model_name")
        await focus(pilot, app, model_name.id)
        await pilot.press(*"qwen-custom-27b")
        await pilot.press("enter")
        await settle(pilot, app)
        assert app.settings.card.model_name == "qwen-custom-27b"

        priorities = pane.query_one("#card-input-priority_usernames")
        await focus(pilot, app, priorities.id)
        await pilot.press(*"alice, bob")
        await pilot.press("enter")
        await settle(pilot, app)
        assert app.settings.card.priority_usernames == ["alice", "bob"]
        assert priorities.region.height >= 3
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(filename=f"model-card-lower-form-{size[0]}x{size[1]}.svg", path=ARTIFACTS)

        await activate(pilot, app, "card-override-chat_jobs")
        await settle(pilot, app)
        assert app.settings.card.chat_jobs is False


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_saved_chat_preference_is_distinct_from_effective_availability(size: tuple[int, int]) -> None:
    app = CardApp()
    app._store.state.settings.card.chat_jobs = True
    app._store.state.card.fields["chat_jobs"] = CardField("chat_jobs", False, "engine")
    async with app.run_test(size=size) as pilot:
        pane = await app.show_card(pilot)
        rendered = pane.query_one("#card-fields").render().plain
        assert "Chat jobs · preference On · effective unavailable" in rendered
        assert "Switch · chat_jobs" not in rendered
        await activate(pilot, app, "card-override-chat_jobs")
        await settle(pilot, app)
        assert app.settings.card.chat_jobs is False


async def test_image_worker_fields_are_absent_from_model_card_controls_and_display() -> None:
    for size in ((80, 24), (200, 60)):
        app = CardApp()
        async with app.run_test(size=size) as pilot:
            pane = await app.show_card(pilot)
            assert_layout(app)
            assert not pane.query("#card-override-nsfw")
            assert not pane.query("#card-override-require_upfront_kudos")
            assert "nsfw" not in pane.query_one("#card-fields").render().plain
            assert not pane.query("#card-input-nsfw")
            assert not pane.query("#card-input-threads")
            for row in pane.query(".card-edit-row"):
                field, apply, auto = (widget.region for widget in row.children)
                assert field.y == apply.y == auto.y
                assert abs(apply.width - auto.width) <= 1
                assert abs(field.width - 4 * apply.width) <= 4
            assert not pane.query("#card-input-require_upfront_kudos")
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            app.save_screenshot(filename=f"no-image-switches-{size[0]}x{size[1]}.svg", path=ARTIFACTS)


async def test_override_toggle_and_reset_are_shell_messages_at_both_sizes() -> None:
    for size in ((80, 24), (200, 60)):
        app = CardApp()
        async with app.run_test(size=size) as pilot:
            await app.show_card(pilot)
            assert_layout(app)
            length = app.current_pane_widget.query_one("#card-input-max_length")
            await focus(pilot, app, length.id)
            await pilot.press(*"1024")
            await activate(pilot, app, "card-apply-max_length")
            await settle(pilot, app)
            assert app.settings.card.max_length == 1024
            assert app.saved[-1].card.max_length == 1024
            app._on_bus_event(
                CardEvent(
                    card=app._store.state.card,
                    pop_body={"models": ["unknown-long-model-name"], "max_length": 1024},
                    ready=True,
                )
            )
            await settle(pilot, app)
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            app.save_screenshot(filename=f"model-card-{size[0]}x{size[1]}.svg", path=ARTIFACTS)
            await activate(pilot, app, "card-auto-max_length")
            await settle(pilot, app)
            assert app.settings.card.max_length is None
            assert app.settings.card.chat_jobs is True
            assert not isinstance(app.screen, ErrorDialog)
            await activate(pilot, app, "card-reset")
            await settle(pilot, app)
            app.save_screenshot(filename=f"model-card-{size[0]}x{size[1]}-preview.svg", path=ARTIFACTS)


async def test_invalid_override_is_rejected_then_recovered() -> None:
    app = CardApp()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await app.show_card(pilot)
        invalid = pane.query_one("#card-input-max_length")
        await focus(pilot, app, invalid.id)
        await pilot.press(*"not-an-integer")
        await pilot.press("enter")
        await settle(pilot, app)
        assert isinstance(app.screen, ErrorDialog)
        assert app.settings.card.max_length is None
        assert app.saved == []
        await pilot.click("#ok")
        await settle(pilot, app)
        await focus(pilot, app, invalid.id)
        for _ in range(len(invalid.value)):
            await pilot.press("backspace")
        await pilot.press(*"4096")
        assert invalid.value == "4096"
        await pilot.press("enter")
        await settle(pilot, app)
        assert app.settings.card.max_length == 4096
        app._on_bus_event(
            CardEvent(
                card=app._store.state.card,
                pop_body={"models": ["unknown-long-model-name"], "max_length": 4096},
                ready=True,
            )
        )
        await settle(pilot, app)
        assert json.loads(pane.query_one("#card-preview").render().plain)["max_length"] == 4096
        await activate(pilot, app, "card-auto-max_length")
        await settle(pilot, app)
        assert app.settings.card.max_length is None
        assert not isinstance(app.screen, ErrorDialog)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
@pytest.mark.parametrize("tokens", [1, 16384])
async def test_maximum_output_input_has_real_geometry_and_saves_boundaries(size: tuple[int, int], tokens: int) -> None:
    app = CardApp()
    async with app.run_test(size=size) as pilot:
        pane = await app.show_card(pilot)
        field = pane.query_one("#card-input-max_length")
        assert field.region.height >= 3
        await focus(pilot, app, field.id)
        await pilot.press(*str(tokens))
        assert field.value == str(tokens)
        await pilot.click("#card-apply-max_length")
        await settle(pilot, app)
        assert app.settings.card.max_length == tokens
        assert app.saved[-1].card.max_length == tokens


async def test_chat_features_are_named_supported_controls_with_auto_detection() -> None:
    app = CardApp()
    async with app.run_test(size=(200, 60)) as pilot:
        pane = await app.show_card(pilot)
        seed = pane.query_one("#card-feature-seed")
        tools = pane.query_one("#card-feature-tools")
        vision = pane.query_one("#card-feature-vision")
        assert seed.value and tools.value
        assert not seed.disabled and not tools.disabled
        assert vision.disabled
        await pilot.click("#card-feature-seed")
        await settle(pilot, app)
        assert app.settings.card.chat_features == ["tools"]
        assert not pane.query_one("#card-feature-seed").value
        await activate(pilot, app, "card-auto-chat_features")
        await settle(pilot, app)
        assert app.settings.card.chat_features is None
