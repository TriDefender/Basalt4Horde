"""The ``serve`` entry point: whole sessions through the real composition, headless.

``cli.serve()`` is what the built program runs. Each test here starts from a configuration
directory in ``tmp_path`` (settings and secrets with obviously fake keys, G2 and G6), builds
the runtime through the real :func:`basalt_worker.runtime.build_runtime` on the two contract
fakes (no network, G8), and runs the interface headless instead of on the terminal. The exit
guards are replaced by recorders — their own behaviour is pinned in
``tests/tui/test_exit_guard.py``; what is pinned here is that ``serve`` hands them the
session's URL, key and worker name, and that the exit path they trigger really ends the app.

No assertion ever looks for prompt text in a log — the tests assert its absence (G11).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from textual.visual import visualize
from textual.widgets import Static

from basalt_worker import cli
from basalt_worker import runtime as runtime_module
from basalt_worker.config import instance_lock, paths
from basalt_worker.config.paths import CONFIG_DIR_ENV, LOG_DIR_ENV
from basalt_worker.config.settings import EngineSettings, Settings, WorkerSettings
from basalt_worker.config.store import Secrets, save_secrets, save_settings
from basalt_worker.tui import exit_guard
from basalt_worker.tui.app import BridgeApp
from basalt_worker.tui.modals import Confirm
from tests.contract.fake_basalt import FakeBasalt, RawScript
from tests.contract.fake_horde import FakeHorde
from tests.integration.test_end_to_end import (
    ENGINE_URL,
    KEY,
    NAME,
    POLL_PATH,
    PROMPT_TEXT,
    ready_engine,
    wait_until,
)

ENGINE_KEY = "fake-engine-key-0000"
LOG_NAME = "basalt-worker.log"


def session_settings() -> Settings:
    """Settings with an attached engine on the fake's URL, under the fixed worker name."""
    return Settings(worker=WorkerSettings(name=NAME), engine=EngineSettings(mode="attached", url=ENGINE_URL))


class Harness:
    """Everything ``serve()`` is given instead of the real world."""

    def __init__(self) -> None:
        self.horde = FakeHorde(api_key=KEY)
        self.basalt: FakeBasalt = ready_engine()
        self.guards: dict[str, Callable[..., Any]] = {}
        self.emergency_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.app: BridgeApp | None = None
        self.pilot: Any = None
        self.held_lock: instance_lock.InstanceLock | None = None

    def install(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, lock_held: bool = False) -> None:
        """Point the config at ``tmp_path`` and replace the world behind ``serve()``."""
        monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "config"))
        monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path / "logs"))
        save_settings(session_settings())
        save_secrets(Secrets(horde_api_key=KEY, basalt_api_key=ENGINE_KEY))

        real_build = runtime_module.build_runtime
        horde, basalt = self.horde, self.basalt

        def build(settings: Settings, **kwargs: Any) -> Any:
            kwargs["horde_transport"] = horde.transport
            kwargs["basalt_transport"] = basalt.transport
            kwargs["lock_path"] = tmp_path / "lock"
            kwargs["engine_interval_s"] = 0.02
            return real_build(
                settings,
                **kwargs,
            )

        monkeypatch.setattr(runtime_module, "build_runtime", build)

        def record_signal(on_exit: Callable[[], None]) -> bool:
            self.guards["signal"] = on_exit
            return True

        def record_console(on_emergency: Callable[[], None]) -> bool:
            self.guards["console"] = on_emergency
            return True

        def record_emergency(*args: Any, **kwargs: Any) -> Any:
            self.emergency_calls.append((args, kwargs))

        monkeypatch.setattr(exit_guard, "install_signal_exit", record_signal)
        monkeypatch.setattr(exit_guard, "install_console_exit", record_console)
        monkeypatch.setattr(exit_guard, "emergency_maintenance", record_emergency)

        async def run_async_headless(app: BridgeApp, **_kwargs: Any) -> Any:
            """Run the app on the test pilot until it exits; a fatal error is re-raised."""
            async with app.run_test(size=(80, 24)) as pilot:
                self.app, self.pilot = app, pilot
                await pilot.pause()
                while app.return_code is None:  # exit() sets it; the loop below then winds down
                    await asyncio.sleep(0.02)

        monkeypatch.setattr(BridgeApp, "run_async", run_async_headless)
        if lock_held:
            self.held_lock = instance_lock.acquire(tmp_path / "lock")
            assert self.held_lock is not None


async def start(harness: Harness) -> asyncio.Task[int]:
    """Run ``serve()`` as a task and wait until its app is up."""
    task = asyncio.create_task(cli.serve())
    for _ in range(750):
        if task.done():
            task.result()  # surface the startup exception instead of disguising it as an interface timeout
        if harness.app is not None:
            return task
        await asyncio.sleep(0.02)
    raise AssertionError("serve() never showed the interface")


def plain(widget: Any) -> str:
    """The widget's rendered plain text (styles stripped)."""
    return visualize(widget, widget.render()).plain


def pop_attempts(horde: FakeHorde) -> list[tuple[str, str, str | None]]:
    """Every pop request the fake saw."""
    return [call for call in horde.calls if call[1] == POLL_PATH]


@pytest.fixture
def no_horde_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key from the environment: the files alone decide (G2)."""
    for name in ("HORDE_API_KEY", "BASALT_API_KEY"):
        monkeypatch.delenv(name, raising=False)


async def test_serve_runs_a_session_and_quits_through_the_interface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_horde_env: None
) -> None:
    """Online, a job done, the log on disk without the prompt; quit asks, exits, and reports 0."""
    harness = Harness()
    harness.horde.jobs.append(
        {"id": "job-1", "model": "test-model", "payload": {"prompt": PROMPT_TEXT, "max_length": 16}}
    )
    harness.basalt.raw_script.append(RawScript(pieces=["Brontide", " mosaic"], finish_reason="stop"))
    harness.install(tmp_path, monkeypatch)
    record = harness.horde.add_worker(NAME)
    task = await start(harness)
    app, pilot = harness.app, harness.pilot
    try:
        await wait_until(lambda: app._store.state.worker_state == "online", message="the worker never came online")
        await wait_until(
            lambda: any(job.job_id == "job-1" and job.state == "submitted" for job in app._store.state.jobs),
            message="the job never reached the interface as submitted",
        )
        assert plain(app.query_one("#worker-pill", Static)) == "online"
        assert plain(app.query_one("#engine-pill", Static)) == "ready"

        await pilot.press("q")  # the interface's own quit flow: a confirm, then the exit
        await pilot.pause()
        assert isinstance(app.screen, Confirm)
        await pilot.press("enter")  # the confirm button holds the focus
        code = await asyncio.wait_for(task, 30)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert code == 0
    assert record["maintenance_mode"] is True, "the exit told the horde the worker is in maintenance"

    log_path = tmp_path / "logs" / LOG_NAME
    text = log_path.read_text(encoding="utf-8")
    assert "online" in text
    assert PROMPT_TEXT not in text, "prompt text leaked into the log file (G11)"
    assert KEY not in text and ENGINE_KEY not in text, "an API key leaked into the log file (G2)"
    moved = log_path.with_suffix(".moved")
    os.replace(log_path, moved)  # the sink was closed: the file is no longer held open

    assert set(harness.guards) == {"signal", "console"}, "both exit guards were asked for"
    harness.guards["console"]()
    assert len(harness.emergency_calls) == 1
    args, kwargs = harness.emergency_calls[0]
    assert args == (session_settings().horde.url, KEY, NAME)
    assert kwargs == {"timeout": 3.0}


async def test_serve_as_a_second_instance_is_read_only_and_exits_from_the_signal_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_horde_env: None
) -> None:
    """With the lock held by another instance: the alert, no worker, no pop — and a clean exit."""
    harness = Harness()
    harness.horde.add_worker(NAME)
    harness.install(tmp_path, monkeypatch, lock_held=True)
    task = await start(harness)
    app = harness.app
    try:
        await wait_until(
            lambda: any(alert.key == "instance-lock" for alert in app._store.state.alerts),
            message="the read-only session never showed its alert",
        )
        await asyncio.sleep(1.3)  # longer than the pop interval's settings minimum
        assert app._store.state.worker_state != "online"
        assert pop_attempts(harness.horde) == [], "a read-only instance must never pop"
        harness.guards["signal"]()  # what a SIGTERM would do
        code = await asyncio.wait_for(task, 20)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert code == 0
    assert pop_attempts(harness.horde) == []


async def test_serve_without_a_key_opens_on_settings_and_never_calls_the_horde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_horde_env: None
) -> None:
    """A first run: no key anywhere — the interface opens on Settings, the worker is unconfigured, the horde hears nothing."""
    harness = Harness()
    harness.install(tmp_path, monkeypatch)
    save_secrets(Secrets(horde_api_key=None, basalt_api_key=ENGINE_KEY))  # no key in the file either
    task = await start(harness)
    app = harness.app
    try:
        assert app.current_pane == "settings"
        await asyncio.sleep(1.3)  # longer than the pop interval's settings minimum
        assert app._store.state.worker_state == "unconfigured"
        assert harness.horde.calls == []
        assert harness.guards["signal"] is not None
        harness.guards["signal"]()
        code = await asyncio.wait_for(task, 20)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert code == 0
    assert harness.horde.calls == []


async def test_serve_refuses_a_broken_settings_file_before_anything_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A settings file that does not parse: the reason on stderr, exit code 2, no interface."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "config"))
    settings_path = paths.settings_path(tmp_path / "config")
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text("this is = not = toml [[", encoding="utf-8")

    def explode(**_kwargs: Any) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError("the runtime must not be built")

    monkeypatch.setattr(runtime_module, "build_runtime", explode)
    assert await cli.serve() == 2
    assert "cannot load settings" in capsys.readouterr().err
