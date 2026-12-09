"""Single-instance lock per config directory (plan D16).

Two workers polling under the same name would corrupt horde-side statistics, so the lock
file records the owning PID and a second instance can detect a live owner — or replace a
file left behind by a crashed process.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from typing import Any

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 0x103
_ERROR_ACCESS_DENIED = 5


class InstanceLock:
    """The handle returned by :func:`acquire`; holds the lock file path and our PID."""

    def __init__(self, path: Path, pid: int) -> None:
        """Store the lock file path and the PID the file was created with."""
        self.path = path
        self.pid = pid
        self._released = False

    def release(self) -> None:
        """Remove the lock file when it still holds our PID; safe to call any number of times."""
        if self._released:
            return
        self._released = True
        try:
            content = self.path.read_text(encoding="ascii").strip()
        except OSError:
            return
        if content == str(self.pid):
            self.path.unlink(missing_ok=True)

    def __enter__(self) -> InstanceLock:
        """Enter the ``with`` block; the lock stays held until the block exits."""
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        """Release the lock when the ``with`` block exits."""
        self.release()


def pid_alive(pid: int) -> bool:
    """Return True when some process on this machine is running with ``pid``.

    Windows: ``OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`` plus the exit code, because
    an exited process keeps its PID reserved while any handle is open. POSIX: ``kill(pid, 0)``.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # the process exists but belongs to another user
    return True


def acquire(path: Path) -> InstanceLock | None:
    """Create ``path`` exclusively and write our PID into it.

    The lock lives in the config directory, which is created on demand. Returns None while a
    live process holds the lock (or the directory cannot be made). A lock file left by a dead
    process is removed once and the creation is retried a single time; a second failure means
    another process won the race, so None is returned.
    """
    pid = os.getpid()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    try:
        return _create(path, pid)
    except FileExistsError:
        holder = _read_pid(path)
        if holder is not None and pid_alive(holder):
            return None
    try:
        path.unlink()
    except OSError:
        return None
    try:
        return _create(path, pid)
    except FileExistsError:
        return None


def _create(path: Path, pid: int) -> InstanceLock:
    """Create ``path`` with ``O_CREAT | O_EXCL`` and write ``pid``; raise FileExistsError if taken."""
    handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(handle, "w", encoding="ascii") as file:
        file.write(str(pid))
    return InstanceLock(path=path, pid=pid)


def _read_pid(path: Path) -> int | None:
    """Read the PID stored in ``path``; a missing or corrupt file reads as stale (None)."""
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _pid_alive_windows(pid: int) -> bool:
    """Windows PID liveness via ``OpenProcess`` and ``GetExitCodeProcess``."""
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.GetLastError.restype = ctypes.c_uint32
    process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return kernel32.GetLastError() == _ERROR_ACCESS_DENIED  # protected process → it exists
    try:
        exit_code = ctypes.c_uint32(0)
        if not kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)):
            return True  # opened but unqueryable: assume alive rather than steal the lock
        return exit_code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(process)
