"""The exit guard: emergency maintenance for a process that is about to be killed.

When the terminal window is closed or the system shuts down there is no time to
drain jobs (plan D7, risk R-8); the best the bridge can do is tell the horde
synchronously, in about :data:`EMERGENCY_BUDGET_S` seconds, that the worker is
in maintenance — otherwise it keeps looking online for up to five minutes.

Everything here is synchronous and blocking on purpose: at signal time the async
runtime may already be gone, so this module never touches it. Best effort
throughout — :func:`emergency_maintenance` never raises, it reports its outcome
as one line instead.
"""

from __future__ import annotations

import contextlib
import signal
import sys
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from basalt_worker.constants import BRIDGE_AGENT, USER_AGENT

__all__ = [
    "EMERGENCY_BUDGET_S",
    "EXIT_MESSAGE",
    "console_exit_handler",
    "emergency_maintenance",
    "install_console_exit",
    "install_signal_exit",
    "signal_exit_handler",
]

#: The whole emergency (lookup + PUT) must fit inside this many seconds.
EMERGENCY_BUDGET_S = 3.0
#: The default maintenance message the horde shows for the worker.
EXIT_MESSAGE = "BasaltWorker was closed; restarting"

_API = "/api/v2"

# Windows console control events (wincon.h): CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT,
# CTRL_SHUTDOWN_EVENT — the ones that mean "this process is going away now".
_CONSOLE_EXIT_EVENTS = frozenset({2, 5, 6})

# The ctypes callback must stay referenced for as long as it is registered,
# otherwise the GC collects it and the process dies on the next console event.
_CONSOLE_HANDLER_REF: Any = None


def _headers(api_key: str) -> dict[str, str]:
    """The exact identity headers the horde client sends on every request."""
    return {
        "apikey": api_key,
        "Client-Agent": BRIDGE_AGENT,
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }


def _remaining_timeout(deadline: float) -> httpx.Timeout:
    """One timeout covering whatever is left of the emergency budget."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.TimeoutException("emergency budget exhausted")
    return httpx.Timeout(remaining)


def emergency_maintenance(
    horde_url: str,
    api_key: str | None,
    worker_name: str,
    message: str = EXIT_MESSAGE,
    *,
    timeout: float = EMERGENCY_BUDGET_S,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Tell the horde, synchronously and best effort, that this worker is in maintenance.

    A blocking :class:`httpx.Client` (never the async runtime): first ``GET
    /api/v2/workers/name/{worker_name}`` for the id, then ``PUT
    /api/v2/workers/{id}`` with ``{"maintenance": true, "maintenance_msg":
    message}``. The whole exchange shares one ``timeout`` budget.

    Args:
        horde_url: The horde's base URL; a trailing slash is not doubled.
        api_key: The owner's API key; without one there is nothing to send.
        worker_name: The worker's registered name.
        message: The maintenance message the horde shows.
        timeout: The total budget in seconds.
        transport: Optional httpx transport (tests inject a mock here).

    Returns:
        One line: ``"maintenance set"``, ``"no key"``, ``"no worker record"``,
        or ``"failed: <reason>"``. Never raises.
    """
    if not api_key:
        return "no key"
    base = horde_url.rstrip("/")
    deadline = time.monotonic() + timeout
    try:
        with httpx.Client(headers=_headers(api_key), timeout=timeout, transport=transport) as client:
            lookup = client.get(
                f"{base}{_API}/workers/name/{quote(worker_name, safe='')}", timeout=_remaining_timeout(deadline)
            )
            if lookup.status_code == 404:
                return "no worker record"
            if not 200 <= lookup.status_code < 300:
                return f"failed: lookup returned {lookup.status_code}"
            worker_id = _json_field(lookup, "id")
            if worker_id is None:
                return "no worker record"
            update = client.put(
                f"{base}{_API}/workers/{quote(str(worker_id), safe='')}",
                json={"maintenance": True, "maintenance_msg": message},
                timeout=_remaining_timeout(deadline),
            )
            if 200 <= update.status_code < 300:
                return "maintenance set"
            return f"failed: update returned {update.status_code}"
    except Exception as error:  # noqa: BLE001 - best effort: every failure becomes the returned line
        return f"failed: {error}"


def _json_field(response: httpx.Response, name: str) -> Any:
    """One field of the response's JSON object, or None when the body is not such an object."""
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload.get(name) if isinstance(payload, dict) else None


def signal_exit_handler(on_exit: Callable[[], None]) -> Callable[[int, Any], None]:
    """Build the handler :func:`signal.signal` wants: it calls ``on_exit()`` and never raises.

    Args:
        on_exit: The emergency callback, called with no arguments.

    Returns:
        The ``(signum, frame)`` callable to register.
    """

    def handler(signum: int, frame: Any) -> None:
        with contextlib.suppress(Exception):  # a signal handler must not raise into the interpreter
            on_exit()

    return handler


def install_signal_exit(on_exit: Callable[[], None]) -> bool:
    """Register ``on_exit`` for SIGTERM and SIGHUP (POSIX only).

    Args:
        on_exit: The emergency callback.

    Returns:
        True on POSIX (both signals registered), False on Windows where SIGHUP
        does not exist and nothing is registered.
    """
    if not hasattr(signal, "SIGHUP"):
        return False
    handler = signal_exit_handler(on_exit)
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGHUP, handler)
    return True


def console_exit_handler(on_emergency: Callable[[], None]) -> Callable[[int], bool]:
    """Build a Windows console control handler.

    The close, logoff and shutdown control events (2, 5, 6) call
    ``on_emergency()`` (never raising) and return True (handled); any other
    control type returns False untouched, leaving the default behaviour.

    Args:
        on_emergency: The emergency callback, called with no arguments.

    Returns:
        The ``(ctrl_type) -> bool`` callable to register.
    """

    def handler(ctrl_type: int) -> bool:
        if ctrl_type not in _CONSOLE_EXIT_EVENTS:
            return False
        with contextlib.suppress(Exception):  # a control handler must not raise into the OS callback
            on_emergency()
        return True

    return handler


def install_console_exit(on_emergency: Callable[[], None]) -> bool:
    """Register ``on_emergency`` with ``SetConsoleCtrlHandler`` (Windows only).

    The ctypes callback is kept alive in a module-level reference; collecting
    it would crash the process on the next console event.

    Args:
        on_emergency: The emergency callback.

    Returns:
        True when registered on Windows, False on other platforms (and if the
        registration call itself failed).
    """
    global _CONSOLE_HANDLER_REF
    if sys.platform != "win32":
        return False
    import ctypes
    import ctypes.wintypes

    handler_type = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.DWORD)
    handler = handler_type(console_exit_handler(on_emergency))
    kernel32 = ctypes.windll.kernel32
    kernel32.SetConsoleCtrlHandler.argtypes = (handler_type, ctypes.wintypes.BOOL)
    kernel32.SetConsoleCtrlHandler.restype = ctypes.wintypes.BOOL
    if not kernel32.SetConsoleCtrlHandler(handler, True):
        return False
    _CONSOLE_HANDLER_REF = handler  # keep the callback alive for the process lifetime
    return True
