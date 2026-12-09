"""The interface's state store: the one place runtime events become interface state.

A :class:`Store` reduces the runtime's :data:`~basalt_worker.engine.events` stream into a single
:class:`UiState` object. The Textual panes read that object and never mutate it; they act by
posting messages (see ``basalt_worker.tui.messages``) and the ``App`` calls the store's small
public mutators. The store imports nothing from Textual: it is plain sync code, unit-tested
without a terminal.

Privacy (G11): nothing here copies prompt or reply text — no published event carries any, and
no reduction rule below stores a payload's text. Bounded collections (the job rows, the log
ring, the engine output tail and the alert list) keep the memory footprint flat over long
sessions.

Every mutating method bumps :attr:`Store.version` when (and only when) something visible
changed, so panes and the ``App`` can diff cheaply instead of re-rendering blindly.
"""

from __future__ import annotations

import copy
import enum
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from basalt_worker.config.settings import Settings
from basalt_worker.core.model_card import EngineFacts, ModelCard
from basalt_worker.engine.events import (
    AlertEvent,
    CardEvent,
    EngineEvent,
    Event,
    HordeEvent,
    JobEvent,
    LogEvent,
    StatsEvent,
    WorkerEvent,
)
from basalt_worker.engine.jobs_types import Outcome

#: Jobs kept in the history deque (oldest dropped first).
JOB_HISTORY = 200
#: Log events kept in the log deque (oldest dropped first).
LOG_HISTORY = 2000
#: Engine output lines kept in the engine tail deque (oldest dropped first).
ENGINE_LOG_TAIL = 500
#: Active alerts kept (newest last; oldest dropped first).
ALERT_HISTORY = 50
#: The prefix the engine supervisor puts on its output lines before they reach a LogEvent.
ENGINE_LINE_PREFIX = "[engine] "

_TERMINAL_JOB_KINDS = frozenset({"submitted", "faulted", "cancelled", "abandoned"})
_HANDLED_JOB_KINDS = frozenset({"started", "progress", "skipped"}) | _TERMINAL_JOB_KINDS
_HORDE_PAYLOAD_KINDS = ("worker", "account", "performance", "modes", "news", "messages")


def _model_names(payload: object) -> frozenset[str]:
    """The model names in a horde ``models`` payload; entries without a string ``name`` are skipped."""
    if not isinstance(payload, list):
        return frozenset()
    return frozenset(
        name for entry in payload if isinstance(entry, Mapping) and isinstance(name := entry.get("name"), str)
    )


@dataclass
class JobRow:
    """One job as the Jobs pane lists it (metadata only)."""

    job_id: str
    kind: str = ""  # "chat" | "prompt"
    model: str = ""
    state: str = "running"  # running | submitted | faulted | cancelled | abandoned
    detail: str = ""
    started_at: float = 0.0  # time.monotonic() of the "started" event
    duration_s: float | None = None
    reward: float | None = None
    fault_reason: str | None = None
    outcome: Outcome | None = None  # the terminal Outcome (prep, dropped, usage, progress_posts, ...)


@dataclass
class UiState:
    """Everything the interface shows, as it stands after the last applied event."""

    worker_state: str = "unconfigured"
    worker_error: str = ""  # the WorkerEvent detail: why the worker is in that state
    worker_record: dict[str, Any] | None = None  # the horde's record of this worker
    engine_state: str = "unknown"
    engine: EngineFacts = field(default_factory=EngineFacts)
    engine_managed: bool = False
    engine_log_tail: deque[str] = field(default_factory=lambda: deque(maxlen=ENGINE_LOG_TAIL))
    card: ModelCard | None = None
    card_preview: dict[str, Any] = field(default_factory=dict)
    card_ready: bool = False
    card_reason: str = ""
    session: dict[str, Any] = field(default_factory=dict)  # the last session statistics snapshot
    account: dict[str, Any] | None = None
    workers: list[dict[str, Any]] = field(default_factory=list)  # every worker of the key (set by the App)
    performance: dict[str, Any] | None = None
    modes: dict[str, Any] | None = None
    news: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)  # moderator messages
    known_models: frozenset[str] = frozenset()  # the model names the horde knows (for the card's suggestions)
    skipped: dict[str, int] = field(default_factory=dict)
    horde_stale: bool = False  # the last horde poll failed
    horde_last_ok_ts: float | None = None
    jobs: deque[JobRow] = field(default_factory=lambda: deque(maxlen=JOB_HISTORY))
    selected_job: str | None = None
    alerts: list[AlertEvent] = field(default_factory=list)
    logs: deque[LogEvent] = field(default_factory=lambda: deque(maxlen=LOG_HISTORY))
    settings: Settings | None = None
    privacy_show_prompts: bool = False
    last_refresh: float = 0.0


class Store:
    """Reduces runtime events into one :class:`UiState`; the interface reads it and never mutates it."""

    def __init__(self, settings: Settings | None = None, *, now: float | None = None) -> None:
        """Create an empty store.

        Args:
            settings: Initial settings, applied exactly like :meth:`set_settings` (without counting
                as a change; the store starts at version 0).
            now: The time the store came up; becomes the initial ``state.last_refresh`` so the
                interface can show an age even before the first refresh. ``None`` leaves it 0.0.
        """
        self._state = UiState()
        self._version = 0
        if settings is not None:
            self._install_settings(settings)
        if now is not None:
            self._state.last_refresh = now

    @property
    def state(self) -> UiState:
        """The live state object; panes treat it as read-only."""
        return self._state

    @property
    def version(self) -> int:
        """Bumped by every public mutator that changed something visible (``apply`` included)."""
        return self._version

    # --- reduction -----------------------------------------------------------------

    def apply(self, event: Event, now: float | None = None) -> bool:
        """Reduce one runtime event into the state.

        Args:
            event: The runtime event (an :class:`~basalt_worker.engine.events.Event` subclass).
            now: The monotonic time of the reduction; defaults to ``time.monotonic()``.

        Returns:
            True when something visible changed (and :attr:`version` moved); False when the
            event changed nothing — including events of unknown types.
        """
        if now is None:
            now = time.monotonic()
        if isinstance(event, WorkerEvent):
            changed = self._apply_worker(event)
        elif isinstance(event, EngineEvent):
            changed = self._apply_engine(event)
        elif isinstance(event, CardEvent):
            changed = self._apply_card(event)
        elif isinstance(event, StatsEvent):
            changed = self._apply_stats(event)
        elif isinstance(event, JobEvent):
            changed = self._apply_job(event, now)
        elif isinstance(event, HordeEvent):
            changed = self._apply_horde(event, now)
        elif isinstance(event, AlertEvent):
            changed = self._apply_alert(event)
        elif isinstance(event, LogEvent):
            changed = self._apply_log(event)
        else:
            return False
        if changed:
            self._version += 1
        return changed

    def _apply_worker(self, event: WorkerEvent) -> bool:
        """Worker state and the reason it is in it."""
        changed = self._state.worker_state != event.state or self._state.worker_error != event.detail
        self._state.worker_state = event.state
        self._state.worker_error = event.detail
        return changed

    def _apply_engine(self, event: EngineEvent) -> bool:
        """Engine state; fresh facts are always a new snapshot worth a redraw."""
        changed = self._state.engine_state != event.state or event.facts is not None
        self._state.engine_state = event.state
        if event.facts is not None:
            self._state.engine = copy.deepcopy(event.facts)
        return changed

    def _apply_card(self, event: CardEvent) -> bool:
        """The advertisement as it stands right now, plus why it is (not) ready."""
        old = (self._state.card, self._state.card_preview, self._state.card_ready, self._state.card_reason)
        preview = dict(event.pop_body)
        self._state.card = event.card
        self._state.card_preview = preview
        self._state.card_ready = event.ready
        self._state.card_reason = event.reason
        return event.card is not old[0] or preview != old[1] or event.ready != old[2] or event.reason != old[3]

    def _apply_stats(self, event: StatsEvent) -> bool:
        """The last session statistics snapshot; only mappings are accepted."""
        if not isinstance(event.snapshot, Mapping):
            return False
        snapshot = dict(event.snapshot)
        changed = snapshot != self._state.session
        self._state.session = snapshot
        return changed

    def _apply_job(self, event: JobEvent, now: float) -> bool:
        """One job's row: created on ``started``, updated on ``progress``, finished by a terminal kind.

        ``skipped`` events carry cumulative counters and update the state's counters instead of a row.
        An unknown kind (e.g. ``popped``) changes nothing.
        """
        if event.kind == "skipped":
            if not event.skipped:
                return False
            before = dict(self._state.skipped)
            self._state.skipped.update(event.skipped)  # the counters arrive cumulative: store as given
            return before != self._state.skipped
        if event.kind not in _HANDLED_JOB_KINDS:
            return False
        row = self._find_or_create_row(event.job_id)
        before = self._row_signature(row)
        if event.kind == "started":
            row.state = "running"
            row.started_at = now
            row.kind = event.job_kind
            row.model = event.model
            row.detail = event.detail
        elif event.kind == "progress":
            row.detail = event.detail
        else:  # terminal: submitted | faulted | cancelled | abandoned
            row.state = event.kind
            row.detail = event.detail
            row.outcome = event.outcome
            if event.outcome is not None:
                row.reward = event.outcome.reward
                reason = event.outcome.fault_reason
                row.fault_reason = reason.value if isinstance(reason, enum.Enum) else reason
                row.duration_s = event.outcome.duration_s
            if isinstance(event.kudos, int | float) and not isinstance(event.kudos, bool):
                row.reward = float(event.kudos)  # the event's kudos wins over the outcome's reward
        return self._row_signature(row) != before

    def _apply_horde(self, event: HordeEvent, now: float) -> bool:
        """Horde monitor payloads by kind.

        An ``error`` marks the state stale; every other kind is proof that the horde answers,
        so each of them clears the marker and stamps the time before doing its own work.
        """
        if event.kind == "error":
            if self._state.horde_stale:
                return False
            self._state.horde_stale = True
            return True
        changed = self._poll_succeeded(now)
        if event.kind == "models":
            names = _model_names(event.payload)
            changed = names != self._state.known_models or changed
            self._state.known_models = names
            return changed
        if event.kind in _HORDE_PAYLOAD_KINDS:
            name = "worker_record" if event.kind == "worker" else event.kind
            old = getattr(self._state, name)
            setattr(self._state, name, event.payload)
            return old != event.payload or changed
        return changed

    def _poll_succeeded(self, now: float) -> bool:
        """The horde answered: clear the stale marker and stamp the time; True when that changed something."""
        changed = self._state.horde_stale or self._state.horde_last_ok_ts != now
        self._state.horde_stale = False
        self._state.horde_last_ok_ts = now
        return changed

    def _apply_alert(self, event: AlertEvent) -> bool:
        """Replace any alert with the same key in place, else append; keep the newest ALERT_HISTORY.

        An empty key is stored as-is (it never replaces anything).
        """
        alerts = self._state.alerts
        if event.key:
            for index, alert in enumerate(alerts):
                if alert.key == event.key:
                    unchanged = alert == event
                    alerts[index] = event
                    return not unchanged
        alerts.append(event)
        excess = len(alerts) - ALERT_HISTORY
        if excess > 0:
            del alerts[:excess]
        return True

    def _apply_log(self, event: LogEvent) -> bool:
        """Append to the log; engine output lines are split into the engine tail without their prefix."""
        self._state.logs.append(event)
        if event.message.startswith(ENGINE_LINE_PREFIX):
            self._state.engine_log_tail.append(event.message[len(ENGINE_LINE_PREFIX) :])
        return True

    # --- direct mutators -------------------------------------------------------------

    def dismiss_alert(self, key: str) -> bool:
        """Remove the first alert with ``key``; True when one was removed."""
        alerts = self._state.alerts
        for index, alert in enumerate(alerts):
            if alert.key == key:
                del alerts[index]
                self._version += 1
                return True
        return False

    def toggle_privacy(self, show: bool | None = None) -> bool:
        """Set prompt visibility; ``None`` flips it. Returns the new value."""
        new = (not self._state.privacy_show_prompts) if show is None else show
        if new != self._state.privacy_show_prompts:
            self._state.privacy_show_prompts = new
            self._version += 1
        return new

    def select_job(self, job_id: str | None) -> bool:
        """Select a job (``None`` clears); True when the selection changed."""
        if self._state.selected_job == job_id:
            return False
        self._state.selected_job = job_id
        self._version += 1
        return True

    def set_settings(self, settings: Settings) -> None:
        """Install settings and the flags derived from them (managed engine, prompt visibility)."""
        before = (self._state.settings, self._state.engine_managed, self._state.privacy_show_prompts)
        self._install_settings(settings)
        if before != (self._state.settings, self._state.engine_managed, self._state.privacy_show_prompts):
            self._version += 1

    def set_workers(self, records: list[dict[str, Any]]) -> bool:
        """Replace the horde's list of every worker of the key; True when it changed."""
        records = list(records)
        if self._state.workers == records:
            return False
        self._state.workers = records
        self._version += 1
        return True

    def mark_refresh(self, now: float | None = None) -> None:
        """Stamp a refresh of the horde data (the interface shows its age); the version always moves."""
        self._state.last_refresh = time.monotonic() if now is None else now
        self._version += 1

    def job(self, job_id: str) -> JobRow | None:
        """The row for ``job_id``, or None when no such job was seen."""
        for row in reversed(self._state.jobs):  # newest-created first
            if row.job_id == job_id:
                return row
        return None

    # --- internals ---------------------------------------------------------------------

    def _install_settings(self, settings: Settings) -> None:
        """Write the settings and their derived flags; shared by ``__init__`` and :meth:`set_settings`."""
        self._state.settings = settings
        self._state.engine_managed = settings.engine.mode == "managed"
        self._state.privacy_show_prompts = settings.ui.show_prompts

    def _find_or_create_row(self, job_id: str) -> JobRow:
        """The row for ``job_id``, created and appended (newest last) when not present."""
        for row in reversed(self._state.jobs):
            if row.job_id == job_id:
                return row
        row = JobRow(job_id=job_id)
        self._state.jobs.append(row)  # the deque bound drops the oldest rows
        return row

    @staticmethod
    def _row_signature(row: JobRow) -> tuple[Any, ...]:
        """Everything a reduction may mutate, for before/after change detection."""
        return (
            row.kind,
            row.model,
            row.state,
            row.detail,
            row.started_at,
            row.duration_s,
            row.reward,
            row.fault_reason,
            row.outcome,
        )
