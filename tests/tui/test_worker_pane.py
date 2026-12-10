"""Worker pane tests: every zone's message, the disabled rules, prefill-once, and the states.

Everything runs the pane inside the real shell (``BridgeApp``) with a
:class:`FakeSupervisor` (read-only reuse of the shell harness), no network (G8),
no horde factory (the shell's ``horde_factory`` stays ``None``), and the demo store
or purpose-built stores.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, Static

from basalt_worker.config.settings import Settings, WorkerSettings
from basalt_worker.constants import BRIDGE_AGENT
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import HordeEvent, WorkerEvent
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.demo import DEMO_WORKER_NAME, demo_store
from basalt_worker.tui.messages import PaneOpen
from basalt_worker.tui.modals import Confirm
from basalt_worker.tui.panes.worker import WorkerPane
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import ClickableRow, HotZone, Pill
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, plain_text, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "panes"

#: The info text the demo store's worker record carries.
DEMO_RECORD_INFO = "Basalt engine, managed by BasaltWorker"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def empty_store() -> Store:
    """A store with no settings at all: the unconfigured session."""
    return Store()


def build_store(*events: WorkerEvent) -> Store:
    """A store on fixed settings with the given worker events applied."""
    store = Store(Settings(worker=WorkerSettings(name=DEMO_WORKER_NAME)))
    for event in events:
        store.apply(event)
    return store


def worker_app(
    store: Store,
    supervisor: FakeSupervisor | None = None,
    bus: EventBus | None = None,
) -> BridgeApp:
    """A real shell over ``store``; no horde factory, so no horde call can ever happen (G8)."""
    return BridgeApp(
        supervisor=supervisor if supervisor is not None else FakeSupervisor(),
        store=store,
        bus=bus,
    )


async def open_worker(app: BridgeApp, pilot: Pilot) -> WorkerPane:
    """Switch the shell to the worker pane and return the pane widget."""
    app.post_message(PaneOpen("worker"))
    await pilot.pause()
    await pilot.pause()
    pane = app.current_pane_widget
    assert isinstance(pane, WorkerPane)
    return pane


async def click(pilot: Pilot, app: BridgeApp, selector: str) -> None:
    """Scroll a control into the pane's scroll container and click it with the mouse."""
    app.query_one(selector).scroll_visible(animate=False)
    await pilot.pause()
    await pilot.pause()
    assert await pilot.click(selector), selector


async def type_into(pilot: Pilot, app: BridgeApp, selector: str, text: str) -> None:
    """Put the caret into an input (scrolled into view) and type ``text``."""
    field = app.query_one(selector, Input)
    field.scroll_visible(animate=False)
    field.clear()
    field.focus()
    await pilot.pause()
    await pilot.press(*text)
    await pilot.pause()


async def confirm(pilot: Pilot, app: BridgeApp, typed: str | None = None) -> None:
    """Answer the confirm dialog that the shell opened, optionally typing ``typed`` first."""
    assert isinstance(app.screen, Confirm)
    if typed is not None:
        await pilot.press(*list(typed))
        await pilot.pause()
        await pilot.press("enter")  # enter inside the typed confirmation submits
    else:
        await pilot.press("enter")  # the confirm button holds focus
    await settle(pilot, app)


# --------------------------------------------------------------------------- #
# Zones: one click, one message, the shell's visible answer
# --------------------------------------------------------------------------- #


async def test_start_zone_posts_worker_start_without_asking() -> None:
    """Start is not destructive: no confirm, ``start_worker`` once."""
    fake = FakeSupervisor()
    app = worker_app(build_store(WorkerEvent(state="stopped")), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        assert not app.query_one("#start", HotZone).disabled
        await click(pilot, app, "#start")  # mouse only
        await settle(pilot, app)
        assert fake.named("start_worker") == [{}]
        assert not isinstance(app.screen, Confirm)


async def test_stop_zone_posts_worker_stop_and_the_shell_confirms() -> None:
    """Stop online: the pane posts the plain message; the shell asks; confirming stops."""
    fake = FakeSupervisor()
    app = worker_app(build_store(WorkerEvent(state="online")), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await click(pilot, app, "#stop")
        await confirm(pilot, app)
        assert fake.named("stop_worker") == [{"maintenance": None, "message": None}]


async def test_maintenance_on_sends_the_typed_message() -> None:
    """A typed maintenance message travels verbatim; the shell asks first."""
    fake = FakeSupervisor()
    app = worker_app(build_store(WorkerEvent(state="online")), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await type_into(pilot, app, "#maintenance-message", "lunch break")
        await click(pilot, app, "#maintenance-on")
        await confirm(pilot, app)
        assert fake.named("set_maintenance") == [{"on": True, "message": "lunch break"}]


async def test_maintenance_on_without_a_message_sends_an_empty_one() -> None:
    """An empty input means an empty message; the shell's question names the setting's message."""
    fake = FakeSupervisor()
    app = worker_app(build_store(WorkerEvent(state="online")), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await click(pilot, app, "#maintenance-on")
        await confirm(pilot, app)
        assert fake.named("set_maintenance") == [{"on": True, "message": ""}]


async def test_maintenance_off_applies_without_asking() -> None:
    """Maintenance off is not destructive: ``set_maintenance(False)`` directly."""
    fake = FakeSupervisor()
    app = worker_app(build_store(WorkerEvent(state="maintenance")), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await click(pilot, app, "#maintenance-off")
        await settle(pilot, app)
        assert not isinstance(app.screen, Confirm)
        assert fake.named("set_maintenance") == [{"on": False, "message": ""}]


async def test_save_info_sends_only_the_changed_fields() -> None:
    """A new name is sent; the fields that still match the record go as ``None``."""
    fake = FakeSupervisor()
    app = worker_app(demo_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await type_into(pilot, app, "#name", "Renamed-worker")
        await click(pilot, app, "#save-info")
        await settle(pilot, app)
        assert not isinstance(app.screen, Confirm)
        assert fake.named("update_worker_info") == [{"info": None, "name": "Renamed-worker", "team": None}]


async def test_save_info_with_unchanged_inputs_is_disabled_so_it_cannot_post() -> None:
    """Prefilled-and-untouched inputs would save three ``None`` fields: the zone sleeps."""
    fake = FakeSupervisor()
    app = worker_app(demo_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        assert app.query_one("#save-info", HotZone).disabled
        await click(pilot, app, "#save-info")
        await settle(pilot, app)
        assert fake.named("update_worker_info") == []


async def test_delete_zone_posts_worker_delete_and_the_shell_asks_for_the_name() -> None:
    """Delete: the pane posts the message with the configured name; the shell asks for it typed."""
    fake = FakeSupervisor()
    app = worker_app(demo_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await click(pilot, app, "#delete")
        await pilot.pause()
        await pilot.press("enter")  # the confirm button is disabled until the name matches
        await settle(pilot, app)
        assert fake.named("delete_worker") == []
        await pilot.press(*list(DEMO_WORKER_NAME))
        await pilot.pause()
        await pilot.press("enter")  # enter inside the typed confirmation submits
        await settle(pilot, app)
        assert fake.named("delete_worker") == [{"confirm_name": DEMO_WORKER_NAME}]


async def test_delete_cancel_keeps_the_worker_and_sends_no_delete() -> None:
    """Cancelling the shell confirmation never deletes the worker."""
    fake = FakeSupervisor()
    app = worker_app(demo_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        await click(pilot, app, "#delete")
        await pilot.press("escape")
        await settle(pilot, app)
        assert not isinstance(app.screen, Confirm)
        assert fake.named("delete_worker") == []


async def test_start_is_reachable_by_keyboard_only() -> None:
    """Tab until the start zone holds focus, then enter: ``start_worker`` runs."""
    fake = FakeSupervisor()
    app = worker_app(build_store(WorkerEvent(state="stopped")), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        for _ in range(40):
            focused = app.focused
            if isinstance(focused, HotZone) and focused.id == "start":
                break
            await pilot.press("tab")
        assert isinstance(app.focused, HotZone) and app.focused.id == "start"
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("start_worker") == [{}]


# --------------------------------------------------------------------------- #
# The disabled rules
# --------------------------------------------------------------------------- #


async def test_online_disables_start_and_maintenance_off_only() -> None:
    """Online: start is asleep, stop and maintenance-on are awake."""
    fake = FakeSupervisor()
    app = worker_app(demo_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_worker(app, pilot)
        assert app.query_one("#start", HotZone).disabled
        assert not app.query_one("#stop", HotZone).disabled
        assert not app.query_one("#maintenance-on", HotZone).disabled
        assert app.query_one("#maintenance-off", HotZone).disabled
        assert not app.query_one("#delete", HotZone).disabled
        await click(pilot, app, "#start")  # a disabled zone posts nothing
        await settle(pilot, app)
        assert fake.named("start_worker") == []


async def test_stopped_disables_stop_and_shows_the_empty_record_sentence() -> None:
    """Stopped: stop is asleep, start is awake; the horde has no record yet."""
    app = worker_app(build_store(WorkerEvent(state="stopped")))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert not pane.query_one("#start", HotZone).disabled
        assert pane.query_one("#stop", HotZone).disabled
        assert pane.query_one("#maintenance-off", HotZone).disabled
        assert plain_text(pane.query_one("#record-empty", Static)).startswith("The horde does not know")
        assert not pane.query_one("#record-title", Static).display


async def test_maintenance_disables_maintenance_on_and_stop() -> None:
    """In maintenance: maintenance-on is asleep, maintenance-off is awake, stop is asleep."""
    app = worker_app(build_store(WorkerEvent(state="maintenance")))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert pane.query_one("#maintenance-on", HotZone).disabled
        assert not pane.query_one("#maintenance-off", HotZone).disabled
        assert pane.query_one("#stop", HotZone).disabled


async def test_unconfigured_disables_every_control() -> None:
    """Unconfigured: every zone, the save zone and the message input are asleep."""
    store = empty_store()
    store.apply(WorkerEvent(state="unconfigured", detail="no horde key in this session"))
    app = worker_app(store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        for zone_id in ("#start", "#stop", "#maintenance-on", "#maintenance-off", "#delete", "#save-info"):
            assert pane.query_one(zone_id, HotZone).disabled, zone_id
        assert pane.query_one("#maintenance-message", Input).disabled
        assert plain_text(pane.query_one("#state-reason", Static)) == "no horde key in this session"


# --------------------------------------------------------------------------- #
# Rendering: facts, record, messages, states
# --------------------------------------------------------------------------- #


async def test_demo_store_renders_facts_record_and_messages() -> None:
    """The demo session fills every fact, the record lines and one moderator message."""
    app = worker_app(demo_store())
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert plain_text(pane.query_one("#fact-name", Static)) == f"name  {DEMO_WORKER_NAME}"
        assert plain_text(pane.query_one("#fact-model", Static)) == "models  basalt-demo"
        assert plain_text(pane.query_one("#fact-threads", Static)) == "threads  4"
        assert plain_text(pane.query_one("#fact-uptime", Static)) == "uptime  2h 00m"
        agent = plain_text(pane.query_one("#fact-agent", Static))
        assert BRIDGE_AGENT in agent
        assert "(fixed)" in agent
        assert plain_text(pane.query_one("#state-reason", Static)) == f"Requesting jobs as {DEMO_WORKER_NAME}"
        pill = pane.query_one("#state", Pill)
        assert plain_text(pill) == "online"
        assert pill.has_class("level-ok")
        assert pane.query_one("#record-title", Static).display
        assert not pane.query_one("#record-empty", Static).display
        assert plain_text(pane.query_one("#record-id", Static)) == "id  worker-demo"
        assert plain_text(pane.query_one("#record-online", Static)) == "online  yes"
        assert plain_text(pane.query_one("#record-maintenance", Static)) == "maintenance  no"
        assert plain_text(pane.query_one("#record-trusted", Static)) == "trusted  yes"
        assert plain_text(pane.query_one("#record-team", Static)) == "team  basalt"
        assert plain_text(pane.query_one("#record-suspicious", Static)) == "suspicion  no"
        assert not pane.query_one("#messages-empty", Static).display
        assert pane.query_one("#messages-title", Static).display
        message = plain_text(pane.query_one("#message-1", Static))
        assert "Welcome to the horde." in message
        assert "system · worker-demo" in message


async def test_blocked_state_carries_the_error_level_and_the_reason() -> None:
    """The pill's level follows the state: blocked is an error, and the reason is shown."""
    app = worker_app(build_store(WorkerEvent(state="blocked", detail="held by the moderators")))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        pill = pane.query_one("#state", Pill)
        assert plain_text(pill) == "blocked"
        assert pill.has_class("level-error")
        assert plain_text(pane.query_one("#state-reason", Static)) == "held by the moderators"


async def test_stale_horde_record_is_marked_without_erasing_last_known_data() -> None:
    """A failed poll marks retained record data stale rather than presenting it as current."""
    store = demo_store()
    store.state.horde_stale = True
    app = worker_app(store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert pane.query_one("#worker-stale", Static).display
        assert plain_text(pane.query_one("#record-id", Static)) == "id  worker-demo"
        store.state.horde_stale = False
        pane.render_state(store.state)
        assert not pane.query_one("#worker-stale", Static).display


async def test_error_and_long_record_values_are_visible_without_markup_interpretation() -> None:
    """The error reason survives rendering and long untrusted record values remain literal."""
    store = build_store(WorkerEvent(state="error", detail="request failed " + "x" * 300))
    store.apply(HordeEvent(kind="worker", payload={"id": "worker-long", "name": "[b]" + "n" * 300 + "[/b]"}))
    app = worker_app(store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert plain_text(pane.query_one("#state-reason", Static)).startswith("request failed ")
        assert "[b]" + "n" * 300 + "[/b]" in pane.query_one("#name", Input).value
        assert pane.query_one("#state-reason", Static).region.width > 0


async def test_all_workers_selects_for_inspection_but_actions_still_target_configured_worker() -> None:
    """Selecting an account worker changes inspection only, never the active-worker action target."""
    fake = FakeSupervisor()
    store = demo_store()
    store.set_workers(
        [
            {"id": "worker-demo", "name": DEMO_WORKER_NAME, "online": True, "models": ["basalt-demo"]},
            {
                "id": "other-worker",
                "name": "other-worker",
                "online": False,
                "models": ["other-model"],
                "info": "other account worker",
            },
        ]
    )
    app = worker_app(store, supervisor=fake)
    async with app.run_test(size=(200, 60)) as pilot:
        pane = await open_worker(app, pilot)
        await pilot.pause()
        await pilot.pause()
        other_row = pane.query_one("#worker-row-other-worker", ClickableRow)
        other_row.scroll_visible(animate=False)
        other_row.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert other_row.has_class("selected")
        assert "Selected record (inspection only): other-worker" in plain_text(
            pane.query_one("#all-worker-detail", Static)
        )
        await click(pilot, app, "#maintenance-on")
        await confirm(pilot, app)
        assert fake.named("set_maintenance") == [{"on": True, "message": ""}]


async def test_unconfigured_shows_empty_facts_and_the_empty_sentences() -> None:
    """Without settings: dashes for the facts, the record and message empty lines, no titles."""
    app = worker_app(empty_store())
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert plain_text(pane.query_one("#fact-name", Static)) == "name  —"
        assert plain_text(pane.query_one("#fact-model", Static)) == "models  —"
        assert plain_text(pane.query_one("#fact-threads", Static)) == "threads  —"
        assert plain_text(pane.query_one("#fact-uptime", Static)) == "uptime  —"
        assert pane.query_one("#record-empty", Static).display
        assert not pane.query_one("#record-title", Static).display
        assert plain_text(pane.query_one("#messages-empty", Static)) == "No messages."
        assert not pane.query_one("#messages-title", Static).display


async def test_markup_in_record_and_settings_text_renders_literally() -> None:
    """A record's info and name (and any other data text) containing markup shows the brackets."""
    store = Store(Settings(worker=WorkerSettings(name="[b]bridge[/b]")))
    store.apply(WorkerEvent(state="online"))
    store.apply(
        HordeEvent(
            kind="worker",
            payload={
                "id": "w-1",
                "name": "[b]named[/b]",
                "info": "[i]loud[/i] info",
                "bridge_agent": "[b]agent[/b]",
                "maintenance_mode": True,
                "uncompleted_jobs": 2,
            },
        )
    )
    app = worker_app(store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert plain_text(pane.query_one("#fact-name", Static)) == "name  [b]bridge[/b]"
        assert plain_text(pane.query_one("#record-agent", Static)) == "agent  [b]agent[/b]"
        assert plain_text(pane.query_one("#record-maintenance", Static)) == "maintenance  yes"
        assert plain_text(pane.query_one("#record-uncompleted", Static)) == "uncompleted jobs  2"
        assert pane.query_one("#info", Input).value == "[i]loud[/i] info"
        assert pane.query_one("#name", Input).value == "[b]named[/b]"


# --------------------------------------------------------------------------- #
# The edit-info inputs: prefilled once, never overwritten
# --------------------------------------------------------------------------- #


async def test_inputs_are_prefilled_from_the_record_once_and_keep_the_typed_text() -> None:
    """The first record prefills the inputs; later renders — even with a new record — do not."""
    bus = EventBus()
    store = demo_store()
    app = worker_app(store, bus=bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert pane.query_one("#info", Input).value == DEMO_RECORD_INFO
        assert pane.query_one("#name", Input).value == DEMO_WORKER_NAME
        assert pane.query_one("#team", Input).value == "basalt"
        await type_into(pilot, app, "#name", "Renamed-worker")
        await bus.publish(WorkerEvent(state="draining"))
        await bus.wait_idle()
        await pilot.pause()
        assert pane.query_one("#name", Input).value == "Renamed-worker"
        await bus.publish(
            HordeEvent(kind="worker", payload={"id": "worker-demo", "name": "Other-name-here", "info": "Other info"})
        )
        await bus.wait_idle()
        await pilot.pause()
        assert pane.query_one("#name", Input).value == "Renamed-worker"
        assert pane.query_one("#info", Input).value == DEMO_RECORD_INFO


async def test_typing_reawakens_the_save_zone_and_clearing_puts_it_back_to_sleep() -> None:
    """The save zone follows the inputs while the user types, without a render."""
    app = worker_app(demo_store())
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_worker(app, pilot)
        assert pane.query_one("#save-info", HotZone).disabled
        await type_into(pilot, app, "#team", "team-id-1")
        assert not pane.query_one("#save-info", HotZone).disabled
        pane.query_one("#team", Input).clear()
        await pilot.pause()
        assert pane.query_one("#save-info", HotZone).disabled


# --------------------------------------------------------------------------- #
# Layout and the screenshot
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
@pytest.mark.parametrize("make_store", [demo_store, empty_store])
async def test_layout_holds_at_both_sizes_with_both_stores(
    size: tuple[int, int], make_store: Callable[[], Store]
) -> None:
    """Every interactive widget stays reachable and visible, populated or empty, at both sizes."""
    app = worker_app(make_store())
    async with app.run_test(size=size) as pilot:
        await open_worker(app, pilot)
        assert_layout(app)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_maintenance_hint_fits_the_input(size: tuple[int, int]) -> None:
    """The maintenance input explains its blank-value behavior at both target widths."""
    app = worker_app(demo_store())
    async with app.run_test(size=size) as pilot:
        await open_worker(app, pilot)
        field = app.query_one("#maintenance-message", Input)
        assert field.placeholder == "Blank uses default message"
        assert field.size.width >= len(field.placeholder) + 2


async def test_a_screenshot_of_the_demo_session_is_written() -> None:
    """One SVG of the worker pane at 200×60 lands in tests/artifacts/panes/."""
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = worker_app(demo_store())
    async with app.run_test(size=(200, 60)) as pilot:
        await open_worker(app, pilot)
        written = app.save_screenshot(filename="worker.svg", path=str(ARTIFACTS))
        assert Path(written).is_file()
