"""Tests for the Jobs pane: the table, the filter, the detail, the privacy-gated prompt text.

Everything runs inside the real shell (``BridgeApp``) against the :class:`FakeSupervisor`
from ``tests.tui/test_app.py``. While ``state.privacy_show_prompts`` is off, the pane never
calls ``app.job_text`` (the fake records every ``job_payload`` call, and there must be none).
"""

from __future__ import annotations

from typing import Any

import pytest
from textual.widgets import Static

from basalt_worker.console import terminal_safe
from basalt_worker.engine.events import JobEvent
from basalt_worker.engine.jobs_types import Outcome
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.demo import demo_store
from basalt_worker.tui.messages import PaneOpen
from basalt_worker.tui.panes.jobs import JobsPane
from basalt_worker.tui.store import Store
from basalt_worker.tui.widgets import ClickableRow, HotZone
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, demo_settings, plain_text, settle


def build_app(supervisor: FakeSupervisor | None = None, store: Store | None = None) -> tuple[BridgeApp, FakeSupervisor]:
    """The real shell on the demo store with a fresh fake supervisor."""
    fake = supervisor if supervisor is not None else FakeSupervisor()
    app = BridgeApp(supervisor=fake, store=store if store is not None else demo_store())
    return app, fake


async def open_jobs(pilot, app: BridgeApp) -> JobsPane:
    """Open the Jobs pane through the shell and return its widget."""
    app.post_message(PaneOpen("jobs"))
    await pilot.pause()
    await pilot.pause()
    pane = app.current_pane_widget
    assert isinstance(pane, JobsPane)
    return pane


def row_ids(pane: JobsPane) -> list[str]:
    """The ids of the table rows currently shown, in display order (newest first).

    Rows for jobs the filter hides stay in the DOM but are not displayed; they do not count.
    """
    return [row.id for row in pane.query("#jobs-scroll ClickableRow") if row.display]


async def focus_by_tab(pilot, app: BridgeApp, widget_id: str, presses: int = 40) -> None:
    """Tab until ``widget_id`` holds the focus; fail when it never does."""
    for _ in range(presses):
        focused = app.focused
        if focused is not None and focused.id == widget_id:
            return
        await pilot.press("tab")
        await pilot.pause()
    raise AssertionError(f"tab never reached {widget_id}; focus is {app.focused!r}")


def running_store() -> Store:
    """The demo settings plus one running prompt job and one faulted one."""
    store = Store(demo_settings())
    store.apply(JobEvent(kind="started", job_id="job-live-1", job_kind="prompt", model="basalt-demo"))
    store.apply(JobEvent(kind="started", job_id="job-old-1", job_kind="chat", model="basalt-demo"))
    store.apply(
        JobEvent(
            kind="faulted",
            job_id="job-old-1",
            job_kind="chat",
            model="basalt-demo",
            detail="empty reply",
            outcome=Outcome(state="faulted", detail="empty reply", duration_s=2.5),
        )
    )
    return store


# --------------------------------------------------------------------------- #
# The table and JobSelect
# --------------------------------------------------------------------------- #


async def test_the_demo_rows_are_listed_newest_first_and_a_click_selects() -> None:
    """Four demo jobs, newest first; clicking one posts JobSelect and highlights only it."""
    app, _fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        assert row_ids(pane) == ["job-job-chat-3", "job-job-chat-2", "job-job-chat-1", "job-job-prompt-1"]
        row = pane.query_one("#job-job-chat-1", ClickableRow)
        await pilot.click("#job-job-chat-1")
        await pilot.pause()
        await pilot.pause()
        assert app._store.state.selected_job == "job-chat-1"
        selected = [r for r in pane.query("#jobs-scroll ClickableRow") if r.has_class("selected")]
        assert [r.id for r in selected] == ["job-job-chat-1"]
        assert row.has_class("selected")
        assert_layout(app)


async def test_job_select_works_from_the_keyboard_only() -> None:
    """Tab to a row and press enter: the same JobSelect as a click, no mouse involved."""
    app, _fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        await focus_by_tab(pilot, app, "job-job-chat-2")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()
        assert app._store.state.selected_job == "job-chat-2"
        assert pane.query_one("#job-job-chat-2", ClickableRow).has_class("selected")


async def test_a_selection_that_no_longer_passes_the_filter_keeps_the_detail() -> None:
    """Select the faulted job, filter to Finished: the row leaves the table, the detail stays."""
    app, _fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        await pilot.click("#job-job-chat-2")
        await pilot.pause()
        await pilot.click("#filter")
        await pilot.pause()  # All → Running: the faulted selection leaves the table, the running job stays
        assert "Filter: Running" in plain_text(pane.query_one("#filter", HotZone))
        assert row_ids(pane) == ["job-job-chat-3"]
        assert app._store.state.selected_job == "job-chat-2"
        assert "Job detail · job-chat-2" in plain_text(pane.query_one("#job-detail-title", Static))


# --------------------------------------------------------------------------- #
# The filter
# --------------------------------------------------------------------------- #


async def test_the_filter_cycles_through_its_four_labels_and_the_right_rows() -> None:
    """One click per step: All → Running → Finished → Faulted → All, rows and counts follow."""
    app, _fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        count = pane.query_one("#job-count", Static)
        assert plain_text(count) == "4 jobs · 1 running"

        await pilot.click("#filter")
        await pilot.pause()
        assert "Filter: Running" in plain_text(pane.query_one("#filter", HotZone))
        assert row_ids(pane) == ["job-job-chat-3"]
        assert plain_text(count) == "1 jobs · 1 running"

        await pilot.click("#filter")
        await pilot.pause()
        assert "Filter: Finished" in plain_text(pane.query_one("#filter", HotZone))
        assert row_ids(pane) == ["job-job-chat-1", "job-job-prompt-1"]
        assert plain_text(count) == "2 jobs · 0 running"

        await pilot.click("#filter")
        await pilot.pause()
        assert "Filter: Faulted" in plain_text(pane.query_one("#filter", HotZone))
        assert row_ids(pane) == ["job-job-chat-2"]
        assert plain_text(count) == "1 jobs · 0 running"

        await pilot.click("#filter")
        await pilot.pause()
        assert "Filter: All" in plain_text(pane.query_one("#filter", HotZone))
        assert row_ids(pane) == ["job-job-chat-3", "job-job-chat-2", "job-job-chat-1", "job-job-prompt-1"]
        assert plain_text(count) == "4 jobs · 1 running"


async def test_the_running_filter_shows_a_running_job_and_counts_it() -> None:
    """A store with a running job: the Running filter keeps it and the count says 1 running."""
    app, _fake = build_app(store=running_store())
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        assert plain_text(pane.query_one("#job-count", Static)) == "2 jobs · 1 running"
        await pilot.click("#filter")
        await pilot.pause()
        assert row_ids(pane) == ["job-job-live-1"]
        assert plain_text(pane.query_one("#job-count", Static)) == "1 jobs · 1 running"
        row = pane.query_one("#job-job-live-1", ClickableRow)
        text = plain_text(row)
        assert "running" in text  # the duration cell
        assert "prompt" in text and "basalt-demo" in text


# --------------------------------------------------------------------------- #
# Empty store and the empty sentence
# --------------------------------------------------------------------------- #


async def test_an_empty_store_shows_the_three_empty_facts() -> None:
    """No jobs: the empty sentence, the detail invitation, and the zero count."""
    app, _fake = build_app(store=Store(demo_settings()))
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        assert plain_text(pane.query_one("#jobs-empty", Static)) == "No jobs yet. First pop registers this worker."
        assert plain_text(pane.query_one("#job-detail-empty", Static)) == "Select a job to see its details."
        assert plain_text(pane.query_one("#job-count", Static)) == "0 jobs · 0 running"
        assert row_ids(pane) == []
        assert_layout(app)


# --------------------------------------------------------------------------- #
# The privacy toggle and the one door to a job's text
# --------------------------------------------------------------------------- #


async def test_privacy_click_flips_the_flag_and_shows_then_hides_the_section() -> None:
    """One click posts the toggle and displays the prompt section; another hides it."""
    app, fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        title = pane.query_one("#job-text-title", Static)
        assert title.display is False  # hidden by default

        await pilot.click("#privacy")
        await settle(pilot, app)
        assert app._store.state.privacy_show_prompts is True
        assert fake.named("set_show_prompts") == [{"on": True}]
        assert "Prompt text: on" in plain_text(pane.query_one("#privacy", HotZone))
        assert title.display is True
        assert pane.query_one("#job-text", Static).display is True
        assert plain_text(pane.query_one("#job-text", Static)) == "Select a job."

        await pilot.click("#privacy")
        await settle(pilot, app)
        assert app._store.state.privacy_show_prompts is False
        assert fake.named("set_show_prompts")[-1] == {"on": False}
        assert title.display is False
        assert pane.query_one("#job-text", Static).display is False
        assert plain_text(pane.query_one("#job-text", Static)) == ""  # hidden text is forgotten, not just covered


async def test_the_prompt_text_comes_through_the_one_door_while_shown() -> None:
    """With prompts shown and a job selected, #job-text shows the fake's payload for it."""
    app, fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        fake.shown = True
        fake.payloads["job-chat-1"] = {
            "kind": "chat",
            "messages": [
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": "Hello there."},
            ],
        }
        await pilot.click("#privacy")
        await settle(pilot, app)
        await pilot.click("#job-job-chat-1")
        await settle(pilot, app)
        text = plain_text(pane.query_one("#job-text", Static))
        assert "system: You are helpful." in text
        assert "user: Hello there." in text
        assert [payload["job_id"] for payload in fake.named("job_payload")] == ["job-chat-1"]


async def test_an_unkept_job_shows_the_nothing_kept_sentence() -> None:
    """Privacy on, selection made, runtime keeps an empty payload: the honest sentence shows."""
    app, fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        fake.shown = True
        fake.payloads["job-prompt-1"] = {}
        await pilot.click("#privacy")
        await settle(pilot, app)
        await pilot.click("#job-job-prompt-1")
        await settle(pilot, app)
        assert plain_text(pane.query_one("#job-text", Static)) == ("No prompt text was kept for this job.")


async def test_a_prompt_job_shows_its_prompt_and_a_new_selection_refetches() -> None:
    """A prompt payload renders as its prompt; selecting another job asks the door only for it."""
    app, fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        fake.shown = True
        fake.payloads["job-prompt-1"] = {"kind": "prompt", "prompt": "Write a haiku about terminals."}
        fake.payloads["job-chat-2"] = {"kind": "prompt", "prompt": "second prompt"}
        await pilot.click("#privacy")
        await settle(pilot, app)
        await pilot.click("#job-job-prompt-1")
        await settle(pilot, app)
        assert plain_text(pane.query_one("#job-text", Static)) == "Write a haiku about terminals."
        await pilot.click("#job-job-chat-2")
        await settle(pilot, app)
        assert plain_text(pane.query_one("#job-text", Static)) == "second prompt"
        assert [payload["job_id"] for payload in fake.named("job_payload")] == [
            "job-prompt-1",
            "job-chat-2",
        ]


async def test_while_hidden_nothing_is_fetched_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Privacy off: selecting jobs must not even knock on the door, let alone ask the runtime.

    The spy sits in front of ``app.job_text`` — the one door — so a pane that fetches while
    hidden fails here, whatever the shell's own guard does.
    """
    app, fake = build_app()
    knocks: list[str] = []
    real_job_text = app.job_text

    async def spy(job_id: str) -> dict[str, Any] | None:
        knocks.append(job_id)
        return await real_job_text(job_id)

    monkeypatch.setattr(app, "job_text", spy)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        await pilot.click("#job-job-chat-1")
        await settle(pilot, app)
        await pilot.click("#job-job-chat-2")
        await settle(pilot, app)
        assert app._store.state.privacy_show_prompts is False
        assert knocks == []
        assert fake.named("job_payload") == []
        assert pane.query_one("#job-text", Static).display is False


async def test_toggling_off_then_on_refetches_through_the_door() -> None:
    """Off clears the pane's memory of what it fetched; on again asks the door anew."""
    app, fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        fake.shown = True
        fake.payloads["job-chat-1"] = {"kind": "chat", "messages": [{"role": "user", "content": "hi"}]}
        await pilot.click("#privacy")
        await settle(pilot, app)
        await pilot.click("#job-job-chat-1")
        await settle(pilot, app)
        assert len(fake.named("job_payload")) == 1
        await pilot.click("#privacy")
        await settle(pilot, app)
        await pilot.click("#privacy")
        await settle(pilot, app)
        assert plain_text(pane.query_one("#job-text", Static)).startswith("user: hi")
        assert len(fake.named("job_payload")) == 2  # asked again, never cached


#: The prompts the display must survive: markup brackets, the characters a terminal obeys,
#: a lone surrogate, emoji the console encoding may not carry, and lengths at the cap.
NASTY_PROMPTS = (
    "plain prompt",
    "[bold red]markup[/] everywhere",
    "[System] note [INST] x [/INST] [TODO]",
    "a\x1b[2Jb\x00c\td\ne\x1b]0;t\x07f",
    "\ud800 lone surrogate",
    "\U0001f600 emoji \U0001f1e6\U0001f1f3 flag",
    "x" * 16384,
    "word " * 3999 + "word",
)


async def test_nasty_prompts_render_without_taking_the_shell_down() -> None:
    """The reported crash, reproduced end to end: with prompt text on, browse prompts the
    markup parser, the renderer and the console encoding could each choke on. The shell
    survives every one; what it shows is the payload minus what a terminal would obey."""
    app, fake = build_app()
    async with app.run_test(size=(100, 30)) as pilot:
        pane = await open_jobs(pilot, app)
        fake.shown = True
        await pilot.click("#privacy")
        await settle(pilot, app)
        job_ids = [row.job_id for row in app._store.state.jobs]
        assert len(job_ids) >= 4, "the demo ring must hold enough jobs to keep rotating"
        for index, text in enumerate(NASTY_PROMPTS):
            job_id = job_ids[index % len(job_ids)]  # rotate: every click moves the selection
            fake.payloads[job_id] = {"kind": "prompt", "prompt": text}
            await pilot.click(f"#job-{job_id}")
            await settle(pilot, app)
            assert app._exception is None, f"the shell died on {text[:24]!r}"
            shown = plain_text(pane.query_one("#job-text", Static))
            assert "\x1b" not in shown and "\x00" not in shown  # nothing for a terminal to obey
            assert shown == terminal_safe(text), f"the shown text lost or gained something: {text[:24]!r}"


# --------------------------------------------------------------------------- #
# The detail block
# --------------------------------------------------------------------------- #


async def test_the_detail_block_shows_the_outcome_facts_of_a_finished_demo_job() -> None:
    """job-chat-1 carries a full outcome: finish, usage, dropped, progress and prep all render."""
    app, _fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        await pilot.click("#job-job-chat-1")
        await pilot.pause()
        await pilot.pause()
        detail = {
            line_id: plain_text(pane.query_one(f"#{line_id}", Static))
            for line_id in (
                "detail-id",
                "detail-kind",
                "detail-model",
                "detail-state",
                "detail-duration",
                "detail-reward",
                "detail-fault",
                "detail-finish",
                "detail-usage",
                "detail-dropped",
                "detail-progress",
                "detail-prep",
            )
        }
        assert detail["detail-id"] == "id job-chat-1"
        assert detail["detail-kind"] == "kind chat"
        assert detail["detail-model"] == "model basalt-demo"
        assert detail["detail-state"] == "state submitted"
        assert detail["detail-duration"] == "duration 38.4s"
        assert detail["detail-reward"] == "reward 25.0"
        assert detail["detail-fault"] == "fault —"
        # The chat runner records the finish reason in submit_body and the token counts in usage.
        assert detail["detail-finish"] == "finish stop"
        assert detail["detail-usage"] == "tokens prompt 612 · completion 256"
        assert detail["detail-dropped"] == "dropped none"
        assert detail["detail-progress"] == "progress posts 19"
        assert detail["detail-prep"] == "prep —"
        assert plain_text(pane.query_one("#detail-age", Static)).startswith("started")
        title = pane.query_one("#job-detail-title", Static)
        rows = [r for r in pane.query("#jobs-scroll ClickableRow") if r.display]
        assert rows
        assert all(row.region.right <= title.region.x for row in rows), (
            [row.region for row in rows],
            title.region,
        )
        assert_layout(app)


async def test_a_finished_prompt_job_reads_the_finish_reason_from_its_usage() -> None:
    """The prompt runner keeps the finish reason in usage; the pane finds it there."""
    store = Store(demo_settings())
    store.apply(JobEvent(kind="started", job_id="job-raw-1", job_kind="prompt", model="basalt-demo"))
    store.apply(
        JobEvent(
            kind="submitted",
            job_id="job-raw-1",
            job_kind="prompt",
            model="basalt-demo",
            kudos=3.5,
            outcome=Outcome(
                state="submitted",
                reward=3.5,
                detail="submitted job-raw-1 (kudos 3.5)",
                usage={"finish_reason": "stop"},
                dropped=["mirostat"],
                prep={
                    "action": "adapted",
                    "source": "Alpaca",
                    "thinking": "unrestricted",
                    "budget_from": "worker default",
                },
                duration_s=9.0,
                progress_posts=0,
            ),
        )
    )
    app, _fake = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        await pilot.click("#job-job-raw-1")
        await pilot.pause()
        await pilot.pause()
        assert plain_text(pane.query_one("#detail-finish", Static)) == "finish stop"
        assert plain_text(pane.query_one("#detail-usage", Static)) == "tokens —"
        assert plain_text(pane.query_one("#detail-dropped", Static)) == "dropped mirostat"
        assert plain_text(pane.query_one("#detail-prep", Static)) == (
            "prep adapted from Alpaca · thinking unrestricted (worker default)"
        )


async def test_a_job_without_an_outcome_shows_dashes_for_the_unknown_facts() -> None:
    """A submitted job with kudos but no outcome: the reward is known, every runner fact is a dash."""
    store = Store(demo_settings())
    store.apply(JobEvent(kind="started", job_id="job-bare-1", job_kind="prompt", model="basalt-demo"))
    store.apply(JobEvent(kind="submitted", job_id="job-bare-1", job_kind="prompt", model="basalt-demo", kudos=12.5))
    app, _fake = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        await pilot.click("#job-job-bare-1")
        await pilot.pause()
        await pilot.pause()
        assert plain_text(pane.query_one("#detail-reward", Static)) == "reward 12.5"
        assert plain_text(pane.query_one("#detail-finish", Static)) == "finish —"
        assert plain_text(pane.query_one("#detail-usage", Static)) == "tokens —"
        assert plain_text(pane.query_one("#detail-dropped", Static)) == "dropped —"
        assert plain_text(pane.query_one("#detail-progress", Static)) == "progress posts —"
        assert plain_text(pane.query_one("#detail-prep", Static)) == "prep —"
        assert plain_text(pane.query_one("#detail-duration", Static)) == "duration —"
        assert plain_text(pane.query_one("#detail-fault", Static)) == "fault —"


async def test_a_faulted_job_shows_its_reason_in_the_table_and_the_detail() -> None:
    """The fault reason is the last cell of the row and the fault fact of the detail."""
    app, _fake = build_app()
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        assert "generation_error" in plain_text(pane.query_one("#job-job-chat-2", ClickableRow))
        await pilot.click("#job-job-chat-2")
        await pilot.pause()
        await pilot.pause()
        assert plain_text(pane.query_one("#detail-fault", Static)) == "fault generation_error"
        assert plain_text(pane.query_one("#detail-state", Static)) == "state faulted"
        assert plain_text(pane.query_one("#detail-duration", Static)) == "duration 1.0s"


async def test_a_job_id_with_unsafe_characters_is_sanitised_in_the_dom_id_only() -> None:
    """A job id like 'job/x:1' still lists, selects and details — under a sanitised DOM id."""
    store = Store(demo_settings())
    weird = "job/x:1"
    store.apply(JobEvent(kind="started", job_id=weird, job_kind="prompt", model="basalt-demo"))
    store.apply(JobEvent(kind="submitted", job_id=weird, job_kind="prompt", model="basalt-demo", kudos=1.0))
    app, _fake = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        assert row_ids(pane) == ["job-job_x_1"]
        await pilot.click("#job-job_x_1")
        await pilot.pause()
        await pilot.pause()
        assert app._store.state.selected_job == weird
        assert "Job detail · job/x:1" in plain_text(pane.query_one("#job-detail-title", Static))


# --------------------------------------------------------------------------- #
# Escaping
# --------------------------------------------------------------------------- #


async def test_markup_in_a_model_name_renders_literally() -> None:
    """A model name carrying [b] must show the brackets, never turn bold."""
    store = Store(demo_settings())
    store.apply(JobEvent(kind="started", job_id="job-markup-1", job_kind="prompt", model="mo[b]del-13b"))
    app, _fake = build_app(store=store)
    async with app.run_test(size=(80, 24)) as pilot:
        pane = await open_jobs(pilot, app)
        assert "mo[b]del-13b" in plain_text(pane.query_one("#job-job-markup-1", ClickableRow))
        await pilot.click("#job-job-markup-1")
        await pilot.pause()
        await pilot.pause()
        assert plain_text(pane.query_one("#detail-model", Static)) == "model mo[b]del-13b"


# --------------------------------------------------------------------------- #
# Layout at both sizes
# --------------------------------------------------------------------------- #


async def test_layout_at_the_two_sizes_with_the_demo_and_the_empty_store() -> None:
    """Every interactive widget is reachable and visible at 80×24 and 200×60, populated or empty."""
    for store in (demo_store(), Store(demo_settings())):
        for size in ((80, 24), (200, 60)):
            app, _fake = build_app(store=store)
            async with app.run_test(size=size) as pilot:
                await open_jobs(pilot, app)
                assert_layout(app)
