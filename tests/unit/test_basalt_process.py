"""Behaviour tests for ``adapters/basalt_process``: plan building, spawning, start/stop ladder.

One test spawns a real throw-away ``python -c`` child (no network, killed via the stop
ladder); everything else runs against an in-process ``FakeHandle`` so the escalation
ladder, port polling and key-file lifetime are deterministic. The default port probe is
exercised against a loopback listener; the engine-output buffer and the key file's mode
(POSIX only) are checked directly.
"""

from __future__ import annotations

import asyncio
import inspect
import socket
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from basalt_worker.adapters.basalt_process import (
    KEY_FILE_NAME,
    LOG_BUFFER_LINES,
    EngineManager,
    LaunchPlan,
    ProcessError,
    _port_open,
    _pump_lines,
    build_launch_plan,
    find_binary,
    url_port,
)

FAKE_KEY = "fake-basalt-key-0000"
SLEEPER = "import time; print('line', flush=True); time.sleep(30)"


class FakeHandle:
    """ProcessHandle double: records signals, dies on one chosen action, wait emulates timeouts.

    ``exit_on`` names the signal that ends the fake ("graceful" | "terminate" | "kill");
    signals before that leave it alive, so ``wait`` reports None (a timeout) and the
    manager escalates exactly like it would against a stubborn real child.
    """

    def __init__(self, exit_on: str | None = None) -> None:
        self.pid = 424242
        self.lines: asyncio.Queue[str] = asyncio.Queue()
        self.actions: list[str] = []
        self.waits: list[float | None] = []
        self.alive = True
        self.exit_code: int | None = None
        self.exit_on = exit_on

    def is_running(self) -> bool:
        return self.alive

    def _act(self, name: str) -> None:
        self.actions.append(name)
        if self.alive and name == self.exit_on:
            self.alive = False
            self.exit_code = 0

    def graceful(self) -> None:
        self._act("graceful")

    def terminate(self) -> None:
        self._act("terminate")

    def kill(self) -> None:
        self._act("kill")

    async def wait(self, timeout: float | None = None) -> int | None:
        self.waits.append(timeout)
        return self.exit_code if not self.alive else None


def spawner_for(handles: list[FakeHandle], exit_on: str | None) -> Any:
    """A sync spawner handing out one recorded FakeHandle per call (proves the sync spawner shape)."""

    def spawn(plan: LaunchPlan) -> FakeHandle:
        handle = FakeHandle(exit_on=exit_on)
        handles.append(handle)
        return handle

    return spawn


def sleeper_plan(tmp_path: Path) -> LaunchPlan:
    """A plan for the real throw-away child: prints one line, then sleeps."""
    return LaunchPlan(argv=[sys.executable, "-c", SLEEPER], env={"PYTHONUNBUFFERED": "1"})


def dummy_plan(tmp_path: Path, *, port: int | None = None) -> LaunchPlan:
    """A never-executed plan (fake spawners ignore argv), optionally carrying a ``--port`` flag."""
    argv = [str(tmp_path / "basalt.exe"), "serve", "--config", str(tmp_path / "cfg.json")]
    if port is not None:
        argv += ["--port", str(port)]
    return LaunchPlan(argv=argv)


# --- find_binary ------------------------------------------------------


def test_find_binary_explicit_existing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    binary = tmp_path / "local basalt"
    binary.write_bytes(b"")
    assert find_binary(str(binary)) == binary
    assert find_binary(binary.name) == binary


def test_find_binary_explicit_missing_is_none(tmp_path: Path) -> None:
    assert find_binary(str(tmp_path / "no-such-basalt.exe")) is None


def test_find_binary_explicit_directory_is_none(tmp_path: Path) -> None:
    assert find_binary(str(tmp_path)) is None  # only files count as binaries


def test_find_binary_path_lookup_finds_discovered_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    name = "basalt.exe" if sys.platform == "win32" else "basalt"
    found = tmp_path / name
    found.write_bytes(b"")
    found.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert find_binary(None) == found


def test_find_binary_path_lookup_misses_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    assert find_binary(None) is None


# --- url_port -----------------------------------------------------------


def test_url_port_reads_the_explicit_port() -> None:
    assert url_port("http://127.0.0.1:9001/v1") == 9001
    assert url_port("http://127.0.0.1:8080") == 8080


def test_url_port_defaults_to_80_when_absent_or_zero() -> None:
    assert url_port("http://127.0.0.1") == 80
    assert url_port("http://127.0.0.1:0") == 80


@pytest.mark.parametrize("url", ["http://h:70000", "http://h:-1", "http://h:abc"])
def test_url_port_rejects_junk_ports(url: str) -> None:
    with pytest.raises(ValueError):
        url_port(url)


# --- build_launch_plan --------------------------------------------------


def test_build_launch_plan_minimal_argv_and_env(tmp_path: Path) -> None:
    binary, config, work = tmp_path / "basalt.exe", tmp_path / "cfg.json", tmp_path / "run"
    plan = build_launch_plan(binary=binary, config=config, url="http://127.0.0.1:8080", work_dir=work)
    assert plan.argv == [str(binary), "serve", "--config", str(config), "--more-samplers", "on"]
    assert plan.cwd is None
    assert plan.env == {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}


def test_build_launch_plan_custom_port_python_and_api_key_file(tmp_path: Path) -> None:
    binary, config, work = tmp_path / "basalt.exe", tmp_path / "cfg.json", tmp_path / "run"
    plan = build_launch_plan(
        binary=binary,
        config=config,
        url="http://127.0.0.1:9001",
        python="py",
        work_dir=work,
        api_key=True,
    )
    assert plan.argv == [
        str(binary),
        "serve",
        "--config",
        str(config),
        "--python",
        "py",
        "--port",
        "9001",
        "--more-samplers",
        "on",
        "--api-key-file",
        str(work / KEY_FILE_NAME),
    ]


def test_build_launch_plan_always_asks_for_more_samplers(tmp_path: Path) -> None:
    """The horde sends these samplers, so a launch cannot omit the flag (the engine's word is on, not true)."""
    plan = build_launch_plan(
        binary=tmp_path / "b",
        config=tmp_path / "c",
        url="http://127.0.0.1:8080",
        work_dir=tmp_path,
    )
    assert plan.argv[plan.argv.index("--more-samplers") + 1] == "on"


def test_build_launch_plan_default_port_omits_the_flag(tmp_path: Path) -> None:
    plan = build_launch_plan(
        binary=tmp_path / "b", config=tmp_path / "c", url="http://127.0.0.1:8080", work_dir=tmp_path
    )
    assert "--port" not in plan.argv


def test_launch_plan_repr_never_contains_the_key(tmp_path: Path) -> None:
    plan = build_launch_plan(
        binary=tmp_path / "b",
        config=tmp_path / "c",
        url="http://127.0.0.1:8080",
        work_dir=tmp_path,
        api_key=True,
    )
    assert not any(FAKE_KEY in arg for arg in plan.argv)  # the key never enters the plan at all
    assert FAKE_KEY not in repr(plan)


# --- the real subprocess through EngineManager --------------------------


async def test_start_spawn_real_child_reads_line_and_stop_stops_it(tmp_path: Path) -> None:
    manager = EngineManager(
        plan=sleeper_plan(tmp_path),
        work_dir=tmp_path,
        port_open=lambda host, port: False,
        graceful_timeout=1.0,
    )
    assert manager.started_at is None
    handle = await manager.start()
    assert manager.running is True
    assert manager.pid == handle.pid
    assert manager.started_at is not None
    line = await asyncio.wait_for(handle.lines.get(), 10)
    assert line == "line"
    assert handle.lines.maxsize == LOG_BUFFER_LINES  # the real handle's buffer is bounded too
    await manager.stop()
    assert manager.running is False
    assert manager.pid is None
    assert manager.started_at is None


async def test_async_spawner_is_awaited(tmp_path: Path) -> None:
    handle = FakeHandle(exit_on="graceful")

    async def spawn(plan: LaunchPlan) -> FakeHandle:
        return handle

    manager = EngineManager(
        plan=dummy_plan(tmp_path), work_dir=tmp_path, spawn=spawn, port_open=lambda host, port: False
    )
    assert await manager.start() is handle


# --- key file lifetime --------------------------------------------------


async def test_start_writes_key_file_and_stop_removes_it(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    work_dir = tmp_path / "run"
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=work_dir,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: False,
        graceful_timeout=5.0,
    )
    handle = await manager.start(api_key=FAKE_KEY)
    key_file = work_dir / KEY_FILE_NAME
    assert key_file.read_text(encoding="utf-8") == FAKE_KEY  # content is exactly the key, no newline
    await manager.stop()
    assert not key_file.exists()
    assert handle.actions == ["graceful"]  # graceful sufficed: no terminate, no kill
    assert handle.waits == [5.0]
    assert manager.running is False


async def test_start_twice_raises_process_error_and_spawns_once(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: False,
        graceful_timeout=5.0,
    )
    await manager.start()
    with pytest.raises(ProcessError, match="already running"):
        await manager.start()
    assert len(handles) == 1


async def test_spawner_failure_raises_process_error_and_removes_the_key(tmp_path: Path) -> None:
    def boom(plan: LaunchPlan) -> FakeHandle:
        raise RuntimeError("no such binary")

    manager = EngineManager(
        plan=dummy_plan(tmp_path), work_dir=tmp_path, spawn=boom, port_open=lambda host, port: False
    )
    with pytest.raises(ProcessError, match="spawner failed"):
        await manager.start(api_key=FAKE_KEY)
    assert not (tmp_path / KEY_FILE_NAME).exists()


# --- the stop ladder ------------------------------------------------------


async def test_stop_escalates_from_graceful_to_terminate_to_kill(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "kill"),
        port_open=lambda host, port: False,
        graceful_timeout=7.0,
    )
    await manager.start()
    await manager.stop()
    handle = handles[0]
    assert handle.actions == ["graceful", "terminate", "kill"]
    assert handle.waits == [7.0, 3.0, 3.0]


async def test_stop_escalates_to_terminate_but_not_kill_when_terminate_works(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "terminate"),
        port_open=lambda host, port: False,
        graceful_timeout=7.0,
    )
    await manager.start()
    await manager.stop()
    handle = handles[0]
    assert handle.actions == ["graceful", "terminate"]
    assert handle.waits == [7.0, 3.0]


async def test_stop_on_already_dead_child_signals_nothing_and_cleans_up(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: False,
        graceful_timeout=5.0,
    )
    await manager.start(api_key=FAKE_KEY)
    handle = handles[0]
    handle.alive = False  # the child died on its own between start and stop
    await manager.stop()  # must not raise
    assert handle.actions == []  # no signals were sent to a corpse
    assert not (tmp_path / KEY_FILE_NAME).exists()
    assert manager.running is False


async def test_stop_polls_until_the_port_closes(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    checks: list[tuple[str, int]] = []
    sleeps: list[float] = []
    results = [True, True, False]  # port stays open twice, then closes

    def port_open(host: str, port: int) -> bool:
        checks.append((host, port))
        return results.pop(0)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    manager = EngineManager(
        plan=dummy_plan(tmp_path, port=9001),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=port_open,
        graceful_timeout=5.0,
        sleep=sleep,
    )
    await manager.start()
    await manager.stop()
    assert checks == [("127.0.0.1", 9001)] * 3
    assert sleeps == [0.25, 0.25]  # one wait between each still-open poll, none after closure


async def test_stop_polls_the_default_port_when_the_plan_has_no_port_flag(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    checks: list[tuple[str, int]] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: checks.append((host, port)) or False,
        graceful_timeout=5.0,
    )
    await manager.start()
    await manager.stop()
    assert checks == [("127.0.0.1", 8080)]


async def test_stop_without_start_is_a_noop(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: False,
    )
    await manager.stop()  # must not raise, must not spawn
    assert handles == []


async def test_stop_is_idempotent_after_a_previous_stop(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: False,
        graceful_timeout=5.0,
    )
    await manager.start()
    await manager.stop()
    await manager.stop()  # second stop: handle forgotten, nothing to do, must not raise
    assert handles[0].actions.count("graceful") == 1


async def test_restart_stops_the_old_child_and_starts_fresh(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    manager = EngineManager(
        plan=dummy_plan(tmp_path),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=lambda host, port: False,
        graceful_timeout=5.0,
    )
    first = await manager.start(api_key=FAKE_KEY)
    second = await manager.restart(api_key=FAKE_KEY)
    assert first is not second
    assert first.actions == ["graceful"]  # the old child went through the stop ladder
    assert manager.pid == second.pid
    assert manager.running is True
    assert len(handles) == 2
    assert (Path(tmp_path) / KEY_FILE_NAME).exists()  # rewritten for the new child's lifetime
    await manager.stop()
    assert not (tmp_path / KEY_FILE_NAME).exists()


# --- the port probe, the output buffer and the key file's mode ------------------------


async def test_stop_awaits_an_async_port_probe(tmp_path: Path) -> None:
    handles: list[FakeHandle] = []
    checks: list[tuple[str, int]] = []

    async def port_open(host: str, port: int) -> bool:
        checks.append((host, port))
        await asyncio.sleep(0)
        return False

    manager = EngineManager(
        plan=dummy_plan(tmp_path, port=9002),
        work_dir=tmp_path,
        spawn=spawner_for(handles, "graceful"),
        port_open=port_open,
        graceful_timeout=5.0,
    )
    await manager.start()
    await manager.stop()
    assert checks == [("127.0.0.1", 9002)]


async def test_default_port_probe_is_a_coroutine_and_sees_a_listener() -> None:
    assert inspect.iscoroutinefunction(_port_open)  # it shares the event loop the interface runs on
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        assert await _port_open("127.0.0.1", port) is False
        server.listen(1)
        assert await _port_open("127.0.0.1", port) is True
    finally:
        server.close()


async def test_engine_output_buffer_keeps_the_newest_lines() -> None:
    total = LOG_BUFFER_LINES + 3

    async def stream() -> AsyncIterator[bytes]:
        for number in range(total):
            yield f"line {number}\n".encode()

    class FakeProcess:
        stdout = stream()

    lines: asyncio.Queue[str] = asyncio.Queue(maxsize=LOG_BUFFER_LINES)
    await _pump_lines(FakeProcess(), lines)  # type: ignore[arg-type]
    assert lines.qsize() == LOG_BUFFER_LINES  # bounded: a talkative engine costs a fixed amount of memory
    assert [lines.get_nowait() for _ in range(2)] == ["line 3", "line 4"]  # the oldest lines made room
    newest = [lines.get_nowait() for _ in range(LOG_BUFFER_LINES - 2)][-1]
    assert newest == f"line {total - 1}"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes are not honoured on Windows")
def test_key_file_is_created_private(tmp_path: Path) -> None:
    key_file = tmp_path / KEY_FILE_NAME
    EngineManager._write_key(key_file, FAKE_KEY)
    assert key_file.read_text(encoding="utf-8") == FAKE_KEY
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
