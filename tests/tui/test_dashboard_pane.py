"""Tests for the Dashboard pane, driven inside the real shell.

The pane under test is the one the shell mounts (``app.current_pane_widget``); every
gesture is clicked or pressed like a user would and asserted through its effect — the
``FakeSupervisor``'s recorded calls, the store, and the shell's current pane. No network
(G8): no ``horde_factory`` is ever attached, so the shell cannot reach ``aihorde.net``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from basalt_worker.config.settings import Settings, WorkerSettings
from basalt_worker.core.model_card import EngineFacts
from basalt_worker.engine.events import AlertEvent, EngineEvent, HordeEvent, JobEvent, WorkerEvent
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.demo import DEMO_WORKER_NAME, demo_store
from basalt_worker.tui.messages import PaneOpen
from basalt_worker.tui.modals import Confirm
from basalt_worker.tui.panes import DashboardPane
from basalt_worker.tui.store import JobRow, Store
from basalt_worker.tui.widgets import Pill, StatusCard
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, plain_text, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "panes"

EMPTY_NAME = "BasaltWorker-dash-empty"

#: Textual DOM ids never carry data characters: the pane sanitises them into these.
WEIRD_JOB_ID = "weird:id/x"
WEIRD_ROW_ID = "job-weird-id-x"


def empty_store() -> Store:
    """A configured but idle session: the worker stopped, nothing seen yet, every number a dash."""
    store = Store(Settings(worker=WorkerSettings(name=EMPTY_NAME)))
    store.apply(WorkerEvent(state="stopped"))
    return store


def build_app(store: Store | None = None, supervisor: FakeSupervisor | None = None) -> BridgeApp:
    """A shell on the given store (the demo session when omitted) with the given seams."""
    return BridgeApp(supervisor=supervisor, store=store if store is not None else demo_store())


def card_text(app: BridgeApp, card_id: str) -> str:
    """A status card's rendered plain text, its three lines joined with ' / '."""
    return " / ".join(plain_text(app.query_one(f"#{card_id}", StatusCard)).splitlines())


async def test_the_demo_session_renders_on_the_mounted_pane() -> None:
    """The mounted pane is the Dashboard and renders the demo session's numbers."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)  # let the shell mount the pane and its rebuilds finish
        pane = app.current_pane_widget
        assert isinstance(pane, DashboardPane)
        assert app.current_pane == "dashboard"
        session = app._store.state.session
        record = app._store.state.worker_record
        assert isinstance(record, dict)
        assert card_text(app, "card-worker") == f"Worker / online / {DEMO_WORKER_NAME} · basalt-demo"
        assert card_text(app, "card-engine") == "Engine / ready / managed · basalt-demo · 65536"
        assert card_text(app, "card-kudos") == (
            f"Kudos / {session['kudos_total']:.1f} / {session['kudos_per_job']:.1f} kudos/job · {session['kudos_per_hour']:.1f} kudos/hr"
            f" · {session['jobs_submitted']} jobs · {session['jobs_faulted']} faults"
        )
        assert card_text(app, "card-horde") == (
            f"Horde / {record['kudos_rewards']:.1f} kudos / {record['performance']} · online"
        )
        assert plain_text(app.query_one("#start-stop")) == "Stop"
        seconds = int(session["uptime_s"])
        hours, minutes = divmod(seconds // 60, 60)
        assert plain_text(app.query_one("#uptime")) == f"uptime {hours}h {minutes:02d}m"
        assert [row.id for row in app.query_one("#jobs-list").children] == [
            "job-job-chat-3",
            "job-job-chat-2",
            "job-job-chat-1",
            "job-job-prompt-1",
        ]
        header = plain_text(app.query_one("#jobs-header"))
        row = plain_text(app.query_one("#job-job-chat-2"))
        assert app.query_one("#jobs-header").display is True
        # The header and the row share column starts: a table, not a loose list.
        assert row.index("faulted") == header.index("state")
        assert row.index("chat") == header.index("kind")
        assert row.index("basalt-demo") == header.index("model")
        assert row.index("generation_error") == header.index("fault")
        assert "1.0s" in row and "—" in row
        assert app.query_one("#alert-basalt-version", Pill).has_class("level-warn")
        assert app.query_one("#alert-horde-news", Pill).has_class("level-info")
        # Idempotent: the same state again changes nothing (no duplicated rows).
        pane.render_state(app._store.state)
        await pilot.pause()
        assert len(app.query_one("#jobs-list").children) == 4
        assert_layout(app)


async def test_an_empty_store_shows_dashes_and_the_two_empty_lines_and_start() -> None:
    """A stopped worker with no data: every number a dash, no jobs, no alerts, and a Start zone."""
    app = build_app(store=empty_store())
    async with app.run_test(size=(80, 24)) as pilot:
        assert card_text(app, "card-worker") == f"Worker / stopped / {EMPTY_NAME} · —"
        assert card_text(app, "card-engine") == "Engine / unknown / attached · — · —"
        assert card_text(app, "card-kudos") == "Kudos / — / — kudos/job · — kudos/hr · — jobs · — faults"
        assert card_text(app, "card-horde") == "Horde / not listed / no answer yet"
        assert plain_text(app.query_one("#start-stop")) == "Start"
        assert plain_text(app.query_one("#uptime")) == "—"
        assert plain_text(app.query_one("#jobs-empty")) == "No jobs yet. First pop registers this worker."
        assert plain_text(app.query_one("#alerts-empty")) == "No alerts."
        assert app.query_one("#jobs-title").display is False
        assert app.query_one("#jobs-header").display is False
        assert app.query_one("#alerts-title").display is False
        assert_layout(app)
        await pilot.resize_terminal(200, 60)
        await pilot.pause()
        await pilot.pause()
        assert_layout(app)


async def test_the_waiting_horde_card_says_no_answer_yet() -> None:
    """With no performance and no modes yet, the horde card's hint asks for patience."""
    store = Store(Settings(worker=WorkerSettings(name=EMPTY_NAME)))
    store.apply(WorkerEvent(state="online"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)):
        assert card_text(app, "card-horde") == "Horde / not listed / no answer yet"


async def test_a_failed_horde_poll_replaces_the_modes_line() -> None:
    """A stale horde: the horde card's hint reads 'the last poll failed'."""
    store = demo_store()
    store.apply(HordeEvent(kind="error"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)):
        assert "the last poll failed" in card_text(app, "card-horde")


async def test_error_and_long_untrusted_worker_reason_stays_literal_and_updates() -> None:
    """An operator-facing error may be long or contain markup; it is data, not success or Rich markup."""
    store = empty_store()
    reason = "[b]engine unavailable[/] " + "retry later " * 40
    store.apply(WorkerEvent(state="error", detail=reason))
    app = build_app(store=store)
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        assert card_text(app, "card-worker").startswith("Worker / error /")
        rendered = app.query_one("#worker-reason")
        assert rendered.display is True
        assert plain_text(rendered) == reason
        # A later recovery removes the error line rather than leaving stale success/error text.
        store.apply(WorkerEvent(state="stopped"))
        app.current_pane_widget.render_state(store.state)
        await pilot.pause()
        assert card_text(app, "card-worker").startswith("Worker / stopped /")
        assert rendered.display is False


async def test_long_job_cells_are_bounded_and_never_masquerade_as_success() -> None:
    """Untrusted model/fault labels are clipped to their columns; error states remain explicit."""
    store = empty_store()
    store.state.jobs.append(
        JobRow(
            job_id="long-id",
            kind="chat",
            model="model-name-" * 8,
            state="faulted",
            fault_reason="generation_error-" * 8,
        )
    )
    app = build_app(store=store)
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        row = plain_text(app.query_one("#job-long-id"))
        assert "faulted" in row
        assert "model-name-…" in row
        assert "generation_erro…" in row
        assert "done" not in row


async def test_the_worker_reason_shows_why_the_worker_is_in_error() -> None:
    """An error state: the card keeps the state word and the reason line appears."""
    store = empty_store()
    store.apply(WorkerEvent(state="error", detail="the engine is down"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)):
        assert card_text(app, "card-worker").startswith("Worker / error /")
        reason = app.query_one("#worker-reason")
        assert reason.display is True
        assert plain_text(reason) == "the engine is down"
    healthy = build_app(store=empty_store())
    async with healthy.run_test(size=(80, 24)):
        assert healthy.query_one("#worker-reason").display is False


async def test_a_loading_engine_shows_the_percent() -> None:
    """While the engine loads, the engine card's value carries the load percent."""
    store = empty_store()
    store.apply(EngineEvent(state="loading", facts=EngineFacts(load_percent=45.0)))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)):
        assert card_text(app, "card-engine").startswith("Engine / loading 45% /")


async def test_each_card_click_navigates_to_its_pane() -> None:
    """The four cards are one-click doors: worker, engine, horde, horde."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        for card_id, pane_name in (
            ("#card-worker", "worker"),
            ("#card-engine", "engine"),
            ("#card-kudos", "horde"),
            ("#card-horde", "horde"),
        ):
            await pilot.click(card_id)
            await pilot.pause()
            await pilot.pause()
            assert app.current_pane == pane_name, card_id
            app.post_message(PaneOpen("dashboard"))
            await pilot.pause()
            await pilot.pause()


async def test_unconfigured_shows_the_first_run_card_instead_of_start_stop() -> None:
    """No horde key yet: the first-run card replaces the start/stop zone and opens Settings."""
    store = Store(Settings(worker=WorkerSettings(name=EMPTY_NAME)))
    store.apply(EngineEvent(state="down"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        assert app.query_one("#first-run").display is True
        assert app.query_one("#start-stop").display is False
        assert app.query_one("#uptime").display is False
        await pilot.click("#first-run")
        await pilot.pause()
        await pilot.pause()
        assert app.current_pane == "settings"


async def test_engine_down_becomes_the_single_dashboard_next_step() -> None:
    """An unavailable engine replaces worker controls with one route to Engine."""
    store = empty_store()
    store.apply(EngineEvent(state="down"))
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        card = app.query_one("#first-run", StatusCard)
        assert card.display
        assert card.title == "Engine is down"
        assert app.query_one("#start-stop").display is False
        await pilot.click("#first-run")
        await settle(pilot, app)
        assert app.current_pane == "engine"


async def test_start_stop_click_starts_a_stopped_worker() -> None:
    """A stopped worker's Start zone calls ``start_worker`` — no confirm for a start."""
    fake = FakeSupervisor()
    app = build_app(store=empty_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        assert plain_text(app.query_one("#start-stop")) == "Start"
        await pilot.click("#start-stop")
        await settle(pilot, app)
        assert fake.named("start_worker") == [{}]
        assert fake.named("stop_worker") == []


async def test_start_stop_click_on_an_online_worker_confirms_the_stop() -> None:
    """An online worker's Stop zone asks first (the shell confirms); confirming stops."""
    fake = FakeSupervisor()
    app = build_app(supervisor=fake)  # the demo session runs online
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        assert plain_text(app.query_one("#start-stop")) == "Stop"
        await pilot.click("#start-stop")
        await settle(pilot, app)
        assert isinstance(app.screen, Confirm)  # the shell asks, not the pane
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("stop_worker") == [{"maintenance": None, "message": None}]
        assert fake.named("start_worker") == []


async def test_clicking_a_job_row_selects_it_and_opens_the_jobs_pane() -> None:
    """One row click is two messages: the job is selected in the store and Jobs opens."""
    app = build_app()
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        await pilot.click("#job-job-chat-1")
        await settle(pilot, app)
        assert app._store.state.selected_job == "job-chat-1"
        assert app.current_pane == "jobs"


async def test_a_job_id_that_cannot_be_a_dom_id_is_sanitised_but_kept_in_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Characters outside ``[A-Za-z0-9_-]`` become ``-`` in the row's id; the real id survives.

    The navigation is asserted on the posted :class:`PaneOpen` reaching ``show_pane``:
    the row's click must carry the real job id in ``JobSelect`` and open Jobs, whatever
    the Jobs pane itself does with the id once mounted.
    """
    store = empty_store()
    store.apply(JobEvent(kind="submitted", job_id=WEIRD_JOB_ID, job_kind="chat", model="m", kudos=1.0))
    app = build_app(store=store)
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        assert WEIRD_ROW_ID in [row.id for row in app.current_pane_widget.query_one("#jobs-list").children]
        opened: list[str] = []

        async def recorder(message: PaneOpen) -> None:
            opened.append(message.pane)

        monkeypatch.setattr(app, "show_pane", recorder)
        await pilot.click(f"#{WEIRD_ROW_ID}")
        await settle(pilot, app)
        assert app._store.state.selected_job == WEIRD_JOB_ID  # the message carries the real id
        assert opened == ["jobs"]


async def test_eleven_jobs_render_exactly_ten_rows_newest_first() -> None:
    """The recent-jobs section caps at ten rows and keeps the newest first."""
    store = empty_store()
    for index in range(11):
        store.apply(JobEvent(kind="submitted", job_id=f"j-{index:02d}", job_kind="chat", model="m", kudos=1.0))
    app = build_app(store=store)
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        row_ids = [row.id for row in app.query_one("#jobs-list").children]
        assert row_ids == [f"job-j-{index:02d}" for index in range(10, 0, -1)]


async def test_dismissing_an_alert_posts_its_key_and_removes_it() -> None:
    """A Dismiss zone posts ``AlertDismiss(key)``; the shell then drops the alert."""
    app = build_app()
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        assert [alert.key for alert in app._store.state.alerts] == ["basalt-version", "horde-news"]
        await pilot.click("#dismiss-basalt-version")
        await settle(pilot, app)
        assert [alert.key for alert in app._store.state.alerts] == ["horde-news"]
        assert "alert-basalt-version" not in [
            widget.id for widget in app.current_pane_widget.query_one("#alerts-list").children
        ]
        assert app.current_pane_widget.query_one("#alert-horde-news", Pill) is not None


async def test_an_alert_title_with_markup_renders_literally() -> None:
    """A '[b]' in an alert's title or body is data, not markup."""
    store = empty_store()
    store.apply(AlertEvent(level="warning", title="[b]bold[/] trick", body="body [i]too[/]", key="markup"))
    app = build_app(store=store)
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        text = plain_text(app.query_one("#alert-text-markup"))
        assert "[b]bold[/] trick" in text
        assert "body [i]too[/]" in text


async def test_the_worker_card_is_reached_by_keyboard_only() -> None:
    """Tab to the worker card and press enter: the Worker pane opens."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        for _ in range(24):
            if app.focused is not None and app.focused.id == "card-worker":
                break
            await pilot.press("tab")
        else:
            raise AssertionError("#card-worker never got the focus")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        assert app.current_pane == "worker"


async def test_the_start_zone_is_reached_by_keyboard_only() -> None:
    """Tab to the start/stop zone of a stopped worker and press enter: the worker starts."""
    fake = FakeSupervisor()
    app = build_app(store=empty_store(), supervisor=fake)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        for _ in range(30):
            if app.focused is not None and app.focused.id == "start-stop":
                break
            await pilot.press("tab")
        else:
            raise AssertionError("#start-stop never got the focus")
        await pilot.press("enter")
        await settle(pilot, app)
        assert fake.named("start_worker") == [{}]


async def test_the_cards_and_the_start_zone_are_on_screen_at_the_minimum_size() -> None:
    """With the demo session at 80×24 the four cards and #start-stop need no scrolling."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        main = app.query_one("#main").region
        for widget_id in ("#card-worker", "#card-engine", "#card-kudos", "#card-horde", "#start-stop"):
            assert main.contains_region(app.query_one(widget_id).region), widget_id
        scroller = app.current_pane_widget.query_one("#dash-scroll")
        assert scroller.scroll_y == 0.0  # nothing was scrolled to see them
        assert_layout(app)


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_session_metric_hints_fit_their_cards(size: tuple[int, int]) -> None:
    """Wrapped session metrics remain visible instead of being ellipsized."""
    app = build_app()
    async with app.run_test(size=size) as pilot:
        await settle(pilot, app)
        screenshot = app.export_screenshot()
        assert "faults" in screenshot
        assert "65536" in screenshot
        for card_id in ("#card-worker", "#card-engine", "#card-kudos", "#card-horde"):
            assert app.query_one(card_id).size.height >= 3


async def test_a_horde_maintenance_mode_replaces_the_standing_hint() -> None:
    """A mode that stops this worker getting jobs is the hint; the worker's kudos stay the value."""
    store = demo_store()
    store.apply(
        HordeEvent(kind="modes", payload={"maintenance_mode": True, "invite_only_mode": False, "raid_mode": False})
    )
    app = build_app(store=store)
    async with app.run_test(size=(80, 24)):
        text = card_text(app, "card-horde")
        assert "horde maintenance" in text
        assert "110.5 kudos" in text


async def test_cards_stack_when_the_pane_is_narrow_and_sit_in_a_row_when_it_is_wide() -> None:
    """80×24 leaves the pane under 120 columns, so the cards are a 2×2 grid; 200×60 is one row."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        cards = app.query_one("#cards")
        assert cards.has_class("-narrow")
        assert cards.region.height >= 11
        await pilot.resize_terminal(200, 60)
        await pilot.pause()
        await pilot.pause()
        assert not app.query_one("#cards").has_class("-narrow")


async def test_job_ids_that_sanitise_alike_get_distinct_rows() -> None:
    """Two job ids that collapse to one DOM fragment still render as two rows, each keeping its real id."""
    store = empty_store()
    store.apply(JobEvent(kind="submitted", job_id="a/b", job_kind="chat", model="m", kudos=1.0))
    store.apply(JobEvent(kind="submitted", job_id="a:b", job_kind="chat", model="m", kudos=2.0))
    app = build_app(store=store)
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)
        row_ids = [row.id for row in app.query_one("#jobs-list").children]
        assert len(row_ids) == 2
        assert len(set(row_ids)) == 2
        pane = app.current_pane_widget
        assert isinstance(pane, DashboardPane)
        assert {pane._job_by_row[row_id] for row_id in row_ids} == {"a/b", "a:b"}


async def test_an_alert_pill_carries_the_sizing_class() -> None:
    """The alert badge has ``alert-pill``, so the sheet can size it instead of stretching it."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        assert app.query_one("#alert-basalt-version", Pill).has_class("alert-pill")


async def test_one_screenshot_at_200x60_with_the_demo_store() -> None:
    """The populated dashboard lands in tests/artifacts/panes/dashboard.svg."""
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = build_app()
    async with app.run_test(size=(200, 60)) as pilot:
        await settle(pilot, app)  # the rebuilds finish before the capture
        written = app.save_screenshot(filename="dashboard.svg", path=str(ARTIFACTS))
        assert Path(written).is_file()
        assert Path(written).read_text(encoding="utf-8").lstrip().startswith("<")


async def test_populated_dashboard_layout_and_screenshot_at_80x24() -> None:
    """The populated dashboard remains valid at minimum size and exports a reviewable SVG."""
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(pilot, app)
        assert_layout(app)
        main = app.query_one("#main").region
        for widget_id in ("#card-worker", "#card-engine", "#card-kudos", "#card-horde", "#start-stop"):
            assert main.contains_region(app.query_one(widget_id).region), widget_id
        written = app.save_screenshot(filename="dashboard-80x24.svg", path=str(ARTIFACTS))
        assert Path(written).is_file()
        assert Path(written).read_text(encoding="utf-8").lstrip().startswith("<")
