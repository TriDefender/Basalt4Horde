"""Managed engine process: launch plan, subprocess spawn and the graceful stop ladder.

The bridge can own the Basalt server process (managed mode, plan §3.3): this module builds
the command line from settings (G7 — binary, config, URL, interpreter and work dir are all
arguments), spawns it with merged stdout/stderr piped into a line queue, and stops it
politely and safely — graceful group signal first, then terminate, then kill, then a wait
for the server port to stop accepting so a follow-up start never fights a lingering
listener (G12). Binary discovery follows plan §1.3: explicit setting → ``PATH`` → None.

Secrets (G2): the API key is never part of a ``LaunchPlan``; ``EngineManager.start``
writes it to ``work_dir/KEY_FILE_NAME`` (mode 0o600 where the OS honours it) only for the
lifetime of the engine and deletes it again on stop or on spawn failure.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

KEY_FILE_NAME = "basalt-api-key"

WINDOWS = sys.platform == "win32"

#: Basalt's default listen port (plan §1.3); the ``--port`` flag is only added when the URL differs.
DEFAULT_PORT = 8080
#: Seconds between "is the port closed yet?" polls while stopping.
PORT_POLL_INTERVAL = 0.25
#: Total budget for the port-closed poll.
PORT_POLL_BUDGET = 10.0
#: Seconds granted between terminate and kill, and after kill.
ESCALATION_WAIT = 3.0
#: Engine output lines kept for the UI when nothing drains them; the oldest line makes room for the newest.
LOG_BUFFER_LINES = 5000


class ProcessError(Exception):
    """A managed-engine lifecycle failure: already running, or the spawner failed."""


@dataclass(frozen=True)
class LaunchPlan:
    """Everything needed to spawn the engine, minus secrets: argv, working dir, extra env.

    When the engine runs with an API key, ``argv`` carries ``--api-key-file
    <work_dir/KEY_FILE_NAME>`` while the key itself is handed to :meth:`EngineManager.start`
    and written to that file only while the engine runs — the plan (and therefore its repr
    and any log line showing it) never contains the key.
    """

    argv: list[str]
    cwd: Path | None = None
    env: dict[str, str] = field(default_factory=dict)


class ProcessHandle(Protocol):
    """The child-process seam (D13): the real subprocess and test doubles both fit this shape."""

    pid: int
    lines: asyncio.Queue[str]

    def is_running(self) -> bool: ...

    def graceful(self) -> None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self, timeout: float | None = None) -> int | None: ...


#: A spawner turns a plan into a handle; async is the norm (the real one must await the loop).
Spawner = Callable[[LaunchPlan], ProcessHandle | Awaitable[ProcessHandle]]


def find_binary(setting: str | None) -> Path | None:
    """Resolve the Basalt binary: an explicit setting (must be an existing file) else ``PATH``.

    A setting that does not point at an existing file yields None (the caller shows
    instructions); otherwise ``basalt.exe`` on Windows / ``basalt`` elsewhere is looked up
    on ``PATH``. Returns None when nothing is found — never raises.
    """
    if setting:
        candidate = Path(setting).expanduser()
        return candidate.absolute() if candidate.is_file() else None
    name = "basalt.exe" if WINDOWS else "basalt"
    found = shutil.which(name)
    return Path(found) if found is not None else None


def url_port(url: str) -> int:
    """The explicit port in ``url``, or 80 when absent; ``urlsplit`` raises for junk ports."""
    return urlsplit(url).port or 80


def build_launch_plan(
    *,
    binary: Path,
    config: Path,
    url: str,
    python: str | None = None,
    api_key: bool = False,
    work_dir: Path,
) -> LaunchPlan:
    """The managed-mode ``basalt serve`` command line plus the child env overrides.

    Flags mirror Basalt's own CLI: ``--python`` only when given, ``--port`` only when the
    URL's port differs from Basalt's default, and ``--api-key-file`` pointing inside
    ``work_dir`` — the key value itself never appears in the plan (G2). ``--more-samplers
    on`` is always present: the horde sends those samplers, and the engine's flag is
    ``on``/``off`` (``true`` is rejected and the process would not start). The env merges
    over ``os.environ`` at spawn time.
    """
    argv = [str(binary), "serve", "--config", str(config)]
    if python:
        argv += ["--python", python]
    port = url_port(url)
    if port != DEFAULT_PORT:
        argv += ["--port", str(port)]
    argv += ["--more-samplers", "on"]
    if api_key:
        argv += ["--api-key-file", str(work_dir / KEY_FILE_NAME)]
    return LaunchPlan(argv=argv, env={"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})


async def _pump_lines(proc: asyncio.subprocess.Process, lines: asyncio.Queue[str]) -> None:
    """Feed the child's merged output into ``lines``, one newline-stripped line per entry.

    The queue is bounded: a full buffer drops its oldest line, so an engine that talks for
    days costs a fixed amount of memory. Cancellation propagates; a dying pipe merely ends
    the pump — log capture is best effort and must never crash the manager.
    """
    if proc.stdout is None:
        return
    with suppress(Exception):
        async for raw in proc.stdout:
            if lines.full():
                with suppress(asyncio.QueueEmpty):
                    lines.get_nowait()
            lines.put_nowait(raw.decode("utf-8", "replace").rstrip("\r\n"))


class SubprocessHandle:
    """:class:`ProcessHandle` over ``asyncio.create_subprocess_exec``.

    A pump task moves the child's merged stdout/stderr into ``lines``; ``graceful`` sends
    ``CTRL_BREAK_EVENT`` on Windows and ``SIGTERM`` to the process group elsewhere. Basalt
    handles SIGTERM (a clean stop) but installs no Ctrl-Break handler: on Windows this step
    ends the launcher at once, and the launcher's kill-on-close job takes the server and the
    engine with it — quick and orphan-free, though not a clean shutdown.
    """

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self.lines: asyncio.Queue[str] = asyncio.Queue(maxsize=LOG_BUFFER_LINES)
        self._pump = asyncio.create_task(_pump_lines(proc, self.lines))

    @property
    def pid(self) -> int:
        """The child's OS process id."""
        return self._proc.pid

    def is_running(self) -> bool:
        """True until the child has exited."""
        return self._proc.returncode is None

    def graceful(self) -> None:
        """Ask the whole child group to shut down nicely."""
        if WINDOWS:
            self._proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)

    def terminate(self) -> None:
        """Ask the child process to terminate (SIGTERM on POSIX, TerminateProcess on Windows)."""
        self._proc.terminate()

    def kill(self) -> None:
        """Kill the child process without a chance to clean up."""
        self._proc.kill()

    async def wait(self, timeout: float | None = None) -> int | None:
        """The exit code, or None when ``timeout`` elapsed first; the pump is drained best effort."""
        try:
            code = await asyncio.wait_for(self._proc.wait(), timeout)
        except TimeoutError:
            return None
        with suppress(TimeoutError):
            await asyncio.wait({self._pump}, timeout=0.5)
        return code


async def spawn_subprocess(plan: LaunchPlan) -> ProcessHandle:
    """Spawn ``plan.argv`` as an asyncio subprocess with DEVNULL stdin and merged piped output.

    Windows: the child gets ``CREATE_NEW_PROCESS_GROUP`` so a graceful stop can send
    ``CTRL_BREAK_EVENT``; POSIX: ``start_new_session`` so ``SIGTERM`` can hit the whole
    group. ``plan.env`` is merged over ``os.environ``; ``plan.cwd`` sets the working dir.
    """
    platform_flags: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
    )
    proc = await asyncio.create_subprocess_exec(
        *plan.argv,
        cwd=plan.cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, **plan.env},
        **platform_flags,
    )
    return SubprocessHandle(proc)


async def _port_open(host: str, port: int) -> bool:
    """The default reachability probe: an async TCP connect to ``host:port`` within one poll interval.

    It never blocks the event loop, so the interface stays responsive while an engine stops.
    """
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), PORT_POLL_INTERVAL)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


async def _settled(value: bool | Awaitable[bool]) -> bool:
    """Await ``value`` when the injected probe is async; pass a plain bool through."""
    result = await value if inspect.isawaitable(value) else value
    return bool(result)


class EngineManager:
    """Owns one managed engine child: spawn (with an ephemeral key file) and the stop ladder."""

    def __init__(
        self,
        *,
        plan: LaunchPlan,
        work_dir: Path,
        spawn: Spawner = spawn_subprocess,
        port_open: Callable[[str, int], bool | Awaitable[bool]] | None = None,
        graceful_timeout: float = 20.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._plan = plan
        self._work_dir = work_dir
        self._spawn = spawn
        self._port_open = port_open if port_open is not None else _port_open
        self._graceful_timeout = graceful_timeout
        self._sleep = sleep
        self._handle: ProcessHandle | None = None
        self._started_at: float | None = None
        self._key_path: Path | None = None

    @property
    def running(self) -> bool:
        """True while a live child is tracked."""
        return self._handle is not None and self._handle.is_running()

    @property
    def pid(self) -> int | None:
        """The tracked child's pid, or None when nothing runs."""
        return self._handle.pid if self._handle is not None else None

    @property
    def started_at(self) -> float | None:
        """``time.monotonic`` of the last successful start; None before a start and after a stop."""
        return self._started_at

    async def start(self, *, api_key: str | None = None) -> ProcessHandle:
        """Spawn the engine; with ``api_key``, write it to ``work_dir/KEY_FILE_NAME`` first.

        The key file is UTF-8, newline-free, mode 0o600 where the OS honours it, and is
        deleted on stop (a stale file from a crashed predecessor is removed here too, so
        the key never outlives the engine — G2). Raises :class:`ProcessError` when an
        engine is already running or when the spawner fails (the fresh key file is then
        removed again).
        """
        if self.running:
            raise ProcessError("engine already running")
        self._work_dir.mkdir(parents=True, exist_ok=True)
        key_path = self._work_dir / KEY_FILE_NAME
        key_path.unlink(missing_ok=True)
        if api_key is not None:
            self._write_key(key_path, api_key)
            self._key_path = key_path
        try:
            spawned = self._spawn(self._plan)
            if inspect.isawaitable(spawned):
                spawned = await spawned
        except Exception as exc:
            key_path.unlink(missing_ok=True)  # no spawn, no key lifetime
            raise ProcessError(f"spawner failed: {type(exc).__name__}") from exc
        self._handle = spawned
        self._started_at = time.monotonic()
        return spawned

    async def stop(self) -> None:
        """Stop the engine gracefully and clean up; idempotent, never raises for a dead child.

        Ladder (G12): graceful group signal, wait up to ``graceful_timeout``; still alive →
        terminate, wait 3 s; still alive → kill, wait 3 s. Then poll until the server port
        stops accepting (at most 10 s at 0.25 s intervals) so a follow-up start never fights
        a lingering listener. Finally the key file is deleted and the handle forgotten.
        """
        handle = self._handle
        if handle is None:
            return
        if handle.is_running():
            self._signal(handle, "graceful")
            if await handle.wait(self._graceful_timeout) is None:
                self._signal(handle, "terminate")
                if await handle.wait(ESCALATION_WAIT) is None:
                    self._signal(handle, "kill")
                    await handle.wait(ESCALATION_WAIT)
        host, port = self._target()
        for _ in range(int(PORT_POLL_BUDGET / PORT_POLL_INTERVAL)):
            if not await _settled(self._port_open(host, port)):
                break
            await self._sleep(PORT_POLL_INTERVAL)
        if self._key_path is not None:
            self._key_path.unlink(missing_ok=True)
            self._key_path = None
        self._handle = None
        self._started_at = None

    async def restart(self, *, api_key: str | None = None) -> ProcessHandle:
        """Stop whatever runs, then start fresh (with a new key file when ``api_key`` is given)."""
        await self.stop()
        return await self.start(api_key=api_key)

    @staticmethod
    def _write_key(path: Path, api_key: str) -> None:
        """Write the key UTF-8 without a trailing newline; the file is mode 0o600 from its creation where honoured."""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, api_key.encode("utf-8"))
        finally:
            os.close(fd)
        with suppress(OSError):
            os.chmod(path, 0o600)  # a file that already existed keeps its old mode otherwise

    @staticmethod
    def _signal(handle: ProcessHandle, method: str) -> None:
        """Invoke a handle signal method, swallowing already-gone / unsupported-OS errors."""
        with suppress(OSError):
            getattr(handle, method)()

    def _target(self) -> tuple[str, int]:
        """Where the managed server listens: localhost, the plan's ``--port`` value (default 8080)."""
        port = DEFAULT_PORT
        argv = self._plan.argv
        for index, item in enumerate(argv):
            if item == "--port" and index + 1 < len(argv):
                with suppress(ValueError):
                    port = int(argv[index + 1])
                break
        return "127.0.0.1", port
