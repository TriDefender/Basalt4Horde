"""The redaction filter and the rotating file sink (``basalt_worker/logsink``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from basalt_worker.engine.events import AlertEvent, LogEvent
from basalt_worker.logsink import LOG_BACKUP_COUNT, LOG_MAX_BYTES, RotatingLogSink, redact

HORDE_KEY = "fake-horde-key-0000"
ENGINE_KEY = "fake-engine-key-0000"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("apikey=fake-horde-key-0000", "apikey=***"),
        ('{"apikey": "fake-horde-key-0000"}', '{"apikey": "***"}'),
        ('{"Authorization": "Bearer abcdef123456"}', '{"Authorization": "*** ***"}'),
        ("Authorization: Bearer abcdef123456", "Authorization: *** ***"),
        ("api_key: fake-engine-key-0000", "api_key: ***"),
        ("api-key = 'fake-engine-key-0000'", "api-key = '***'"),
        ("API key: whatever-comes-here", "API key: ***"),
        ("the horde answered 503; backing off 2s", "the horde answered 503; backing off 2s"),  # nothing to scrub
        ("job abc submitted (kudos 1.5)", "job abc submitted (kudos 1.5)"),
        ("bearer short", "bearer short"),  # too short to be a token
    ],
)
def test_redact_replaces_a_secret_where_it_is_named(text: str, expected: str) -> None:
    assert redact(text) == expected


def test_redact_erases_the_known_key_values_wherever_they_occur() -> None:
    text = f"connecting with {HORDE_KEY} and the engine key {ENGINE_KEY}; a normal line stays"
    assert redact(text, [HORDE_KEY, ENGINE_KEY]) == "connecting with *** and the engine key ***; a normal line stays"
    assert redact("abc", ["abc"]) == "abc"  # a value too short to be a key never shreds ordinary words
    assert redact("", ["", "fake-horde-key-0000"]) == ""


def test_the_sink_writes_level_filtered_redacted_lines(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "basalt-worker.log"
    sink = RotatingLogSink(path, secrets=[HORDE_KEY])
    try:
        sink(LogEvent(level="debug", message="debug line"))
        sink(LogEvent(level="info", message=f"worker online as bridge; key {HORDE_KEY}"))
        sink(LogEvent(level="warning", message="pop failed (status 0, rc unreachable); backing off 1s"))
        sink(AlertEvent(level="error", title="not a log event", key="x"))  # only log events are written
        sink(LogEvent(level="nonsense", message="an unknown level reads as info"))
    finally:
        sink.close()
        sink.close()  # idempotent

    lines = sink.lines()
    assert [line.split(" ", 2)[2] for line in lines] == [  # date and time stripped: level, then message
        "INFO worker online as bridge; key ***",
        "WARNING pop failed (status 0, rc unreachable); backing off 1s",
        "INFO an unknown level reads as info",
    ]
    date, time, _ = lines[0].split(" ", 2)
    assert date[:4].isdigit() and len(date) == 10 and len(time) == 8  # "2026-12-09 02:47:39 …"
    assert HORDE_KEY not in path.read_text(encoding="utf-8")


def test_the_level_setting_admits_its_own_level_and_above(tmp_path: Path) -> None:
    for level, admitted in (("debug", 4), ("info", 3), ("warning", 2), ("error", 1)):
        sink = RotatingLogSink(tmp_path / f"{level}.log", level=level)
        try:
            for event_level in ("debug", "info", "warning", "error"):
                sink(LogEvent(level=event_level, message=f"a {event_level} line"))
        finally:
            sink.close()
        assert len(sink.lines()) == admitted, level
    with pytest.raises(ValueError, match="unknown log level"):
        RotatingLogSink(tmp_path / "never.log", level="chatty")


def test_the_file_rolls_over_and_keeps_a_bounded_number_of_backups(tmp_path: Path) -> None:
    path = tmp_path / "basalt-worker.log"
    assert (LOG_MAX_BYTES, LOG_BACKUP_COUNT) == (5 * 1024 * 1024, 3)  # the plan's 5 MB × 3
    sink = RotatingLogSink(path, max_bytes=600, backup_count=2)
    try:
        for number in range(60):  # far more than 600 bytes × 3 files
            sink(LogEvent(level="info", message=f"line {number:03d} " + "x" * 40))
    finally:
        sink.close()
    rolled = sorted(tmp_path.glob("basalt-worker.log*"))
    assert [file.name for file in rolled] == ["basalt-worker.log", "basalt-worker.log.1", "basalt-worker.log.2"]
    assert all(file.stat().st_size <= 700 for file in rolled)
    assert "line 059" in path.read_text(encoding="utf-8")  # the live file holds the newest lines
