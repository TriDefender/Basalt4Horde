"""Optional checks against a real Basalt binary running ``--mock-engine`` (no GPU, no model).

Skipped unless ``BASALT_BIN`` names a basalt executable; ``BASALT_PYTHON`` optionally names the
interpreter its launcher should use (without it the launcher's own default applies). Nothing here
contacts the horde (G8): the engine is started on a spare loopback port and stopped by the test.

The mock engine cannot be combined with ``--config``, so these tests hand-build the launch plan
instead of going through the supervisor's config launch. They pin what the unit tests cannot: the
shape of the real ``/health``, version, models and status answers, both stream paths through the
real server, the control routes' real answers (``/sleep`` is 501 on a mock engine), and that the
stop ladder — the normal one and a forced one — leaves no process, port or key file behind on
this platform. Basalt puts every child in a kill-on-close job, which is what makes that true.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from basalt_worker.adapters.basalt_client import BasaltClient, BasaltError
from basalt_worker.adapters.basalt_process import (
    KEY_FILE_NAME,
    EngineManager,
    LaunchPlan,
    ProcessHandle,
    spawn_subprocess,
)
from basalt_worker.adapters.engine_facts import gather_facts
from basalt_worker.config.settings import EngineSettings, Settings
from basalt_worker.engine.bus import EventBus
from basalt_worker.engine.engine_supervisor import EngineSupervisor
from basalt_worker.engine.events import EngineEvent
from basalt_worker.engine.ports import EngineError

BIN = os.environ.get("BASALT_BIN")
PYTHON = os.environ.get("BASALT_PYTHON")

pytestmark = pytest.mark.skipif(not BIN, reason="set BASALT_BIN to a basalt executable to run the real-engine checks")

FAKE_KEY = "fake-real-engine-key-0000"
STARTUP_TIMEOUT_S = 120.0


def free_port() -> int:
    """A loopback port nothing listens on right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def mock_plan(port: int, work_dir: Path) -> LaunchPlan:
    """``basalt serve --mock-engine`` on ``port`` with its key file inside ``work_dir``."""
    argv = [
        str(BIN),
        "serve",
        "--mock-engine",
        "--port",
        str(port),
        "--more-samplers",
        "on",
        "--api-key-file",
        str(work_dir / KEY_FILE_NAME),
    ]
    if PYTHON:
        argv += ["--python", PYTHON]
    return LaunchPlan(argv=argv, env={"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})


def process_table() -> dict[int, int]:
    """pid → parent pid for every process; ``{}`` when this platform offers no reader."""
    if sys.platform == "win32":
        command = [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | ForEach-Object { $_.ProcessId.ToString() + '|' + $_.ParentProcessId }",
        ]
    else:
        command = ["ps", "-axo", "pid=,ppid="]
    try:
        finished = subprocess.run(
            command, capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace"
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, int] = {}
    for line in finished.stdout.splitlines():
        parts = line.replace("|", " ").split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = int(parts[1])
    return table


def descendants(pid: int, table: dict[int, int]) -> set[int]:
    """``pid`` and everything below it in the process tree."""
    tree = {pid}
    while True:
        grown = tree | {child for child, parent in table.items() if parent in tree}
        if grown == tree:
            return tree
        tree = grown


def port_open(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


async def wait_healthy(url: str) -> None:
    """Wait until ``/health`` answers 200, or fail with the engine's last words."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    last = "no answer"
    async with httpx.AsyncClient(base_url=url, timeout=5) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get("/health")
                last = f"{response.status_code} {response.text[:200]}"
                if response.status_code == 200:
                    return
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.25)
    raise AssertionError(f"the engine did not become healthy within {STARTUP_TIMEOUT_S} s; last answer: {last}")


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[tuple[EngineManager, ProcessHandle, str]]:
    """A running real engine on a spare port: ``(manager, handle, url)``; always stopped afterwards."""
    port = free_port()
    manager = EngineManager(plan=mock_plan(port, tmp_path), work_dir=tmp_path, graceful_timeout=5.0)
    handle = await manager.start(api_key=FAKE_KEY)
    try:
        await wait_healthy(f"http://127.0.0.1:{port}")
        yield manager, handle, f"http://127.0.0.1:{port}"
    finally:
        await manager.stop()


async def test_the_real_engine_reports_itself_streams_and_takes_its_control_routes(
    engine: tuple[EngineManager, ProcessHandle, str],
) -> None:
    _manager, _handle, url = engine
    async with BasaltClient(url, api_key=FAKE_KEY) as basalt:
        facts, state, probe = await gather_facts(basalt)
        assert state == "ready"  # the classifier reads the real /health, /api/extra/version, /v1/models, /v1/status
        assert probe is None  # the mock model is text-only: there is nothing to probe
        assert facts.is_basalt and facts.reachable and facts.loaded
        assert facts.version and "basalt" in facts.version
        assert facts.model_id and facts.n_ctx and isinstance(facts.concurrency, int) and facts.concurrency >= 1
        assert facts.external_sleep is False

        chat = await basalt.chat_stream(
            {
                "model": facts.model_id,
                "messages": [{"role": "user", "content": "Reply with one word."}],
                "max_tokens": 16,
            }
        )
        assert chat.error is None and chat.status == 200 and chat.chunks
        raw = await basalt.raw_stream({"prompt": "Hello", "max_length": 16})
        assert raw.error is None and raw.status == 200 and raw.pieces and raw.text

        assert isinstance(await basalt.wake(), dict)  # idempotent on an awake engine
        with pytest.raises(BasaltError) as refused:
            await basalt.sleep()  # a mock engine has nothing to put to sleep
        assert (refused.value.status, refused.value.kind) == (501, "http")

    async with BasaltClient(url, api_key="not-the-engines-key") as stranger:
        with pytest.raises(BasaltError) as rejected:
            await stranger.status()
        assert rejected.value.status == 401


async def test_an_attached_supervisor_follows_the_real_engine(
    engine: tuple[EngineManager, ProcessHandle, str],
) -> None:
    _manager, _handle, url = engine
    bus = EventBus()
    events: list[Any] = []
    bus.subscribe(events.append)
    settings = Settings(engine=EngineSettings(mode="attached", url=url))
    async with BasaltClient(url, api_key=FAKE_KEY) as basalt:
        supervisor = EngineSupervisor(settings=settings, bus=bus, basalt=basalt, interval_s=0.2)
        loop = asyncio.create_task(supervisor.run())
        try:
            for _ in range(300):
                if supervisor.state == "ready":
                    break
                await asyncio.sleep(0.1)
            assert supervisor.state == "ready" and supervisor.facts.is_basalt
            with pytest.raises(EngineError, match="not supported by this engine"):
                await supervisor.action("sleep")  # the engine's real 501, in the user's words
            assert await supervisor.action("wake") == {"status": "awake"}
        finally:
            await supervisor.stop()
            await asyncio.wait_for(loop, 10)
        await bus.wait_idle()
    assert any(isinstance(event, EngineEvent) and event.state == "ready" for event in events)


async def test_stopping_the_real_engine_leaves_no_process_port_or_key_file(tmp_path: Path) -> None:
    port = free_port()
    manager = EngineManager(plan=mock_plan(port, tmp_path), work_dir=tmp_path, graceful_timeout=5.0)
    handle = await manager.start(api_key=FAKE_KEY)
    await wait_healthy(f"http://127.0.0.1:{port}")
    table = process_table()
    tree = descendants(handle.pid, table)
    if table:
        assert len(tree) >= 2  # the launcher and at least its server child
    assert (tmp_path / KEY_FILE_NAME).read_text(encoding="utf-8") == FAKE_KEY  # private to the engine's lifetime

    await manager.stop()
    await asyncio.sleep(0.5)

    after = process_table()
    assert sorted(pid for pid in tree if pid in after) == []  # nothing of the tree survived
    assert not (tmp_path / KEY_FILE_NAME).exists()
    assert port_open(port) is False


async def test_a_forced_stop_of_the_launcher_takes_the_whole_tree_down(tmp_path: Path) -> None:
    async def spawn_without_graceful(plan: LaunchPlan) -> ProcessHandle:
        handle = await spawn_subprocess(plan)
        handle.graceful = lambda: None  # the worst case: the polite step is unavailable
        return handle

    port = free_port()
    manager = EngineManager(
        plan=mock_plan(port, tmp_path), work_dir=tmp_path, spawn=spawn_without_graceful, graceful_timeout=1.0
    )
    handle = await manager.start(api_key=FAKE_KEY)
    await wait_healthy(f"http://127.0.0.1:{port}")
    tree = descendants(handle.pid, process_table())

    await manager.stop()  # waits out the graceful timeout, then terminates the launcher
    await asyncio.sleep(0.5)

    after = process_table()
    assert sorted(pid for pid in tree if pid in after) == []
    assert port_open(port) is False
    assert not (tmp_path / KEY_FILE_NAME).exists()
