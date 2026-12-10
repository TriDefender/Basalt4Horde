"""Tests for the Horde pane: the refresh gesture, kudos figures, account, workers table,
horde state, and the skipped-reason lines — driven inside the real shell.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from textual.widgets import Static

from basalt_worker.config.settings import Settings
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.events import HordeEvent, JobEvent, StatsEvent
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.demo import demo_store
from basalt_worker.tui.messages import PaneOpen
from basalt_worker.tui.panes.horde import KUDOS_HINT, SKIPPED_REASONS, STALE_TEXT, HordePane
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import ClickableRow, Pill, Sparkline
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, plain_text, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "panes"

WORKER_ONE: dict[str, Any] = {
    "id": "w-1",
    "name": "north-ridge",
    "online": True,
    "models": ["basalt-demo"],
    "threads": 4,
    "uptime": 90061,  # 1 d 1 h
    "requests_fulfilled": 123,
    "uncompleted_jobs": 4,
    "nonconformant_replies": 0,
    "performance": "5.1 tok/s",
    "kudos_details": {"generated": 456.5, "uptime": 12},
    "maintenance_mode": False,
    "paused": False,
    "flagged": False,
    "messages": [{"id": "m-1"}, {"id": "m-2"}],
}

WORKER_TWO: dict[str, Any] = {
    "id": "w-2",
    "name": "[b]odd",
    "online": False,
    "models": ["other-model"],
    "threads": 2,
    "uptime": 59,
    "requests_fulfilled": 31,
    "maintenance_mode": True,
    "paused": True,
    "flagged": True,
}


def build_app(store: Store | None = None, bus: EventBus | None = None) -> BridgeApp:
    """A BridgeApp on a FakeSupervisor with the given store; no horde factory (no network, G8)."""
    return BridgeApp(
        supervisor=FakeSupervisor(),
        store=store if store is not None else demo_store(),
        bus=bus,
    )


def workers_store(workers: list[dict[str, Any]]) -> Store:
    """A fresh store whose ``workers`` the horde has already answered with."""
    store = Store(Settings())
    store.set_workers(workers)
    return store


async def open_horde(app: BridgeApp, pilot: Any) -> HordePane:
    """Switch the shell to the Horde pane and return the pane widget."""
    app.post_message(PaneOpen("horde"))
    await pilot.pause()
    await pilot.pause()
    pane = app.current_pane_widget
    assert isinstance(pane, HordePane)
    return pane


async def publish(bus: EventBus, pilot: Any, *events: HordeEvent | JobEvent | StatsEvent) -> None:
    """Reduce events into the store through the bus (the shell's real render path)."""
    for event in events:
        await bus.publish(event)
    await bus.wait_idle()
    await pilot.pause()
    await pilot.pause()


def lines_of(pane: HordePane, listing_id: str) -> list[str]:
    """The plain texts of a listing's children, in DOM order."""
    return [plain_text(child) for child in pane.query_one(f"#{listing_id}").children]


# --------------------------------------------------------------------------- #
# The refresh gesture
# --------------------------------------------------------------------------- #


async def test_clicking_refresh_stamps_the_store_and_calls_no_runtime() -> None:
    """#refresh posts Refresh('horde'); the shell stamps it; without a horde client nothing else runs."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await open_horde(app, pilot)
        before = app._store.state.last_refresh
        await pilot.click("#refresh")
        await settle(pilot, app)
        assert app._store.state.last_refresh > before
        assert app.current_pane == "horde"  # the shell kept the pane


async def test_refresh_is_reachable_by_keyboard_only() -> None:
    """Tab to #refresh, press enter: the same stamp happens without the mouse."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await open_horde(app, pilot)
        before = app._store.state.last_refresh
        for _ in range(20):
            if app.focused is not None and app.focused.id == "refresh":
                break
            await pilot.press("tab")
        assert app.focused is not None and app.focused.id == "refresh"
        await pilot.press("enter")
        await settle(pilot, app)
        assert app._store.state.last_refresh > before


# --------------------------------------------------------------------------- #
# The workers table
# --------------------------------------------------------------------------- #


async def test_the_first_worker_is_selected_and_its_figures_shown() -> None:
    """Before any click the first row is selected and #worker-detail carries its figures."""
    app = build_app(workers_store([WORKER_ONE, WORKER_TWO]))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await settle(pilot, app)  # the row rebuild worker has finished
        row_one = pane.query_one("#worker-w-1", ClickableRow)
        assert row_one.has_class("selected")
        assert not pane.query_one("#worker-w-2", ClickableRow).has_class("selected")
        assert plain_text(row_one) == "north-ridge  online  basalt-demo  4"
        assert plain_text(pane.query_one("#workers-header", Static)) == "name  online  model  threads"
        detail = plain_text(pane.query_one("#worker-detail", Static))
        assert "uptime  1 d 1 h" in detail
        assert "fulfilled  123" in detail
        assert "uncompleted  4" in detail
        assert "nonconformant  0" in detail
        assert "performance  5.1 tok/s" in detail
        assert "kudos generated  456.5" in detail
        assert "uptime kudos  12" in detail
        assert "flags  no flags" in detail
        assert "messages  2" in detail
        pane.render_state(app._store.state)
        pane.render_state(app._store.state)
        await pilot.pause()
        assert plain_text(pane.query_one("#worker-detail", Static)) == detail  # idempotent


async def test_clicking_the_second_row_selects_it_locally_and_posts_nothing() -> None:
    """A row click moves the selection and the detail; the store and the shell are untouched."""
    store = workers_store([WORKER_ONE, WORKER_TWO])
    app = build_app(store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await settle(pilot, app)
        pane.query_one("#worker-w-2", ClickableRow).scroll_visible(animate=False)
        await pilot.pause()
        before = (store.version, app._store.state.last_refresh)
        await pilot.click("#worker-w-2")
        await settle(pilot, app)
        row_two = pane.query_one("#worker-w-2", ClickableRow)
        assert row_two.has_class("selected")
        assert not pane.query_one("#worker-w-1", ClickableRow).has_class("selected")
        assert plain_text(row_two) == "[b]odd  offline  other-model  2"  # markup renders literally
        detail = plain_text(pane.query_one("#worker-detail", Static))
        assert "fulfilled  31" in detail
        assert "uptime  59 s" in detail
        assert "flags  maintenance, paused, flagged" in detail
        assert "messages  —" in detail
        assert (store.version, app._store.state.last_refresh) == before  # no store change, no stamp
        assert len(app.screen_stack) == 1  # and no dialog


async def test_the_session_worker_is_selected_ahead_of_the_others() -> None:
    """The worker this session is running leads the detail, even when it is not the first row."""
    current = dict(WORKER_TWO)
    current["id"] = "w-current"
    current["name"] = "this-one"
    store = workers_store([WORKER_ONE, current])
    store.apply(HordeEvent(kind="worker", payload={"id": "w-current", "name": "this-one"}))
    app = build_app(store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await settle(pilot, app)
        assert pane.query_one("#worker-w-current", ClickableRow).has_class("selected")
        assert not pane.query_one("#worker-w-1", ClickableRow).has_class("selected")
        assert "fulfilled  31" in plain_text(pane.query_one("#worker-detail", Static))


async def test_no_workers_shows_the_empty_line() -> None:
    """Without workers the header, rows and detail hide and the empty line tells it."""
    app = build_app(Store(Settings()))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        assert pane.query_one("#workers-empty", Static).display is True
        assert plain_text(pane.query_one("#workers-empty", Static)) == "No workers on this key yet."
        assert pane.query_one("#workers-header", Static).display is False
        assert pane.query_one("#worker-detail", Static).display is False


# --------------------------------------------------------------------------- #
# Kudos
# --------------------------------------------------------------------------- #


async def test_the_kudos_figures_follow_the_demo_session() -> None:
    """Every figure shows the demo store's value, read from the state, not copied numbers."""
    state = demo_store().state
    session = state.session
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        assert plain_text(pane.query_one("#kudos-earned", Static)) == (
            f"earned this session  {session['kudos_total']:.1f}"
        )
        assert plain_text(pane.query_one("#kudos-jobs", Static)) == (
            f"jobs  {session['jobs_submitted']} submitted · {session['jobs_faulted']} faulted"
        )
        assert plain_text(pane.query_one("#kudos-per-job", Static)) == f"kudos per job  {session['kudos_per_job']:.1f}"
        assert plain_text(pane.query_one("#kudos-per-hour", Static)) == (
            f"kudos per hour  {session['kudos_per_hour']:.1f}"
        )
        last_reward = next(row.reward for row in reversed(state.jobs) if row.reward is not None)
        assert plain_text(pane.query_one("#kudos-last", Static)) == f"last reward  {last_reward:.1f}"
        spark = pane.query_one("#kudos-spark", Sparkline)
        assert spark.series == tuple(session["kudos_per_minute"])
        assert plain_text(spark) != "···"  # the demo series is populated
        assert plain_text(pane.query_one("#kudos-hint", Static)) == KUDOS_HINT


async def test_an_empty_and_a_missing_kudos_series_render_without_error() -> None:
    """``kudos_per_minute`` as an empty list and as an absent key both give the dot placeholder."""
    bus = EventBus()
    store = Store(Settings())
    app = build_app(store, bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await publish(bus, pilot, StatsEvent(snapshot={"kudos_total": 1.0, "kudos_per_minute": []}))
        spark = pane.query_one("#kudos-spark", Sparkline)
        assert spark.series == ()
        assert plain_text(spark) == "···"
        assert plain_text(pane.query_one("#kudos-earned", Static)) == "earned this session  1.0"
        await publish(bus, pilot, StatsEvent(snapshot={"kudos_total": 2.0}))
        assert spark.series == ()
        assert plain_text(pane.query_one("#kudos-earned", Static)) == "earned this session  2.0"


# --------------------------------------------------------------------------- #
# Account
# --------------------------------------------------------------------------- #


async def test_the_account_shows_the_demo_owner() -> None:
    """The demo account: name, kudos, the trusted pill, and dashes where the record has nothing."""
    account = demo_store().state.account
    assert isinstance(account, dict)
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        assert pane.query_one("#account-empty", Static).display is False
        assert plain_text(pane.query_one("#account-name", Static)) == f"username  {account['username']}"
        assert plain_text(pane.query_one("#account-kudos", Static)) == f"kudos  {account['kudos']:.1f}"
        trusted = pane.query_one("#account-trusted", Pill)
        assert plain_text(trusted) == "trusted"
        assert trusted.has_class("level-ok")
        suspicious = pane.query_one("#account-suspicious", Pill)
        assert plain_text(suspicious) == "not suspicious"  # a count of 0 is not suspicious
        assert suspicious.has_class("level-neutral")
        invited = pane.query_one("#account-invited", Pill)
        assert plain_text(invited) == f"invited {account['worker_invited']}"
        assert invited.has_class("level-warn")
        details = account["kudos_details"]
        assert plain_text(pane.query_one("#account-breakdown", Static)) == "\n".join(
            f"{key}  {value}" for key, value in details.items()
        )
        usage = account["usage"]
        contributions = account["contributions"]
        assert plain_text(pane.query_one("#account-usage", Static)) == "\n".join(
            (
                f"usage megapixelsteps  {usage['megapixelsteps']}",
                f"usage requests  {usage['requests']}",
                f"contributions megapixelsteps  {contributions['megapixelsteps']}",
                f"contributions fulfillments  {contributions['fulfillments']}",
            )
        )


async def test_account_fields_read_the_schema_names_and_escape_the_username() -> None:
    """``UserDetails`` keys drive the pills, breakdown and usage; markup in the name shows literally."""
    bus = EventBus()
    store = Store(Settings())
    app = build_app(store, bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await publish(
            bus,
            pilot,
            HordeEvent(
                kind="account",
                payload={
                    "username": "[b]old",
                    "kudos": 0,
                    "trusted": False,
                    "suspicious": 3,
                    "worker_invited": 2,
                    "kudos_details": {"accumulated": 10, "gifted": 2.5},
                    "usage": {"requests": 7},
                    "contributions": {"fulfillments": 5},
                },
            ),
        )
        assert plain_text(pane.query_one("#account-name", Static)) == "username  [b]old"
        trusted = pane.query_one("#account-trusted", Pill)
        assert plain_text(trusted) == "not trusted" and trusted.has_class("level-neutral")
        suspicious = pane.query_one("#account-suspicious", Pill)
        assert plain_text(suspicious) == "suspicious 3" and suspicious.has_class("level-warn")
        invited = pane.query_one("#account-invited", Pill)
        assert plain_text(invited) == "invited 2" and invited.has_class("level-warn")
        assert plain_text(pane.query_one("#account-breakdown", Static)) == "accumulated  10\ngifted  2.5"
        assert (
            plain_text(pane.query_one("#account-usage", Static)) == "usage requests  7\ncontributions fulfillments  5"
        )
        await publish(bus, pilot, HordeEvent(kind="account", payload={"username": "plain", "kudos": 1}))
        assert plain_text(pane.query_one("#account-breakdown", Static)) == "breakdown  —"
        assert plain_text(pane.query_one("#account-usage", Static)) == "usage  —"
        assert plain_text(pane.query_one("#account-suspicious", Pill)) == "not suspicious"
        assert plain_text(pane.query_one("#account-invited", Pill)) == "not invited"


async def test_without_an_account_the_empty_line_tells_it() -> None:
    """No account yet: the empty line shows, the account block hides."""
    app = build_app(Store(Settings()))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        empty = pane.query_one("#account-empty", Static)
        assert empty.display is True
        assert plain_text(empty) == "No account yet: set a horde API key, or wait for the horde's first answer."
        assert pane.query_one("#account-name", Static).display is False
        assert pane.query_one("#account-kudos", Static).display is False
        assert pane.query_one("#account-pills").display is False
        assert pane.query_one("#account-breakdown", Static).display is False
        assert pane.query_one("#account-usage", Static).display is False


# --------------------------------------------------------------------------- #
# Skipped reasons
# --------------------------------------------------------------------------- #


def test_the_owner_wordings_are_verbatim() -> None:
    """The three wordings the owner dictated appear exactly."""
    assert SKIPPED_REASONS["bridge_version"] == "requests require a validated backend"
    assert SKIPPED_REASONS["models"] == "nobody is asking for the advertised model"
    assert SKIPPED_REASONS["max_context_length"] == "raise the card limits"
    assert SKIPPED_REASONS["max_length"] == "raise the card limits"


async def test_skipped_lines_sort_by_count_then_name_and_unknowns_report_the_horde() -> None:
    """Count descending, then by name; a reason outside the table is 'reported by the horde'."""
    bus = EventBus()
    store = Store(Settings())
    app = build_app(store, bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await publish(
            bus,
            pilot,
            JobEvent(kind="skipped", skipped={"bridge_version": 2, "something_new": 5, "aa_unknown": 5}),
        )
        assert pane.query_one("#skipped-empty", Static).display is False
        assert lines_of(pane, "skipped-list") == [
            "aa_unknown ×5 — reported by the horde",
            "something_new ×5 — reported by the horde",
            "bridge_version ×2 — requests require a validated backend",
        ]


async def test_the_skipped_table_covers_the_demo_reasons() -> None:
    """The demo's counters render ordered, with the owner's wordings; names outside the schema are not invented."""
    assert "queue_full" not in SKIPPED_REASONS
    assert "mg_size" not in SKIPPED_REASONS
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        assert lines_of(pane, "skipped-list") == [
            "models ×4 — nobody is asking for the advertised model",
            "max_length ×2 — raise the card limits",
            "bridge_version ×1 — requests require a validated backend",
        ]


async def test_no_skips_show_the_empty_line() -> None:
    """An empty counter dict hides the lines and shows 'Nothing was skipped yet.'."""
    app = build_app(Store(Settings()))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        empty = pane.query_one("#skipped-empty", Static)
        assert empty.display is True
        assert plain_text(empty) == "Nothing was skipped yet."


# --------------------------------------------------------------------------- #
# The horde's own state
# --------------------------------------------------------------------------- #


async def test_the_stale_line_follows_the_state() -> None:
    """Fresh hides #horde-stale; a failed poll shows it; an answered poll hides it again."""
    bus = EventBus()
    store = Store(Settings())
    app = build_app(store, bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        stale = pane.query_one("#horde-stale", Static)
        assert stale.display is False
        await publish(bus, pilot, HordeEvent(kind="error"))
        assert stale.display is True
        assert plain_text(stale) == STALE_TEXT
        await publish(
            bus, pilot, HordeEvent(kind="modes", payload={"maintenance_mode": False, "invite_only_mode": False})
        )
        assert stale.display is False


async def test_the_age_line_shows_the_answer_age() -> None:
    """A stamped answer gives 'answered 12 s ago' (the never-case is pinned by the empty-store test)."""
    store = Store(Settings())
    # Any answered poll stamps horde_last_ok_ts with the store's monotonic clock (apply's `now`).
    store.apply(HordeEvent(kind="modes", payload={"maintenance_mode": False}), now=100.0)
    app = build_app(store)
    with patch("basalt_worker.tui.panes.horde.time") as clock:
        clock.monotonic.return_value = 112.2
        async with app.run_test(size=(80, 24)) as pilot:
            pane = await open_horde(app, pilot)
            assert plain_text(pane.query_one("#horde-age", Static)) == "answered 12 s ago"


async def test_the_modes_follow_the_schema_names_and_ignore_aliases() -> None:
    """Unknown: the empty line. Known: the pills per schema switch, else the open line. An alias does not count."""
    bus = EventBus()
    store = Store(Settings())
    app = build_app(store, bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        maintenance = pane.query_one("#mode-maintenance", Pill)
        invite = pane.query_one("#mode-invite", Pill)
        open_line = pane.query_one("#modes-open", Static)
        empty_line = pane.query_one("#modes-empty", Static)
        assert empty_line.display is True and plain_text(empty_line) == "no answer yet"
        assert maintenance.display is False and invite.display is False and open_line.display is False
        await publish(
            bus, pilot, HordeEvent(kind="modes", payload={"maintenance_mode": True, "invite_only_mode": False})
        )
        assert maintenance.display is True and maintenance.has_class("level-warn")
        assert invite.display is False and open_line.display is False and empty_line.display is False
        await publish(
            bus, pilot, HordeEvent(kind="modes", payload={"maintenance_mode": False, "invite_only_mode": True})
        )
        assert invite.display is True and invite.has_class("level-info")
        assert maintenance.display is False
        await publish(
            bus, pilot, HordeEvent(kind="modes", payload={"maintenance_mode": False, "invite_only_mode": False})
        )
        assert open_line.display is True and plain_text(open_line) == "The horde is open."
        assert maintenance.display is False and invite.display is False
        await publish(bus, pilot, HordeEvent(kind="modes", payload={"maintenance": True}))  # not a schema key
        assert maintenance.display is False
        await publish(
            bus,
            pilot,
            HordeEvent(kind="modes", payload={"maintenance_mode": False, "invite_only_mode": False, "raid_mode": True}),
        )
        raid = pane.query_one("#mode-raid", Pill)
        assert raid.display is True and raid.has_class("level-warn")
        assert open_line.display is False


async def test_horde_wide_load_is_not_shown() -> None:
    """Queue size, worker counts and tokens per minute are the horde's load, not this worker's."""
    app = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        for widget_id in (
            "#performance-queued",
            "#performance-workers",
            "#performance-jobs",
            "#performance-threads",
            "#performance-tokens",
        ):
            assert list(pane.query(widget_id)) == []
        text = "\n".join(plain_text(child) for child in pane.query(Static))
        performance = demo_store().state.performance
        assert isinstance(performance, dict)
        for figure in ("4120", "321", "2400", "88000", "54000"):
            assert figure not in text, figure


async def test_the_news_shows_the_two_newest_entries() -> None:
    """The first two entries render as title plus first content line; a third is ignored."""
    bus = EventBus()
    store = Store(Settings())
    app = build_app(store, bus)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_horde(app, pilot)
        await publish(
            bus,
            pilot,
            HordeEvent(
                kind="news",
                payload=[
                    {"title": "first", "newspiece": "line one\nline two"},
                    {"title": "second", "newspiece": "second body"},
                    {"title": "third", "newspiece": "third body"},
                ],
            ),
        )
        news_one = pane.query_one("#news-1", Static)
        news_two = pane.query_one("#news-2", Static)
        assert news_one.display is True and plain_text(news_one) == "first\nline one"
        assert news_two.display is True and plain_text(news_two) == "second\nsecond body"
        await publish(bus, pilot, HordeEvent(kind="news", payload=[{"title": "only", "body": "legacy body"}]))
        assert plain_text(news_one) == "only\n—"  # ``body`` is not the schema's content field
        assert news_two.display is False


# --------------------------------------------------------------------------- #
# Layout and the screenshot
# --------------------------------------------------------------------------- #


async def test_the_layout_holds_at_both_sizes_with_the_demo_and_an_empty_store() -> None:
    """All three layout rules hold at 80×24 and at 200×60, populated and empty."""
    for store in (demo_store(), Store(Settings())):
        for size in ((80, 24), (200, 60)):
            app = build_app(store)
            async with app.run_test(size=size) as pilot:
                await open_horde(app, pilot)
                await settle(pilot, app)
                assert_layout(app)


async def test_one_screenshot_at_200x60_with_the_demo_store() -> None:
    """The populated pane at 200×60 lands in tests/artifacts/panes/horde.svg."""
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = build_app()
    async with app.run_test(size=(200, 60)) as pilot:
        await open_horde(app, pilot)
        await settle(pilot, app)
        written = app.save_screenshot(filename="horde.svg", path=str(ARTIFACTS))
        assert Path(written).is_file()
        assert Path(written).read_text(encoding="utf-8").lstrip().startswith("<")
