"""Tests for :mod:`basalt_worker.console`: streams the writer cannot kill, text the
terminal cannot be made to obey.

The first group states the danger as a fact — a strict stream dies on a character its
encoding cannot carry — and then locks the hardening that keeps the interface's writer
thread alive through one. The second group locks what ``terminal_safe`` strips and,
just as importantly, what it keeps.
"""

from __future__ import annotations

import io
import sys
from contextlib import suppress

import pytest

from basalt_worker.console import harden_console_streams, harden_stream, terminal_safe

#: The streams ``harden_console_streams`` owns.
_STREAM_NAMES = ("__stdout__", "__stderr__", "stdout", "stderr")


def _strict_stream(encoding: str) -> io.TextIOWrapper:
    """A stream that raises on the first character its encoding cannot carry.

    ``newline="\\n"`` keeps the write from translating newlines to the platform's
    separator, so the byte assertions below see exactly what was written.
    """
    return io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict", newline="\n")


# --------------------------------------------------------------------------- #
# The danger, stated as a fact
# --------------------------------------------------------------------------- #


def test_a_strict_stream_dies_on_a_character_its_encoding_cannot_carry() -> None:
    """The crash the hardening exists for: gbk (this machine's console) cannot carry an emoji."""
    stream = _strict_stream("gbk")
    with pytest.raises(UnicodeEncodeError):
        stream.write("\U0001f600")
    # …and utf-8 cannot carry a lone surrogate either.
    utf8 = _strict_stream("utf-8")
    with pytest.raises(UnicodeEncodeError):
        utf8.write("\ud800")


# --------------------------------------------------------------------------- #
# harden_stream / harden_console_streams
# --------------------------------------------------------------------------- #


def test_harden_stream_lets_the_unencodable_through_as_an_escape() -> None:
    """After hardening, an emoji on a gbk stream is written as its escape — no raise."""
    stream = _strict_stream("gbk")
    harden_stream(stream)
    stream.write("ok \U0001f600")
    stream.flush()
    assert stream.buffer.getvalue() == b"ok \\U0001f600"


def test_harden_stream_lets_a_lone_surrogate_through_as_an_escape() -> None:
    """A lone surrogate — unencodable in every codec — degrades the same way."""
    stream = _strict_stream("utf-8")
    harden_stream(stream)
    stream.write("\ud800x")
    stream.flush()
    assert stream.buffer.getvalue() == b"\\ud800x"


def test_harden_stream_leaves_encodable_text_byte_identical() -> None:
    """The handler is only a floor: what the encoding can carry is written as before."""
    stream = _strict_stream("utf-8")
    harden_stream(stream)
    text = "plain 你好 \U0001f600\n"
    stream.write(text)
    stream.flush()
    assert stream.buffer.getvalue() == text.encode("utf-8")


def test_harden_stream_tolerates_what_it_cannot_reconfigure() -> None:
    """A stream without ``reconfigure``, a missing stream, a closed stream: never a raise."""

    class Stub:
        """An object with no ``reconfigure`` at all — a replaced or harness stream."""

    harden_stream(Stub())
    harden_stream(None)
    closed = _strict_stream("utf-8")
    closed.close()
    harden_stream(closed)  # reconfigure on a closed stream raises; hardening swallows it


def test_harden_console_streams_reaches_every_real_stream_and_restores_them() -> None:
    """The function's own call on this process: every reconfigurable stream ends up
    forgiving, and the test leaves the process exactly as it found it."""
    targets = [
        stream
        for stream in (getattr(sys, name, None) for name in _STREAM_NAMES)
        if stream is not None and hasattr(stream, "reconfigure") and hasattr(stream, "errors")
    ]
    saved = [(stream, stream.errors) for stream in targets]
    try:
        harden_console_streams()
        assert all(stream.errors == "backslashreplace" for stream in targets)
    finally:
        for stream, errors in saved:
            with suppress(Exception):
                stream.reconfigure(errors=errors)


# --------------------------------------------------------------------------- #
# terminal_safe
# --------------------------------------------------------------------------- #


def test_terminal_safe_strips_the_characters_a_terminal_would_obey() -> None:
    """The ESC goes, so the sequence behind it can no longer drive the terminal."""
    assert terminal_safe("a\x1b[31mb") == "a[31mb"  # the colour cannot start
    assert terminal_safe("a\x1b[2Jb") == "a[2Jb"  # nor can the screen clear
    assert terminal_safe("\x1b]0;pwned\x07x") == "]0;pwnedx"  # nor a title change
    assert terminal_safe("a\x00b\x07c") == "abc"  # NUL and the bell have no place in text


def test_terminal_safe_keeps_tab_and_newline() -> None:
    """The text's own formatting survives."""
    assert terminal_safe("a\tb\nc") == "a\tb\nc"


def test_terminal_safe_strips_del_and_the_c1_set() -> None:
    assert terminal_safe("\x7fdel\x80c1\x9fend") == "delc1end"


def test_terminal_safe_keeps_what_the_console_must_still_render() -> None:
    """Emoji, Chinese, markup brackets and dashes survive: what the console's encoding
    cannot carry is :func:`harden_console_streams`' business, not this one's."""
    text = "\U0001f600 你好 [System] note — dash / bold[/]"
    assert terminal_safe(text) == text


def test_terminal_safe_is_idempotent_and_empty_safe() -> None:
    assert terminal_safe("") == ""
    once = terminal_safe("a\x1bb")
    assert terminal_safe(once) == once
