"""The rotating file log behind the redaction filter (plan §3.5, D11).

Everything the runtime wants read is published on the bus as a ``LogEvent``; the interface keeps
its own in-memory ring of them. This module is the second destination: a rotating file in the
user's log directory. Every line passes :func:`redact` first — an API key or an authorization
header is replaced where it is named, and the key values this process knows disappear wherever
they occur — so a secret that slips into a message is never written to disk (G2).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from basalt_worker.engine.events import Event, LogEvent

#: One log file grows to this before it rolls over.
LOG_MAX_BYTES = 5 * 1024 * 1024
#: Rolled-over files kept next to the live one.
LOG_BACKUP_COUNT = 3

_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}

# a named secret: `apikey: "…"`, `"Authorization": "Bearer …"`, `api_key=…`
_NAMED_SECRET = re.compile(r"(?i)(api[\s_-]*key|apikey|authorization)\b([\"']?\s*[:=]\s*[\"']?)([^\s,\"'}\]]+)")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub API keys and authorization headers from ``text``.

    A secret is replaced where it is named (``apikey: ***``), a bearer token wherever it
    follows the word "Bearer", and every value in ``secrets`` this process knows wherever it
    occurs at all — the last rule is the one that never depends on how the message was worded.
    """
    out = _BEARER.sub("Bearer ***", text)
    out = _NAMED_SECRET.sub(lambda match: f"{match.group(1)}{match.group(2)}***", out)
    for secret in secrets:
        if secret and len(secret) >= 4:  # a shorter value would shred ordinary words
            out = out.replace(secret, "***")
    return out


class RotatingLogSink:
    """Writes every ``LogEvent`` at or above ``level`` to a rotating file, redacted."""

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = LOG_MAX_BYTES,
        backup_count: int = LOG_BACKUP_COUNT,
        secrets: Iterable[str] = (),
        level: str = "info",
    ) -> None:
        self.path = path
        self.level_name = level.lower()
        if self.level_name not in _LEVELS:
            raise ValueError(f"unknown log level {level!r}; expected one of {tuple(_LEVELS)}")
        self._minimum = _LEVELS[self.level_name]
        self._secrets = tuple(secret for secret in secrets if secret)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handler: RotatingFileHandler | None = RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
        )
        self._handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        self._logger = logging.Logger("basalt_worker", self._minimum)  # private: nothing leaks to the root logger
        self._logger.addHandler(self._handler)

    def __call__(self, event: Event) -> None:
        """Bus subscriber: append one log event's redacted message when its level qualifies."""
        if not isinstance(event, LogEvent):
            return
        level = _LEVELS.get(event.level, logging.INFO)
        if level >= self._minimum:
            self._logger.log(level, redact(event.message, self._secrets))

    def close(self) -> None:
        """Flush and release the file; safe to call more than once."""
        handler, self._handler = self._handler, None
        if handler is not None:
            self._logger.removeHandler(handler)
            handler.close()

    def lines(self) -> list[str]:
        """The live file's current content, for tests and the log pane's hint."""
        text: Any = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        return [line for line in text.splitlines() if line]
