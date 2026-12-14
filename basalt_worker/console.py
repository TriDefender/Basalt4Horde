"""What the process's console may be asked to carry: hardened streams, display-safe text.

Two facts about the terminal drive this module:

1. Every screen update is rendered to a string and a background thread writes it to
   ``sys.__stdout__`` (Textual's Windows driver) or ``sys.__stderr__`` (its Linux
   driver). The stream's error handler decides what happens to a character that the
   stream's encoding cannot represent: under ``strict`` the write raises inside the
   writer thread, the thread dies, and once Textual's output queue fills the whole
   interface freezes. One emoji in a horde prompt — on a console whose code page has
   no emoji — would take the entire bridge down. :func:`harden_console_streams`
   relaxes the handlers before the interface runs so such characters appear as
   ``\\U0001f600``-style escapes instead of killing the process.

2. Text kept for the interface arrives from outside (a horde request's prompt or chat
   content). A terminal obeys the control characters inside it: an ESC can clear the
   screen, retitle the window or turn the rest of the text into a hyperlink.
   :func:`terminal_safe` strips exactly those — the C0 set (tab and newline are the
   text's own formatting and survive), DEL and the C1 set — leaving everything else,
   emoji and Chinese included, untouched.

Neither function is allowed to fail a launch: a stream that cannot be reconfigured
(test captures, windowed builds without a console) is left as it is.
"""

from __future__ import annotations

import sys
from contextlib import suppress

__all__ = ["harden_console_streams", "harden_stream", "terminal_safe"]

#: The streams the terminal interface's frames may be written to.
_STREAM_NAMES = ("__stdout__", "__stderr__", "stdout", "stderr")

#: The error handler the writer thread's output needs: every character the stream's
#: encoding cannot represent becomes a readable escape instead of raising.
_SAFE_ERRORS = "backslashreplace"


def harden_stream(stream: object) -> None:
    """Relax one stream's error handler so an unencodable character cannot kill its writer.

    Args:
        stream: Any object; the ones without a ``reconfigure`` (test captures,
            replaced streams) and the ones that refuse the change are left alone.
    """
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is None:
        return
    # Hardening may never be the reason a launch fails: a closed, replaced or otherwise
    # un-reconfigurable stream is simply left as it is.
    with suppress(Exception):  # noqa: BLE001 - see above; the whole point is never to raise
        reconfigure(errors=_SAFE_ERRORS)


def harden_console_streams() -> None:
    """Harden every console stream of this process (see the module docstring).

    Call it once before the interface runs. Idempotent, and never raises.
    """
    for name in _STREAM_NAMES:
        harden_stream(getattr(sys, name, None))


def terminal_safe(text: str) -> str:
    """``text`` without the control characters a terminal would obey or choke on.

    Stripped: C0 (``\\x00``–``\\x1f``, ESC included), DEL and the C1 set
    (``\\x7f``–``\\x9f``). Kept: tab and newline — the text's own formatting — and
    everything else, emoji and Chinese included (whether the console can encode them
    is :func:`harden_console_streams`' business, not this one's).
    """
    kept: list[str] = []
    for char in text:
        code = ord(char)
        if char == "\t" or char == "\n" or not (code < 0x20 or 0x7F <= code <= 0x9F):
            kept.append(char)
    return "".join(kept)
