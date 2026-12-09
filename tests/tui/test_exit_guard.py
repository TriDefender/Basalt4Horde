"""Tests for the exit guard: emergency maintenance and the two exit-handler installers.

The blocking :class:`httpx.Client` is driven through a sync
:class:`httpx.MockTransport`; a recording handler captures every request the
guard makes.
"""

from __future__ import annotations

import inspect
import json
import signal
import sys

import httpx
import pytest

from basalt_worker.constants import BRIDGE_AGENT, USER_AGENT
from basalt_worker.tui.exit_guard import (
    EMERGENCY_BUDGET_S,
    EXIT_MESSAGE,
    console_exit_handler,
    emergency_maintenance,
    install_console_exit,
    install_signal_exit,
    signal_exit_handler,
)

FAKE_KEY = "000000-deadbeef0000000000000000000000000000000000000000000000000000"  # obviously fake (G2)


class Recorder:
    """A sync MockTransport handler that records requests and plays back canned answers."""

    def __init__(
        self,
        *,
        lookup_status: int = 200,
        lookup_body: dict | None = None,
        update_status: int = 200,
        transport_error: Exception | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict | None] = []
        self.lookup_status = lookup_status
        self.lookup_body = {"id": "worker-1"} if lookup_body is None else lookup_body
        self.update_status = update_status
        self.transport_error = transport_error

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.transport_error is not None:
            raise self.transport_error
        body: dict | None = None
        if request.content:
            body = json.loads(request.content)
        self.requests.append(request)
        self.bodies.append(body)
        if "workers/name/" in request.url.path:
            return httpx.Response(self.lookup_status, json=self.lookup_body)
        return httpx.Response(self.update_status, json={})


def test_happy_path_gets_the_id_then_puts_maintenance() -> None:
    """The guard looks the worker up by name and PUTs the exact maintenance body and headers."""
    recorder = Recorder()
    transport = httpx.MockTransport(recorder)
    result = emergency_maintenance("https://aihorde.net", FAKE_KEY, "north-ridge", transport=transport)
    assert result == "maintenance set"
    assert [request.method for request in recorder.requests] == ["GET", "PUT"]
    lookup, update = recorder.requests
    assert lookup.url.path == "/api/v2/workers/name/north-ridge"
    assert update.url.path == "/api/v2/workers/worker-1"
    assert recorder.bodies[1] == {"maintenance": True, "maintenance_msg": EXIT_MESSAGE}
    for request in recorder.requests:
        assert request.headers["apikey"] == FAKE_KEY
        assert request.headers["Client-Agent"] == BRIDGE_AGENT
        assert request.headers["User-Agent"] == USER_AGENT
        assert request.headers["Content-Type"] == "application/json"


def test_default_message_and_custom_message() -> None:
    """The PUT carries the default message, or the caller's message when given."""
    recorder = Recorder()
    emergency_maintenance("https://aihorde.net", FAKE_KEY, "north", transport=httpx.MockTransport(recorder))
    assert recorder.bodies[1]["maintenance_msg"] == EXIT_MESSAGE
    recorder2 = Recorder()
    emergency_maintenance(
        "https://aihorde.net", FAKE_KEY, "north", "back in a minute", transport=httpx.MockTransport(recorder2)
    )
    assert recorder2.bodies[1]["maintenance_msg"] == "back in a minute"


def test_trailing_slash_in_the_base_url_is_not_doubled() -> None:
    """A horde URL with a trailing slash must not produce a doubled slash in the path."""
    recorder = Recorder()
    emergency_maintenance("https://aihorde.net/", FAKE_KEY, "north-ridge", transport=httpx.MockTransport(recorder))
    assert recorder.requests[0].url.path == "/api/v2/workers/name/north-ridge"
    assert "//" not in recorder.requests[0].url.path.replace("://", "")
    assert recorder.requests[1].url.path == "/api/v2/workers/worker-1"


def test_no_key_sends_nothing() -> None:
    """Without a key the guard answers 'no key' and makes zero requests."""
    recorder = Recorder()
    assert (
        emergency_maintenance("https://aihorde.net", None, "north-ridge", transport=httpx.MockTransport(recorder))
        == "no key"
    )
    assert (
        emergency_maintenance("https://aihorde.net", "", "north-ridge", transport=httpx.MockTransport(recorder))
        == "no key"
    )
    assert recorder.requests == []


def test_lookup_404_is_no_worker_record_and_no_put() -> None:
    """A 404 on the lookup means no such worker: no PUT is attempted."""
    recorder = Recorder(lookup_status=404)
    result = emergency_maintenance("https://aihorde.net", FAKE_KEY, "ghost", transport=httpx.MockTransport(recorder))
    assert result == "no worker record"
    assert [request.method for request in recorder.requests] == ["GET"]


def test_lookup_500_fails_without_raising() -> None:
    """Any other lookup status is a failure line, never an exception."""
    recorder = Recorder(lookup_status=500)
    result = emergency_maintenance("https://aihorde.net", FAKE_KEY, "north", transport=httpx.MockTransport(recorder))
    assert result.startswith("failed: ")


def test_lookup_without_an_id_is_no_worker_record() -> None:
    """A 200 body that carries no worker id is treated like a missing record."""
    recorder = Recorder(lookup_body={"workers": []})
    result = emergency_maintenance("https://aihorde.net", FAKE_KEY, "north", transport=httpx.MockTransport(recorder))
    assert result == "no worker record"
    assert [request.method for request in recorder.requests] == ["GET"]


def test_update_500_fails_without_raising() -> None:
    """A failing PUT is a failure line, never an exception."""
    recorder = Recorder(update_status=500)
    result = emergency_maintenance("https://aihorde.net", FAKE_KEY, "north", transport=httpx.MockTransport(recorder))
    assert result.startswith("failed: ")
    assert [request.method for request in recorder.requests] == ["GET", "PUT"]


def test_transport_error_fails_without_raising() -> None:
    """A transport error anywhere becomes a failure line, never an exception."""
    recorder = Recorder(transport_error=httpx.ConnectError("no route to horde"))
    result = emergency_maintenance("https://aihorde.net", FAKE_KEY, "north", transport=httpx.MockTransport(recorder))
    assert result.startswith("failed: ")
    assert recorder.requests == []


def test_timeout_budget_never_raises() -> None:
    """An exhausted budget becomes a failure line, never an exception."""
    recorder = Recorder()
    result = emergency_maintenance(
        "https://aihorde.net", FAKE_KEY, "north", timeout=0.0, transport=httpx.MockTransport(recorder)
    )
    assert result.startswith("failed: ")
    assert EMERGENCY_BUDGET_S == 3.0  # the default budget stays what the contract fixed


# --------------------------------------------------------------------------- #
# signal exit handler
# --------------------------------------------------------------------------- #


def test_signal_exit_handler_calls_on_exit_with_signal_arguments() -> None:
    """The handler matches signal.signal's (signum, frame) shape and calls on_exit once."""
    calls: list[int] = []
    handler = signal_exit_handler(lambda: calls.append(1))
    handler(15, None)
    handler(1, None)
    assert calls == [1, 1]
    assert len(inspect.signature(handler).parameters) == 2, "the handler takes (signum, frame)"


def test_signal_exit_handler_survives_a_raising_on_exit() -> None:
    """An on_exit that raises must not raise out of the signal handler."""
    calls: list[int] = []

    def bad_exit() -> None:
        calls.append(1)
        raise RuntimeError("shutdown exploded")

    handler = signal_exit_handler(bad_exit)
    handler(15, None)  # must not raise
    assert calls == [1]


def test_install_signal_exit_is_false_on_windows() -> None:
    """Windows has no SIGHUP: nothing is registered and the answer is False."""
    if sys.platform == "win32":
        assert install_signal_exit(lambda: None) is False
    else:  # pragma: no cover - exercised only on POSIX runners
        assert install_signal_exit(lambda: None) is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only registration")
def test_install_signal_exit_returns_true_on_posix() -> None:
    """On POSIX both SIGTERM and SIGHUP are registered (and restored afterwards)."""

    old_term, old_hup = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
    try:
        assert install_signal_exit(lambda: None) is True
        assert signal.getsignal(signal.SIGTERM) is not old_term
        assert signal.getsignal(signal.SIGHUP) is not old_hup
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGHUP, old_hup)


# --------------------------------------------------------------------------- #
# console exit handler (Windows)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ctrl_type", [2, 5, 6])
def test_console_exit_handler_handles_close_logoff_shutdown(ctrl_type: int) -> None:
    """The close, logoff and shutdown events (2, 5, 6) call on_emergency and count as handled."""
    calls: list[int] = []
    handler = console_exit_handler(lambda: calls.append(1))
    assert handler(ctrl_type) is True
    assert calls == [1]


@pytest.mark.parametrize("ctrl_type", [0, 1, 3])
def test_console_exit_handler_leaves_other_events_untouched(ctrl_type: int) -> None:
    """Ctrl+C (0), Ctrl+Break (1) and other control events return False and call nothing."""
    calls: list[int] = []
    handler = console_exit_handler(lambda: calls.append(1))
    assert handler(ctrl_type) is False
    assert calls == []


def test_console_exit_handler_survives_a_raising_on_emergency() -> None:
    """An on_emergency that raises must not raise out of the control handler."""

    def bad() -> None:
        raise RuntimeError("shutdown exploded")

    assert console_exit_handler(bad)(2) is True


def test_install_console_exit_is_false_off_windows() -> None:
    """Off Windows nothing can be installed."""
    if sys.platform != "win32":
        assert install_console_exit(lambda: None) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only registration")
def test_install_console_exit_returns_true_on_windows() -> None:
    """On Windows the handler registers through SetConsoleCtrlHandler."""
    import ctypes

    assert install_console_exit(lambda: None) is True
    # The callback stays referenced at module level (collecting it would crash the process).
    from basalt_worker.tui import exit_guard

    assert exit_guard._CONSOLE_HANDLER_REF is not None
    # Undo the registration so the test process keeps its default console behaviour.
    kernel32 = ctypes.windll.kernel32
    kernel32.SetConsoleCtrlHandler(exit_guard._CONSOLE_HANDLER_REF, False)
