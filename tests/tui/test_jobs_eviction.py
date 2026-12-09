"""Prompt text is available only while the selected job remains in the visible job ring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Static

from basalt_worker.tui.panes.jobs import JobsPane
from basalt_worker.tui.store import Store
from tests.tui.layout import assert_layout
from tests.tui.test_app import FakeSupervisor, demo_settings, plain_text
from tests.tui.test_jobs_pane import build_app, open_jobs, settle

ARTIFACTS = Path(__file__).resolve().parents[1] / "artifacts" / "W4C" / "verification"


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_evicted_selected_job_does_not_fetch_or_show_its_prompt(size: tuple[int, int]) -> None:
    """A stale selected id has no visible detail or prompt section and never reaches the payload door."""
    store = Store(demo_settings())
    store.select_job("evicted-id")
    store.toggle_privacy(True)
    fake = FakeSupervisor()
    fake.shown = True
    fake.payloads["evicted-id"] = {"kind": "prompt", "prompt": "stale private text"}
    app, _ = build_app(fake, store)

    async with app.run_test(size=size) as pilot:
        pane = await open_jobs(pilot, app)
        prompt = pane.query_one("#job-text", Static)

        assert pane.query_one("#job-text-title", Static).display is False
        assert prompt.display is False
        assert plain_text(prompt) == ""
        assert fake.named("job_payload") == []
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(filename=f"stale-{size[0]}x{size[1]}.svg", path=str(ARTIFACTS))


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_eviction_while_prompt_fetch_is_pending_discards_result(size: tuple[int, int]) -> None:
    """A pending prompt result is discarded and cleared when its selected row leaves the ring."""
    app, fake = build_app()
    requested = asyncio.Event()
    release = asyncio.Event()

    async def delayed_job_text(job_id: str) -> dict[str, Any] | None:
        requested.set()
        await release.wait()
        return {"kind": "prompt", "prompt": f"private text for {job_id}"}

    app.job_text = delayed_job_text
    store = app._store
    store.toggle_privacy(True)
    fake.shown = True

    async with app.run_test(size=size) as pilot:
        pane: JobsPane = await open_jobs(pilot, app)
        await pilot.click("#job-job-chat-1")
        await requested.wait()

        store.state.jobs.clear()
        app._refresh_ui()
        assert pane.query_one("#job-text-title", Static).display is False
        prompt = pane.query_one("#job-text", Static)
        assert prompt.display is False
        assert plain_text(prompt) == ""
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(filename=f"evicted-pending-{size[0]}x{size[1]}.svg", path=str(ARTIFACTS))

        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert prompt.display is False
        assert plain_text(prompt) == ""


@pytest.mark.parametrize("size", [(80, 24), (200, 60)])
async def test_opt_out_while_prompt_fetch_is_pending_discards_result(size: tuple[int, int]) -> None:
    """Turning privacy off while loading clears the view and prevents a late prompt write."""
    app, _fake = build_app()
    requested = asyncio.Event()
    release = asyncio.Event()

    async def delayed_job_text(job_id: str) -> dict[str, Any] | None:
        requested.set()
        await release.wait()
        return {"kind": "prompt", "prompt": f"private text for {job_id}"}

    app.job_text = delayed_job_text
    app._store.toggle_privacy(True)

    async with app.run_test(size=size) as pilot:
        pane = await open_jobs(pilot, app)
        await pilot.click("#job-job-chat-1")
        await requested.wait()
        await pilot.click("#privacy")
        await settle(pilot, app)

        prompt = pane.query_one("#job-text", Static)
        assert pane.query_one("#job-text-title", Static).display is False
        assert prompt.display is False
        assert plain_text(prompt) == ""
        assert_layout(app)
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        app.save_screenshot(filename=f"optout-pending-{size[0]}x{size[1]}.svg", path=str(ARTIFACTS))

        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert prompt.display is False
        assert plain_text(prompt) == ""
